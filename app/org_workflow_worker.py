"""Host-side worker for durable OpenLineage delivery and Paperclip issue exchange."""
import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import re
import sqlite3
import sys
import threading
import time
from urllib.parse import urlsplit

import org_workflow as wf
from org_rules import OrgRegistry, RegistryError


def endpoint(value):
    v=wf.string(value,2000);u=urlsplit(v)
    if any(ord(c)<33 for c in v):wf.fail(400,'Invalid endpoint')
    try:port=u.port
    except ValueError:wf.fail(400,'Invalid endpoint port')
    if port==0:wf.fail(400,'Invalid endpoint port')
    if u.scheme not in ('https','http') or not u.hostname or u.username or u.password or u.query or u.fragment:
        wf.fail(400,'Use a fixed HTTPS service base URL without credentials, query or fragment')
    if u.scheme=='http':
        try: local=ipaddress.ip_address(u.hostname).is_loopback
        except ValueError:local=u.hostname=='localhost'
        if not local:wf.fail(400,'Cleartext HTTP is allowed only on loopback')
    return v.rstrip('/')


def bind(path,team,scope,adapter,url,space,*,token_env=None):
    team,scope,space=(wf.string(x) for x in (team,scope,space));url=endpoint(url)
    if adapter not in wf.ADAPTERS:wf.fail(400,'Unknown adapter')
    if adapter=='paperclip':space=wf.canonical_id(space)
    default='BRIDGE_'+adapter.upper()+'_TOKEN'
    secret=token_env if token_env is not None else (default if adapter=='paperclip' or os.getenv(default) else '')
    if (secret and not re.fullmatch(r'BRIDGE_[A-Z0-9_]{1,72}_TOKEN',secret)) or (not secret and adapter=='paperclip'):
        wf.fail(400,'Provide a BRIDGE_*_TOKEN secret slot; anonymous mode is limited to OpenLineage')
    reg=OrgRegistry(path)
    with reg.transaction() as db:
        if not db.execute('SELECT 1 FROM members WHERE team=?',(team,)).fetchone():wf.fail(404,'Team has no enrolled member')
        if secret:
            assigned=db.execute('SELECT team,scope,adapter,endpoint,space FROM wf_secret_slots WHERE name=?',(secret,)).fetchone()
            identity=(team,scope,adapter,url,space)
            if assigned and tuple(assigned)!=identity:wf.fail(409,'Choose a separate connector token slot for this binding')
            db.execute('INSERT OR IGNORE INTO wf_secret_slots VALUES(?,?,?,?,?,?)',(secret,*identity))
        row=db.execute('SELECT b.*,s.secret_env FROM wf_bindings b LEFT JOIN wf_binding_secrets s USING(team,scope,adapter) WHERE team=? AND scope=? AND adapter=?',(team,scope,adapter)).fetchone()
        if row and (row['endpoint'],row['space'],row['secret_env'])==(url,space,secret):
            return {'adapter':adapter,'generation':row['generation'],'new':False}
        generation=(row['generation'] if row else 0)+1
        try:
            db.execute("""INSERT INTO wf_bindings VALUES(?,?,?,?,?,?) ON CONFLICT(team,scope,adapter)
                       DO UPDATE SET endpoint=excluded.endpoint,space=excluded.space,generation=excluded.generation""",
                       (team,scope,adapter,url,space,generation))
        except sqlite3.IntegrityError:
            wf.fail(409,'This external company/namespace is already bound to a different team scope')
        db.execute('INSERT OR REPLACE INTO wf_binding_secrets VALUES(?,?,?,?)',(team,scope,adapter,secret))
        wf.audit(db,team,'[host]','workflow-bind',{'scope':scope,'adapter':adapter,'space':space,'generation':generation})
        return {'adapter':adapter,'generation':generation,'new':True}


class Transport(Exception):
    def __init__(self,kind,reason):self.kind=kind;super().__init__(reason)


def connect(url):
    u=urlsplit(url);cls=http.client.HTTPSConnection if u.scheme=='https' else http.client.HTTPConnection
    conn=cls(u.hostname,u.port,timeout=5)
    try:conn.connect()
    except Exception:conn.close();raise
    return conn


def credentials(cfg):
    secret=cfg['secret_env'];token=os.getenv(secret,'') if secret else ''
    if secret and not token:raise Transport('blocked','Configured secret slot does not contain a token')
    headers={'Accept':'application/json','Content-Type':'application/json'}
    if token:headers['Authorization']='Bearer '+token
    run_slot=secret[:-len('_TOKEN')]+'_RUN_ID' if secret else None
    if cfg['adapter']=='paperclip' and run_slot and os.getenv(run_slot):
        headers['X-Paperclip-Run-Id']=os.environ[run_slot]
    return headers


def request(cfg,method,suffix,payload=None):
    headers=credentials(cfg);write=method=='POST'
    try:conn=connect(cfg['endpoint'])
    except (OSError,http.client.HTTPException):
        raise Transport('retry','Cannot connect before dispatch') from None
    try:
        path=urlsplit(cfg['endpoint']).path.rstrip('/')+suffix
        raw=wf.canon(payload).encode('utf-8') if payload is not None else None
        conn.request(method,path,body=raw,headers=headers);resp=conn.getresponse();data=resp.read(524289)
        if len(data)>524288:raise Transport('uncertain' if write else 'blocked','Remote response exceeds size limit')
        if not (200<=resp.status<300):
            if resp.status==404 and not write:return 404,{}
            if write and (resp.status>=500 or resp.status in (408,429)):kind='uncertain'
            elif not write and (resp.status>=500 or resp.status in (408,429)):kind='retry'
            else:kind='blocked'
            raise Transport(kind,'Remote returned HTTP '+str(resp.status))
        if not data:return resp.status,{}
        try:return resp.status,json.loads(data.decode('utf-8'))
        except (ValueError,UnicodeError,RecursionError):
            if write and cfg['adapter']=='openlineage':return resp.status,{}  # Any successful HTTP response acknowledges ingestion.
            raise Transport('uncertain' if write else 'blocked','Invalid remote response format') from None
    except (OSError,http.client.HTTPException):
        raise Transport('uncertain' if write else 'retry','Connection lost '+('after dispatch began' if write else 'during a read')) from None
    finally:conn.close()


def pull(path,token,scope,issue):
    issue=wf.canonical_id(issue);reg=OrgRegistry(path)
    def authorize(db):
        team,member,role=reg.identity(db,token or '',None)
        if role=='agent':wf.fail(403,'Agent may not import external issues')
        wf.scope_access(db,team,member,scope,'write')
        return team,member,dict(wf.binding(db,team,scope,'paperclip'))
    with reg.transaction(False) as db:
        team,member,cfg=authorize(db)
    code,record=request(cfg,'GET','/api/issues/'+issue)
    with reg.transaction() as db:
        if authorize(db)!=(team,member,cfg):
            wf.fail(409,'Account or connector changed during import')
        if code==404:
            key=(team,scope,'paperclip',cfg['space'],wf.canon([cfg['endpoint'],issue]))
            cur=db.execute("""UPDATE wf_availability SET state='unavailable' WHERE team=? AND scope=? AND adapter=? AND space=?
                             AND external_id=? AND state!='unavailable'""",key)
            if cur.rowcount:wf.audit(db,team,member,'workflow-unavailable',{'scope':scope,'adapter':'paperclip','external_id':issue})
            return {'state':'unavailable','external_id':issue,'new':bool(cur.rowcount)}
        if not isinstance(record,dict) or record.get('id')!=issue:wf.fail(409,'Remote response refers to a different issue')
        return wf.ingest(db,team,member,cfg,record,'authenticated_pull')


def make_receiver(path,team,scope,port=8766):
    """OpenLineage HTTP transport endpoint; a local producer supplies its own member grant."""
    reg=OrgRegistry(path)
    class Inbound(BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def reply(self,code,obj):
            body=wf.canon(obj).encode('utf-8')
            self.send_response(code);self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write(body)
        def do_POST(self):
            if self.path!='/api/v1/lineage':return self.reply(404,{'error':'Unknown endpoint'})
            port=self.server.server_port;suffix='' if port==80 else ':'+str(port)
            host=self.headers.get('Host','')
            if self.headers.get_all('Host') not in (['127.0.0.1'+suffix],['localhost'+suffix]) or (
                self.headers.get_all('Origin') not in (None,['http://'+host])) or self.headers.get('Sec-Fetch-Site')=='cross-site':
                return self.reply(403,{'error':'Local producer required'})
            auth=self.headers.get_all('Authorization',[])
            if len(auth)!=1 or not auth[0].startswith('Bearer ') or len(auth[0])>(16507 if auth[0].startswith('Bearer sso.') else 264):return self.reply(401,{'error':'Member token required'})
            lengths=self.headers.get_all('Content-Length',[])
            if self.headers.get('Transfer-Encoding') or len(lengths)!=1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0])>8:
                return self.reply(400,{'error':'A content length is required'})
            if self.headers.get_content_type()!='application/json':return self.reply(415,{'error':'Expected JSON'})
            n=int(lengths[0])
            if n>512000:return self.reply(413,{'error':'RunEvent exceeds size limit'})
            try:
                record=json.loads(self.rfile.read(n).decode('utf-8'))
                with reg.transaction() as db:
                    enterprise,member,role=reg.identity(db,auth[0][7:],None)
                    if enterprise!=team or role=='agent':wf.fail(403,'Unauthorized producer for this binding')
                    wf.scope_access(db,team,member,scope,'write');cfg=wf.binding(db,team,scope,'openlineage')
                    r=wf.ingest(db,team,member,cfg,record,'authenticated_push')
                return self.reply(201 if r['new'] else 200,r)
            except RegistryError as exc:return self.reply(exc.status,{'error':str(exc)})
            except (ValueError,UnicodeError,RecursionError):return self.reply(400,{'error':'Invalid RunEvent JSON'})
            except sqlite3.Error:return self.reply(503,{'error':'Cannot access workflow ledger'})
    return ThreadingHTTPServer(('127.0.0.1',port),Inbound)


def set_state(db,j,status,reason=None,receipt=None,retry_at=0):
    db.execute('UPDATE wf_jobs SET status=?,reason=?,receipt=?,next_at=? WHERE id=?',
               (status,reason,receipt,retry_at,j['id']))
    wf.audit(db,j['team'],'[worker]','workflow-'+status,
             {'id':j['id'],'scope':j['scope'],'reason':reason,'receipt':receipt})
    return {'id':j['id'],'status':status,'reason':reason,'receipt':receipt,'next_at':retry_at}


def verify(db,j,now):
    deadline=db.execute('SELECT expires_at FROM wf_limits WHERE job_id=?',(j['id'],)).fetchone()
    if not deadline or now>=deadline[0]:wf.fail(409,'Job execution deadline has expired')
    cfg=wf.binding(db,j['team'],j['scope'],j['adapter'])
    if cfg['generation']!=j['binding_gen']:wf.fail(409,'Connector changed since scheduling')
    auth=wf.live_authority(db,j['team'],j['member'],j['scope'],j['rule'],j['version'],j['task'],j['result'])
    if auth!=j['auth_epoch']:wf.fail(403,'Submitting credential was revoked or replaced since scheduling')
    return cfg


def run_job(path,job_id,*,now=None):
    reg=OrgRegistry(path);fixed=now
    def clock():return int(time.time() if fixed is None else fixed)
    now=clock()
    def lookup(db):
        r=db.execute('SELECT * FROM wf_jobs WHERE id=?',(job_id,)).fetchone()
        if not r:wf.fail(404,'Unknown job')
        return r
    with reg.transaction() as db:
        j=lookup(db)
        if j['status']=='sending' and j['next_at']<=now:
            return set_state(db,j,'uncertain','Previous worker stopped after claiming delivery; verify the receiver')
        if j['status'] not in ('queued','retry') or j['next_at']>now:
            return {k:j[k] for k in ('id','status','reason','receipt','next_at')}
        try:cfg=verify(db,j,now)
        except RegistryError as e:return set_state(db,j,'blocked',str(e))
        attempt=j['attempts']+1
        started=db.execute('SELECT finish_time FROM wf_started WHERE job_id=?',(job_id,)).fetchone()
        if started:
            db.execute("INSERT OR IGNORE INTO wf_completion_budget VALUES(?,?)",(job_id,j['attempts']))
        initial=db.execute("SELECT start_attempt FROM wf_completion_budget WHERE job_id=?",(job_id,)).fetchone()
        phase_attempt=attempt-initial[0] if initial else attempt
        # Persist ownership before I/O. An interrupted write requires explicit reconciliation.
        db.execute("UPDATE wf_jobs SET status='sending',attempts=?,next_at=?,reason=NULL WHERE id=?",(attempt,now+30,job_id))

    def owned(row):
        return row['status']=='sending' and row['attempts']==attempt

    def current(row):
        return {k:row[k] for k in ('id','status','reason','receipt','next_at')}

    failure=None
    paperclip=j['adapter']=='paperclip'
    wire=json.loads(j['wire'])
    try:
        if paperclip:
            route='/api/issues/'+j['external_id']
            code,issue=request(cfg,'GET',route)
            if code==404:raise Transport('blocked','Target issue is unavailable')
            if not isinstance(issue,dict) or issue.get('id')!=j['external_id'] or issue.get('companyId')!=cfg['space']:
                raise Transport('blocked','Remote issue identity/company does not match the binding')
            route+='/comments'
        else:
            route='/api/v1/lineage'
            if started:wire['eventTime']=started[0]
            else:
                wire['eventType']='START'
                wire.pop('outputs',None)

        # The committed dispatch decision is the authorization boundary. No other
        # team is blocked by an external read, upload, or response body.
        with reg.transaction() as db:
            row=lookup(db)
            if not owned(row):return current(row)
            cfg=verify(db,row,clock())
            db.execute("UPDATE wf_jobs SET next_at=? WHERE id=?",(clock()+30,job_id))
        code,reply=request(cfg,'POST',route,wire)
        if paperclip:
            if not isinstance(reply,dict) or not isinstance(reply.get('id'),str) or not reply['id']:
                raise Transport('uncertain','Receiver accepted the write without an identifiable comment receipt')
            receipt=wf.canon({'http_status':code,'comment_id':reply['id']})
        else:
            receipt=wf.canon({'http_status':code,'run_id':wire['run']['runId'],'event_type':wire['eventType']})
    except RegistryError as e:
        failure=Transport('blocked',str(e))
    except Transport as e:
        failure=e

    with reg.transaction() as db:
        row=lookup(db)
        if not owned(row):return current(row)
        if failure:
            kind='blocked' if failure.kind=='retry' and phase_attempt>=8 else failure.kind
            delay=min(86400,60*2**min(phase_attempt-1,11)) if kind=='retry' else 0
            return set_state(db,row,kind,str(failure),receipt=row['receipt'],retry_at=clock()+delay if delay else 0)
        if paperclip or started:return set_state(db,row,'done',receipt=receipt)
        db.execute('INSERT INTO wf_started VALUES(?,?,?)',(job_id,receipt,wf.instant()))
        db.execute('INSERT INTO wf_completion_budget VALUES(?,?)',(job_id,attempt))
        set_state(db,row,'queued',reason='START acknowledged; COMPLETE pending',receipt=receipt)
    # Persist the START receipt before acquiring a new lease and checking current authority for COMPLETE.
    return run_job(path,job_id,now=fixed)


def reconcile(path,job_id,outcome,evidence):
    if outcome not in ('accepted','verified_absent'):wf.fail(400,'Unknown reconciliation decision')
    evidence=wf.string(evidence,4000);reg=OrgRegistry(path)
    with reg.transaction() as db:
        j=db.execute('SELECT * FROM wf_jobs WHERE id=?',(job_id,)).fetchone()
        if not j:wf.fail(404,'Unknown job')
        if j['status']=='blocked' and outcome=='verified_absent' and j['adapter']=='openlineage' and db.execute(
                'SELECT 1 FROM wf_started WHERE job_id=?',(job_id,)).fetchone():
            verify(db,j,int(time.time()))
            db.execute('INSERT OR REPLACE INTO wf_completion_budget VALUES(?,?)',(job_id,j['attempts']))
        elif j['status']!='uncertain':
            wf.fail(409,'Only an uncertain delivery or a verified missing COMPLETE can be reconciled')
        wf.audit(db,j['team'],'[host]','workflow-reconcile',{'id':job_id,'scope':j['scope'],'outcome':outcome,'evidence':evidence})
        if outcome=='accepted' and j['adapter']=='openlineage' and not db.execute(
                'SELECT 1 FROM wf_started WHERE job_id=?',(job_id,)).fetchone():
            db.execute('INSERT INTO wf_started VALUES(?,?,?)',(job_id,evidence,wf.instant()))
            db.execute('INSERT INTO wf_completion_budget VALUES(?,?)',(job_id,j['attempts']))
            return set_state(db,j,'queued',reason='START receipt reconciled; COMPLETE pending',receipt=evidence)
        return set_state(db,j,'done',receipt=evidence) if outcome=='accepted' else set_state(db,j,'retry','Host verified absence: '+evidence)


def drain(path,limit,stop=None):
    if not 1<=limit<=100:wf.fail(400,'Limit must be between 1 and 100')
    reg=OrgRegistry(path)
    with reg.transaction(False) as db:
        ids=[r[0] for r in db.execute("""SELECT id FROM wf_jobs WHERE status IN ('queued','retry','sending')
                     AND next_at<=? ORDER BY id LIMIT ?""",(int(time.time()),limit))]
    rows=[]
    for j in ids:
        if stop is not None and stop.is_set():break
        rows.append(run_job(path,j))
    return {'jobs':rows}


def work(path,*,limit,interval,stop=None,report=None):
    if not 1<=limit<=100 or not 1<=interval<=3600:wf.fail(400,'Use a batch size of 1–100 and a poll interval of 1–3600 seconds')
    stop=stop if stop is not None else threading.Event()
    def console(result):
        if result.get('jobs') or result.get('error'):print(wf.canon(result),flush=True)
    sink=report or console
    while not stop.is_set():
        try:sink(drain(path,limit,stop))
        except sqlite3.OperationalError as exc:
            if getattr(exc,'sqlite_errorcode',None) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                raise
            sink({'error':'Ledger busy; waiting for the next batch'})
        stop.wait(interval)


def cli(argv=None):
    p=argparse.ArgumentParser(description='Run a local Context Bridge integration worker')
    p.add_argument('--db',required=True)
    sub=p.add_subparsers(dest='action',required=True)
    c=sub.add_parser('bind');c.add_argument('team');c.add_argument('scope');c.add_argument('adapter',choices=wf.ADAPTERS)
    c.add_argument('endpoint');c.add_argument('external_space',help='Paperclip company UUID or OpenLineage namespace')
    g=c.add_mutually_exclusive_group();g.add_argument('--token-env');g.add_argument('--anonymous',action='store_true')
    c=sub.add_parser('pull');c.add_argument('scope');c.add_argument('issue')
    c=sub.add_parser('run');c.add_argument('id',type=int)
    c=sub.add_parser('receive');c.add_argument('team');c.add_argument('scope');c.add_argument('--port',type=int,default=8766)
    c=sub.add_parser('drain');c.add_argument('--limit',type=int,default=20)
    c=sub.add_parser('work');c.add_argument('--limit',type=int,default=20);c.add_argument('--interval',type=int,default=30)
    c=sub.add_parser('reconcile');c.add_argument('id',type=int);c.add_argument('decision',choices=('accepted','verified_absent'))
    c.add_argument('--evidence',required=True)
    a=p.parse_args(argv)
    try:
        if a.action=='receive':
            with make_receiver(a.db,a.team,a.scope,a.port) as server:
                print(f'OpenLineage receiver: http://127.0.0.1:{server.server_port}/api/v1/lineage',flush=True)
                try:server.serve_forever()
                except KeyboardInterrupt:pass
            return 0
        if a.action=='bind':out=bind(a.db,a.team,a.scope,a.adapter,a.endpoint,a.external_space,token_env='' if a.anonymous else a.token_env)
        elif a.action=='pull':out=pull(a.db,os.getenv('BRIDGE_MEMBER_TOKEN'),a.scope,a.issue)
        elif a.action=='run':out=run_job(a.db,a.id)
        elif a.action=='reconcile':out=reconcile(a.db,a.id,a.decision,a.evidence)
        elif a.action=='work':
            try:work(a.db,limit=a.limit,interval=a.interval)
            except KeyboardInterrupt:pass
            return 0
        else:out=drain(a.db,a.limit)
        print(wf.canon(out));return 0
    except (RegistryError,Transport,sqlite3.Error,OSError,ValueError) as e:
        print(wf.canon({'error':str(e)}),file=sys.stderr);return 1


if __name__=='__main__':sys.exit(cli())
