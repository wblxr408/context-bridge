"""Internal model sharing within the existing budgeted worker tree.

The native MCP keeps its own retrieval and indexing semantics, but sends numeric
inference to the same model owner as enhanced retrieval. No extra process/store.
"""
import hmac
import json
import os
import secrets
import socket
import socketserver
import threading
import asyncio
import functools
import logging
from resource_client import receive,send,MAX_REQUEST,MAX_RESPONSE


class InferenceBridge:
    def __init__(self, models):
        self.models=models
        self.token=secrets.token_urlsafe(32)
        owner=self
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(5)
                try:
                    request=receive(self.request,MAX_REQUEST)
                    if not isinstance(request,dict) or not hmac.compare_digest(str(request.get('token','')),owner.token):
                        raise PermissionError('Inference authentication failed')
                    texts=request.get('texts')
                    if not isinstance(texts,list) or not 1<=len(texts)<=2 or any(not isinstance(x,str) for x in texts):
                        raise ValueError('Inference requires one or two text inputs')
                    operation=request.get('operation')
                    if operation=='embed' and request.get('model')==models.embedding_name:
                        result=models.embed(texts)
                    elif operation=='rerank' and request.get('model')==models.reranker_name and isinstance(request.get('query'),str):
                        result=models.rerank(request['query'],texts)
                    else:raise ValueError('Unsupported inference operation/model')
                    send(self.request,{'result':result},MAX_RESPONSE)
                except Exception as exc:
                    try:send(self.request,{'error':str(exc)[:600]},MAX_RESPONSE)
                    except OSError:pass
        # One handler, bounded socket backlog; model access also shares a lock
        # with foreground inference. Native background indexing cannot fan out.
        self.server=socketserver.TCPServer(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()

    def environment(self):
        return {'ENGINEERING_INFERENCE':json.dumps({'port':self.server.server_address[1],'token':self.token})}

    def close(self):
        self.server.shutdown();self.server.server_close()


class RemoteModel:
    def __init__(self, model_name):self.model_name=model_name
    def call(self,operation,texts,query=None):
        endpoint=json.loads(os.environ['ENGINEERING_INFERENCE'])
        with socket.create_connection(('127.0.0.1',endpoint['port']),timeout=5) as sock:
            sock.settimeout(120)
            send(sock,{'token':endpoint['token'],'model':self.model_name,
                       'operation':operation,'texts':texts,'query':query},MAX_REQUEST)
            response=receive(sock,MAX_RESPONSE)
        if 'error' in response:raise RuntimeError(response['error'])
        return response['result']
    def embed(self,texts,**kwargs):
        batch=[]
        for text in texts:
            batch.append(text)
            if len(batch)==2:
                yield from self.call('embed',batch);batch=[]
        if batch:yield from self.call('embed',batch)
    def rerank(self,query,documents,**kwargs):
        batch=[]
        for text in documents:
            batch.append(text)
            if len(batch)==2:
                yield from self.call('rerank',batch,query);batch=[]
        if batch:yield from self.call('rerank',batch,query)


def limit_write_advisory(seconds=10):
    """A committed note must not lose its receipt waiting on optional recommendations."""
    from basic_memory.mcp.tools import write
    original=write._similar_notes
    if getattr(original,'_engineering_bounded',False):return
    @functools.wraps(original)
    async def bounded(*args,**kwargs):
        try:return await asyncio.wait_for(original(*args,**kwargs),timeout=seconds)
        except TimeoutError:
            logging.warning('Note saved; optional similar-note advice exceeded its time budget')
            return []
    bounded._engineering_bounded=True
    write._similar_notes=bounded


class _OnDemandTemplates:
    """The native HTTP prompt router owns rendering. No template is used by MCP discovery."""
    def __getattr__(self, name):
        from basic_memory.api.template_loader import template_loader
        return getattr(template_loader, name)


def install_native_providers():
    # Basic Memory 1.0 eagerly builds the entire Handlebars grammar when
    # importing its HTTP prompt router. Defer only that one dependency of
    # the router. All request validators, routes and tools load normally.
    # This is the single-threaded, private child before the server starts.
    import sys
    from types import ModuleType
    import basic_memory
    key='basic_memory.api.template_loader'
    if (getattr(basic_memory,'__version__',None)!='1.0.0' or
            os.environ.get('ENGINEERING_MEMORY_NATIVE_RAW')!='1' or key in sys.modules):
        return _install_providers()
    shim=ModuleType(key)
    shim.template_loader=_OnDemandTemplates()
    sys.modules[key]=shim
    try:
        return _install_providers()
    finally:
        if sys.modules.get(key) is shim:
            del sys.modules[key]


def _install_providers():
    # Process-local dependency injection; installed packages remain untouched.
    from basic_memory.repository.fastembed_provider import FastEmbedEmbeddingProvider
    from basic_memory.repository.fastembed_rerank_provider import FastEmbedRerankProvider
    FastEmbedEmbeddingProvider._create_model=lambda provider:RemoteModel(provider._resolved_model_name())
    FastEmbedRerankProvider._create_model=lambda provider:RemoteModel(provider.model_name)
    limit_write_advisory()
