"""Offline consumer contracts for the organization runtime audit O01–O15."""
import contextlib
import email.message
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from org_rules import OrgRegistry, RegistryError
import org_fused_recall as fused
import org_memory_freshness as fresh
import org_memory_runtime as runtime
import org_task_bridge as bridge
import org_web
import org_workflow_worker as worker


class OrgAudit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'team.sqlite'
        self.reg = OrgRegistry(self.path)
        self.a = self.reg.enroll('team', 'Alice')['token']
        self.b = self.reg.enroll('team', 'Bob', 'reviewer')['token']
        self.enterContext(patch.dict(os.environ, ENGINEERING_MEMORY_HOME=str(self.root)))
        os.environ.pop('BRIDGE_MEMORY_EMBEDDING_MODEL', None)
        self.enterContext(patch.object(fused, 'numeric', return_value=({}, 'offline')))
        host = SimpleNamespace(require_outcome=lambda item: None,
            anchored_item=lambda rows, n, quote, item: dict(item, quote=quote, authority='derived_candidate'))
        self.enterContext(patch.object(runtime, 'host_module', return_value=host))
        self.note = self.root / 'source.md'

    def act(self, action, **kwargs):
        return self.reg.execute(self.a, action, {'scope': 'desk', **kwargs})

    def mem(self, op, **kwargs):
        return self.act('knowledge_memory', op=op, **kwargs)

    def lease(self, caps, calls):
        agent = self.reg.assign_agent('team', 'bot', 'Alice', 'desk')['token']
        self.act('lease-issue', actor='bot', task='run', capabilities=caps,
                 ttl=300, calls=calls, tokens=20000, version='v1')
        return self.reg.execute(agent, 'lease-claim', {'scope':'desk','task':'run'})['token']

    def test_o01(self):
        self.reg.enroll('team', 'John')
        req = Mock(path='/api')
        req.cookie_value.return_value = ''
        req.server = SimpleNamespace(direct=True, registry=self.reg)
        actors = self.reg.list_local_actors()
        idx = next(i for i, actor in enumerate(actors) if actor['member'] == 'John')
        def post(action, data):
            body = json.dumps(dict(action=action, data=data)).encode()
            req.rfile = io.BytesIO(body)
            req.headers = email.message.Message()
            for k,v in [('Content-Type','application/json'),('Content-Length',str(len(body))),
                        ('Host','localhost'),('Origin','http://localhost')]:
                req.headers[k] = v
            req.headers['X-Bridge-Actor'] = actors[idx]['selection']
            org_web.Workbench.do_POST(req)
            return req.reply.call_args.args
        self.assertEqual(post('view', {})[1]['member'], 'John')
        self.reg.enroll('team', 'Evelyn')
        status, value = post('view', {})
        self.assertTrue(status == 409 or value['member'] == 'John')
        self.reg.revoke('team', 'John')
        self.assertIn(post('result', dict(scope='desk', task='run', result='r'))[0], (401,409))
        self.assertEqual(self.reg.execute(self.a, 'view', {})['results'], [])

    def corpus(self, miss=False):
        self.note.write_text('original', encoding='utf-8')
        with self.reg.transaction() as db:
            fresh.register_original(db, 'team','desk','note',self.root,'source.md')
        for i, title in enumerate(('apple','orange','banana','omega'), 1):
            step = f'step-{i:04d}'
            self.mem('record', step=step, task=title, outcome='success', turns=[{'content':title}],
                     result=title, note_sources=['note'] if i == 1 else [])
            self.mem('compile', step=step, compilation={'analysis':[{'claim':title,'turn':1}], 'insights':[]})
            self.mem('feedback', query='absent'+str(i) if miss and i>2 else title,
                     relevant=[step], event=str(i))

    def review(self, phase, gen=1, direct=False):
        try:
            return self.reg.execute('' if direct else self.b, 'generation-review',
                dict(scope='desk',kind='generation',generation=gen,transition=phase),
                direct_identity=('team','Bob') if direct else None)
        except RegistryError as exc:
            self.fail((phase, exc.status))

    def test_o02(self):
        self.corpus()
        self.mem('evolve', generation=0)
        self.review('validate')
        self.mem('feedback',query='omega',event='after',relevant=['step-0004'])
        self.review('shadow')
        self.review('activate')
        self.note.write_text('new source material', encoding='utf-8')
        fresh.maintain(self.reg)
        self.assertEqual(self.act('generation-status')['generations'][0]['state'], 'needs_reeval')
        self.assertEqual(self.mem('recall',query='omega')['recommended'][0]['step'], 'step-0004')
        gen = self.mem('evolve', generation=0)['generation']
        self.assertGreater(gen, 1)
        self.review('validate',gen)
        self.mem('feedback',query='banana',event='new',relevant=['step-0003'])
        self.review('shadow',gen)
        self.assertEqual(self.review('activate',gen)['active'],gen)
        self.assertEqual(self.review('rollback',gen)['active'],0)

    def test_o03(self):
        self.corpus(miss=True)
        self.mem('evolve',generation=0)
        self.review('validate')
        evidence = json.loads(self.act('generation-status')['generations'][0]['validation'])
        self.assertEqual((evidence['parent'],evidence['candidate']), (0,0))
        self.assertEqual(evidence['events'],['3','4'])
        self.assertEqual(evidence['provider']['candidate'],1)
        self.mem('feedback',query='omega',event='after',relevant=['step-0004'])
        self.review('shadow')
        shadow = json.loads(self.act('generation-status')['generations'][0]['shadow'])
        self.assertEqual(shadow['events'], ['after'])
        self.assertEqual(shadow['metric'], 'NDCG@3')

    def task_cases(self):
        sqlite3.connect(self.root/'state.sqlite').close()
        case = dict(workspace='W',identity=['job',1],event='final',task='lesson',outcome='success',
                    turns=[{'event':'tool1','content':'before'}],result='before',insights=[])
        host=SimpleNamespace(closed_cases=lambda bank: [case], require_outcome=lambda item:None)
        self.enterContext(patch.object(bridge,'host_module',return_value=host))
        return case

    def sync(self,mapping):
        with self.reg.transaction() as db:
            return bridge.sync(db,'team',{'task_workspaces': mapping})

    def test_o04(self):
        case = self.task_cases()
        self.assertEqual(self.sync({'W':'desk'}),1)
        self.sync({})
        with self.reg.transaction(False) as db:
            self.assertEqual(runtime.Corpus(db,'team','desk').rows(),[])
        self.sync({'W':'desk'})
        case['result']='revised'
        self.sync({'W':'desk'})
        with self.reg.transaction(False) as db:
            self.assertEqual([row['result'] for row in runtime.Corpus(db,'team','desk').rows()],['revised'])

    def test_o05(self):
        self.task_cases()
        with patch.dict(os.environ,BRIDGE_ORG_MEMORY_BYTES='100'):
            self.assertEqual(self.sync({'W':'desk'}),0)
        self.assertEqual(self.mem('read',layer='index')['runs'],[])
        self.assertEqual(self.sync({'W':'desk'}),1)
        self.assertEqual(self.sync({'W':'desk'}),0)

    def test_o06(self):
        self.corpus()
        self.mem('evolve',generation=0)
        self.review('validate',direct=True)
        self.mem('feedback',query='omega',event='after',relevant=['step-0004'])
        self.review('shadow',direct=True)
        self.assertEqual(self.review('activate',direct=True)['active'],1)

    def test_o07(self):
        lease = self.lease(['record','board-read'],2)
        os.environ.update(BRIDGE_MEMORY_MODEL_URL='https://offline.invalid', BRIDGE_MEMORY_EMBEDDING_MODEL='example')
        (self.root/'config.json').write_text('{}')
        sqlite3.connect(self.root/'state.sqlite').close()
        class Ledger:
            class BudgetExceeded(Exception): pass
            @staticmethod
            def reserve_call(*args,**kwargs): raise Ledger.BudgetExceeded()
        with patch.object(runtime.org_memory_budget,'load_ledger',return_value=Ledger), \
                patch.object(runtime.org_memory_budget.request,'urlopen',side_effect=AssertionError):
            with self.assertRaises(RegistryError) as err:
                self.reg.execute(lease,'knowledge_memory',dict(scope='desk',op='record',step='step-0001',
                    task='run',turns=[{'role':'user','content':'example'}],outcome='success',result='done'))
            self.assertEqual(err.exception.status,429)
        with self.reg.transaction(False) as db:
            self.assertEqual(db.execute('SELECT calls FROM org_leases').fetchone()[0],1)
        self.assertEqual(self.reg.execute(lease,'board-read',dict(scope='desk',task='run'))['entries'],[])

    def test_o08(self):
        class Clock:
            elapsed = 0
            def monotonic(self): return self.elapsed
            def sleep(self, sec): self.elapsed += sec
        clock=Clock()
        lease=self.lease(['events'],2)
        req=Mock(path='/events?scope=desk',wfile=io.BytesIO())
        req.headers=email.message.Message()
        req.headers['Authorization']='Bearer '+lease
        req.server=SimpleNamespace(registry=self.reg,stream_slots=threading.BoundedSemaphore(16))
        with patch.object(org_web,'time',clock):
            org_web.Workbench.event_stream(req)
        self.assertGreaterEqual(clock.elapsed,60)
        self.assertEqual(self.reg.execute(lease,'events-page',dict(scope='desk',after=0))['events'],[])
        with self.assertRaises(RegistryError):
            self.reg.execute(lease,'events-page',dict(scope='desk',after=0))

    def test_o09(self):
        self.corpus()
        connect = sqlite3.connect
        def immediate(*args,**kwargs):
            kwargs['timeout']=0
            return connect(*args,**kwargs)
        with contextlib.closing(connect(self.path)) as writer, patch.object(sqlite3,'connect',immediate):
            writer.execute('BEGIN IMMEDIATE')
            try:
                step = self.mem('read',layer='raw',step='step-0004',start=1,end=1)
            except sqlite3.Error as e:
                self.fail(e.sqlite_errorname)
            self.assertEqual(step['turns'],[{'content':'omega'}])

    def test_o10(self):
        self.corpus()
        with patch.object(fused,'passage',wraps=fused.passage) as render:
            run = self.mem('evolve',generation=0)
        self.assertEqual(run['fusion']['baseline'],1)
        self.assertLessEqual(render.call_count,4)

    def propose(self,base,answer='allow'):
        source='manual'+str(base)
        self.act('knowledge_sources',source_id=source,text='Always request signed form.',fact_at='2026-01-02T00:00:00Z')
        self.act('knowledge_propose',rule='R',base=base,text='Always request signed form',source=source,
            evidence=[dict(id='e',source=source,quote='signed form',stance='support')],
            cases=[dict(id='release',category='in_scope',facts={'operation':'release'},expect='allow',evidence='e'),
                   dict(id='other',category='out_of_scope',facts={'operation':'other'},expect='out_of_scope',evidence='e')],
            policy={'clauses':[{'when':{'operation':'release'},'outcome':answer}],'default':'out_of_scope'})

    def publish(self,n,**kwargs):
        return self.reg.execute(self.b,'publish',dict(rule='R',version=n,**kwargs))

    def job(self):
        self.propose(0)
        self.publish(1)
        self.act('use',rule='R',version=1,task='release',result='report@1')
        worker.bind(self.path,'team','desk','openlineage','https://offline.invalid','team.lab',token_env='')
        return self.act('workflow-enqueue',key='job',adapter='openlineage',rule='R',
                        version=1,task='release',result='report@1',external_id='reporting')['id']

    def test_o11(self):
        company='3bea6897-cd0a-4143-a0b0-89d81c09d535'
        worker.bind(self.path,'team','desk','paperclip','https://offline.invalid',company)
        def add(i):
            record=dict(id='e6ead0eb-e5e6-46df-b413-15a483bd1c76',companyId=company,title='report',status='in_progress',
                        updatedAt=f'2026-12-01T00:00:{i:02d}Z',description='x'*30000)
            return self.act('workflow-import',adapter='paperclip',record=record)['id']
        old,new=add(1),add(2)
        try:
            page=self.reg.execute(self.a,'view',{'external_limit':1})
        except RegistryError as exc:
            self.fail(exc.status)
        self.assertLess(len(json.dumps(page)),10000)
        self.assertEqual([r['id'] for r in page['external_records']],[new])
        add(3)
        page=self.reg.execute(self.a,'view',{'external_limit':1,'external_before':page['next_external']})
        self.assertEqual([r['id'] for r in page['external_records']],[old])
        detail=self.reg.execute(self.a,'workflow-detail',{'id':old})
        self.assertEqual(len(detail['record']['description']),30000)

    def test_o12(self):
        job=self.job()
        phases=[]
        def send(cfg,method,route,wire):
            with contextlib.closing(sqlite3.connect(self.path,timeout=0)) as peer:
                try: peer.execute('BEGIN IMMEDIATE')
                except sqlite3.OperationalError as e: self.fail(e.sqlite_errorname)
                peer.rollback()
            phases.append(wire['eventType'])
            if len(phases)==1:
                self.reg.revoke('team','Alice')
            return 201,{}
        with patch.object(worker,'request',side_effect=send):
            outcome=worker.run_job(self.path,job)
        self.assertEqual(phases,['START'])
        self.assertEqual(outcome['status'],'blocked')

    def test_o13(self):
        server=Mock(next_maintenance=0, next_collection=float('inf'))
        server.maintain_leases=org_web.MemoryWorkbenchServer.maintain_leases.__get__(server)
        error=sqlite3.OperationalError('busy')
        error.sqlite_errorcode=sqlite3.SQLITE_BUSY
        server.registry.transaction.side_effect=[error,self.reg.transaction()]
        try:
            org_web.MemoryWorkbenchServer.service_actions(server)
        except sqlite3.OperationalError as exc: self.fail(exc.sqlite_errorcode)
        self.assertLessEqual(server.next_maintenance,time.monotonic()+5)
        server.next_maintenance=0
        org_web.MemoryWorkbenchServer.service_actions(server)
        self.assertGreater(server.next_maintenance,time.monotonic()+10)

    def test_o14(self):
        job=self.job()
        phases=[]
        def send(cfg,method,route,wire):
            phases.append((wire['eventType'],wire['run']['runId']))
            if len(phases) in (7,9): return 201,{}
            raise worker.Transport('retry','connection failure')
        clock = int(time.time())
        with patch.object(worker,'request',side_effect=send):
            for _ in range(7):
                result=worker.run_job(self.path,job,now=clock)
                clock=result['next_at']
            self.assertEqual(result['status'],'retry')
            self.assertEqual(worker.run_job(self.path,job,now=clock)['status'],'done')
        self.assertEqual([t for t,_ in phases],['START']*7+['COMPLETE']*2)
        self.assertEqual(len({rid for _,rid in phases}),1)

    def test_o14_complete_recovery(self):
        job=self.job()
        phases=[]
        def send(cfg,method,route,wire):
            phases.append(wire['eventType'])
            if len(phases) in (1,10): return 201,{}
            raise worker.Transport('retry','connection failure')
        now=int(time.time())
        with patch.object(worker,'request',side_effect=send):
            while True:
                result=worker.run_job(self.path,job,now=now)
                if result['status']!='retry': break
                now=result['next_at']
            self.assertEqual((result['status'],len(phases)),('blocked',9))
            worker.reconcile(self.path,job,'verified_absent','receiver confirms missing completion')
            self.assertEqual(worker.run_job(self.path,job,now=now)['status'],'done')
            self.assertEqual(phases.count('START'),1)

    def test_o15(self):
        self.propose(0)
        self.publish(1)
        self.propose(1,'deny')
        with self.assertRaises(RegistryError) as error:
            self.publish(2)
        self.assertEqual(error.exception.status,409)
        self.publish(2,reason='documented exception')
        events=self.reg.execute(self.b,'view',{})['events']
        decision=next(r for r in events if r['kind']=='publish' and r['version']==2)
        details=json.loads(decision['detail'])
        self.assertEqual(details['reason'],'documented exception')
        self.assertEqual(details['comparison']['new']['false_deny'],1)
        self.assertEqual(details['comparison']['new']['total'],2)
