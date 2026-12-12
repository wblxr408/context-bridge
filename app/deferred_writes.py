"""Durable native-write intents in the existing listener database."""
import json
from pathlib import Path
import sqlite3
import time
import uuid
import yaml
import zlib
from contextlib import contextmanager

WRITE_NAMES={'bm_write':'bm_write','write_note':'bm_write','bm_edit':'bm_edit','edit_note':'bm_edit'}
TERMINAL={'saved','failed','needs_review'}

def encoded(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,default=str)

def operation_key(home,args,operation):
    """Scope replay to the local owner and bank, independent of the chat transport."""
    if (not isinstance(operation,str) or not operation.strip() or len(operation)>128
            or not operation.isprintable()):
        raise ValueError('operation_id must be a nonempty printable string up to 128 characters')
    project=args.get('project') or 'main'
    if not isinstance(project,str) or not project.strip():raise ValueError('Invalid write project')
    from project_identity import main_aliases
    try:vault=json.loads((home/'config.json').read_text(encoding='utf-8'))['vault']
    except (OSError,ValueError,KeyError):vault=Path.home()/'basic-memory'
    bank=project.casefold().rstrip('/')
    if bank in main_aliases(vault):bank='main'
    import os
    owner=os.path.normcase(str(Path.home().resolve()))
    # A business retry may use a different presentation format. Retain a
    # machine-readable native result and keep transport options out of identity.
    args.update(project=bank if bank=='main' else project,output_format='json')
    return 'write:'+uuid.uuid5(uuid.NAMESPACE_URL,encoded([owner,bank,operation])).hex

def document(text):
    text=text.replace('\r\n','\n');meta={};body=text
    if text.startswith('---\n'):
        parts=text[4:].split('\n---',1)
        if len(parts)==2:
            meta=yaml.safe_load(parts[0]) or {};body=parts[1].lstrip('\n')
    if not isinstance(meta,dict):raise ValueError('Note frontmatter must be an object')
    return {'body':body.rstrip('\n'),'meta':json.loads(encoded(meta))}

def equivalent(actual,desired):
    if desired is None:return False
    value=document(actual)
    return value['body']==desired['body'] and all(value['meta'].get(k)==v for k,v in desired['meta'].items())

def result_value(response):
    if 'error' in response:raise RuntimeError(encoded(response['error']))
    result=response.get('result',{})
    if result.get('isError'):raise RuntimeError(' '.join(c.get('text','') for c in result.get('content',[])))
    value=result.get('structuredContent')
    if value is None:
        text=next((c['text'] for c in result.get('content',[]) if c.get('type')=='text'),'')
        try:value=json.loads(text)
        except ValueError:value=text
    while isinstance(value,dict) and 'result' in value:value=value['result']
    return value

class WriteQueue:
    def __init__(self,home,*,recover=False,existing=False):
        self.path=Path(home)/'state.sqlite';self.existing=existing
        if not existing:self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS native_write_intents(
              id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL, payload TEXT NOT NULL,
              prepared TEXT, desired TEXT, before_version TEXT, state TEXT NOT NULL,
              created REAL NOT NULL, updated REAL NOT NULL, available REAL NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0, error TEXT, result TEXT);
              CREATE INDEX IF NOT EXISTS native_write_due ON native_write_intents(state,created);''')
            db.execute('BEGIN IMMEDIATE')
            if 'archive' not in {r[1] for r in db.execute('PRAGMA table_info(native_write_intents)')}:
                db.execute('ALTER TABLE native_write_intents ADD COLUMN archive BLOB')
            if recover:db.execute("UPDATE native_write_intents SET state='confirming' WHERE state='running'")
    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.path.resolve().as_uri()+'?mode=rw',uri=True,timeout=5) if self.existing else sqlite3.connect(self.path,timeout=5)
        db.row_factory=sqlite3.Row
        try:
            with db:yield db
        finally:db.close()
    def enqueue(self,message):
        params=message.get('params',{});args=params.get('arguments',{})
        if not isinstance(args,dict):raise ValueError('Write arguments must be an object')
        args=dict(args)
        if 'operation_id' in args:
            key=operation_key(self.path.parent,args,args.pop('operation_id'))
        else:
            key=message.get('_engineering_request_key') or uuid.uuid4().hex
        payload={'name':WRITE_NAMES[params['name']],'arguments':args}
        if payload['name']=='bm_write' and not isinstance(args.get('content'),str):
            raise ValueError('Write content must be a string; not accepted')
        raw=encoded(payload)
        if len(raw.encode('utf-8'))>1024*1024:raise ValueError('Write exceeds 1 MiB budget')
        if not isinstance(key,str) or not 1<=len(key)<=200:raise ValueError('Invalid write request identity')
        now=time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            prior=db.execute('SELECT * FROM native_write_intents WHERE request_key=?',(key,)).fetchone()
            if prior:
                original=json.loads(zlib.decompress(prior['archive']))['payload'] if prior['archive'] else prior['payload']
                if original!=raw:raise ValueError('Write request identity conflicts with existing content')
                return self.public(prior)
            identity=uuid.uuid4().hex
            db.execute("INSERT INTO native_write_intents(id,request_key,payload,state,created,updated,available) VALUES(?,?,?,'queued',?,?,?)",(identity,key,raw,now,now,now))
            return self.public(db.execute('SELECT * FROM native_write_intents WHERE id=?',(identity,)).fetchone())
    @staticmethod
    def public(row):
        return {'write_id':row['id'],'state':row['state'],'saved':row['state']=='saved',
                'knowledge_admission':'separate_source_bound_review_required','raw_evidence_preserved':True,
                'attempts':row['attempts'],'created':row['created'],'updated':row['updated'],
                'next_attempt_at':row['available'] if row['state'] not in TERMINAL else None,
                'error':row['error'],'receipt':json.loads(row['result']) if row['result'] else None,
                'message':'已保存' if row['state']=='saved' else '已持久化；服务空闲后自动处理，请用 memory_write_status 查询' if row['state'] not in TERMINAL else '需要处理，详见状态原因'}
    def status(self,write_id=None,limit=20):
        if type(limit) is not int or not 1<=limit<=100:raise ValueError('Status limit must be 1..100')
        receipts='SELECT id,state,attempts,created,updated,available,error,result FROM native_write_intents'
        with self.connect() as db:
            if write_id is not None:
                row=db.execute(receipts+' WHERE id=?',(write_id,)).fetchone()
                if row is None:raise ValueError('Unknown write receipt')
                return self.public(row)
            return {'writes':[self.public(r) for r in db.execute(receipts+' ORDER BY created DESC,rowid DESC LIMIT ?',(limit,))]}
    def due(self):
        from project_identity import main_aliases,target_aliases,resolve_target,target_identity
        with self.connect() as db:
            db.execute('BEGIN')
            now=time.time()
            def take(identity):
                value=dict(db.execute('SELECT * FROM native_write_intents WHERE id=?',(identity,)).fetchone())
                if value['state']=='running':value['state']='confirming'
                return value
            # Delayed predecessors still participate in ordering when another write is due.
            pending=" FROM native_write_intents WHERE state IN ('queued','confirming','running')"
            if not db.execute('SELECT 1'+pending+' AND available<=? LIMIT 1',(now,)).fetchone():
                return None
            ordered=pending+' ORDER BY created,rowid'
            first=db.execute('SELECT id,available'+ordered+' LIMIT 1').fetchone()
            if first['available']<=now:return take(first['id'])
            try:vault=json.loads((self.path.parent/'config.json').read_text(encoding='utf-8'))['vault']
            except (OSError,ValueError,KeyError):vault=Path.home()/'basic-memory'
            aliases=main_aliases(vault)
            candidates=[]
            wanted=set()
            for identity,available,location in db.execute("""SELECT id,available,json_extract(coalesce(prepared,payload),
                    '$.arguments.project','$.arguments.identifier','$.arguments.directory','$.arguments.title')"""+ordered):
                project,identifier,directory,title=json.loads(location)
                bank=str(project or 'main').casefold()
                name=identifier or str(directory or '').rstrip('/')+'/'+str(title or '')
                if bank in aliases:
                    bank='main'
                    wanted.add(target_identity(name))
                candidates.append((identity,available,bank,name))
            targets=target_aliases(vault,wanted) if wanted else {}
            blocked=set();blocked_banks=set()
            for identity,available,bank,name in candidates:
                if bank in blocked_banks:continue
                target=resolve_target(name,targets if bank=='main' else {})
                if target is None:blocked_banks.add(bank)
                key=(bank,target)
                if key in blocked:continue
                blocked.add(key)
                if available<=now:return take(identity)
            return None
    def update(self,identity,**fields):
        allowed={'state','available','attempts','error','result','prepared','desired','before_version'}
        if set(fields)-allowed:raise ValueError('Unknown queue field')
        fields['updated']=time.time()
        with self.connect() as db:
            db.execute('UPDATE native_write_intents SET '+','.join(k+'=?' for k in fields)+' WHERE id=?',(*fields.values(),identity))
    def defer(self,row,error,confirming=False):
        # Queue entries have no expiry or retry-count eviction.
        self.update(row['id'],state='confirming' if confirming else 'queued',
                    available=time.time()+min(300,2**min(row['attempts']+1,8)),error=str(error)[-600:])

    def compact(self,*,older_than=None,limit=50):
        """Lossless terminal redundancy archive, keeping original receipts and request identity."""
        if older_than is None:older_than=time.time()-7*86400
        count=saved=0
        with self.connect() as db:
            rows=db.execute("SELECT * FROM native_write_intents WHERE state='saved' AND updated<? AND archive IS NULL LIMIT ?",(older_than,limit)).fetchall()
        for row in rows:
            # Compression can be slow. Keep it outside the writer transaction so
            # foreground durable acceptance continues even during cold archival.
            raw=encoded({k:row[k] for k in ('payload','prepared','desired','before_version')}).encode('utf-8')
            compressed=zlib.compress(raw)
            original=sum(len((row[k] or '').encode('utf-8')) for k in ('payload','prepared','desired','before_version'))
            if len(compressed)>=original:continue
            with self.connect() as db:
                changed=db.execute("UPDATE native_write_intents SET payload='{}',prepared=NULL,desired=NULL,before_version=NULL,archive=? WHERE id=? AND state='saved' AND updated=? AND archive IS NULL",
                    (compressed,row['id'],row['updated'])).rowcount
                if changed:count+=1;saved+=original-len(compressed)-2
        return {'archived':count,'bytes_reclaimed':saved,'receipts_retained':True}

def prepare(payload,before):
    args=dict(payload['arguments']);desired=None;version=before.get('checksum') if before else None
    if payload['name']=='bm_write':
        desired=document(args.get('content',''))
        meta=dict(args.get('metadata') or {});meta.update(desired['meta'])
        for key,source in [('title','title'),('type','note_type'),('tags','tags')]:
            if key not in meta and args.get(source) is not None:meta[key]=args[source]
        kind=meta.get('type') or args.get('note_type') or 'note'
        if not isinstance(kind,str) or not kind.strip():raise ValueError('Note type must be a nonempty string')
        if args.get('note_type') not in (None,'note',kind):raise ValueError('Conflicting note_type and frontmatter type')
        # v1's native note_type default otherwise replaces metadata.type in both
        # the stored file and typed search index. Carry one canonical type.
        args['note_type']=kind;meta['type']=kind
        desired['meta']=json.loads(encoded(meta))
        if before and (args.get('overwrite') or args.get('expected_checksum')):
            if not args.get('expected_checksum'):args['expected_checksum']=version
        elif before is None:args['overwrite']=False
    elif before:
        if not args.get('expected_checksum'):args['expected_checksum']=version
        content=before['content'];operation=args.get('command');addition=args.get('content') or ''
        if operation=='append':desired=document(content+('\n' if content and not content.endswith('\n') else '')+addition)
        elif operation=='set_metadata':desired=document(content)
        # Complex formatting/section edits keep the revision guard but do not
        # guess the native formatter's result after an uncertain response.
        if desired and args.get('metadata'):desired['meta'].update(args['metadata'])
    return {'name':payload['name'],'arguments':args},desired,version

STATUS_TOOL={'name':'memory_write_status','description':'Read durable save status by write_id, or recent saves. queued/confirming means NOT yet confirmed saved; the existing service automatically processes writes when idle. No model call.',
 'inputSchema':{'type':'object','properties':{'write_id':{'type':'string'},'limit':{'type':'integer','minimum':1,'maximum':100}},'additionalProperties':False},'annotations':{'readOnlyHint':True}}
