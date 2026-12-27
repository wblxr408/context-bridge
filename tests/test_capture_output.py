"""Frozen B08 extraction fixture: attributable source quotes, held omissions and cost."""
import json
import unittest
from unittest.mock import patch

import test_listener_batches as fixture

listener = fixture.listener
capture_batches = fixture.capture_batches


class CaptureOutput(unittest.TestCase):
    setUp = fixture.ListenerBatches.setUp
    turn = fixture.ListenerBatches.turn
    enqueue = fixture.ListenerBatches.enqueue
    restart = fixture.ListenerBatches.restart

    def events(self, count):
        expected = {}
        for n in range(count):
            identity, quote = self.enqueue(f'policy-{n}',cwd=f'D:/workspace-{n}',phrase=f'项目专用审核规则 {n}')
            expected[identity] = (f'D:/workspace-{n}',quote)
        self.now += 31
        return expected

    def test_five_distinct_scoped_preferences_survive_a_single_returned_batch(self):
        expected = self.events(5)
        def classify(config, home, request, existing, **kwargs):
            return fixture.result_for(request), {'input_tokens':113,'output_tokens':526}
        with patch.object(listener, 'judge', side_effect=classify) as provider:
            with patch.object(listener, 'validate_notes', side_effect=RuntimeError('publication interrupted')):
                self.service.process_one()
            self.restart()
            self.now += 400
            for _ in range(7):
                self.service.process_one()
        self.assertEqual(provider.call_count,1)
        for workspace, quote in expected.values():
            results=self.service.memory.recall('退款',scope=workspace,mode='text')['results']
            self.assertTrue(any(quote in r['excerpt'] for r in results),(workspace,results))
            self.assertFalse(any(wrong in r['excerpt'] for other,wrong in expected.values() if other!=workspace for r in results))
        report=fixture.budget_report(self.service.store.db,self.config)
        self.assertEqual((report['charged_calls'],report['actual_tokens']),(1,639))

    def test_missing_and_budget_deferred_members_keep_sources_and_ready_siblings(self):
        expected=self.events(4)
        retained,deferred,missing,false_negative=expected
        one_off=self.turn('one-off','本次演示约定默认使用临时退款配置，演示结束后恢复原有配置。',
                          '该选择仅在演示过程中有效。',turn='one-off')
        self.service.store.ingest(one_off,'codex')
        empty=self.service.store.db.execute('SELECT id FROM jobs ORDER BY rowid DESC LIMIT 1').fetchone()[0]
        self.now+=31
        def classify(config,home,request,existing,**kwargs):
            result=fixture.result_for(request)
            events={row['id']:row for row in result['events']}
            events[deferred].update(notes=[],reason='deferred_output_budget')
            self.assertNotIn(empty, events, 'An explicitly temporary demo should not consume a judgment slot')
            events[false_negative].update(notes=[],reason='no_durable_evidence')
            return {'events':[events[x] for x in (deferred,retained,false_negative)]},{'input_tokens':50,'output_tokens':55}
        with patch.object(listener,'judge',side_effect=classify) as provider:
            for _ in range(6): self.service.process_one()
        self.assertEqual(provider.call_count,1)
        rows={r['id']:r for r in self.service.store.db.execute('SELECT id,state,payload,result FROM jobs')}
        self.assertIn(rows[retained]['state'],('awaiting_index','saved'))
        for identity,status in ((deferred,'deferred_output_budget'),(missing,'missing_event'),
                                (false_negative,'uncovered_declaration')):
            self.assertEqual(rows[identity]['state'],'needs_review')
            self.assertEqual(json.loads(rows[identity]['result'])['capture_outcome']['disposition'],status)
            self.assertIn(expected[identity][1],json.loads(rows[identity]['payload'])['user'])
        self.assertEqual(rows[empty]['state'],'filtered')
        status=capture_batches.status(self.service.store)['batches'][0]
        self.assertEqual(status['outcomes'][missing]['disposition'],'missing_event')
        self.assertEqual(status['outcomes'][deferred]['disposition'],'deferred_output_budget')
        self.assertEqual(status['outcomes'][retained]['notes'],1)

    def test_small_provider_output_limit_leaves_other_sources_queued(self):
        expected=self.events(4)
        self.config.update(model_backend='otari',otari={'max_output_tokens':512})
        def classify(config,home,request,existing,**kwargs):
            return fixture.result_for(request),{'input_tokens':65,'output_tokens':180}
        with patch.object(listener,'judge',side_effect=classify):
            self.service.process_one()
        states={r['id']:r['state'] for r in self.service.store.db.execute('SELECT id,state FROM jobs')}
        self.assertEqual(set(states),set(expected))
        self.assertEqual(list(states.values()).count('ready_to_save'),1)
        self.assertEqual(list(states.values()).count('queued'),3)

    def test_partial_member_keeps_valid_quote_for_review_with_uncovered_requirement(self):
        first='以后本项目退款重试必须使用稳定幂等键，并核验原始请求。'
        second='以后本项目退款超过指定金额时还须记录审批人和原因。'
        path=self.turn('two-rules',first+'\n\n'+second,'已记录两个独立的约定。',turn='two-rules')
        self.service.store.ingest(path,'codex')
        self.now+=31
        def classify(config,home,request,existing,**kwargs):
            result=fixture.result_for(request)
            note=result['events'][0]['notes'][0]
            note.update(value=first,lesson=first,durability_quote=first,evidence=[{'source':'user','quote':first}])
            return result,{'input_tokens':30,'output_tokens':40}
        with patch.object(listener,'judge',side_effect=classify) as provider:
            self.service.process_one()
            self.service.process_one()
        row=self.service.store.db.execute('SELECT state,payload,result FROM jobs').fetchone()
        self.assertEqual(row['state'],'needs_review')
        envelope=json.loads(row['result'])
        self.assertEqual(envelope['judgment']['notes'][0]['value'],first)
        self.assertEqual(envelope['capture_outcome'],{'complete':False,'disposition':'uncovered_declaration','notes':1})
        self.assertIn(second,json.loads(row['payload'])['user'])
        self.assertEqual(provider.call_count,1)
