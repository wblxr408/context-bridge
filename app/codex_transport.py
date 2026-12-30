"""Optional Codex host transport. Private hooks never enter public MCP discovery."""
import json
import os
from pathlib import Path
import queue
import re
import socket
import sys
import threading
import time
import uuid

from hook_mcp import handler, TOOLS
from codex_catalog import load as load_catalog
from resource_client import CodexConnection, MAX_REQUEST, MAX_RESPONSE, OwnerOffline, receive, rpc, send
from session_scope import scope_within


def _route(params, scope, binding):
    args = params['arguments']
    session = args['session_id']
    thread = params['_meta']['threadId']
    cwd = args['cwd']
    role = 'rail' if params['name'] == TOOLS['rail'] else 'memory'
    spec = handler('codex', args['hook_event_name'], role, 3)
    if (not isinstance(session, str) or not session or not isinstance(thread, str) or not thread
            or not isinstance(cwd, str) or not Path(cwd).is_absolute()
            or set(args) - spec['input'].keys() or set(params) - {'name', 'arguments', '_meta'}
            or 'callId' in params['_meta']):
        raise ValueError('Invalid host event')
    if thread != session:
        return None
    resolved = Path(cwd).resolve(strict=True)
    if not (scope_within(str(resolved), scope) if scope else resolved == Path.cwd().resolve()):
        raise ValueError('Outside the connection workspace')
    payload = dict(args,agent_id=thread)
    if len(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode())>MAX_RESPONSE:
        raise ValueError('Oversized hook')
    return dict(client='codex', binding=binding if role=='rail' else '', rail_only=False,
                mcp=True, payload=payload)


def _legacy(home, argv, params, deadline):
    import subprocess
    if not params['binding']:
        argv = [sys.executable, str(home/'app/memory_cli.py'), 'hook', '--home', str(home), '--kind', 'codex']
    proc = subprocess.run(argv, input=json.dumps(params['payload']).encode(), stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=max(0,deadline-time.monotonic()), check=True,
                          env=dict(os.environ, CONTEXTRAIL_MCP_HOOK='1'),
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
    if len(proc.stdout)>MAX_RESPONSE:
        raise ValueError('Oversized response')
    result = json.loads(proc.stdout)
    if not isinstance(result,dict):
        raise ValueError('Invalid fallback response')
    return result


class HookChannel:
    """One short lease owned exclusively by the private FIFO worker."""

    def __init__(self):
        self.saved = None

    def close(self):
        if self.saved:
            self.saved[0].close()
            self.saved = None

    def connect(self, endpoint, reuse, deadline):
        if self.saved:
            sock, owner, until = self.saved
            self.saved = None
            if reuse and owner == endpoint and time.monotonic() < until:
                try:
                    # Revalidate the owner and socket before sending any event.
                    # Only this side-effect-free probe can be abandoned.
                    sock.settimeout(.1)
                    send(sock,{'token':endpoint['token'],'probe':1},4096)
                    ready = receive(sock,128,min(deadline,time.monotonic()+.1))
                    if ready == {'ready':True} and ready['ready'] is True:
                        return sock
                except (OSError, ValueError):
                    pass
            sock.close()
        sock=socket.create_connection(('127.0.0.1',endpoint['port']), timeout=.25)
        try:
            if reuse:
                sock.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
            return sock
        except OSError:
            sock.close()
            raise


def _dispatch(home, params, argv, deliver, deadline, channel):
    if params is None:
        return deliver({})
    try:
        endpoint = json.loads((home/'resource-endpoint.json').read_bytes())
        if (endpoint.get('native_hook_version') != 1 or not endpoint.get('token')
                or type(endpoint['port']) is not int or not 1 <= endpoint['port'] <= 65535):
            raise ValueError('Unavailable endpoint')
        envelope = {'token':endpoint['token'], 'message':dict(method='engineering/native_hook',params=params)}
        reuse=type(endpoint.get('native_channel_version')) is int and endpoint['native_channel_version']==1
        if reuse:
            envelope['native_channel']=1
        if len(json.dumps(envelope,ensure_ascii=False).encode()) > MAX_REQUEST:
            raise ValueError('Over broker budget')
        sock = channel.connect(endpoint,reuse,deadline)
    except (OSError, ValueError, KeyError):
        channel.close()
        return deliver(_legacy(home,argv,params,deadline))
    # No retry after a write. Only the owner's explicit, pre-dispatch
    # refusal below may fall back. Never accept commands from the request.
    try:
        if time.monotonic()>=deadline:
            raise TimeoutError('Hook expired before dispatch')
        sock.settimeout(max(.01, deadline-time.monotonic()))
        send(sock,envelope,MAX_REQUEST)
        reply = receive(sock,MAX_RESPONSE,deadline)
        if reply == {'fallback': True} and reply['fallback'] is True:
            return deliver(_legacy(home,argv,params,deadline))
        if (set(reply) != {'output','ack'} or not isinstance(reply['output'],dict)
                or type(reply['ack']) is not bool):
            raise ValueError('Hook refused')
        deliver(reply['output'])
        if reply['ack']:
            sock.settimeout(.45)
            send(sock,{'flushed':True},128)
            receive(sock,4096,min(deadline,time.monotonic()+.45))
        if reuse:
            lease=receive(sock,128,min(deadline,time.monotonic()+.1))
            if lease=={'reusable':True} and lease['reusable'] is True:
                channel.saved=(sock,endpoint,time.monotonic()+.45)
                sock=None
    finally:
        if sock is not None:
            sock.close()


def serve(home, workspace, client_id, write, binding, remaining):
    if (not re.fullmatch(r'rail-[a-f0-9]{32}',binding) or len(remaining)<2
            or remaining[0] != '--' or not Path(remaining[1]).is_absolute()):
        raise ValueError('Expected a fixed Codex binding and absolute fallback')
    argv = remaining[1:]
    channel = HookChannel()
    output = threading.Lock()
    ready = threading.Event()
    closing = threading.Event()
    pending = {}
    guard = threading.Lock()
    initialized = False
    catalog = load_catalog(home)

    def emit(reply, deadline=None, cancelled=None):
        wait = 5 if deadline is None else max(0, deadline-time.monotonic())
        if not output.acquire(timeout=wait):
            raise TimeoutError('Stalled host output')
        try:
            if (closing.is_set() or cancelled and cancelled.is_set()
                    or deadline is not None and time.monotonic()>=deadline):
                raise TimeoutError('Host no longer waiting')
            write(reply)
        finally:
            output.release()

    def failure(identity, reason='Local transport unavailable'):
        emit(dict(jsonrpc='2.0',id=identity,error=dict(code=-32000,message=reason)))

    def call(item):
        message, scope, deadline, cancelled = item
        identity = message['id']
        published = False
        def deliver(value):
            nonlocal published
            text = json.dumps(value,ensure_ascii=False,separators=(',',':'))
            if time.monotonic()>=deadline:
                raise TimeoutError()
            published = True
            emit(dict(jsonrpc='2.0',id=identity,result={'content':[dict(type='text',text=text)]}),
                 deadline, cancelled)
        try:
            if closing.is_set() or cancelled.is_set():
                return
            if workspace.scope != scope:
                raise ValueError('Workspace changed before dispatch')
            if deadline is not None:
                if not ready.is_set() or time.monotonic()>=deadline:
                    raise ValueError('Expired or uninitialized')
                params = _route(message['params'],scope,binding)
                _dispatch(home,params,argv,deliver,deadline,channel)
            else:
                message['_engineering_request_key']=client_id+':'+uuid.uuid4().hex
                session=dict(session_id=client_id,scope=scope)
                if message['method'] in ('initialize','tools/list'):
                    try:
                        if catalog is not None:
                            reply=catalog.discover(home,message,session)
                        else:
                            reply=rpc(home,message,session=session,connect_wait=.35)
                    except OwnerOffline:
                        # No owner connection. Keep the local fallback reachable
                        # without claiming any public tools on its behalf.
                        result = {'tools':[]} if message['method']=='tools/list' else {
                            'protocolVersion':message['params']['protocolVersion'],
                            'serverInfo':{'name':'Codex offline hooks','version':'1'},
                            'capabilities':{'tools':{}}}
                        reply=dict(jsonrpc='2.0',id=identity,result=result)
                else:
                    expected_owner=None
                    connection=CodexConnection(lambda: not closing.is_set() and not cancelled.is_set()
                                               and workspace.scope == scope)
                    if catalog is not None and message['method']=='tools/call':
                        expected_owner=catalog.confirm(home,session,connection=connection)
                    reply=rpc(home,message,session=session,expected_owner=expected_owner,codex=connection)
                if message['method']=='tools/list':
                    tools=reply.get('result',{}).get('tools',[])
                    if any(t.get('name') in TOOLS.values() for t in tools):
                        raise ValueError('Reserved host tool name')
                if message['method']=='initialize' and 'result' in reply:
                    ready.set()
                published=True
                if workspace.scope != scope:
                    published=False
                    raise ValueError('Scope narrowed')
                emit(reply,cancelled=cancelled)
        except OwnerOffline:
            if not published and not closing.is_set() and not cancelled.is_set():
                failure(identity, 'Local memory listener unavailable; request not sent')
        except Exception:
            if not published and not closing.is_set() and not cancelled.is_set():
                failure(identity)
        finally:
            with guard:
                pending.pop(identity,None)

    # One FIFO per lane. An expensive public call cannot block a private
    # callback, and the next callback waits for the preceding flush receipt.
    def consume(lane):
        while (item:=lane.get()) is not None:
            if closing.is_set():
                return
            try:
                call(item)
            except (OSError,TimeoutError):
                closing.set()
                return

    lanes = [queue.Queue(maxsize=8),queue.Queue(maxsize=8)]
    workers = [threading.Thread(target=consume,args=(lane,),daemon=True) for lane in lanes]
    for worker in workers:
        worker.start()
    while line:=sys.stdin.buffer.readline(2*MAX_RESPONSE+1):
        identity=None
        try:
            if len(line)>2*MAX_RESPONSE:
                while line and not line.endswith(b'\n'):
                    line=sys.stdin.buffer.readline(MAX_REQUEST)
                raise ValueError('Oversized message')
            msg=json.loads(line)
            if not isinstance(msg,dict) or msg.get('jsonrpc')!='2.0':
                raise ValueError('Expected a JSON-RPC request')
            identity=msg.get('id')
            method=msg.get('method')
            if method is not None and (not isinstance(method,str) or method.startswith('engineering/')):
                raise ValueError('Reserved method')
            params=msg.get('params')
            name=params.get('name') if isinstance(params,dict) else None
            private=method=='tools/call' and name in TOOLS.values()
            if not private and len(line)>MAX_REQUEST:
                raise ValueError('Over public request budget')
            if method=='notifications/cancelled':
                with guard:
                    cancelled = pending.get(params['requestId'])
                    if cancelled:
                        cancelled.set()
                continue
            if method=='server/discover':
                # The upstream only implements initialize + tools/list. Do not
                # cold-start its model worker for an unsupported extension.
                if 'id' in msg:
                    emit(dict(jsonrpc='2.0',id=identity,error=dict(code=-32601,message='Method not found')))
                continue
            if method=='initialize':
                if initialized or type(identity) not in (str,int) or not isinstance(params,dict) or not params.get('protocolVersion'):
                    raise ValueError('Invalid initialize')
                initialized=True
            if not initialized:
                raise ValueError('Initialize first')
            msg.pop('_engineering_session',None)
            msg.pop('_engineering_discovery_if_ready',None)
            if workspace.observe(msg,emit) or 'id' not in msg or method is None:
                continue
            if type(identity) not in (str,int):
                raise ValueError('Invalid id')
            deadline=time.monotonic()+(8 if name==TOOLS['rail'] else 1.75) if private else None
            with guard:
                if identity in pending:
                    raise ValueError('Duplicate id')
                cancelled=threading.Event()
                lanes[int(private)].put_nowait((msg,workspace.scope,deadline,cancelled))
                pending[identity]=cancelled
        except (ValueError,TypeError,KeyError,queue.Full,RecursionError):
            failure(identity)
    closing.set()
    for lane in lanes:
        try:
            lane.put_nowait(None)
        except queue.Full:
            pass
    for worker in workers:
        worker.join(timeout=.6)
    if not workers[1].is_alive():
        channel.close()
