"""Bounded shared execution owned by the existing EngineeringMemoryListener."""
import copy
import hmac
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import sqlite3
import socketserver
import subprocess
import sys
import threading
import time
import weakref
from resource_client import receive,send,MAX_REQUEST,MAX_RESPONSE
from resource_limits import JobBudget,numeric_environment,resume_process
from deferred_writes import WriteQueue,WRITE_NAMES,STATUS_TOOL,encoded,result_value,prepare,equivalent


class _PreparedEntry(list):
    """Weak-referenceable (rows, size, statistics) entry owned by a reader LRU."""


class _PreparedViews:
    """Reuse committed projections only within one attached catalog.

    The index owns no rows. Evicting the last reader entry releases its data.
    A borrower gets independent containers without waiting on a Hook lock.
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.entries = weakref.WeakValueDictionary()

    def borrow(self, key):
        with self.lock:
            entry = self.entries.get(key)
        return copy.deepcopy(entry) if entry is not None else None

    def publish(self, key, entry):
        prepared = _PreparedEntry(entry)
        with self.lock:
            self.entries[key] = prepared
        return prepared


class ResourceBroker:
    def __init__(self,home,config,worker_env=None,worker_command=None):
        self.home=Path(home);self.config=config
        cfg=config.get('resource_manager',{})
        self.memory_mib=max(64,min(1280,int(cfg.get('memory_mib',1280))))
        self.cpu_percent=max(1,min(20,int(cfg.get('cpu_percent',20))))
        self.idle_seconds=max(1,min(600,float(cfg.get('idle_seconds',60))))
        self.warm_on_start=cfg.get('warm_on_start') is True
        self._warm_started=False
        self.queue_seconds=max(.05,min(35,float(cfg.get('queue_seconds',15))))
        self.request_seconds=max(.1,min(120,float(cfg.get('request_seconds',120))))
        self.slots=threading.BoundedSemaphore(max(1,min(8,int(cfg.get('queue_size',8)))))
        # Discovery must not consume admission or wait behind a long model call.
        # Metadata belongs to this listener lifetime, not to an idle worker PID.
        self.discovery_slots=threading.BoundedSemaphore(8)
        self.discovery=None;self.discovery_error=None;self.discovery_ready=threading.Event()
        self.execution=threading.Lock();self.stopping=threading.Event()
        self._channel_lock=threading.Lock()
        self._waiting_channels=set()
        self.foreground_lock=threading.Lock();self.foreground_waiters=0
        self.active_method=None;self.active_started=0;self.worker_phase='idle'
        self.hook_catalog=None
        self._context_reader=None
        self._alternate_reader=None
        self._rail_reader=None
        # This SQLite connection is never owned by the native model worker.
        # Its own lock keeps reads serialized even during worker discovery.
        self._rail_execution=threading.Lock()
        self._rail_settings=self._catalog_settings(config)
        self._routing_lock=threading.Lock()
        self._routes=bytearray(65536)
        self._reading=0
        self.context_idle=threading.Event()
        self.context_idle.set()
        self.process=None;self.job=None;self.responses=None;self.initialized=None
        self.requests=None;self.writer=None
        self.last_used=time.monotonic();self.serial=0;self.starts=0;self.peak=0
        self.worker_env=worker_env or {};self.worker_command=worker_command
        from session_scope import resolve_startup_session_scope
        self.session_scope = resolve_startup_session_scope(config=config, env={**os.environ, **self.worker_env})
        self.server=None;self.token=secrets.token_urlsafe(32);self.endpoint=self.home/'resource-endpoint.json'
        self.writes=WriteQueue(self.home,recover=True)
    def attach_context(self,owner):
        """Share the committed catalog, not the watcher's long reconciliation lock."""
        if not owner._catalog_ready or not owner._catalog_events:
            raise ValueError("Context reader requires a reconciled event owner")
        self._prepared_views = _PreparedViews()
        primary=self._open_reader(owner)
        try:
            alternate=self._open_reader(owner,alternate=True)
        except BaseException:
            primary.close()
            raise
        self._alternate_reader=alternate
        self.hook_catalog=self._context_reader=primary

    @staticmethod
    def _catalog_settings(config):
        return tuple(config.get(key) for key in ('session_scope','bind_session_pwd','vault','memory_models',
                                                'memory_embedding_model','memory_reranker_model'))

    def _try_rail_read(self, message, budget_end):
        if (self._context_reader is None or '_engineering_session' in message
                or message['method'] != 'engineering/runtime'):
            return None
        params = message.get('params')
        if not isinstance(params, dict) or params.get('name') not in ('query_revision', 'recall'):
            return None
        if params.get('name') == 'recall':
            options = params.get('kwargs')
            if not isinstance(options, dict) or options.get('mode') != 'text':
                return None
        wait = max(0, min(self.queue_seconds, budget_end - time.monotonic()))
        if not self._rail_execution.acquire(timeout=wait):
            raise TimeoutError('Memory catalog queue deadline exceeded')
        try:
            if self.stopping.is_set():
                raise RuntimeError('Memory listener is stopping')
            deadline = min(budget_end, time.monotonic() + self.request_seconds)
            if time.monotonic() >= deadline:
                raise TimeoutError('Memory request expired before dispatch')
            try:
                response = self._rail_read(message, deadline)
            except (OSError, sqlite3.Error, ValueError):
                # Only these idempotent reads may return to the governed
                # worker. Discard any partially reconciled view first.
                if self._rail_reader:
                    self._rail_reader.close()
                    self._rail_reader = None
                response = None
            if time.monotonic() >= deadline:
                raise TimeoutError('Memory request deadline exceeded')
            return response
        finally:
            self._rail_execution.release()

    def _rail_read(self,message,deadline):
        """Serve only compact, internal Rail catalog reads under the business slot.

        An attached owner has already reconciled this catalog. Its durable
        notifications and the normal source revalidation still apply. Session
        grants, model requests and unrestricted searches stay with the adapter.
        """
        if (self._context_reader is None or self.session_scope is not None
                or '_engineering_session' in message or self.worker_command
                or self.worker_env.get('ENGINEERING_MEMORY_CATALOG_EVENTS')!='1'
                or message['method']!='engineering/runtime'):
            return None
        params=message.get('params')
        if not isinstance(params,dict):return None
        name=params.get('name')
        args=params.get('args',[])
        options=params.get('kwargs',{})
        if not isinstance(args,list) or not isinstance(options,dict):return None
        if name=='query_revision':
            if args or options:return None
        elif name=='recall':
            if (len(args)!=1 or not isinstance(args[0],str) or not args[0].strip() or len(args[0])>1024
                    or options.keys()-{'scope','mode','limit','page','include_revision','compact'}
                    or options.get('mode')!='text' or options.get('include_revision') is not True
                    or options.get('compact',True) is not True
                    or not isinstance(options.get('scope'),str) or not options['scope'].strip()
                    or len(options['scope'])>1024
                    or type(options.get('limit',5)) is not int or not 1<=options.get('limit',5)<=20
                    or type(options.get('page',1)) is not int or options.get('page',1)<1):
                return None
        else:return None
        # A new worker reads the current deployment. A changed startup binding
        # or vault must never be bypassed by a listener from a prior generation.
        cfg=json.loads((self.home/'config.json').read_text(encoding='utf-8'))
        from session_scope import resolve_startup_session_scope
        if (self._catalog_settings(cfg)!=self._rail_settings
                or resolve_startup_session_scope(config=cfg,env={**os.environ,**self.worker_env}) is not None):
            return None
        owner=self._context_reader
        from canonical import canonical_path
        if (not cfg.get('vault') or canonical_path(cfg['vault'])!=owner.vault
                or owner.state!=(self.home/'state.sqlite').absolute()):
            return None
        self._begin_read()
        try:
            return self._rail_reply(message, deadline, owner, cfg, name, args, options)
        finally:
            self._end_read()

    def _rail_reply(self,message,deadline,owner,cfg,name,args,options):
        if not self._rail_reader:
            from memory_runtime import MemoryRuntime,LocalModels
            from types import SimpleNamespace
            # Preserve revision and model identity without loading inference
            # dependencies. This reader cannot embed or rerank.
            metadata=None
            if cfg.get('memory_models',True):
                defaults=LocalModels(self.home/'models')
                metadata=SimpleNamespace(
                    embedding_name=cfg.get('memory_embedding_model',defaults.embedding_name),
                    reranker_name=cfg.get('memory_reranker_model',defaults.reranker_name))
            reader=MemoryRuntime(owner.vault,owner.state,use_models=False,model_backend=metadata,catalog_events=True)
            reader._catalog_ready=True
            reader._prepared_views=self._prepared_views
            reader.knowledge_config=owner.knowledge_config
            reader.catalog.cache_limit=2*1024*1024
            reader.selected_cache_limit=1024*1024
            self._rail_reader=reader
        reader=self._rail_reader
        # Separate connection: neither Hook channel nor its receipts wait on us.
        from memory_integration import mcp_result
        reader.db.execute('PRAGMA busy_timeout='+str(max(0,min(100,int((deadline-time.monotonic())*1000)))))
        reader.db.set_progress_handler(lambda: int(time.monotonic()>=deadline),2000)
        try:
            value=reader.query_revision() if name=='query_revision' else reader.recall(*args,**options)
            return {'jsonrpc':'2.0','id':message.get('id'),'result':mcp_result(value)}
        finally:
            reader.db.set_progress_handler(None,0)

    def _open_reader(self,owner,*,alternate=False):
        from memory_runtime import MemoryRuntime
        reader=MemoryRuntime(owner.vault,owner.state,use_models=False,catalog_events=True)
        reader._prepared_views=self._prepared_views
        reader.catalog.cache_limit=(2 if alternate else 4)*1024*1024
        reader.selected_cache_limit=(1 if alternate else 2)*1024*1024
        reader.knowledge_config=getattr(owner,"knowledge_config",{})
        reader._catalog_ready=True
        from hook_delivery import _table
        with reader.db:
            _table(reader.db)
        reader._delivery_ready=True
        reader.catalog.revision()
        from knowledge_signals import warm_scopes
        try:
            warm_scopes(reader)
        except Exception as exc:
            logging.info("Optional context warm-up deferred (%s)",type(exc).__name__)
        from knowledge_receipts import Receipts
        reader._receipt_buffer=Receipts(reader.db)
        return reader

    def _begin_read(self):
        with self._routing_lock:
            self._reading += 1
            self.context_idle.clear()

    def _end_read(self):
        with self._routing_lock:
            self._reading -= 1
            if not self._reading:
                self.context_idle.set()

    def context_reader(self,payload):
        """Pin each session to a single receipt buffer for the owner's lifetime.

        A bucket collision only shares a queue. Session IDs never grant access,
        and neither IDs nor paths are retained in the fixed-size routing table.
        """
        primary=self.hook_catalog
        alternate=self._alternate_reader
        session=payload.get('session_id') if isinstance(payload,dict) else None
        if not primary or not alternate or not isinstance(session,str) or not session:
            return primary
        slot=hash(session)%len(self._routes)
        with self._routing_lock:
            if not self._routes[slot]:
                if primary.lock.acquire(blocking=False):
                    primary.lock.release()
                    self._routes[slot]=1
                else:
                    self._routes[slot]=2
            return primary if self._routes[slot]==1 else alternate

    def flush_context(self):
        complete=True
        for reader in (self._context_reader,self._alternate_reader):
            if reader and reader.lock.acquire(blocking=False):
                try:
                    complete=reader._receipt_buffer.flush() and complete
                finally:
                    reader.lock.release()
            elif reader:
                complete=False
        return complete

    @property
    def worker_pid(self):return self.process.pid if self.process and self.process.poll() is None else None
    def _start_worker(self,deadline,*,native=True):
        if self.process and self.process.poll() is None:
            if native and self.initialized is None:
                try:self._initialize_native(deadline)
                except BaseException:
                    self._stop_worker();raise
            return
        self._stop_worker()
        self.worker_phase='starting'
        if self.discovery is None:
            self.discovery_error=None;self.discovery_ready.clear()
        env=os.environ.copy();env.update(numeric_environment())
        # Event mode belongs to this listener's live watcher, not a parent process.
        env.pop('ENGINEERING_MEMORY_CATALOG_EVENTS',None)
        env.update(self.worker_env)
        env['ENGINEERING_MEMORY_HOME']=str(self.home);env['ENGINEERING_MEMORY_WORKER']='1'
        # An inference-only request must not start the native child.
        env['ENGINEERING_INITIAL_DISCOVERY']='1' if native else '0'
        python=Path(sys.executable)
        if python.name.lower()=='pythonw.exe':python=python.with_name('python.exe')
        command=self.worker_command or [str(python),'-u',str(Path(__file__).with_name('resource_worker.py'))]
        try:
            self.job=JobBudget(self.memory_mib,self.cpu_percent)
            env['ENGINEERING_MEMORY_JOB']=self.job.name
            self.process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                env=env,bufsize=65536,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|4)
            self.job.assign(self.process)
            resume_process(self.process)
            self.responses=queue.Queue(maxsize=16)
            self.requests=queue.Queue(maxsize=4)
            process,responses,requests=self.process,self.responses,self.requests
            def write_requests():
                # A stalled worker can stop reading mid-frame. Its owner must
                # remain free to enforce the same deadline and terminate the job.
                try:
                    while (data:=requests.get()) is not None:
                        process.stdin.write(data)
                        process.stdin.flush()
                except OSError as error:
                    try:responses.put_nowait(error)
                    except queue.Full:pass
            self.writer=threading.Thread(target=write_requests,name='memory-worker-input',daemon=True)
            self.writer.start()
            stderr_tail=bytearray();stderr_done=threading.Event()
            def output():
                try:
                    while True:
                        line=process.stdout.readline(MAX_RESPONSE+1)
                        if not line:break
                        if len(line)>MAX_RESPONSE:raise ValueError('Worker response exceeds 8 MiB budget')
                        item=json.loads(line)
                        if 'id' in item:responses.put_nowait(item)
                except Exception as exc:
                    try:responses.put_nowait(exc)
                    except queue.Full:pass
                finally:
                    stderr_done.wait(1)
                    diagnostic=bytes(stderr_tail).decode('utf-8',errors='replace')
                    diagnostic=re.sub(r'\x1b\[[0-9;]*[A-Za-z]','',diagnostic)
                    diagnostic=re.sub(r'(?i)(bearer\s+)\S+',r'\1[REDACTED]',diagnostic)
                    diagnostic=re.sub(r'''(?ix)((?:api[_-]?key|access[_-]?token|authorization|password|secret)\s*[=:]\s*)[^\s,;]+''',r'\1[REDACTED]',diagnostic)
                    diagnostic=re.sub(r'(https?://)[^/@\s]+:[^/@\s]+@',r'\1[REDACTED]@',diagnostic)
                    phase='business request not sent' if self.worker_phase=='starting' else 'request outcome may be unknown; do not replay writes'
                    error=ConnectionError('Memory worker exited: '+diagnostic.strip()[-400:]+'; '+phase)
                    try:responses.put_nowait(error)
                    except queue.Full:pass
            def stderr():
                # Retain only a bounded tail; expose it only after redaction on failure.
                try:
                    while chunk:=process.stderr.read1(4096):
                        stderr_tail.extend(chunk)
                        del stderr_tail[:-8192]
                finally:stderr_done.set()
            threading.Thread(target=output,daemon=True).start();threading.Thread(target=stderr,daemon=True).start()
            self.requests.put_nowait(b'GO\n');self.starts+=1
            if native:
                self._initialize_native(deadline)
            else:
                self.worker_phase='ready';self.last_used=time.monotonic()
        except BaseException as exc:
            self.discovery_error=str(exc)[:600]
            self.discovery_ready.set()
            self._stop_worker();raise
    def _initialize_native(self,deadline):
        started=time.monotonic()
        self.initialized=self._exchange({'method':'initialize','params':{'protocolVersion':'2024-11-05',
            'capabilities':{},'clientInfo':{'name':'engineering-memory-shared','version':'1'}}},deadline)
        self.requests.put_nowait(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        snapshot=self._capture_discovery(deadline)
        # Publish only a complete, successful snapshot. Waiting chats can now
        # connect while the lock owner proceeds with its actual business.
        self.discovery=snapshot;self.discovery_error=None
        self.worker_phase='ready';self.last_used=time.monotonic()
        self.discovery_ready.set()
        logging.info('Memory discovery ready pages=%d seconds=%.3f',len(snapshot['pages']),time.monotonic()-started)
    def _capture_discovery(self,deadline):
        initialized=self.initialized
        if 'error' in initialized:
            raise RuntimeError('Memory discovery initialize failed: '+str(initialized['error'].get('message','unknown error'))[:400])
        result=initialized.get('result')
        if not isinstance(result,dict) or not isinstance(result.get('capabilities'),dict):
            raise ValueError('Memory discovery returned invalid initialization')
        pages={};cursor=None;size=0
        if 'tools' in result['capabilities']:
            for _ in range(64):
                params={} if cursor is None else {'cursor':cursor}
                page=self._exchange({'method':'tools/list','params':params},deadline)
                if 'error' in page:
                    raise RuntimeError('Memory tool discovery failed: '+str(page['error'].get('message','unknown error'))[:400])
                if not isinstance(page.get('result'),dict) or not isinstance(page['result'].get('tools'),list):
                    raise ValueError('Memory discovery returned an invalid tool page')
                if cursor is None:
                    page['result']['tools'].append(copy.deepcopy(STATUS_TOOL))
                for tool in page['result']['tools']:
                    if tool['name'] in WRITE_NAMES:
                        tool.setdefault('inputSchema',{'type':'object'}).setdefault('properties',{})['operation_id']={
                            'type':'string','minLength':1,'maxLength':128,
                            'description':'Reuse for retries of this one write to the same project. A new edit requires a new ID.'}
                        tool['description']+=' Saves are durably queued and executed automatically when idle. queued is not saved. Track the returned write_id with memory_write_status; do not resubmit the same pending write.'
                size+=len(json.dumps(page,ensure_ascii=False).encode('utf-8'))
                if size>MAX_RESPONSE:raise ValueError('Memory tool catalog exceeds 8 MiB discovery budget')
                pages[cursor]=page
                cursor=page['result'].get('nextCursor')
                if cursor is None:break
                if not isinstance(cursor,str) or cursor in pages:
                    raise ValueError('Memory discovery returned an invalid or repeated cursor')
            else:raise ValueError('Memory tool catalog exceeds 64 page discovery budget')
        return {'initialize':copy.deepcopy(initialized),'pages':pages}
    def _discover(self,message):
        if not self.discovery_slots.acquire(blocking=False):
            raise RuntimeError('Memory discovery busy: connection budget reached')
        try:
            if message['method']=='ping':return {'jsonrpc':'2.0','id':message.get('id'),'result':{}}
            if self.discovery is None:
                deadline=time.monotonic()+self.request_seconds
                acquired=self.execution.acquire(blocking=False)
                if not acquired:
                    if not self.discovery_ready.wait(max(0,deadline-time.monotonic())):
                        raise RuntimeError('Memory discovery deadline exceeded while loading real descriptors')
                    if self.discovery is None and not self.discovery_error:
                        # A cold inference request finished without starting the
                        # native child. One waiting discoverer must initialize it.
                        acquired=self.execution.acquire(timeout=max(0,deadline-time.monotonic()))
                        if not acquired:
                            raise RuntimeError('Memory discovery deadline exceeded while waiting for the worker')
                if acquired:
                    try:
                        if self.stopping.is_set():raise RuntimeError('Memory listener is stopping')
                        self.active_method='discovery';self.active_started=time.monotonic()
                        if self.discovery is None:self._start_worker(deadline)
                    finally:
                        self.active_method=None;self.execution.release()
                if self.stopping.is_set():raise RuntimeError('Memory listener is stopping')
                if self.discovery is None:
                    raise RuntimeError(self.discovery_error or 'Memory discovery failed before descriptors were ready')
            snapshot=self.discovery
            if message['method']=='initialize':response=snapshot['initialize']
            else:
                params=message.get('params',{})
                cursor=params.get('cursor') if isinstance(params,dict) else []
                if not (cursor is None or isinstance(cursor,str)) or cursor not in snapshot['pages']:
                    return {'jsonrpc':'2.0','id':message.get('id'),
                            'error':{'code':-32602,'message':'Invalid memory tool discovery cursor'}}
                response=snapshot['pages'][cursor]
            response=copy.deepcopy(response);response['id']=message.get('id')
            return response
        finally:self.discovery_slots.release()
    def _exchange(self,message,deadline):
        if time.monotonic()>=deadline:raise TimeoutError('Memory request deadline exceeded; writes are not automatically retried')
        self.serial+=1;identity=self.serial
        message=dict(message,jsonrpc='2.0',id=identity)
        message.pop('_engineering_request_key',None)
        data=(json.dumps(message,ensure_ascii=False)+'\n').encode('utf-8')
        if len(data)>MAX_REQUEST:raise ValueError('Request exceeds 1 MiB budget')
        self.requests.put_nowait(data)
        while True:
            left=deadline-time.monotonic()
            if left<=0:raise TimeoutError('Memory request deadline exceeded; writes are not automatically retried')
            # Only interrupt read-only discovery during shutdown. The
            # original outcome and deadlines of writes are unaffected.
            discovery=self.active_method=='discovery'
            if discovery and self.stopping.is_set():
                raise ConnectionError('Listener stopped during native discovery')
            try:response=self.responses.get(timeout=min(left,.1) if discovery else left)
            except queue.Empty:
                if discovery:continue
                raise TimeoutError('Memory request deadline exceeded; writes are not automatically retried')
            if isinstance(response,BaseException):raise response
            if response.get('id')==identity:return response
    def execute(self,message,*,session=None):
        if not isinstance(message,dict) or not isinstance(message.get('method'),str):
            raise ValueError('Expected a JSON-RPC request object')
        if message['method']=='engineering/archive_embeddings':
            raise ValueError('Snapshot inference is private to listener maintenance')
        # Session authority travels in the authenticated client envelope, never
        # in the forwarded JSON-RPC object or in shared discovery state.
        message = dict(message)
        message.pop('_engineering_session', None)
        message.pop('_engineering_write_probe', None)
        if session is not None:
            from session_scope import canonicalize_scope
            if not isinstance(session, dict) or not isinstance(session.get('session_id'), str) or not session['session_id']:
                raise ValueError('Invalid MCP connection')
            message['_engineering_session'] = {
                'session_id': session['session_id'],
                'scope': canonicalize_scope(session.get('scope'), strict=True),
            }
        if self.stopping.is_set():raise RuntimeError('Memory listener is stopping')
        # Codex has a short first-turn catalog window. A release-pinned
        # client may probe readiness without reserving discovery/worker
        # capacity. Never forward this hint to a native tool or a write.
        probe = message.pop('_engineering_discovery_if_ready', None)
        if (probe is True and session is not None and self.discovery is None
                and message['method'] in {'initialize', 'tools/list'}):
            return {'jsonrpc':'2.0', 'id':message.get('id'),
                    'error':{'code':-32049, 'message':'Native discovery pending'}}
        if message['method'] in {'initialize','tools/list','ping'}:return self._discover(message)
        if (self.session_scope is None and not (session or {}).get('scope')
                and self.config.get('allow_unscoped_admin') is not True):
            from native_lifecycle import unbound_error, workspace_read
            read = workspace_read(message, internal_runtime=session is None)
            if read:
                # Deny before queue admission, native discovery or the hook fast path.
                from contextlib import closing
                with closing(sqlite3.connect(self.home / 'state.sqlite', timeout=5)) as db:
                    denied = unbound_error(db, read, session_id=(session or {}).get('session_id'))
                return {'jsonrpc': '2.0', 'id': message.get('id'), 'result': denied}
        if message['method']=='tools/call':
            params=message.get('params',{});name=params.get('name')
            if name in WRITE_NAMES:return self._write_response(message,self.writes.enqueue(message))
            if name=='memory_write_status':return self._write_response(message,self.writes.status(**params.get('arguments',{})))
        budget_end=time.monotonic()+min(135,self.queue_seconds+self.request_seconds)
        if message['method']=='engineering/ack_context':
            from memory_integration import mcp_result
            from knowledge_receipts import PREFIX,SECONDARY
            receipt=message['params']['receipt']
            reader=self._context_reader
            if isinstance(receipt,str) and receipt.startswith(SECONDARY):
                reader=self._alternate_reader
                receipt=PREFIX+receipt[len(SECONDARY):]
            accepted=False
            if reader is not None:
                with reader.lock:
                    if not self.stopping.is_set():
                        accepted=reader._receipt_buffer.acknowledge(receipt)
            return {'jsonrpc':'2.0','id':message.get('id'),'result':mcp_result({'acknowledged':accepted})}
        if message['method']=='engineering/prepare_hook':
            requested=message.get('params',{}).get('deadline')
            if type(requested) not in {int,float} or not math.isfinite(requested):
                raise ValueError('Invalid optional Hook deadline')
            budget_end=min(budget_end,requested,time.monotonic()+2)
            if budget_end<=time.monotonic():raise TimeoutError('Optional Hook expired before admission')
            message={**message,'params':{**message['params'],'deadline':budget_end}}
            # Use the watcher's existing current view. No model start, long
            # inference queue or private Basic Memory child on this deadline.
            if self.hook_catalog is not None:
                from memory_integration import mcp_result
                from hook_delivery import prepare
                catalog=self.context_reader(message['params']['payload'])
                result={'output':{},'receipt':None}
                started=time.monotonic()
                if catalog.lock.acquire(timeout=max(0, budget_end-time.monotonic())):
                    try:
                        self._begin_read()
                        if self.stopping.is_set():raise RuntimeError("Memory listener is stopping")
                        params=message['params']
                        result=prepare(catalog,params['payload'],params['max_chars'],
                                       mode=params.get('mode'),deadline=budget_end)
                        if catalog in (self._context_reader,self._alternate_reader) and result.get("receipt"):
                            from knowledge_receipts import PREFIX,SECONDARY
                            prefix=SECONDARY if catalog is self._alternate_reader else PREFIX
                            result["receipt"]=prefix+result["receipt"]
                    finally:
                        self._end_read()
                        catalog.lock.release()
                elapsed=time.monotonic()-started
                if elapsed>.7 or result.get("deferred"):
                    logging.info("Optional context seconds=%.3f receipt=%s deferred=%s",
                                 elapsed,bool(result["receipt"]),result.get("deferred","deadline" if
                                 time.monotonic()>=budget_end else "no"))
                return {'jsonrpc':'2.0','id':message.get('id'),'result':mcp_result(result)}
        if not self.slots.acquire(blocking=False):raise RuntimeError('Memory service busy: queue budget reached')
        acquired=False
        dispatched=False
        try:
            with self.foreground_lock:self.foreground_waiters+=1
            try:
                local_response = self._try_rail_read(message, budget_end)
                if local_response is not None:
                    return local_response
                acquired=self.execution.acquire(timeout=max(0,min(self.queue_seconds,budget_end-time.monotonic())))
            finally:
                with self.foreground_lock:self.foreground_waiters-=1
            if not acquired:
                logging.warning('Memory business queue deadline active_method=%s active_seconds=%.3f worker_phase=%s discovery_ready=%s',
                    self.active_method,time.monotonic()-self.active_started if self.active_method else 0,
                    self.worker_phase,self.discovery is not None)
                raise TimeoutError('Memory service busy: queue deadline exceeded')
            if self.stopping.is_set():raise RuntimeError('Memory listener is stopping')
            self.active_method=message['method'];self.active_started=time.monotonic()
            deadline=min(budget_end,time.monotonic()+self.request_seconds)
            if time.monotonic()>=deadline:raise TimeoutError('Memory request expired before dispatch')
            dispatched=True
            # The governed worker answers these operations itself. After an
            # idle reap, discovering a second MCP process can exceed the entire
            # Rail query deadline. Keep the worker's normal scope/revision checks.
            params = message.get('params')
            local = (message['method']=='engineering/runtime' and isinstance(params,dict)
                     and (params.get('name') in ('classify_evidence','rank_task_passages','refresh_topics',
                                                 'verify_receipt','query_revision')
                          or (params.get('name')=='recall' and isinstance(params.get('kwargs'),dict)
                              and params['kwargs'].get('mode')=='text')))
            # A detached fallback also prepares its own delivery directly from
            # the governed worker. Discovery can exhaust its two-second budget.
            self._start_worker(deadline,native=not (local or message['method']=='engineering/prepare_hook'))
            response=self._exchange(message,deadline)
            response['id']=message.get('id')
            self.last_used=time.monotonic()
            self.peak=max(self.peak,self.job.peak_bytes())
            return response
        except (TimeoutError,ConnectionError,BrokenPipeError,OSError,ValueError) as exc:
            if dispatched:self._stop_worker()
            raise RuntimeError(str(exc)) from exc
        finally:
            if acquired:
                self.active_method=None
                if self.discovery is None:self.discovery_ready.set()
                self.execution.release()
            self.slots.release()
    @staticmethod
    def _write_response(message,value):
        return {'jsonrpc':'2.0','id':message.get('id'),'result':{'isError':False,
            'content':[{'type':'text','text':encoded(value)}],'structuredContent':{'result':value}}}
    def _read_write_target(self,payload,deadline):
        args=payload['arguments'];identifier=args.get('identifier') or args.get('title')
        if not identifier:raise ValueError('Write needs identifier or title')
        response=self._exchange({'method':'tools/call','_engineering_write_probe':True,'params':{'name':'bm_read','arguments':{
            'project':args.get('project') or 'main','identifier':identifier,'output_format':'json'}}},deadline)
        try:
            note=result_value(response)
        except RuntimeError as exc:
            if 'NOT_FOUND' in str(exc):return None
            raise
        if not isinstance(note,dict) or not isinstance(note.get('content'),str) or not note.get('checksum'):
            raise RuntimeError('Cannot confirm native note content and revision')
        return note
    def snapshot_embed(self,texts,path,name):
        """Run at most one owner batch in the existing, idle budgeted worker."""
        with self.foreground_lock:
            if self.stopping.is_set() or self.foreground_waiters or not self.execution.acquire(blocking=False):
                return None
        try:
            self.active_method='archive_embeddings';self.active_started=time.monotonic()
            # Leave room in the foreground queue deadline for a new caller.
            deadline=self.active_started+min(self.request_seconds,self.queue_seconds/2,10)
            self._start_worker(deadline,native=False)
            response=self._exchange({'method':'engineering/archive_embeddings',
                                     'params':{'texts':texts,'path':path,'name':name}},deadline)
            self.last_used=time.monotonic()
            if self.job:self.peak=max(self.peak,self.job.peak_bytes())
            vectors=response.get('result')
            if not isinstance(vectors,list) or len(vectors)!=len(texts):
                raise RuntimeError('Worker could not compare the full snapshot batch')
            return vectors
        except (TimeoutError,ConnectionError,BrokenPipeError,OSError,ValueError):
            self._stop_worker()
            raise
        finally:
            self.active_method=None
            if self.discovery is None:self.discovery_ready.set()
            self.execution.release()
    def drain_write(self):
        # Leave the idle worker to callers already waiting; accepted writes stay durable.
        with self.foreground_lock:
            if self.stopping.is_set() or self.foreground_waiters or not self.execution.acquire(blocking=False):return False
        row=None;dispatched=False
        try:
            row=self.writes.due()
            if row is None:return False
            self.active_method='deferred_write';self.active_started=time.monotonic()
            deadline=time.monotonic()+self.request_seconds
            self._start_worker(deadline)
            payload=json.loads(row['prepared'] or row['payload'])
            before=self._read_write_target(payload,deadline)
            if row['state']=='confirming':
                desired=json.loads(row['desired']) if row['desired'] else None
                if before and equivalent(before['content'],desired):
                    self.writes.update(row['id'],state='saved',error=None,result=encoded({'confirmed_by':'native_read','file_path':before.get('file_path')}))
                    return True
                # Replaying is allowed only with the same compare-and-swap guard,
                # or create-if-absent. A changed target requires human reconciliation.
                args=payload['arguments']
                safe=(before and args.get('expected_checksum')==before['checksum']) or (before is None and payload['name']=='bm_write' and not args.get('overwrite') and not args.get('expected_checksum'))
                if not safe:
                    self.writes.update(row['id'],state='needs_review',error='Target changed after an uncertain write; no replay')
                    return True
            else:
                payload,desired,version=prepare(payload,before)
                self.writes.update(row['id'],prepared=encoded(payload),desired=encoded(desired) if desired is not None else None,before_version=version)
            # Persist uncertainty BEFORE dispatch. Restart recovery reads before replay.
            self.writes.update(row['id'],state='running',attempts=row['attempts']+1)
            dispatched=True
            response=self._exchange({'method':'tools/call','params':payload},deadline)
            try:value=result_value(response)
            except RuntimeError as exc:
                if 'LOCKED' in str(exc):self.writes.defer(row,str(exc))
                elif any(code in str(exc) for code in ('REVISION_CONFLICT','ALREADY_EXISTS')):
                    self.writes.update(row['id'],state='needs_review',error=str(exc)[-600:],result=encoded(response))
                else:self.writes.update(row['id'],state='failed',error=str(exc)[-600:],result=encoded(response))
            else:self.writes.update(row['id'],state='saved',error=None,result=encoded(value))
            self.last_used=time.monotonic()
            return True
        except (TimeoutError,ConnectionError,BrokenPipeError,OSError,RuntimeError,sqlite3.Error) as exc:
            if row:self.writes.defer(row,str(exc),confirming=dispatched or row['state']=='confirming')
            self._stop_worker()
            return False
        except (ValueError,TypeError,KeyError) as exc:
            if row:self.writes.update(row['id'],state='failed',error=str(exc)[-600:])
            return False
        finally:
            self.active_method=None;self.execution.release()
    def _stop_worker(self):
        if self.job:
            try:self.peak=max(self.peak,self.job.peak_bytes())
            finally:self.job.close();self.job=None
        if self.writer:
            self.requests.put_nowait(None)
            self.writer.join()
            self.requests=None;self.writer=None
        if self.process:
            try:self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:self.process.kill();self.process.wait(timeout=5)
            for stream in (self.process.stdin,self.process.stdout,self.process.stderr):
                try:stream.close()
                except OSError:pass
        self.process=None;self.responses=None;self.initialized=None
        self.worker_phase='idle'
    def reap_idle(self):
        with self.foreground_lock:
            if self.foreground_waiters or not self.execution.acquire(blocking=False):return False
        try:
            if self.process and time.monotonic()-self.last_used>=self.idle_seconds:
                self._stop_worker();return True
            return False
        finally:self.execution.release()
    def stats(self):
        return {'worker_pid':self.worker_pid,'starts':self.starts,'peak_job_mib':round(self.peak/1024**2,2),
                'memory_limit_mib':self.memory_mib,'cpu_limit_percent':self.cpu_percent,'idle_seconds':self.idle_seconds}
    def prewarm(self):
        # Only called by the listener's startup thread, before publication
        # or from start() for standalone installations.
        if self.warm_on_start and not self._warm_started and not self.stopping.is_set():
            self._warm_started=True
            threading.Thread(target=self._warm_discovery_once,name='memory-discovery-warmup',daemon=True).start()

    def _warm_discovery_once(self):
        if self.stopping.is_set():return
        started=time.monotonic()
        try:
            result=self._discover({'method':'tools/list','id':None})
            if 'error' in result:raise RuntimeError('Native tool discovery did not return a catalog')
            logging.info('One-time native memory warm-up ready seconds=%.3f',time.monotonic()-started)
        except (TimeoutError,ConnectionError,RuntimeError,OSError,ValueError) as exc:
            # Do not start a retry loop or cache catalog data. The normal caller can retry.
            logging.warning('One-time native memory warm-up did not complete (%s)',type(exc).__name__)
    def _authenticated(self,request):
        token=request.get('token') if isinstance(request,dict) else None
        return isinstance(token,str) and token.isascii() and hmac.compare_digest(token,self.token)
    @staticmethod
    def _channel_request(request):
        # Only the private envelope can opt in. A public MCP message cannot
        # grant this capability through its params, method or metadata.
        version=request.get('native_channel')
        message=request.get('message')
        if (type(version) is not int or version!=1 or 'session' in request
                or not isinstance(message,dict) or message.get('method')!='engineering/native_hook'):
            return False
        params=message.get('params')
        return isinstance(params,dict) and params.get('client')=='codex' and params.get('mcp') is True
    def _serve_channel(self,conn,request):
        from native_hook import serve
        # In particular, do not delay the reuse marker behind an ACK response.
        conn.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
        for count in range(1,33):
            if self.stopping.is_set():return
            conn.settimeout(5)
            serve(self,conn,request['message']['params'])
            with self._channel_lock:
                reusable=count<32 and not self.stopping.is_set() and len(self._waiting_channels)<4
                if reusable:self._waiting_channels.add(conn)
            if not reusable:
                send(conn,{'reusable':False},128)
                return
            try:
                # One deadline covers the whole idle handshake, including
                # partial frames. A probe alone cannot reserve a thread.
                deadline=time.monotonic()+.8
                conn.settimeout(.8)
                send(conn,{'reusable':True},128)
                probe=receive(conn,128,deadline)
                if (self.stopping.is_set() or not self._authenticated(probe)
                        or set(probe)!={'token','probe'} or type(probe['probe']) is not int
                        or probe['probe']!=1):
                    return
                send(conn,{'ready':True},128)
                request=receive(conn,MAX_REQUEST,deadline)
                if not self._authenticated(request) or not self._channel_request(request):return
            finally:
                with self._channel_lock:self._waiting_channels.discard(conn)
    def start(self):
        owner=self
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(5)
                try:
                    request=receive(self.request,MAX_REQUEST)
                    if not owner._authenticated(request):
                        raise PermissionError('Unauthorized local memory connection')
                    message=request.get('message')
                    if isinstance(message,dict) and message.get('method')=='engineering/native_hook':
                        if request.get('session') is not None:
                            raise PermissionError('Native hooks do not accept MCP sessions')
                        from native_hook import serve
                        try:
                            if owner._channel_request(request):
                                owner._serve_channel(self.request,request)
                            else:
                                serve(owner,self.request,message.get('params'))
                        except (OSError,ValueError,EOFError,RuntimeError):pass
                        return
                    result=owner.execute(message,session=request.get('session'))
                except Exception as exc:result={'broker_error':str(exc)[:600]}
                try:
                    self.request.settimeout(5);send(self.request,result,MAX_RESPONSE)
                except (OSError,ValueError):pass
        class Server(socketserver.ThreadingMixIn,socketserver.TCPServer):
            daemon_threads=True;block_on_close=False;allow_reuse_address=False;request_queue_size=16
            def __init__(self,*args,**kwargs):
                self.connections=threading.BoundedSemaphore(16);super().__init__(*args,**kwargs)
            def process_request(self,request,address):
                if not self.connections.acquire(blocking=False):self.shutdown_request(request);return
                try:super().process_request(request,address)
                except BaseException:self.connections.release();raise
            def process_request_thread(self,request,address):
                try:super().process_request_thread(request,address)
                finally:self.connections.release()
        temporary=self.endpoint.with_suffix('.new')
        server=Server(('127.0.0.1',0),Handler)
        try:
            self.home.mkdir(parents=True,exist_ok=True)
            temporary.write_text(json.dumps({'port':server.server_address[1],'token':self.token,'pid':os.getpid(),
                'hook_deadline_version':1,'native_hook_version':int(self.hook_catalog is not None),
                'native_channel_version':1}),encoding='utf-8')
            if os.name=='nt':
                identity=os.environ.get('USERDOMAIN','')+'\\'+os.environ['USERNAME']
                completed=subprocess.run(['icacls.exe',str(temporary),'/inheritance:r','/grant:r',identity+':F','*S-1-5-18:F'],
                    capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW,timeout=15)
                if completed.returncode:raise PermissionError('Cannot restrict memory endpoint to current user')
            else:temporary.chmod(0o600)
            os.replace(temporary,self.endpoint)
            threading.Thread(target=server.serve_forever,daemon=True).start()
        except BaseException:
            server.server_close()
            try:temporary.unlink(missing_ok=True)
            except OSError:logging.warning('Could not remove unpublished memory endpoint')
            raise
        # shutdown() waits for serve_forever's exit event, even if it never ran.
        self.server=server
        self.prewarm()
        def idle():
            while not self.stopping.wait(1):
                try:self.drain_write();self.reap_idle()
                except Exception:logging.exception('Durable write processing deferred; intent retained')
        threading.Thread(target=idle,daemon=True).start()
    def close(self):
        self.stopping.set()
        with self._channel_lock:
            for conn in self._waiting_channels:
                try:conn.shutdown(socket.SHUT_RDWR)
                except OSError:pass
        self.discovery_error='Memory listener is stopping';self.discovery_ready.set()
        if self.server:self.server.shutdown();self.server.server_close()
        with self.execution:
            self._stop_worker()
        with self._rail_execution:
            if self._rail_reader:
                self._rail_reader.close()
                self._rail_reader=None
        for reader in (self._context_reader,self._alternate_reader):
            if reader is not None:
                with reader.lock:
                    reader._receipt_buffer.flush(1200)
                    reader.close()
        self._context_reader=self._alternate_reader=self.hook_catalog=None
        try:
            if json.loads(self.endpoint.read_text(encoding='utf-8')).get('token')==self.token:self.endpoint.unlink()
        except (OSError,ValueError):pass
