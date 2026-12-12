"""Research leases, scope, continuation, paging and failure accounting."""
import json
import sqlite3
import sys
from pathlib import Path
import time
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'app'))
import test_otari_workflow as fixture
from otari_workflow import ResearchWorkflow
from otari_gateway import GatewayError
from model_synthesis import reserve_call, settle_call, gateway_call_history


class WorkflowCases(TestCase):
    setUp=fixture.ResearchContract.setUp
    tearDown=fixture.ResearchContract.tearDown
    workflow=fixture.ResearchContract.workflow

    def test_r01_old_worker_cannot_republish(self):
        flow=self.workflow()
        task=flow.create('refund policy')
        successor=self.workflow()
        def late(worker_task):
            with self.memory.db:
                self.memory.db.execute('UPDATE otari_tasks SET lease_until=0 WHERE id=?',(task['id'],))
            result=successor.run(task['id'])
            self.assertEqual(result['status'],'completed')
            raise GatewayError('transport_error','late',dispatched=True)
        with mock.patch.object(flow,'_execute',late):
            flow.run(task['id'])
        self.assertEqual(flow.get(task['id'])['status'],'completed')
        self.assertEqual(len(self.calls),1)

    def test_r02_retry_interrupted_materialization(self):
        flow=self.workflow()
        url='https://docs.example.org/refunds'
        import otari_workflow
        write=otari_workflow.atomic_text
        def interrupt(path,body):
            write(path,body)
            raise OSError('lost after publication')
        with mock.patch.object(otari_workflow,'atomic_text',interrupt), self.assertRaises(OSError):
            flow._source(url,['docs.example.org'])
        self.web_text='A different document'
        result=self.workflow()._source(url,['docs.example.org'])
        self.assertEqual(result['revision'],2)
        versions=self.memory.db.execute('select body from otari_sources order by revision').fetchall()
        self.assertEqual([json.loads(r[0])['excerpt'] for r in versions],
                         ['The official refund limit is 30 days.', self.web_text])

    def test_r03_remote_never_reads_or_persists_local_fact(self):
        flow=self.workflow()
        with mock.patch.object(self.memory,'reflect',wraps=self.memory.reflect) as recall:
            task=flow.run(flow.create('refund policy',source_policy='remote_only',mcp=True)['id'])
            self.assertEqual(recall.call_count,0)
        self.assertEqual(task['sources'],[])
        self.assertEqual(task['status'],'paused')
        self.assertEqual(task['resume_reason'],'configuration')
        with self.assertRaises(ValueError):
            flow.create('refund policy',source_policy='remote_only')

    def test_r03_reusing_incomplete_evidence_preserves_its_limits(self):
        flow=self.workflow()
        flow.source_loader=lambda url: dict(url=url,text='partial',truncated=True,source_chars=70000)
        prior=flow.run(flow.create('refund policy',web=True)['id'])
        self.assertEqual(prior['answer']['status'],'insufficient_evidence')
        reused=flow.run(flow.create('refund policy',evidence_task_id=prior['id'])['id'])
        self.assertEqual(reused['answer']['status'],'insufficient_evidence')
        self.assertEqual(len(self.calls),1)

    def test_r04_explicit_rebind_without_replaying_sent_requests(self):
        flow=self.workflow()
        task=flow.run(flow.create('refund policy',source_policy='remote_only',mcp=True)['id'])
        self.config['research']['mcp_server_ids']=['allowed']
        self.assertFalse(task['can_resume'])
        flow.rebind(task['id'])
        result=flow.run(task['id'])
        self.assertEqual(result['status'],'completed')
        self.assertEqual(self.calls[0][1]['mcp_server_ids'],['allowed'])
        with self.assertRaises(ValueError):
            flow.rebind(task['id'])

    def test_r05_end_or_expiry_disables_all_resume_routes(self):
        flow=self.workflow()
        result=flow.run(flow.create('refund policy')['id'])
        self.assertFalse(any(r['can_resume'] for r in [flow.list()[0],result,flow.get(result['id'])]))
        self.fail_once='reflect'
        item=flow.run(flow.create('refund policy')['id'])
        with mock.patch('otari_workflow.time.time',return_value=time.time()+86400):
            self.assertFalse(flow.get(item['id'])['can_resume'])
            self.assertFalse(flow.list()[0]['can_resume'])

    def test_r06_pages_do_not_return_full_details_or_shift(self):
        flow=self.workflow()
        ids=[flow.create(str(n))['id'] for n in range(38)]
        self.assertNotIn('gateway',flow.list()[0])
        first=flow.page()
        flow.create('later')
        second=flow.page(cursor=first['next_cursor'])
        self.assertEqual(first['total'],38)
        self.assertEqual([r['id'] for r in first['items']+second['items']],ids[::-1])
        self.assertEqual(flow.page(status='pending')['total'],39)
        self.assertEqual(flow.page(status='completed')['items'],[])

    def test_r07_compact_progress_version_changes_only_on_transition(self):
        flow=self.workflow()
        task=flow.create('refund policy')
        self.assertNotIn('steps',flow.list()[0])
        before=flow.progress(task['id'])
        self.assertEqual(flow.progress(task['id']),before)
        flow.run(task['id'])
        after=flow.progress(task['id'])
        self.assertNotEqual(before['version'],after['version'])
        self.assertFalse(after['can_resume'])
        self.assertNotIn('sources',after)

    def test_r08_and_r10_paid_failure_reconciles_with_step(self):
        flow=self.workflow()
        usage={'input_tokens':100,'output_tokens':9,'otari':{'cost_usd':'0.002'}}
        err=GatewayError('output_limit','limit',dispatched=True,usage=usage,metadata=usage['otari'])
        flow.gateway_factory=lambda config: mock.Mock(complete=mock.Mock(side_effect=err))
        result=flow.run(flow.create('refund policy')['id'])
        self.assertEqual(self.memory.db.execute('SELECT tokens FROM calls').fetchone()[0],109)
        self.assertEqual(result['billing_attempts'][0]['state'],'failed')
        self.assertEqual(result['billing_attempts'][0]['usage']['otari']['cost_usd'],'0.002')
        self.assertEqual(result['billing_attempts'][0]['call_id'],result['steps'][0]['call_id'])

    def test_r05_legacy_mixed_material_not_replayed(self):
        flow=self.workflow()
        item=flow.create('refund policy',source_policy='remote_only',mcp=True)
        item.update(status='paused',answer_context={'observations':[{'source':'private'}]})
        with self.memory.db:
            self.memory.db.execute('UPDATE otari_tasks SET body=? WHERE id=?',(json.dumps(item),item['id']))
        for result in [flow.get(item['id']),flow.progress(item['id']),flow.list()[0]]:
            self.assertFalse(result['can_resume'])
            self.assertEqual(result['resume_reason'],'reconciliation_required')
        self.assertEqual(flow.page(status='continue')['total'],0)

    def test_r06_only_actionable_tasks_in_continue(self):
        flow=self.workflow()
        task=flow.create('refund policy')
        self.fail_once='reflect'
        flow.run(task['id'])
        with mock.patch('otari_workflow.time.time',return_value=time.time()+86400):
            self.assertEqual(flow.page(status='continue')['total'],0)

    def test_r10_unknown_review_does_not_inflate_task(self):
        flow=self.workflow()
        task=flow.run(flow.create('refund policy')['id'])
        db=self.memory.db
        call=reserve_call(db,self.config,operation_id='bridge-retired-review')
        settle_call(db,call,{'input_tokens':1,'output_tokens':2,'otari':{'cost_usd':'0.002','operation_id':'bridge-retired-review'}})
        separate=reserve_call(db,self.config,operation_id='org_other')
        settle_call(db,separate,{'input_tokens':8,'output_tokens':2,'otari':{'cost_usd':'1','operation_id':'org_other'}})
        page=flow.page()
        self.assertEqual(page.get('unassigned_billing'),dict(calls=1,known_cost_usd='0.002',unpriced=0))
        self.assertEqual(len(flow.get(task['id'])['billing_attempts']),1)

    def test_r09_refusal_and_retry_keep_independent_attempts(self):
        self.config['max_calls_per_hour']=1
        db=self.memory.db
        a=reserve_call(db,self.config,operation_id='once')
        settle_call(db,a,error=GatewayError('configuration','missing credential',dispatched=False))
        b=reserve_call(db,self.config,operation_id='twice')
        settle_call(db,b,error=GatewayError('rate_limited','limit',status=429,dispatched=True,
                    metadata={'operation_id':'twice'}))
        c=reserve_call(db,self.config,operation_id='twice')
        settle_call(db,c,{'input_tokens':2,'output_tokens':1,'otari':{'operation_id':'twice','cost_usd':'0.1'}})
        self.assertNotEqual(b,c)
        self.assertEqual([r['state'] for r in gateway_call_history(db)],['succeeded','failed'])
        self.assertEqual(reserve_call(db,self.config,operation_id='twice'),c)
