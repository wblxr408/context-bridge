"""Batching preserves original evidence, one dispatch identity and uncertain cost."""
import copy
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_listener_convergence as fixture
listener = fixture.listener
from model_synthesis import budget_report
from otari_gateway import GatewayError
import capture_batches

REAL_JUDGE = listener.judge


def result_for(payload):
    events = []
    for entry in payload['batch']:
        quote = entry['event']['user']
        events.append({'id': entry['id'], 'reason': 'Explicit scoped continuing declaration', 'notes': [{
            'title': '业务幂等约定', 'kind': 'preference', 'scope': '仅用户声明的当前项目',
            'lesson': quote, 'limitations': '不扩大到其他项目', 'related_path': '',
            'subject': '退款', 'predicate': '重试', 'value': quote,
            'evidence': [{'source': 'user', 'quote': quote}],
            'durability': 'explicit_future_preference', 'durability_quote': quote}]})
    return {'events': events}


class ListenerBatches(unittest.TestCase):
    setUp = fixture.ListenerConvergence.setUp
    turn = fixture.ListenerConvergence.turn

    def enqueue(self, name, *, cwd='D:/refund', phrase='稳定业务幂等键'):
        quote = '以后仅在本项目中重试退款时必须使用' + phrase + '，并且保留原始请求和适用限制。'
        path = self.turn(name, quote, '已记录，引用原始声明，不扩大其适用范围。', cwd=cwd, turn=name)
        self.service.store.ingest(path, 'codex')
        return self.service.store.db.execute('SELECT id FROM jobs ORDER BY rowid DESC LIMIT 1').fetchone()[0], quote

    def restart(self):
        self.service.memory.close();self.service.store.db.close()
        self.service = listener.Service(self.home, self.config)

    def test_legacy_unknown_retry_is_not_dispatched_again_while_new_events_continue(self):
        legacy, _ = self.enqueue('legacy')
        with self.service.store.db:
            self.service.store.db.execute("UPDATE jobs SET state='retry',attempts=1,error=? WHERE id=?",
                ('Memory request deadline exceeded; writes are not automatically retried', legacy))
            self.service.store.db.execute('INSERT INTO calls(started,tokens) VALUES(?,?)', (self.now, 12000))
        self.restart()
        fresh, _ = self.enqueue('fresh', cwd='D:/other');self.now += 31
        calls = []
        def judge(config, home, payload, existing, *args, **kwargs):
            calls.append(copy.deepcopy(payload));return result_for(payload), {'input_tokens': 20, 'output_tokens': 7}
        with patch.object(listener, 'judge', side_effect=judge):
            self.service.process_one();self.service.process_one()
        self.assertEqual([{e['id'] for e in p['batch']} for p in calls], [{fresh}], 'An old unknown dispatch must not be folded into a new paid batch.')
        held = self.service.store.db.execute('SELECT state,attempts FROM jobs WHERE id=?', (legacy,)).fetchone()
        self.assertEqual(held['state'], 'reconciliation_required');self.assertEqual(held['attempts'], 1)
        self.assertEqual(budget_report(self.service.store.db, self.config)['charged_calls'], 2)
        self.assertEqual(capture_batches.status(self.service.store)['legacy'][0]['job_id'], legacy)

    def test_legacy_returned_response_resumes_local_publication_without_reclassification(self):
        identity, quote = self.enqueue('returned-legacy')
        from admission import POLICY
        judgment = result_for({'batch': [{'id': identity, 'event': {'user': quote}}]})['events'][0]
        envelope = {'judgment': judgment, 'existing': [], 'admission_policy': POLICY}
        with self.service.store.db:
            self.service.store.db.execute("UPDATE jobs SET state='retry',attempts=1,result=?,error='Local save interrupted' WHERE id=?",
                                          (json.dumps(envelope, ensure_ascii=False), identity))
            self.service.store.db.execute('INSERT INTO calls(started,tokens) VALUES(?,?)', (self.now, 12000))
        self.restart();self.now += 31
        self.service.process_one()
        self.assertEqual(self.calls, [], 'A retained legacy response must not cause another model call.')
        rows = self.service.memory.recall('退款', scope='D:/refund', mode='text')['results']
        self.assertTrue(rows);self.assertIn(quote, rows[0]['excerpt'])
        self.assertEqual(budget_report(self.service.store.db, self.config)['charged_calls'], 1)

    def test_two_scoped_events_share_a_call_but_keep_their_own_evidence(self):
        first, qa = self.enqueue('a')
        second, qb = self.enqueue('b', cwd='D:/other', phrase='独立对账业务键')
        calls = []
        def judge(config, home, payload, existing, *args, **kwargs):
            calls.append(copy.deepcopy(payload));return result_for(payload), {'input_tokens': 32, 'output_tokens': 11}
        self.now += 31
        with patch.object(listener, 'judge', side_effect=judge):
            for _ in range(3):self.service.process_one()
        self.assertEqual(len(calls), 1)
        self.assertEqual({e['id'] for e in calls[0]['batch']}, {first, second})
        local = self.service.memory.recall('退款', scope='D:/refund', mode='text')['results']
        foreign = self.service.memory.recall('退款', scope='D:/other', mode='text')['results']
        self.assertTrue(local);self.assertTrue(foreign)
        self.assertIn(qa, local[0]['excerpt']);self.assertNotIn(qb, local[0]['excerpt'])
        self.assertIn(qb, foreign[0]['excerpt'])

    def test_post_response_interruption_reuses_the_persisted_result_without_another_model_call(self):
        self.enqueue('a');self.now += 31
        calls = []
        def judge(config, home, payload, existing, *args, **kwargs):
            calls.append(copy.deepcopy(payload));return result_for(payload), {'input_tokens': 32, 'output_tokens': 11}
        with patch.object(listener, 'judge', side_effect=judge):
            with patch.object(listener, 'validate_notes', side_effect=RuntimeError('Temporary admission worker interruption')):
                self.service.process_one()
            self.restart();self.now += 1001
            self.service.process_one()
        self.assertEqual(len(calls), 1, 'An already returned judgment must be resumed from durable result evidence.')
        report = budget_report(self.service.store.db, self.config)
        self.assertEqual(report['actual_tokens'], 43)
        self.assertEqual(report['charged_calls'], 1)

    def test_definite_unsent_retry_keeps_frozen_members_evidence_model_and_operation_id(self):
        self.config.update(model_backend='otari', otari={'models': {'extract': 'original-model'}})
        first, _ = self.enqueue('a');self.now += 31
        calls = []
        def judge(config, home, payload, existing, *args, **kwargs):
            calls.append((copy.deepcopy(config), copy.deepcopy(payload)))
            if len(calls) == 1:
                raise GatewayError('configuration', 'Request was not sent', dispatched=False)
            return result_for(payload), {'input_tokens': 32, 'output_tokens': 11}
        with patch.object(listener, 'judge', side_effect=judge):
            self.service.process_one()
            self.config['otari']['models']['extract'] = 'new-model'
            self.enqueue('b', cwd='D:/other')
            self.restart();self.now += 1001
            for _ in range(6):self.service.process_one()
        attempts = [(c, p) for c, p in calls if first in {e['id'] for e in p['batch']}]
        self.assertEqual(len(attempts), 2)
        self.assertTrue(attempts[0][1].get('_gateway_operation_id'))
        self.assertEqual(attempts[0][1], attempts[1][1], 'A retry must not add a new event or retrieve different evidence.')
        self.assertEqual(attempts[1][0]['otari']['models']['extract'], 'original-model')

    def test_unknown_dispatch_needs_reconciliation_and_keeps_its_charge_without_redispatch(self):
        self.config['model_backend'] = 'otari'
        identity, _ = self.enqueue('a');self.now += 31
        calls = []
        def judge(config, home, payload, existing, *args, **kwargs):
            calls.append(copy.deepcopy(payload))
            raise GatewayError('transport_error', 'Response lost after dispatch', dispatched=True)
        with patch.object(listener, 'judge', side_effect=judge):
            self.service.process_one();self.restart();self.now += 1001
            self.service.process_one();self.now += 1001;self.service.process_one()
        self.assertEqual(len(calls), 1, 'An idempotency header alone does not prove safe hosted replay.')
        row = self.service.store.db.execute('SELECT state FROM jobs WHERE id=?', (identity,)).fetchone()
        self.assertEqual(row['state'], 'reconciliation_required')
        report = budget_report(self.service.store.db, self.config)
        self.assertEqual(report['charged_calls'], 1)
        self.assertGreater(report['uncertain_tokens'], 0)

    def test_cross_event_quote_is_rejected_before_either_source_becomes_current(self):
        first, _ = self.enqueue('a')
        self.enqueue('b', cwd='D:/other', phrase='独立对账业务键');self.now += 31
        def judge(config, home, payload, existing, *args, **kwargs):
            result = result_for(payload)
            result['events'][0]['notes'], result['events'][1]['notes'] = result['events'][1]['notes'], result['events'][0]['notes']
            return result, {'input_tokens': 32, 'output_tokens': 11}
        with patch.object(listener, 'judge', side_effect=judge):self.service.process_one()
        self.assertEqual(self.service.memory.recall('退款', scope='D:/refund', mode='text')['results'], [])
        self.assertEqual(self.service.memory.recall('退款', scope='D:/other', mode='text')['results'], [])
        state = self.service.store.db.execute('SELECT state FROM jobs WHERE id=?', (first,)).fetchone()[0]
        self.assertEqual(state, 'needs_review')

    def test_invalid_shape_stays_for_review_without_local_retry_loop(self):
        identity, _ = self.enqueue('invalid');self.now += 31
        with patch.object(listener, 'judge', return_value=({'events': 'invalid'}, {'input_tokens': 32, 'output_tokens': 11})):
            self.service.process_one()
        self.assertEqual(self.service.store.db.execute('SELECT state FROM jobs WHERE id=?', (identity,)).fetchone()[0], 'needs_review')
        self.assertEqual(budget_report(self.service.store.db, self.config)['actual_tokens'], 43)

    def test_cancelled_member_does_not_resurrect_or_leave_cancellation_pending(self):
        first, _ = self.enqueue('cancelled')
        second, quote = self.enqueue('retained', cwd='D:/other');self.now += 31
        def judge(config, home, payload, existing, **kwargs):
            self.service.store.cancel_jobs([first], '用户撤回该事件的学习')
            return result_for(payload), {'input_tokens': 32, 'output_tokens': 11}
        with patch.object(listener, 'judge', side_effect=judge):
            self.service.process_one();self.service.process_one()
        entries = {e['id']: e for e in self.service.store.queue_status()['jobs']['entries']}
        self.assertEqual(entries[first]['state'], 'cancelled')
        self.assertEqual(entries[first]['stage'], 'cancelled')
        self.assertEqual(entries[first]['cancel_requested'], 0)
        self.assertEqual(self.service.memory.recall('退款', scope='D:/refund', mode='text')['results'], [])
        self.assertIn(quote, self.service.memory.recall('退款', scope='D:/other', mode='text')['results'][0]['excerpt'])

    def test_all_members_cancelled_before_dispatch_do_not_spend_a_call(self):
        identity, _ = self.enqueue('cancel-before');self.now += 31
        freeze = capture_batches.freeze
        def cancelled(service, entries, estimate):
            batch = freeze(service, entries, estimate)
            service.store.cancel_jobs([identity], '用户在发送前撤回')
            return batch
        with patch.object(capture_batches, 'freeze', side_effect=cancelled), patch.object(listener, 'judge') as judge:
            self.service.process_one()
        self.assertEqual(judge.call_count, 0)
        self.assertEqual(budget_report(self.service.store.db, self.config)['charged_calls'], 0)

    def test_process_death_after_dispatch_requires_receipt_without_replay(self):
        identity, _ = self.enqueue('interrupted');self.now += 31
        class ProcessStopped(BaseException):pass
        with patch.object(listener, 'judge', side_effect=ProcessStopped):
            with self.assertRaises(ProcessStopped):self.service.process_one()
        self.restart();self.now += 1001
        with patch.object(listener, 'judge') as judge:self.service.process_one()
        self.assertEqual(judge.call_count, 0)
        self.assertEqual(self.service.store.db.execute('SELECT state FROM jobs WHERE id=?', (identity,)).fetchone()[0], 'reconciliation_required')
        self.assertGreater(budget_report(self.service.store.db, self.config)['uncertain_tokens'], 0)

    def test_receipt_cli_recovers_original_work_and_charge_once_without_model_dispatch(self):
        identity, quote = self.enqueue('receipt');self.now += 31
        calls = []
        def judge(config, home, payload, existing, **kwargs):
            calls.append(copy.deepcopy(payload))
            raise GatewayError('transport_error', 'Response lost', dispatched=True)
        with patch.object(listener, 'judge', side_effect=judge):self.service.process_one()
        def cli(command, *args):
            return subprocess.run([sys.executable, '-X', 'utf8', str(fixture.ROOT / 'app/listener.py'), command,
                                   '--home', str(self.home), *args], capture_output=True, text=True, encoding='utf-8', timeout=30)
        listing = cli('batch-status')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        batch = json.loads(listing.stdout)['batches'][0]
        self.assertEqual(batch['members'], [identity])
        receipt = {'batch_id': batch['id'], 'operation_id': batch['id'], 'result': result_for(calls[0]),
                   'usage': {'input_tokens': 32, 'output_tokens': 11}, 'evidence': '供应商请求回执 receipt-17，经原操作记录核对。'}
        path = self.home / 'receipt.json'
        bad = dict(receipt, operation_id='different-operation')
        path.write_text(json.dumps(bad), encoding='utf-8')
        self.assertNotEqual(cli('batch-reconcile', '--input', str(path)).returncode, 0)
        path.write_text(json.dumps(receipt), encoding='utf-8')
        accepted = cli('batch-reconcile', '--input', str(path))
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout)['state'], 'pending')
        self.restart()
        with patch.object(listener, 'judge') as repeated:
            self.service.process_one()
        self.assertEqual(repeated.call_count, 0)
        recalled = self.service.memory.recall('退款', scope='D:/refund', mode='text')['results']
        self.assertIn(quote, recalled[0]['excerpt'])
        duplicate = cli('batch-reconcile', '--input', str(path))
        self.assertEqual(duplicate.returncode, 0, duplicate.stderr)
        self.assertEqual(json.loads(duplicate.stdout)['state'], 'applied')
        bad = copy.deepcopy(receipt);bad['result']['events'][0]['notes'][0]['value'] = '扩大到所有项目的未经声明的结论。'
        path.write_text(json.dumps(bad), encoding='utf-8')
        self.assertNotEqual(cli('batch-reconcile', '--input', str(path)).returncode, 0)
        report = budget_report(self.service.store.db, self.config)
        self.assertEqual(report['charged_calls'], 1)
        self.assertEqual(report['actual_tokens'], 43)
        self.assertEqual(report['uncertain_tokens'], 0)

    def test_hosted_retry_uses_frozen_contract_through_real_http(self):
        import test_otari_gateway as gateway_fixture
        gateway = gateway_fixture.GatewayContract()
        gateway.setUp();self.addCleanup(gateway.tearDown)
        self.config.update(gateway.config)
        identity, quote = self.enqueue('hosted');self.now += 31
        gateway.status = 429;gateway.raw = {'detail': 'budget limit'}
        with patch.object(listener, 'judge', side_effect=REAL_JUDGE):self.service.process_one()
        original = gateway.requests[0]
        gateway.status = 200;gateway.raw = None
        payload = json.loads(original[2]['messages'][-1]['content'])['event']
        gateway.output = result_for(payload)
        self.config['otari']['models']['extract'] = 'changed-after-unsent'
        self.now += 1001
        with patch.object(listener, 'judge', side_effect=REAL_JUDGE):
            self.service.process_one();self.service.process_one()
        self.assertEqual(len(gateway.requests), 2)
        self.assertEqual(gateway.requests[0][2], gateway.requests[1][2])
        self.assertEqual(gateway.requests[0][1]['Idempotency-Key'], gateway.requests[1][1]['Idempotency-Key'])
        self.assertIn(quote, self.service.memory.recall('退款', scope='D:/refund', mode='text')['results'][0]['excerpt'])
        report = budget_report(self.service.store.db, self.config)
        self.assertEqual(report['charged_calls'], 1)
        self.assertEqual(report['actual_tokens'], 28)

    def test_invalid_hosted_output_retains_actual_usage_and_waits_for_review(self):
        import test_otari_gateway as gateway_fixture
        gateway = gateway_fixture.GatewayContract()
        gateway.setUp();self.addCleanup(gateway.tearDown)
        self.config.update(gateway.config)
        identity, _ = self.enqueue('invalid-hosted');self.now += 31
        gateway.output = {'events': 'invalid'}
        with patch.object(listener, 'judge', side_effect=REAL_JUDGE):
            self.service.process_one();self.now += 1001;self.service.process_one()
        self.assertEqual(len(gateway.requests), 1)
        self.assertEqual(self.service.store.db.execute('SELECT state FROM jobs WHERE id=?', (identity,)).fetchone()[0], 'needs_review')
        report = budget_report(self.service.store.db, self.config)
        self.assertEqual(report['actual_tokens'], 28);self.assertEqual(report['uncertain_tokens'], 0)

    def test_returned_response_resumes_while_new_model_work_is_blocked(self):
        import ingest_delivery
        identity, _ = self.enqueue('publish-only');self.now += 31
        with patch.object(listener, 'judge', side_effect=lambda c, h, p, e, **kw: (result_for(p), {'input_tokens': 32, 'output_tokens': 11})) as judge:
            with patch.object(listener, 'validate_notes', side_effect=RuntimeError('Local admission interrupted')):
                self.service.process_one()
            self.config['max_calls_per_day'] = 1
            ingest_delivery.defer(self.service.store, identity, 'model_budget_exhausted', 301, shared_stage='judge')
            self.now += 302
            # Another incoming event still has no model allowance, while this
            # response needs only local publication and original-source admission.
            other, _ = self.enqueue('still-blocked', cwd='D:/other')
            ingest_delivery.defer(self.service.store, other, 'model_budget_exhausted', 3600, shared_stage='judge')
            self.service.process_one()
        self.assertEqual(judge.call_count, 1)
        self.assertEqual(self.service.store.db.execute('SELECT state FROM jobs WHERE id=?', (identity,)).fetchone()[0], 'ready_to_save')

    def test_codex_default_model_is_resolved_before_frozen_retry(self):
        self.config.pop('model', None)
        user = self.home / 'user';(user / '.codex').mkdir(parents=True)
        settings = user / '.codex/config.toml';settings.write_text('model = "original-default"\n', encoding='utf-8')
        self.enqueue('default-model');self.now += 31
        models = []
        def judge(config, home, payload, existing, **kwargs):
            models.append(config.get('model'))
            if len(models) == 1:raise RuntimeError('NO_INFERENCE: isolated executable unavailable')
            return result_for(payload), {'input_tokens': 32, 'output_tokens': 11}
        with patch.object(capture_batches.Path, 'home', return_value=user), patch.object(listener, 'judge', side_effect=judge):
            self.service.process_one()
            settings.write_text('model = "later-default"\n', encoding='utf-8');self.now += 301
            self.service.process_one()
        self.assertEqual(models, ['original-default', 'original-default'])
