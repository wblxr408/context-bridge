"""Extend the existing Basic Memory stdio server, preserving unsupported native requests."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from memory_integration import dispatch,extra_tools,mcp_result
from memory_runtime import runtime_from_config
from model_synthesis import generator_from_config
from native_lifecycle import NativeLifecycle, deliver, mcp_error, unbound_error, workspace_read
from resource_client import WorkspaceBinding
from session_scope import out_of_scope_payload
from uuid import uuid4

_ROOTS_REPLY = object()

class Adapter:
    def __init__(self,memory,config,home,*,session_scope=None,session_id=None,clock=None):
        self.memory,self.config,self.home=memory,config,home
        self.list_ids=set()
        self.context_ids={}
        from session_scope import resolve_startup_session_scope
        resolved_scope=resolve_startup_session_scope(explicit_scope=session_scope,config=config)
        self.session_id=session_id or uuid4().hex
        self.clock=clock
        self.workspace = WorkspaceBinding(resolved_scope)
        self.lifecycle=NativeLifecycle(memory,session_scope=resolved_scope,session_id=self.session_id,clock=clock,
                                       allow_unscoped_admin=config.get('allow_unscoped_admin') is True)
        self.send_native=None
        self.send_client=None

    @property
    def session_scope(self):
        return self.lifecycle.scope_gate.bound_scope()

    def _active_gate(self, message):
        """Derive trusted server-side scope gate; strip spoofed headers on direct stdio."""
        from session_scope import scope_within
        transport_session = message.pop('_engineering_session', None)
        base_gate = self.lifecycle.scope_gate
        if os.environ.get('ENGINEERING_MEMORY_WORKER') == '1' and isinstance(transport_session, dict):
            req_scope = transport_session.get('scope')
            req_session_id = transport_session.get('session_id') or base_gate.session_id
            base_bound = base_gate.bound_scope()
            if not req_scope or (base_bound and not scope_within(self.memory.resolve_scope(req_scope), base_bound)):
                req_scope = base_gate.raw_bound_scope
            return self.lifecycle.gate(req_scope, req_session_id, self.clock)
        return base_gate

    def _governed_audit(self, args, gate):
        from session_scope import note_in_scope
        bound = gate.bound_scope()
        if bound is None:
            return mcp_result(self.memory.governance(**args))
        identifier = args.get('identifier')
        if identifier is not None:
            decision = None
            rec = self.lifecycle.resolve_identifier_record(identifier)
            if rec is not None:
                decision = gate.evaluate_note('memory_governance', rec.get('scope'), identifier=str(identifier))
                if not decision.allowed:
                    return mcp_error(out_of_scope_payload(bound_scope=decision.bound_scope, tool_name='memory_governance',
                        requested_identifier=str(identifier), scope_filtered=1, reason=decision.reason))
            gov = self.memory.governance(**args)
            note_scope = gov.get('scope') or 'unknown'
            if rec is None and gov.get('state') != 'unknown_source':
                decision = gate.evaluate_note('memory_governance', note_scope, identifier=str(identifier))
                if not decision.allowed:
                    return mcp_error(out_of_scope_payload(bound_scope=decision.bound_scope, tool_name='memory_governance',
                        requested_identifier=str(identifier), scope_filtered=1, reason=decision.reason))
            return deliver(mcp_result(gov), gate, 'memory_governance', decision)
        audit = self.memory.governance(**args)
        all_records = audit.get('records', [])
        visible = [r for r in all_records if note_in_scope(r.get('scope'), bound)]
        visible_sources = {r['source'] for r in visible}
        filtered_count = len(all_records) - len(visible)
        from collections import Counter
        audit = dict(audit)
        audit['records'] = visible
        audit['notes'] = len(visible)
        audit['counts'] = dict(Counter(r['state'] for r in visible))
        audit['review_queue'] = [r for r in audit.get('review_queue', []) if r.get('source') in visible_sources]
        audit['verification_backlog'] = [r for r in audit.get('verification_backlog', []) if r.get('source') in visible_sources]
        audit['scope_review'] = [r for r in audit.get('scope_review', []) if r.get('source') in visible_sources]
        audit['scope_candidates'] = {k: v for k, v in (audit.get('scope_candidates') or {}).items() if note_in_scope(k, bound)}
        audit['scope_filtered'] = filtered_count
        audit['bound_scope'] = bound
        return mcp_result(audit)

    def _governed_source_bindings(self, citations, gate):
        """Filter source_bindings by bound session scope and audit explicit cross-scope lookups."""
        from session_scope import note_in_scope
        bound = gate.bound_scope()
        records = self.memory.governance(deduplicate=False)['records']
        by_source = {r['source']: r for r in records}
        by_path = {r['path']: r for r in records}
        if citations is None:
            raw = self.memory.source_bindings(None)
            allowed = []
            for item in raw:
                rec = by_source.get(item['source']) or by_path.get(item['path'])
                if rec is not None and note_in_scope(rec.get('scope'), bound):
                    allowed.append(item)
            return allowed
        if isinstance(citations, str):
            requested = [citations]
        else:
            requested = list(citations)
        allowed_citations = []
        decisions = []
        for citation in requested:
            if not isinstance(citation, str):
                continue
            rec = by_source.get(citation) or self.lifecycle.resolve_identifier_record(citation, records)
            if rec is None:
                continue
            dec = gate.evaluate_note('source_bindings', rec.get('scope'), identifier=citation)
            if dec.allowed:
                allowed_citations.append(citation)
                decisions.append(dec)
        if not allowed_citations:
            return []
        value = self.memory.source_bindings(allowed_citations)
        for dec in decisions:
            if deliver(None, gate, 'source_bindings', dec) is not None:
                return []
        return value

    def _governed_validate_sources(self, bindings, gate):
        """Prevent validate_sources from acting as an out-of-scope existence/version oracle."""
        if not isinstance(bindings, list):
            return False
        records = self.memory.governance(deduplicate=False)['records']
        by_source = {r['source']: r for r in records}
        by_path = {r['path']: r for r in records}
        decisions = []
        for binding in bindings:
            if not isinstance(binding, dict):
                return False
            path_val = binding.get('path')
            source_val = binding.get('source')
            if not isinstance(path_val, str) or not isinstance(source_val, str):
                return False
            rec = by_source.get(source_val) or by_path.get(path_val)
            note_scope = rec.get('scope') if rec is not None else self.lifecycle._disk_note_scope(path_val)
            dec = gate.evaluate_note(
                'validate_sources',
                note_scope or 'unknown',
                identifier=source_val or path_val,
            )
            if not dec.allowed:
                return False
            decisions.append(dec)
        return self.memory.validate_sources(bindings) and all(
            deliver(None, gate, 'validate_sources', dec) is None for dec in decisions
        )

    def _governed_recall(self, args, supplied, gate):
        from session_scope import note_in_scope
        options = dict(supplied)
        for reserved in ('session_scope', 'session_id', 'clock', 'bound_mode', 'allow_unscoped_admin',
                         'strict_binding', 'allow_global_grants'):
            options.pop(reserved, None)
        decision = gate.evaluate_query('memory_recall', options.get('scope'))
        if not decision.allowed:
            return mcp_error(out_of_scope_payload(
                bound_scope=decision.bound_scope, tool_name='memory_recall', reason=decision.reason,
                extra={'results': [], 'total': 0, 'page': options.get('page', 1), 'lifecycle_filtered': 0},
            ))
        # The runtime also has a scope gate. Pin it to the authorized target so
        # retrieval cannot choose a different grant or consume this one twice.
        options.update(scope=decision.effective_scope, session_scope=decision.effective_scope,
                       session_id=gate.session_id, clock=gate.clock, bound_mode=True)
        found = self.memory.recall(*args, **options)
        if found.get('out_of_scope'):
            return mcp_error(found)
        found['bound_scope'] = decision.bound_scope
        for row in found['results']:
            row['in_session_scope'] = note_in_scope(row.get('scope'), decision.bound_scope)
            if decision.grant_id and not row['in_session_scope']:
                row['grant_id'] = decision.grant_id
        return deliver(mcp_result(found), gate, 'memory_recall', decision)

    def request(self,message):
        worker = os.environ.get('ENGINEERING_MEMORY_WORKER') == '1'
        internal_runtime = worker and '_engineering_session' not in message
        write_probe = message.pop('_engineering_write_probe', False) is True and worker
        gate = self._active_gate(message)
        if self.workspace.observe(message, self.send_client):
            if self.workspace.scope:
                self.lifecycle.scope_gate.bind_from_roots([self.workspace.scope])
            return _ROOTS_REPLY
        if message.get('method')=='initialize':
            if self.workspace.scope:
                self.lifecycle.scope_gate.bind_from_roots([self.workspace.scope])
            return None
        read = workspace_read(message, internal_runtime=internal_runtime)
        if read and not self.lifecycle.admin and gate.bound_scope() is None and not (write_probe and read == 'bm_read'):
            denied = unbound_error(self.memory.db, read, session_id=gate.session_id, clock=gate.clock)
            return {'jsonrpc':'2.0','id':message.get('id'),'result':denied}
        if message.get('method')=='engineering/prepare_hook':
            from hook_delivery import prepare
            params=message['params']
            value=prepare(self.memory,params['payload'],params['max_chars'],mode=params.get('mode'),deadline=params['deadline'])
            return {'jsonrpc':'2.0','id':message['id'],'result':mcp_result(value)}
        if message.get('method')=='engineering/runtime':
            params=message.get('params',{});name=params.get('name')
            if name not in {'recall','notes','observations','retain','reflect','page','judge','query_revision',
                            'governance','source_bindings','validate_sources','rank_task_passages','classify_evidence','refresh_topics','verify_receipt'}:
                raise ValueError('Unsupported shared memory operation')
            args=params.get('args',[]);supplied=params.get('kwargs',{})
            if not isinstance(args,list) or not isinstance(supplied,dict):
                raise ValueError('Shared memory arguments must be an array and object')
            kwargs=dict(supplied)
            decision = None
            if name=='judge':
                from listener import judge
                from otari_gateway import GatewayError
                try:value=judge(self.config,self.home,*args,**kwargs)
                except GatewayError as error:
                    return {'jsonrpc':'2.0','id':message['id'],'result':{'isError':True,
                        'content':[{'type':'text','text':str(error)}],
                        'structuredContent':{'gateway_error':error.record()}}}
            elif name=='verify_receipt':
                from receipt_verifier import verify_structured_receipt
                ledger = kwargs.get('ledger')
                req_scope = kwargs.get('scope')
                receipt_payload = kwargs.get('receipt')
                if not isinstance(ledger, dict) or not isinstance(req_scope, str) or not isinstance(receipt_payload, dict):
                    raise ValueError('verify_receipt requires ledger dict, scope string, and receipt dict')
                sources = kwargs.get('sources')
                if sources is not None and not isinstance(sources, dict):
                    raise ValueError('verify_receipt sources must be a dict mapping relative paths to text')
                verify_mode = kwargs.get('verify_mode', 'machine')
                value = verify_structured_receipt(
                    ledger,
                    req_scope,
                    receipt_payload,
                    sources=sources,
                    expected_snapshot=kwargs.get('expected_snapshot'),
                    memory=self.memory,
                    verify_mode=verify_mode,
                    tau_con=kwargs.get('tau_con'),
                    tau_ent=kwargs.get('tau_ent'),
                )
            else:
                synthesize=kwargs.pop('_synthesize',False)
                if type(synthesize) is not bool or synthesize and name not in {'reflect','page'}:
                    raise ValueError('Synthesis is supported only for reflection and knowledge pages')
                if synthesize:kwargs['generator']=generator_from_config(self.config,self.home,self.memory)
                # Never trust caller-supplied internal governance kwargs over RPC.
                for reserved in ('session_scope', 'session_id', 'clock', 'bound_mode'):
                    kwargs.pop(reserved, None)
                bound = gate.bound_scope()
                if bound is not None and name == 'recall':
                    return {'jsonrpc':'2.0','id':message['id'],'result':self._governed_recall(args,kwargs,gate)}
                elif bound is not None and name in {'observations', 'reflect', 'page'}:
                    req_scope = kwargs.get('scope')
                    if req_scope is None and name == 'observations' and args:
                        req_scope = args[0]; args = args[1:]
                    elif req_scope is None and name == 'reflect' and len(args) >= 2:
                        req_scope = args[1]; args = [args[0], *args[2:]]
                    elif req_scope is None and name == 'page' and len(args) >= 3:
                        req_scope = args[2]; args = [args[0], args[1], *args[3:]]
                    decision = gate.evaluate_query(name, req_scope)
                    if not decision.allowed:
                        return {'jsonrpc':'2.0','id':message['id'],'result':mcp_error(
                            out_of_scope_payload(bound_scope=decision.bound_scope, tool_name=name,
                                requested_scope=str(req_scope) if req_scope is not None else None,
                                scope_filtered=1, reason=decision.reason))}
                    kwargs['scope'] = decision.effective_scope
                    kwargs['bound_mode'] = True
                elif bound is not None and name == 'governance':
                    return {'jsonrpc':'2.0','id':message['id'],'result':self._governed_audit(kwargs if not args else {'identifier': args[0], **kwargs}, gate)}
                elif bound is not None and name == 'notes':
                    from session_scope import note_in_scope
                    value = [n for n in self.memory.notes() if note_in_scope(n.get('scope'), bound)]
                    return {'jsonrpc':'2.0','id':message['id'],'result':mcp_result(value)}
                elif bound is not None and name == 'source_bindings':
                    citations = kwargs.get('citations') if 'citations' in kwargs else (args[0] if args else None)
                    return {'jsonrpc':'2.0','id':message['id'],'result':mcp_result(self._governed_source_bindings(citations, gate))}
                elif bound is not None and name == 'validate_sources':
                    bindings = kwargs.get('bindings') if 'bindings' in kwargs else (args[0] if args else None)
                    return {'jsonrpc':'2.0','id':message['id'],'result':mcp_result(self._governed_validate_sources(bindings, gate))}
                value=getattr(self.memory,name)(*args,**kwargs)
            return {'jsonrpc':'2.0','id':message['id'],'result':deliver(mcp_result(value),gate,name,decision)}
        if message.get('method')=='tools/list':
            self.list_ids.add(message.get('id'))
            return None
        if message.get('method')!='tools/call': return None
        params=message.get('params',{})
        renamed={'read_note':'bm_read','read_content':'bm_read','write_note':'bm_write','edit_note':'bm_edit',
                 'search_notes':'bm_search','build_context':'bm_context','list_memory_projects':'bm_project'}
        old_name=params.get('name')
        if old_name in renamed:
            params['name']=renamed[old_name]
            arguments=params.setdefault('arguments',{})
            if old_name=='read_content' and 'path' in arguments:arguments['identifier']=arguments.pop('path')
            if old_name=='list_memory_projects':arguments['command']='list'
            if old_name=='search_notes' and 'search_type' in arguments:
                mode=arguments.pop('search_type')
                arguments.setdefault('mode',{'vector':'semantic','keyword':'text'}.get(mode,mode))
        name=params.get('name');args=params.get('arguments',{})
        early = self.lifecycle.request(message, session_gate=gate)
        if early is not None:
            return early
        main=self.lifecycle.main_project(args.get('project')) and not args.get('project_id') and not args.get('search_all_projects')
        if main and name in {'read_note','read_content','bm_read'}:
            from checkpoint_lifecycle import from_config
            retired=from_config(self.config,self.home).read(args.get('identifier') or args.get('path') or '')
            if retired and retired['state']!='restored':
                pending = self.lifecycle.reads.pop(message['id'], None)
                dec = pending[2] if pending else None
                if gate.bound_scope() is not None:
                    retired_scope = retired.get('scope') or retired.get('cwd') or (retired.get('meta') or {}).get('cwd') or 'unknown'
                    dec = self.lifecycle.authorize_read(gate, dec, retired_scope, args.get('identifier') or args.get('path') or '')
                    if not dec.allowed:
                        return {'jsonrpc':'2.0','id':message['id'],'result':mcp_error(
                            out_of_scope_payload(bound_scope=dec.bound_scope, tool_name='bm_read',
                                requested_identifier=str(args.get('identifier') or args.get('path') or ''),
                                scope_filtered=1, reason=dec.reason))}
                return {'jsonrpc':'2.0','id':message['id'],'result':deliver(mcp_result(retired),gate,'bm_read',dec)}
        if main and name in {'recent_activity','build_context','search_notes'}:
            explicit_history=name=='search_notes' and ('checkpoint_history' in args.get('note_types',[]) or
                (args.get('metadata_filters') or {}).get('historical') is True)
            self.context_ids[message.get('id')]=(name,explicit_history)
            if name in {'recent_activity','build_context'}:args['output_format']='json'
        if name == 'memory_governance':
            self.context_ids.pop(message.get('id'), None)
            return {'jsonrpc':'2.0','id':message['id'],'result':self._governed_audit(args, gate)}
        if name == 'memory_recall' and gate.bound_scope() is not None:
            result = self._governed_recall([], {'compact': False, **args}, gate)
            return {'jsonrpc':'2.0','id':message['id'],'result':result}
        decision = None
        if name in {'memory_reflect', 'memory_knowledge_page'} and gate.bound_scope() is not None:
            decision = gate.evaluate_query(name, args.get('scope'))
            if not decision.allowed:
                return {'jsonrpc':'2.0','id':message['id'],'result':mcp_error(
                    out_of_scope_payload(bound_scope=decision.bound_scope, tool_name=name,
                        requested_scope=str(args.get('scope')) if args.get('scope') is not None else None,
                        scope_filtered=1, reason=decision.reason))}
            args = {**args, 'scope': decision.effective_scope}
        result=dispatch(self.memory,params.get('name'),args,generator_from_config(self.config,self.home,self.memory),
                        session_scope=gate.raw_bound_scope,session_id=gate.session_id,clock=gate.clock)
        if result is not None:self.context_ids.pop(message.get('id'),None)
        return None if result is None else {'jsonrpc':'2.0','id':message['id'],'result':deliver(result,gate,name,decision)}

    def response(self,message):
        message=self.lifecycle.response(message,self.send_native)
        if message is None:return None
        context=self.context_ids.pop(message.get('id'),None)
        if context and 'result' in message and not message['result'].get('isError'):
            from checkpoint_lifecycle import from_config,is_history
            data=from_config(self.config,self.home).load()
            denied=set()
            for record in data['records'].values():
                if record['state']!='restored':denied.update(record[k] for k in ('permalink','title','path'))
            if not context[1]:
                for note in self.memory.notes():
                    if is_history(note['meta']):denied.update(note[k] for k in ('permalink','title','path'))
            def forbidden(value):
                return isinstance(value,str) and any(x in value for x in denied)
            def filtered(value):
                if isinstance(value,list):return [v for item in value if (v:=filtered(item)) is not None]
                if isinstance(value,dict):
                    if any(forbidden(v) for v in value.values() if isinstance(v,str)):return None
                    cleaned={k:filtered(v) for k,v in value.items()}
                    if 'primary_result' in cleaned and cleaned['primary_result'] is None:return None
                    if isinstance(cleaned.get('results'),list):
                        cleaned['total']=len(cleaned['results']);cleaned['total_is_exact']=False
                        cleaned['history_filtered']=True
                    return cleaned
                return None if forbidden(value) else value
            result=message['result'];payload=result.get('structuredContent')
            if payload is not None:payload=payload.get('result',payload)
            else:
                try:payload=json.loads(next(c['text'] for c in result.get('content',[]) if c.get('type')=='text'))
                except (ValueError,StopIteration):payload={'error':'Unstructured automatic context withheld; use exact read_note.'}
            message['result']=mcp_result(filtered(payload) or {'results':[],'history_filtered':True})
        if message.get('id') in self.list_ids:
            self.list_ids.discard(message['id'])
            if 'result' in message:
                names={t['name'] for t in message['result'].get('tools',[])}
                message['result'].setdefault('tools',[]).extend(t for t in extra_tools() if t['name'] not in names)
                for tool in message['result'].get('tools',[]):
                    if tool['name'] in {'bm_search','bm_context','recent_activity','bm_list','bm_find'}:
                        tool['inputSchema'].setdefault('properties',{})['scope']={'type':'string','description':'Narrow within the bound session scope; cannot widen outside session scope without an explicit user grant.'}
                    if tool['name'] in {'bm_search','bm_context','recent_activity'}:
                        tool['inputSchema'].setdefault('properties',{})['include_history']={'type':'boolean','description':'Include preserved in-scope historical, duplicate, expired or disputed sources. Never relaxes scope isolation. Default false.'}
                        tool['description']+=' Current main knowledge excludes expired, disputed and duplicate sources and enforces session scope isolation. Use include_history=true for in-scope history only.'
        return message

def main():
    import argparse
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--session-scope', default=None)
    parser.add_argument('--session-id', default=None)
    parsed, _ = parser.parse_known_args(sys.argv[1:])
    home=Path(os.environ.get('ENGINEERING_MEMORY_HOME') or Path.home()/'.codex/services/engineering-memory')
    config=json.loads((home/'config.json').read_text(encoding='utf-8'))
    memory=runtime_from_config(config,home)
    adapter=Adapter(memory,config,home,session_scope=parsed.session_scope,session_id=parsed.session_id)
    # This private native child is already governed by its parent adapter and
    # (when shared) the existing broker's durable write queue. Avoid SDK re-entry.
    from resource_limits import numeric_environment
    env=os.environ.copy();env.update(numeric_environment())
    env.update(BASIC_MEMORY_AUTO_UPDATE='false',ENGINEERING_MEMORY_NATIVE_RAW='1')
    if env.get('MEMORY_PROXY_TRACE')=='true':
        import faulthandler
        faulthandler.enable()
        faulthandler.dump_traceback_later(45,repeat=False)
    env.update(BASIC_MEMORY_SEMANTIC_EMBEDDING_MODEL=config.get('memory_embedding_model','sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2'),
               BASIC_MEMORY_SEMANTIC_EMBEDDING_PROVIDER='fastembed',BASIC_MEMORY_SEMANTIC_EMBEDDING_DIMENSIONS='384',
               BASIC_MEMORY_RERANKER_ENABLED='true',BASIC_MEMORY_RERANKER_MODEL=config.get('memory_reranker_model','BAAI/bge-reranker-base'),
               BASIC_MEMORY_SEMANTIC_EMBEDDING_CACHE_DIR=str(config['model_cache']),HF_HOME=str(Path(config['model_cache'])/'hf'))
    server=config.get('basic_memory_server')
    # Use the installed console entry point inside the selected Python environment.
    # uv's per-user trampoline can fail Windows directory canonicalization even
    # though this environment can read its installed package and allowed vault.
    command=[server,'mcp'] if server else [sys.executable,'-c','from basic_memory.cli.main import app; app()','mcp']
    inference=None
    if memory.models and config.get('memory_reranker_path'):
        if server:raise ValueError('Compact shared inference requires the managed native Basic Memory entry')
        from shared_inference import InferenceBridge
        inference=InferenceBridge(memory.models)
        env.update(inference.environment())
        command=[sys.executable,str(Path(__file__).with_name('native_memory.py')),'mcp']
    process=None
    stdout_lock=threading.Lock();stdin_lock=threading.Lock()
    def emit(message):
        frame=(json.dumps(message,ensure_ascii=False)+'\n').encode('utf-8')
        if env.get('ENGINEERING_MEMORY_WORKER')=='1':
            from resource_client import MAX_RESPONSE
            if len(frame)>MAX_RESPONSE:
                # The broker reads one bounded line. Never tear an evidence record
                # or lose synchronization with the next request on this worker.
                error={'code':-32001,'message':'Complete response exceeds the memory transport limit. '
                       'For reads, request fewer results or a compact preview and retrieve sources separately. '
                       'For writes, verify the outcome before retrying.',
                       'data':{'required_bytes':len(frame),'limit_bytes':MAX_RESPONSE}}
                frame=(json.dumps({'jsonrpc':'2.0','id':message.get('id'),'error':error})+'\n').encode('utf-8')
        with stdout_lock:
            sys.stdout.buffer.write(frame);sys.stdout.buffer.flush()
    def start_native():
        nonlocal process
        with stdin_lock:
            if process is None:
                process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                         env=env,bufsize=65536,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                threading.Thread(target=output,daemon=True).start()
                threading.Thread(target=stderr,daemon=True).start()
    def native(message):
        start_native()
        with stdin_lock:
            process.stdin.write((json.dumps(message,ensure_ascii=False)+'\n').encode('utf-8'));process.stdin.flush()
    adapter.send_native=native
    adapter.send_client=emit
    def handle(message):
        try:
            # Private parent pipe only. The broker rejects this method from
            # connected clients and it is never exposed as an MCP tool.
            if (env.get('ENGINEERING_MEMORY_WORKER')=='1'
                    and message.get('method')=='engineering/archive_embeddings'):
                params=message['params']
                texts=params['texts']
                if (not memory.models or not memory.models.embedding_path
                        or memory.models.embedding_path!=params['path']
                        or memory.models.embedding_name!=params['name']
                        or not isinstance(texts,list) or not 1<=len(texts)<=8
                        or any(not isinstance(text,str) or not 1<=len(text)<=420 for text in texts)):
                    raise ValueError('Invalid snapshot batch or mismatched local model')
                emit({'jsonrpc':'2.0','id':message['id'],'result':memory.models.embed(texts)})
                return
            if env.get('MEMORY_PROXY_TRACE')=='true':
                print('MCP request started: '+str(message.get('id'))+' '+str(message.get('params',{}).get('name') or message.get('method')),file=sys.stderr,flush=True)
            response=adapter.request(message)
            if response is _ROOTS_REPLY:return
            if response is None: native(message)
            else: emit(response)
            if env.get('MEMORY_PROXY_TRACE')=='true':
                print('MCP request dispatched: '+str(message.get('id')),file=sys.stderr,flush=True)
        except Exception as error:
            # Model/retrieval failures are explicit, never silently downgraded to another retrieval contract.
            from listener import clean
            if 'id' in message: emit({'jsonrpc':'2.0','id':message['id'],'result':{'isError':True,'content':[{'type':'text','text':clean(str(error),1000)}]}})
    def output():
        for line in process.stdout:
            try:
                response=adapter.response(json.loads(line))
                if response is not None:emit(response)
            except ValueError:
                sys.stderr.buffer.write(b'Non-protocol child stdout ignored.\n');sys.stderr.buffer.flush()
            except BrokenPipeError:break
        if os.environ.get('ENGINEERING_MEMORY_WORKER')=='1':
            # Notify the owner promptly instead of keeping an uncertain business
            # request alive after the native child has exited.
            os._exit(1)
    def stderr():
        for line in process.stderr:
            sys.stderr.buffer.write(line);sys.stderr.buffer.flush()
    try:
        # Start only the private, budgeted child requested by the broker.
        # Its imports overlap the numeric imports on this owning thread.
        if (inference and os.environ.get('ENGINEERING_MEMORY_WORKER')=='1'
                and os.environ.get('ENGINEERING_INITIAL_DISCOVERY')=='1'):
            start_native()
        if memory.models:
            import numpy
            import onnxruntime
        with ThreadPoolExecutor(max_workers=1) as pool:
            for line in sys.stdin.buffer:
                try: message=json.loads(line)
                except ValueError: continue
                params=message.get('params',{})
                if message.get('method')=='tools/call' and params.get('name') in {'search_notes','memory_recall','memory_reflect','memory_knowledge_page'}:
                    if memory.models:memory.models.load_dependencies()
                    pool.submit(handle,message)
                else: handle(message)
    finally:
        if process is not None:
            process.stdin.close()
            try: process.wait(timeout=10)
            except subprocess.TimeoutExpired: process.terminate();process.wait(timeout=5)
        memory.close()
        if inference:inference.close()

if __name__=='__main__':main()
