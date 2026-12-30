"""Small per-chat transport. Never starts an unbounded fallback model server."""
import json
import os
from pathlib import Path
import socket
import struct
import sys
import time
import uuid

MAX_REQUEST=1024*1024
MAX_RESPONSE=8*1024*1024


class OwnerOffline(ConnectionError):
    """Connection failed before any request bytes were dispatched."""


class WorkspaceBinding:
    """One stdio connection. Only an outstanding server request can supply a roots reply."""

    def __init__(self, scope=None):
        self.scope = scope
        self.request_roots = False
        self.pending = None

    def _bind(self, params):
        from session_scope import extract_mcp_roots, scope_within
        if not isinstance(params, dict):
            return
        # Client descriptors and arbitrary tool metadata are not workspace roots.
        roots = extract_mcp_roots({k: params.get(k) for k in ("roots", "rootUri", "rootPath", "workspaceFolders")})
        for root in roots:
            if not (root.startswith("/") or root[1:3] == ":/"):
                continue
            if self.scope is None or scope_within(root, self.scope):
                self.scope = root
                break

    def observe(self, message, emit):
        method = message.get("method")
        if method == "initialize":
            params = message.get("params") or {}
            self._bind(params)
            capabilities = params.get("capabilities") if isinstance(params, dict) else None
            self.request_roots = (self.scope is None and isinstance(capabilities, dict)
                                  and isinstance(capabilities.get("roots"), dict))
        elif method == "notifications/initialized" and self.request_roots and emit:
            self.request_roots = False
            self.pending = "bridge-roots-" + uuid.uuid4().hex
            emit({"jsonrpc": "2.0", "id": self.pending, "method": "roots/list", "params": {}})
        elif method is None and self.pending is not None and message.get("id") == self.pending:
            self.pending = None
            result = message.get("result")
            if "error" not in message and isinstance(result, dict):
                self._bind({"roots": result.get("roots")})
            return True
        return False

def receive(sock,limit,deadline=None):
    def exact(n):
        data=bytearray()
        while len(data)<n:
            if deadline is not None:
                left=deadline-time.monotonic()
                if left<=0:raise TimeoutError("Memory transport deadline exceeded")
                sock.settimeout(left)
            part=sock.recv(n-len(data))
            if not part:raise ConnectionError('Memory service disconnected; request outcome may be unknown')
            data.extend(part)
        return data
    length=struct.unpack('!I',exact(4))[0]
    if not 0<length<=limit:raise ValueError('Memory message exceeds configured size budget')
    return json.loads(exact(length))

def send(sock,value,limit):
    data=json.dumps(value,ensure_ascii=False).encode('utf-8')
    if len(data)>limit:raise ValueError('Memory message exceeds configured size budget')
    sock.sendall(struct.pack('!I',len(data))+data)

def _listener_starting(home):
    """A live, recent startup may extend only a Codex pre-dispatch wait."""
    try:
        with (Path(home)/'listener-starting.json').open('rb') as f:
            raw = f.read(1025)
        if len(raw) > 1024:
            return False
        mark = json.loads(raw)
        if not isinstance(mark, dict) or mark.keys() != {'pid','started'}:
            return False
        pid, started = mark['pid'], mark['started']
        if (type(pid) is not int or not 0 < pid <= 2147483647
                or type(started) not in (int,float) or not 0 <= time.time()-started <= 25):
            return False
        if os.name == 'nt':
            import _winapi
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
            try:
                return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
            finally:
                _winapi.CloseHandle(handle)
        os.kill(pid, 0)  # POSIX existence check only
        return True
    except (OSError, ValueError, OverflowError, RecursionError):
        return False


class CodexConnection:
    """Bind checks to the first connected generation, never a stale port."""
    def __init__(self, active=None):
        self.owner = None
        self.active = active

    def check(self):
        if self.active is not None and not self.active():
            raise OwnerOffline('Codex request no longer active before dispatch')


def rpc(home,message,timeout=145,*,session=None,connect_wait=None,expected_owner=None,codex=None):
    deadline=time.monotonic()+timeout
    connect_deadline=min(deadline,time.monotonic()+(25 if connect_wait is None else connect_wait))
    if codex is not None:
        grace = time.monotonic()+.2
        if codex.owner is not None:
            expected_owner=codex.owner
    endpoint_path=Path(home)/'resource-endpoint.json'
    while True:
        if codex is not None:
            codex.check()
        try:
            raw=endpoint_path.read_bytes()
            if expected_owner is not None and raw!=expected_owner:
                if codex is not None:
                    raise OwnerOffline('Listener replaced before dispatch')
                raise RuntimeError('Owner changed before connect; business request not sent')
            endpoint=json.loads(raw.decode('utf-8'))
            if message.get('method')=='engineering/prepare_hook' and endpoint.get('hook_deadline_version')!=1:
                raise RuntimeError('Existing memory owner does not enforce optional Hook deadlines')
            cap=.08 if codex is not None else 3
            sock=socket.create_connection(('127.0.0.1',endpoint['port']),timeout=min(cap,max(.01,connect_deadline-time.monotonic())))
            break
        except OwnerOffline:
            raise
        except (FileNotFoundError,ConnectionRefusedError,TimeoutError) as exc:
            remaining=connect_deadline-time.monotonic()
            if codex is not None:
                if remaining<=0 or (time.monotonic()>=grace and not _listener_starting(home)):
                    raise OwnerOffline('No listener before dispatch') from exc
                time.sleep(min(.04,remaining))
                continue
            if isinstance(exc,TimeoutError):
                if connect_wait is not None:
                    raise OwnerOffline('Listener connection timed out before dispatch') from exc
                raise RuntimeError('Existing EngineeringMemoryListener resource service is unavailable; business request not sent') from exc
            if remaining<=0:
                if connect_wait is not None:
                    raise OwnerOffline('No listener before dispatch') from exc
                raise RuntimeError('Existing EngineeringMemoryListener unavailable after bounded connection wait; business request not sent') from exc
            time.sleep(min(.2,remaining))
        except (OSError,ValueError) as exc:
            if codex is not None:
                raise OwnerOffline('Listener unavailable before dispatch') from exc
            raise RuntimeError('Existing EngineeringMemoryListener resource service is unavailable; business request not sent') from exc
    # Connection retries end before send. A disconnect after this point is never replayed.
    with sock:
        if codex is not None:
            codex.owner=raw
        if expected_owner is not None and endpoint_path.read_bytes()!=expected_owner:
            if codex is not None:
                raise OwnerOffline('Listener replaced before dispatch')
            raise RuntimeError('Owner changed while connecting; business request not sent')
        sock.settimeout(max(.01,deadline-time.monotonic()))
        envelope = {'token':endpoint['token'],'message':message}
        if session is not None:
            envelope['session'] = session
        if codex is not None:
            codex.check()
        send(sock,envelope,MAX_REQUEST)
        result=receive(sock,MAX_RESPONSE,deadline)
    if 'broker_error' in result:raise RuntimeError(result['broker_error'])
    return result

class RemoteRuntime:
    def __init__(self,home):
        self.home=Path(home);self._db=None
    @property
    def db(self):
        # Hook injection receipts only; models and search never live in this process.
        if self._db is None:
            import sqlite3
            self._db=sqlite3.connect(self.home/'state.sqlite',timeout=30)
        return self._db
    def invoke(self,name,*args,**kwargs):
        if name == 'verify_receipt':
            fields = ('ledger', 'scope', 'receipt')
            if len(args) > len(fields) or any(key in kwargs for key in fields[:len(args)]):
                raise TypeError('Expected ledger, scope and receipt once each')
            kwargs.update(zip(fields, args))
            if 'receipt_payload' in kwargs:
                if 'receipt' in kwargs:
                    raise TypeError('Duplicate receipt')
                kwargs['receipt'] = kwargs.pop('receipt_payload')
            args = ()
        response=rpc(self.home,{'jsonrpc':'2.0','id':1,'method':'engineering/runtime',
                              'params':{'name':name,'args':args,'kwargs':kwargs}})
        if 'error' in response:raise RuntimeError(response['error']['message'])
        result=response['result']
        if result.get('isError'):
            details=result.get('structuredContent',{}).get('gateway_error')
            if name=='judge' and details is not None:
                from otari_gateway import GatewayError
                raise GatewayError.from_record(details)
            raise RuntimeError(result['content'][0]['text'])
        return result['structuredContent']['result']

    def verify_receipt(self, ledger, scope, receipt, **options):
        return self.invoke('verify_receipt', ledger, scope, receipt, **options)
    def prepare_optional_hook(self,payload,max_chars,*,deadline,mode=None):
        remaining=deadline-time.monotonic()
        if remaining>0:
            try:
                response=rpc(self.home,{'jsonrpc':'2.0','id':1,'method':'engineering/prepare_hook',
                    'params':{'payload':payload,'max_chars':max_chars,'mode':mode,'deadline':deadline}},timeout=remaining)
                if time.monotonic()<deadline and 'result' in response and not response['result'].get('isError'):
                    return response['result']['structuredContent']['result']
            except (OSError,RuntimeError):
                pass
        return {'output':{},'receipt':None}

    def refresh_topics(self, limit=12):
        return self.invoke('refresh_topics',limit)

    def acknowledge_optional_hook(self,receipt,*,deadline=None):
        from knowledge_receipts import PREFIX, SECONDARY
        if receipt.startswith(PREFIX):
            wait=.45 if deadline is None else max(.06,min(.45,deadline-time.monotonic()))
            try:
                response=rpc(self.home,{"jsonrpc":"2.0","id":1,"method":"engineering/ack_context",
                        "params":{"receipt":receipt}},timeout=wait)
                if response["result"]["structuredContent"]["result"]["acknowledged"]:
                    return
            except (OSError,RuntimeError,KeyError,ConnectionError):
                pass
            # The listener may have published the prepared receipt before a
            # restart. Only that exact receipt may be confirmed by this fallback.
            receipt=receipt[len(SECONDARY if receipt.startswith(SECONDARY) else PREFIX):]
        # Spend only unused foreground time after a successful stdout flush.
        # Stream ingestion can own the writer for several hundred milliseconds.
        import sqlite3
        from contextlib import closing
        try:
            wait=.9 if deadline is None else min(1.2,max(0,deadline-time.monotonic()))
            with closing(sqlite3.connect(self.home/'state.sqlite',timeout=wait)) as db,db:
                db.execute("UPDATE memory_hook_deliveries SET phase='flushed' WHERE receipt=? AND phase='prepared'",(receipt,))
        except sqlite3.OperationalError as error:
            if getattr(error,'sqlite_errorcode',None) not in {sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED}:raise

    def recall(self,*args,**kwargs):return self.invoke('recall',*args,**kwargs)
    def query_revision(self):return self.invoke('query_revision')
    def source_bindings(self,citations=None):return self.invoke('source_bindings',citations)
    def validate_sources(self,bindings):return self.invoke('validate_sources',bindings)
    def notes(self):return self.invoke('notes')
    def observations(self,*args,**kwargs):return self.invoke('observations',*args,**kwargs)
    def governance(self,*args,**kwargs):return self.invoke('governance',*args,**kwargs)
    def published_sources_match(self, event_id, sources):
        # Compare in the listener's own ledger. Don't send an uncited full turn
        # to the worker or hold a local lock across the retain RPC.
        from contextlib import closing
        import sqlite3
        from memory_integration import published_sources_match
        uri=(self.home/'state.sqlite').absolute().as_uri()+'?mode=ro'
        with closing(sqlite3.connect(uri,uri=True,timeout=2)) as db:
            return published_sources_match(db,event_id,sources)

    def retain(self,*args,**kwargs):return self.invoke('retain',*args,**kwargs)
    def reflect(self,query,scope=None,generator=None,*,as_of=None,history=False):
        options={}
        if as_of is not None:options['as_of']=as_of
        if history:options['history']=history
        return self.invoke('reflect',query,scope,_synthesize=generator is not None,**options)
    def page(self,name,query,scope=None,refresh=False,generator=None,*,history=False,version=None):
        return self.invoke('page',name,query,scope,refresh,_synthesize=generator is not None,history=history,version=version)
    def close(self):
        if self._db:self._db.close();self._db=None

def main():
    import argparse
    from session_scope import resolve_startup_session_scope
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--session-scope')
    parser.add_argument('--codex-hook-binding')
    parsed, remaining = parser.parse_known_args(sys.argv[1:])
    home=Path(os.environ.get('ENGINEERING_MEMORY_HOME') or Path.home()/'.codex/services/engineering-memory')
    client_id=uuid.uuid4().hex
    workspace = WorkspaceBinding(resolve_startup_session_scope(explicit_scope=parsed.session_scope))
    def emit(response):
        sys.stdout.buffer.write((json.dumps(response,ensure_ascii=False)+'\n').encode('utf-8'))
        sys.stdout.buffer.flush()
    if parsed.codex_hook_binding is not None:
        from codex_transport import serve
        return serve(home, workspace, client_id, emit, parsed.codex_hook_binding, remaining)
    while True:
        line=sys.stdin.buffer.readline(MAX_REQUEST+1)
        if not line:break
        message={}
        try:
            if len(line)>MAX_REQUEST:
                while line and not line.endswith(b'\n'):line=sys.stdin.buffer.readline(MAX_REQUEST+1)
                raise ValueError('MCP input exceeds 1 MiB request budget')
            message=json.loads(line)
            if not isinstance(message,dict):raise ValueError('MCP request must be an object')
            # Never trust caller-supplied internal transport session metadata.
            message.pop('_engineering_session', None)
            if workspace.observe(message, emit) or 'id' not in message or 'method' not in message:
                continue
            message['_engineering_request_key']=client_id+':'+uuid.uuid4().hex
            response=rpc(home,message,session={'session_id':client_id,'scope':workspace.scope})
        except Exception as exc:
            response={'jsonrpc':'2.0','id':message.get('id') if isinstance(message,dict) else None,'error':{'code':-32000,'message':str(exc)[:600]}}
        emit(response)

if __name__=='__main__':main()
