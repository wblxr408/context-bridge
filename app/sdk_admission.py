"""Installed Basic Memory SDK/CLI read adapter; same policy as the managed MCP bridge.

No process, models or listener are started here. The private managed provider is raw:
its parent adapter applies policy after native discovery and before client pagination.
"""
from functools import wraps
import inspect
import json
import os
import asyncio
import uuid
from pathlib import Path

def governed(name,*,compatible=True,service_home=None):
    def decorate(function):
        signature=inspect.signature(function,eval_str=True)
        @wraps(function)
        async def wrapped(*args,**kwargs):
            if not compatible:raise RuntimeError('Native SDK contract changed; review required before access')
            writing=name in {'bm_write','bm_edit'}
            operation=kwargs.pop('operation_id',None) if writing else None
            if os.environ.get('ENGINEERING_MEMORY_NATIVE_RAW')=='1':
                native={k:v for k,v in kwargs.items() if k not in {'include_history','scope'} or k in signature.parameters}
                return await function(*args,**native)
            extras={k:kwargs.pop(k) for k in ('include_history','scope') if k in kwargs and k not in signature.parameters}
            bound=signature.bind(*args,**kwargs)
            supplied=dict(bound.arguments)
            bound.apply_defaults();arguments=dict(bound.arguments)
            history=arguments.pop('include_history',extras.get('include_history',False));scope=arguments.pop('scope',extras.get('scope'))
            if type(history) is not bool:raise ValueError('include_history must be boolean')
            if writing:
                from deferred_writes import WriteQueue
                home=Path(os.environ.get('ENGINEERING_MEMORY_HOME') or service_home or Path.home()/'.codex/services/engineering-memory')
                source=arguments if operation is None else supplied
                native={k:v for k,v in source.items() if k!='context' and v is not None}
                if operation is not None:native['operation_id']=operation
                message={'method':'tools/call','params':{'name':name,'arguments':native},
                         '_engineering_request_key':'sdk:'+uuid.uuid4().hex}
                # Same existing queue as broker and offline helper. No API timeout
                # or second background processor; the owning listener drains it.
                def enqueue():return WriteQueue(home,existing=True).enqueue(message)
                receipt=await asyncio.to_thread(enqueue)
                return receipt if arguments.get('output_format')=='json' else json.dumps(receipt,ensure_ascii=False)
            from memory_runtime import MemoryRuntime
            from native_lifecycle import NativeLifecycle, unbound_error
            from memory_integration import mcp_result
            from session_scope import resolve_startup_session_scope
            home=Path(os.environ.get('ENGINEERING_MEMORY_HOME') or service_home or Path.home()/'.codex/services/engineering-memory')
            config=json.loads((home/'config.json').read_text(encoding='utf-8'))
            session_scope=resolve_startup_session_scope(config=config)
            memory=MemoryRuntime(config['vault'],home/'state.sqlite',use_models=False)
            try:
                adapter=NativeLifecycle(memory,session_scope=session_scope,
                                        allow_unscoped_admin=config.get('allow_unscoped_admin') is True)
                context=arguments.pop('context',None)
                native={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':dict(arguments)}}
                if scope and name in {'bm_search','bm_context','recent_activity','bm_list','bm_find'}:
                    native['params']['arguments']['scope']=scope
                if history:native['params']['arguments']['include_history']=True
                original_format=arguments.get('output_format','json')
                if session_scope is None and history and not adapter.admin:
                    early={'result':unbound_error(memory.db,name)}
                else:
                    early=adapter.request(native)
                if early is not None:
                    data=early['result']['structuredContent']['result']
                    return data if original_format=='json' else json.dumps(data,ensure_ascii=False)
                pending=[native]
                while pending:
                    current=pending.pop(0)
                    params=current['params']['arguments']
                    response=await function(**params,context=context)
                    data=adapter.response({'jsonrpc':'2.0','id':1,'result':mcp_result(response)},pending.append)
                    if data is None:continue
                    data=data['result']['structuredContent']['result']
                    return data if original_format=='json' else json.dumps(data,ensure_ascii=False)
                return {'results':[],'total':0}
            finally:memory.close()
        additions=[]
        if name in {'bm_write','bm_edit'} and 'operation_id' not in signature.parameters:
            additions.append(inspect.Parameter('operation_id',inspect.Parameter.KEYWORD_ONLY,default=None,annotation=str|None))
        if name in {'bm_read','bm_search','bm_context','recent_activity','bm_list','bm_find'}:
            for key,default,annotation in [('include_history',False,bool),('scope',None,str|None)]:
                if key not in signature.parameters:additions.append(inspect.Parameter(key,inspect.Parameter.KEYWORD_ONLY,default=default,annotation=annotation))
        params=list(signature.parameters.values())
        pos=next((i for i,p in enumerate(params) if p.kind==inspect.Parameter.VAR_KEYWORD),len(params))
        wrapped.__signature__=signature.replace(parameters=params[:pos]+additions+params[pos:])
        wrapped.__annotations__=inspect.get_annotations(function,eval_str=True)
        wrapped.__annotations__.update({p.name:p.annotation for p in additions})
        return wrapped
    return decorate
