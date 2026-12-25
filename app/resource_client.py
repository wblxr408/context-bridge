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

def rpc(home,message,timeout=145):
    deadline=time.monotonic()+timeout
    connect_deadline=min(deadline,time.monotonic()+25)
    while True:
        try:
            endpoint=json.loads((Path(home)/'resource-endpoint.json').read_text(encoding='utf-8'))
            if message.get('method')=='engineering/prepare_hook' and endpoint.get('hook_deadline_version')!=1:
                raise RuntimeError('Existing memory owner does not enforce optional Hook deadlines')
            sock=socket.create_connection(('127.0.0.1',endpoint['port']),timeout=min(3,max(.01,connect_deadline-time.monotonic())))
            break
        except (FileNotFoundError,ConnectionRefusedError) as exc:
            remaining=connect_deadline-time.monotonic()
            if remaining<=0:
                raise RuntimeError('Existing EngineeringMemoryListener unavailable after bounded connection wait; business request not sent') from exc
            time.sleep(min(.2,remaining))
        except (OSError,ValueError) as exc:
            raise RuntimeError('Existing EngineeringMemoryListener resource service is unavailable; business request not sent') from exc
    # Connection retries end before send. A disconnect after this point is never replayed.
    with sock:
        sock.settimeout(max(.01,deadline-time.monotonic()))
        send(sock,{'token':endpoint['token'],'message':message},MAX_REQUEST)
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
        from knowledge_receipts import PREFIX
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
            receipt=receipt[len(PREFIX):]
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
    from session_scope import extract_mcp_roots, resolve_startup_session_scope, scope_within
    home=Path(os.environ.get('ENGINEERING_MEMORY_HOME') or Path.home()/'.codex/services/engineering-memory')
    client_id=uuid.uuid4().hex
    session_scope=resolve_startup_session_scope(env=os.environ)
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
            if message.get('method')=='initialize':
                roots=extract_mcp_roots(message.get('params'))
                if roots:
                    if session_scope is None or scope_within(roots[0], session_scope):
                        session_scope=roots[0]
            if 'id' not in message:continue
            message['_engineering_request_key']=client_id+':'+uuid.uuid4().hex
            if session_scope is not None:
                message['_engineering_session']={'session_id':client_id,'scope':session_scope}
            response=rpc(home,message)
        except Exception as exc:
            response={'jsonrpc':'2.0','id':message.get('id') if isinstance(message,dict) else None,'error':{'code':-32000,'message':str(exc)[:600]}}
        sys.stdout.buffer.write((json.dumps(response,ensure_ascii=False)+'\n').encode('utf-8'));sys.stdout.buffer.flush()

if __name__=='__main__':main()
