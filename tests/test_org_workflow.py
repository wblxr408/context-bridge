"""Observable contracts for shared editing, durable delivery and first-party wire formats."""
import json
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys, tempfile, threading, time, unittest
from uuid import UUID
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
from org_rules import OrgRegistry, RegistryError

ISSUE='e6ead0eb-e5e6-46df-b413-15a483bd1c76'
COMPANY='3bea6897-cd0a-4143-a0b0-89d81c09d535'
class Remote(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def reply(self,status,body):
        d=json.dumps(body).encode(); self.send_response(status);self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(d)));self.end_headers();self.wfile.write(d)
    def do_GET(self):
        if self.headers.get('Authorization')!='Bearer fixture': return self.reply(401,{})
        if self.path=='/api/issues/'+ISSUE and self.server.visible:
            return self.reply(200,{'id':ISSUE,'companyId':COMPANY,'title':'Monthly report','status':'in_progress','updatedAt':'2026-12-01T00:00:00Z'})
        return self.reply(404,{})
    def do_POST(self):
        obj=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.posts.append((self.path,obj))
        if self.server.unclear:
            return self.reply(503,{})
        if self.path=='/api/issues/'+ISSUE+'/comments':
            return self.reply(201,{'id':'comment-1','body':obj['body']})
        if self.path=='/api/v1/lineage':
            return self.reply(201,{})
        return self.reply(404,{})

class WorkflowContract(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.path=Path(t.name)/'team.db'
        self.reg=OrgRegistry(self.path)
        self.a=self.reg.enroll('lab','A')['token'];self.b=self.reg.enroll('lab','B','reviewer')['token']
    def act(self,a,**data):
        return self.reg.execute(self.a,a,data)
    def governance(self,source):
        self.act('knowledge_sources',scope='docs',source_id=source,text='Release requires a signed form.',
                 fact_at='2026-01-02T00:00:00Z')
        return dict(evidence=[dict(id='e',source=source,quote='signed form',stance='support')],
                    cases=[dict(id='release',category='in_scope',facts={'operation':'release'},expect='allow',evidence='e'),
                           dict(id='other',category='out_of_scope',facts={'operation':'other'},expect='out_of_scope',evidence='e')],
                    policy={'clauses':[{'when':{'operation':'release'},'outcome':'allow'}],'default':'out_of_scope'})
    def seed(self):
        n=self.act('knowledge_propose',base=0,rule='R',scope='docs',text='sign',source='form',
                   **self.governance('form'))['version']
        self.reg.execute(self.b,'publish',dict(rule='R',version=n))
        self.act('use',rule='R',version=n,scope='docs',task='release',result='report@1')
    def module(self):
        try: import org_workflow_worker as w
        except ModuleNotFoundError: self.fail('No durable dispatcher exists for a saved work item')
        return w
    def remote(self):
        srv=ThreadingHTTPServer(('127.0.0.1',0),Remote);srv.visible=True;srv.unclear=False;srv.posts=[]
        th=threading.Thread(target=srv.serve_forever,daemon=True);th.start()
        self.addCleanup(th.join);self.addCleanup(srv.server_close);self.addCleanup(srv.shutdown)
        cred=patch.dict('os.environ',{'BRIDGE_PAPERCLIP_TOKEN':'fixture'});cred.start();self.addCleanup(cred.stop)
        return srv,'http://127.0.0.1:%s'%srv.server_port
    def enqueue(self,key,adapter,external):
        return self.act('workflow-enqueue',key=key,adapter=adapter,rule='R',version=1,scope='docs',
                        task='release',result='report@1',external_id=external)
    def test_three_way_edits_conflicts_and_frozen_resubmission(self):
        gov=self.governance('handbook §7')
        try: d=self.act('draft-create',draft='order',rule='R',base=0,scope='docs',text='keep form',source='handbook',gov=gov)
        except RegistryError as e:self.fail(f'Member could not create a shared draft: {e}')
        self.assertEqual(d['revision'],1)
        self.act('draft-edit',draft='order',revision=1,changes={'text':'keep signed form'})
        merged=self.reg.execute(self.b,'draft-edit',dict(draft='order',revision=1,changes={'source':'handbook §7'}))
        self.assertEqual((merged['text'],merged['source']),('keep signed form','handbook §7'))
        clash=self.reg.execute(self.b,'draft-edit',dict(draft='order',revision=1,changes={'text':'scan signed form'}))
        self.assertEqual((clash['conflict'],clash['fields'],clash['current']['text'],clash['attempted']['text']),
                         (True,['text'],'keep signed form','scan signed form'))
        s=self.act('draft-submit',draft='order',revision=3);self.assertEqual(s['version'],1)
        self.reg.execute(self.b,'draft-edit',dict(draft='order',revision=3,changes={'text':'keep signed original and scan'}))
        self.assertRaises(RegistryError,self.reg.execute,self.b,'publish',dict(rule='R',version=1))
        self.act('draft-submit',draft='order',revision=4,reason='Require both originals and scans.')
        self.reg.execute(self.b,'publish',dict(rule='R',version=2))
        rules=self.act('view')['rules'];self.assertEqual({(r['version'],r['text'],r['status']) for r in rules},
                         {(1,'keep signed form','obsolete'),(2,'keep signed original and scan','active')})
    def test_bidirectional_external_snapshots_and_idempotent_work(self):
        self.seed();w=self.module();srv,url=self.remote()
        w.bind(self.path,'lab','docs','paperclip',url,COMPANY);w.bind(self.path,'lab','docs','openlineage',url,'team.lab')
        paper=w.pull(self.path,self.a,'docs',ISSUE)
        self.assertTrue(paper['new']);self.assertFalse(w.pull(self.path,self.a,'docs',ISSUE)['new'])
        j=self.enqueue('comment-1','paperclip',ISSUE)
        self.assertEqual(j['id'],self.enqueue('comment-1','paperclip',ISSUE)['id'])
        self.assertEqual(w.run_job(self.path,j['id'])['status'],'done')
        self.assertEqual(w.run_job(self.path,j['id'])['status'],'done');self.assertEqual(len(srv.posts),1)
        self.assertEqual(srv.posts[0][0],'/api/issues/'+ISSUE+'/comments');self.assertIn('report@1',srv.posts[0][1]['body'])
        self.assertIsInstance(srv.posts[0][1].get('clientRequestId'),str,'The Paperclip receiver needs a stable request key')
        UUID(srv.posts[0][1]['clientRequestId'])
        ol=self.enqueue('record-run','openlineage','reporting');w.run_job(self.path,ol['id'])
        endpoint,event=srv.posts[-1];self.assertEqual(endpoint,'/api/v1/lineage')
        lineage=[obj for route,obj in srv.posts if route=='/api/v1/lineage']
        self.assertEqual([r['eventType'] for r in lineage],['START','COMPLETE'])
        self.assertEqual(lineage[0]['run']['runId'],event['run']['runId'])
        self.assertEqual(event['schemaURL'],'https://openlineage.io/spec/1-0-5/OpenLineage.json#/$defs/RunEvent')
        self.assertEqual((event['eventType'],event['job']['namespace'],len(event['outputs'])),('COMPLETE','team.lab',1))
        saved=self.act('workflow-import',adapter='openlineage',scope='docs',record=event)
        self.assertTrue(saved['new']);self.assertFalse(self.act('workflow-import',adapter='openlineage',scope='docs',record=event)['new'])
        srv.visible=False
        self.assertEqual(w.pull(self.path,self.a,'docs',ISSUE)['state'],'unavailable')
        objects=self.act('view')['external_records'];self.assertTrue(any('Monthly report' in str(r['record']) for r in objects))

    def test_editing_a_governed_draft_cannot_discard_pending_objections(self):
        self.act('knowledge_sources',scope='docs',source_id='guide',text='Use a signed form.',fact_at='2026-01-02T00:00:00Z')
        gov={'evidence':[{'id':'e','source':'guide','quote':'signed form','stance':'support'}],
             'cases':[{'id':'submit','category':'in_scope','facts':{'operation':'submit'},'expect':'allow','evidence':'e'},
                      {'id':'other','category':'out_of_scope','facts':{'operation':'other'},'expect':'out_of_scope','evidence':'e'}],
             'policy':{'clauses':[{'when':{'operation':'submit'},'outcome':'allow'}],'default':'out_of_scope'}}
        self.act('draft-create',draft='rich',rule='R',base=0,scope='docs',text='Keep form',source='guide',gov=gov)
        self.act('draft-submit',draft='rich',revision=1)
        objection=self.reg.execute(self.b,'knowledge_object',dict(rule='R',version=1,source='guide',quote='signed form',note='Require signature'))
        self.act('draft-edit',draft='rich',revision=1,changes={'text':'Keep signed form'})
        with self.assertRaises(RegistryError):
            self.act('draft-submit',draft='rich',revision=2,reason='Added signature')
        self.reg.execute(self.b,'knowledge_decide',dict(objection_id=objection['id'],disposition='incorporate',reason='Add signature'))
        with self.assertRaises(RegistryError):self.reg.execute(self.b,'publish',dict(rule='R',version=1))
        self.act('draft-submit',draft='rich',revision=2,reason='Required a signed form on submission')
        self.reg.execute(self.b,'publish',dict(rule='R',version=2))
        rich=self.act('knowledge_view',scope='docs');self.assertEqual(rich['bundles'][-1]['amends'],1)
    def test_revoked_and_stale_work_stop_and_ambiguous_delivery_is_not_reposted(self):
        self.seed();w=self.module();srv,url=self.remote();w.bind(self.path,'lab','docs','openlineage',url,'team.lab')
        j=self.enqueue('dispatch','openlineage','reporting');srv.unclear=True
        self.assertEqual(w.run_job(self.path,j['id'])['status'],'uncertain')
        self.assertEqual(w.run_job(self.path,j['id'])['status'],'uncertain');self.assertEqual(len(srv.posts),1)
        self.assertEqual(w.reconcile(self.path,j['id'],'accepted','operator verified receiver START receipt 5')['status'],'queued')
        srv.unclear=False
        self.assertEqual(w.run_job(self.path,j['id'])['status'],'done')
        self.assertEqual([x[1]['eventType'] for x in srv.posts],['START','COMPLETE'])
        j=self.enqueue('old','openlineage','reporting')
        self.reg.execute(self.b,'withdraw',dict(rule='R',version=1,reason='policy revised'))
        self.assertEqual(w.run_job(self.path,j['id'])['status'],'blocked');self.assertEqual(len(srv.posts),2)
    def test_cross_day_retry_rechecks_actor_and_scope_before_sending(self):
        self.seed();w=self.module();srv,url=self.remote();w.bind(self.path,'lab','docs','openlineage',url,'team.lab')
        first=self.enqueue('delayed','openlineage','reporting')
        start=int(time.time())
        with patch('org_workflow_worker.connect',side_effect=ConnectionRefusedError('unavailable')):
            self.assertEqual(w.run_job(self.path,first['id'],now=start)['status'],'retry')
        self.assertEqual(w.run_job(self.path,first['id'],now=start+90000)['status'],'done')
        self.assertEqual(len(srv.posts),2)
        overdue=self.enqueue('expired','openlineage','reporting')
        self.assertEqual(w.run_job(self.path,overdue['id'],now=start+31*86400)['status'],'blocked')
        other=self.enqueue('revoked','openlineage','reporting');self.reg.revoke('lab','A');self.reg.enroll('lab','A',rotate=True)
        self.assertEqual(w.run_job(self.path,other['id'])['status'],'blocked');self.assertEqual(len(srv.posts),2)

    def test_project_revocation_retry_limit_and_expired_delivery_lease(self):
        self.seed();w=self.module();srv,url=self.remote();w.bind(self.path,'lab','docs','paperclip',url,COMPANY)
        t=int(time.time());first=self.enqueue('limit','paperclip',ISSUE)
        with patch('org_workflow_worker.connect',side_effect=ConnectionRefusedError()):
            for _ in range(7):
                result=w.run_job(self.path,first['id'],now=t);self.assertEqual(result['status'],'retry')
                t=result['next_at']
            self.assertEqual(w.run_job(self.path,first['id'],now=t)['status'],'blocked')
        crash=self.enqueue('crash','paperclip',ISSUE);wire=w.request
        def die(cfg,method,route,body=None):
            result=wire(cfg,method,route,body)
            if method=='POST':raise SystemExit('worker stopped after receiver accepted')
            return result
        with patch('org_workflow_worker.request',side_effect=die):
            with self.assertRaises(SystemExit):w.run_job(self.path,crash['id'],now=t)
        self.assertEqual(w.run_job(self.path,crash['id'],now=t+5)['status'],'sending')
        self.assertEqual(w.run_job(self.path,crash['id'],now=t+31)['status'],'uncertain');self.assertEqual(len(srv.posts),1)
        late=self.enqueue('project-revoked','paperclip',ISSUE)
        self.reg.access_admin('project',team='lab',scope='docs')
        self.assertEqual(w.run_job(self.path,late['id'])['status'],'blocked');self.assertEqual(len(srv.posts),1)

    def test_standard_openlineage_sender_posts_unwrapped_event_and_isolated_scope(self):
        self.seed();w=self.module();_,url=self.remote();w.bind(self.path,'lab','docs','openlineage',url,'team.lab')
        factory=getattr(w,'make_receiver',None)
        self.assertTrue(callable(factory),'An OpenLineage transport cannot send its native RunEvent to this service')
        receiver=factory(self.path,'lab','docs',0);thread=threading.Thread(target=receiver.serve_forever,daemon=True);thread.start()
        self.addCleanup(thread.join);self.addCleanup(receiver.server_close);self.addCleanup(receiver.shutdown)
        event={'eventType':'COMPLETE','eventTime':'2026-12-01T01:02:03Z','run':{'runId':ISSUE},
               'job':{'namespace':'team.lab','name':'export'},'inputs':[],'outputs':[],
               'schemaURL':'https://openlineage.io/spec/1-0-5/OpenLineage.json#/definitions/RunEvent',
               'producer':'https://example.org/agent'}
        def send(record,token):
            conn=http.client.HTTPConnection(*receiver.server_address,timeout=3)
            try:
                conn.request('POST','/api/v1/lineage',json.dumps(record),{'Content-Type':'application/json','Authorization':'Bearer '+token})
                r=conn.getresponse();r.read();return r.status
            finally:conn.close()
        self.assertEqual(send(event,self.a),201);self.assertEqual(send(event,self.a),200)
        other=self.reg.enroll('other','A')['token'];self.assertEqual(send(event,other),403)
        changed={**event,'outputs':[{'namespace':'unrelated','name':'hidden'}]}
        self.assertEqual(send(changed,self.a),403)
        self.assertEqual([(r['via'],r['record']['job']['name']) for r in self.act('view')['external_records']],
                         [('authenticated_push','export')])

    def test_an_existing_secret_slot_cannot_be_sent_to_a_second_endpoint(self):
        self.seed();w=self.module();_,one=self.remote();_,two=self.remote()
        w.bind(self.path,'lab','docs','paperclip',one,COMPANY)
        other=self.reg.enroll('finance','reviewer','reviewer')['token']
        with self.assertRaises(RegistryError) as denied:w.bind(self.path,'finance','audit','paperclip',two,COMPANY)
        self.assertEqual(denied.exception.status,409)
        w.bind(self.path,'finance','audit','paperclip',two,COMPANY,token_env='BRIDGE_FINANCE_PAPERCLIP_TOKEN')
        with patch.dict('os.environ',{'BRIDGE_FINANCE_PAPERCLIP_TOKEN':'finance-only'}):
            with self.assertRaises(w.Transport) as result:w.pull(self.path,other,'audit',ISSUE)
        self.assertEqual(result.exception.kind,'blocked')  # Receiver only accepts the first binding's token.

    def test_foreground_worker_wakes_for_later_work_and_stops_between_batches(self):
        self.seed();w=self.module();srv,url=self.remote();w.bind(self.path,'lab','docs','paperclip',url,COMPANY)
        run=getattr(w,'work',None)
        self.assertTrue(callable(run),'A foreground worker must dispatch a later job without a second operator command')
        seen=[];halt=threading.Event()
        def report(batch):
            seen.append(batch)
            if not batch['jobs']:self.enqueue('arrived-later','paperclip',ISSUE)
            else:halt.set()
        run(self.path,limit=1,interval=1,stop=halt,report=report)
        self.assertEqual([[r['status'] for r in b['jobs']] for b in seen],[[],['done']])
        self.assertEqual(len(srv.posts),1)

    def test_rebinding_preserves_both_origins_and_only_marks_its_remote_copy_unavailable(self):
        self.seed();w=self.module();_,one=self.remote();second,two=self.remote()
        w.bind(self.path,'lab','docs','paperclip',one,COMPANY)
        self.assertTrue(w.pull(self.path,self.a,'docs',ISSUE)['new'])
        with patch.dict('os.environ',{'BRIDGE_REPLACEMENT_TOKEN':'fixture'}):
            w.bind(self.path,'lab','docs','paperclip',two,COMPANY,token_env='BRIDGE_REPLACEMENT_TOKEN')
            self.assertTrue(w.pull(self.path,self.a,'docs',ISSUE)['new'],'An unrelated provider endpoint must have its own evidence')
            second.visible=False;w.pull(self.path,self.a,'docs',ISSUE)
        self.assertEqual({r['endpoint']:r['state'] for r in self.act('view')['external_records']},
                         {one:'observed',two:'unavailable'})
