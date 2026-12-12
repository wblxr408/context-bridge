"""Classifier consumers must receive complete, scoped originals or a visible budget hold."""
import json
import unittest
from unittest.mock import patch

import test_listener_batches as fixture


class CaptureInput(unittest.TestCase):
    setUp = fixture.ListenerBatches.setUp
    turn = fixture.ListenerBatches.turn
    enqueue = fixture.ListenerBatches.enqueue

    def long_turn(self, name='large'):
        rule = '以后仅在本项目中重试退款时必须核验审批人，并且保留原始请求和适用限制。'
        user = '甲' * 1400 + '\n\n' + rule + '\n\n' + '乙' * 2200
        final = '丙' * 1400 + '\n\n' + json.dumps({'automatic': False}) + '\n\n' + '丁' * 2200
        self.service.store.ingest(self.turn(name, user, final, turn=name), 'codex')
        self.now += 31
        return user, final, rule

    def test_classifier_receives_middle_condition_in_both_roles_and_can_admit_it(self):
        user, final, rule = self.long_turn()
        seen = []
        def classify(config, home, request, existing, **kwargs):
            entry, = request['batch']
            event = entry['event']
            seen.append((event['user'], event['final']))
            paragraphs = event['final'].split('\n\n')
            if len(paragraphs) == 3 and json.loads(paragraphs[1])['automatic'] is False:
                original = event['user'].split('\n\n')[1]
                result = fixture.result_for({'batch':[{'id':entry['id'], 'event':{'user':original}}]})
            else:
                result = {'events':[{'id':entry['id'], 'reason':'deferred_review', 'notes':[]}]}
            return result, {'input_tokens':4100, 'output_tokens':210}

        with patch.object(fixture.listener, 'judge', side_effect=classify):
            self.service.process_one()
        row = self.service.store.db.execute('SELECT state,result FROM jobs').fetchone()
        self.assertEqual(row['state'], 'ready_to_save')
        self.assertEqual(json.loads(row['result'])['judgment']['notes'][0]['value'], rule)
        self.assertEqual(seen, [(user, final)])

    def assert_budget_hold(self, reason):
        user, final, _ = self.long_turn()
        self.service.process_one()
        job, = self.service.store.queue_status()['jobs']['entries']
        self.assertEqual((job['state'], job['attempts'], job['reason']),
                         ('context_budget_blocked', 0, reason))
        row = self.service.store.db.execute('SELECT payload FROM jobs').fetchone()
        payload = json.loads(row['payload'])
        self.assertEqual((payload['user'], payload['final']), (user, final))
        self.assertEqual(fixture.budget_report(self.service.store.db, self.config)['charged_calls'], 0)
        self.assertEqual(len(self.calls), 0)

    def test_indivisible_turn_over_daily_allowance_keeps_both_roles_for_review(self):
        self.config['max_tokens_per_day'] = 30000
        self.assert_budget_hold('capture_exceeds_daily_budget')

    def test_indivisible_turn_over_gateway_limit_is_held_before_dispatch(self):
        self.config.update(model_backend='otari', otari={'models':{'extract':'offline'}, 'max_request_bytes':18000})
        self.assert_budget_hold('capture_exceeds_request_bytes')

    def test_gateway_capacity_splits_members_before_their_requests_are_frozen(self):
        self.config.update(model_backend='otari', otari={'models':{'extract':'offline'}, 'max_request_bytes':20000})
        for name in ('left', 'right'):
            path = self.turn(name, '以后本项目默认保留退款凭证。' + '甲' * 1550, '乙' * 1550, turn=name)
            self.service.store.ingest(path, 'codex')
        self.now += 31
        for _ in range(2):
            self.service.process_one()
        self.assertEqual([len(call['batch']) for call in self.calls], [1, 1])
        self.assertEqual(len({call['batch'][0]['id'] for call in self.calls}), 2)

    def test_big_waiting_turn_does_not_prevent_a_smaller_turn_using_remaining_capacity(self):
        self.config['max_tokens_per_day'] = 50000
        with self.service.store.db as db:
            db.execute('INSERT INTO calls(started,tokens) VALUES(?,?)', (self.now, 25000))
        self.long_turn()
        self.service.process_one()
        smaller, _ = self.enqueue('small')
        self.now += 31
        self.service.process_one()
        self.assertEqual([[e['id'] for e in c['batch']] for c in self.calls], [[smaller]])

    def legacy_batch(self, *, sibling=False, policy=False):
        self.long_turn()
        def classify(config, home, request, existing, **kwargs):
            self.calls.append(request)
            output = [dict(id=e['id'], reason='no_durable_evidence', notes=[]) for e in request['batch']]
            return {'events':output}, {'input_tokens':640, 'output_tokens':128}
        self.enterContext(patch.object(fixture.listener, 'judge', side_effect=classify))
        db = self.service.store.db
        target = db.execute('SELECT id FROM jobs').fetchone()[0]
        if sibling:
            self.enqueue('other')
            self.now += 31
        entries = []
        for row in db.execute('SELECT id,payload FROM jobs ORDER BY created'):
            payload = json.loads(row['payload'])
            event = {role:payload[role] for role in ('user', 'final')}
            if row['id'] == target:
                event['user'] = '乙' * 1200
            entries.append(dict(id=row['id'], event=event, _payload=payload, existing_notes=[]))
        batch = fixture.capture_batches.freeze(self.service, entries, 40000)
        if not policy:
            contract = json.loads(batch['contract'])
            contract.pop('output_policy')
            with db:
                db.execute('UPDATE memory_capture_batches SET contract=?', (json.dumps(contract),))
        return batch, target

    def test_unsent_older_window_is_held_without_reserving_or_redispatching(self):
        batch, target = self.legacy_batch(policy=True)
        self.service.process_one()
        db = self.service.store.db
        job = db.execute('SELECT state,attempts,error FROM jobs WHERE id=?', (target,)).fetchone()
        self.assertEqual((len(self.calls), *job), (0, 'needs_review', 0, 'deferred_input_window'))
        self.assertEqual(fixture.budget_report(db, self.config)['charged_calls'], 0)
        retained = fixture.capture_batches.for_job(db, target)
        self.assertEqual((retained['request'], retained['entries']), (batch['request'], batch['entries']))

    def test_unsent_mixed_legacy_batch_keeps_complete_member_dispatchable(self):
        batch, target = self.legacy_batch(sibling=True)
        original = json.loads(batch['request'])['batch']
        self.service.process_one()
        self.assertEqual([e['id'] for c in self.calls for e in c['batch']],
                         [e['id'] for e in original if e['id'] != target])
        held = self.service.store.db.execute('SELECT state,attempts FROM jobs WHERE id=?', (target,)).fetchone()
        self.assertEqual(tuple(held), ('needs_review', 0))
        intact = self.service.store.db.execute('SELECT state,attempts FROM jobs WHERE id!=?', (target,)).fetchone()
        self.assertEqual(tuple(intact), ('ready_to_save', 1))

    def test_original_receipt_charged_once_but_only_the_complete_member_can_publish(self):
        from model_synthesis import reserve_call
        batch, target = self.legacy_batch(sibling=True)
        db = self.service.store.db
        entries = json.loads(batch['request'])['batch']
        intact, = [e for e in entries if e['id'] != target]
        result = fixture.result_for({'batch':[intact]})
        result['events'].append(dict(id=target,reason='no_durable_evidence',notes=[]))
        call = reserve_call(db, self.config, estimate=40000, operation_id=batch['id'])
        usage = {'input_tokens':640, 'output_tokens':128}
        with db:
            db.execute("UPDATE memory_capture_batches SET state='returned',call_id=?,result=?,usage=?",
                       (call, json.dumps(result), json.dumps(usage)))
            db.execute("UPDATE jobs SET state='retry',attempts=1")
        self.service.process_one()
        jobs = {r['id']:r['state'] for r in db.execute('SELECT id,state FROM jobs')}
        self.assertEqual(jobs, {target:'needs_review', intact['id']:'ready_to_save'})
        self.assertEqual(self.calls, [])
        report = fixture.budget_report(db, self.config)
        self.assertEqual((report['charged_calls'], report['actual_tokens']), (1, 768))
        self.assertEqual(json.loads(fixture.capture_batches.for_job(db, target)['result']), result)

    def test_completed_legacy_window_waiting_for_save_cannot_be_silently_skipped(self):
        batch, target = self.legacy_batch()
        db = self.service.store.db
        prior = dict(judgment=dict(id=target,reason='no_durable_evidence',notes=[]),
                     existing=[],admission_policy=batch['policy'],batch_id=batch['id'])
        with db:
            db.execute("UPDATE memory_capture_batches SET state='completed'")
            db.execute("UPDATE jobs SET state='ready_to_save',result=?,attempts=1", (json.dumps(prior),))
        self.service.process_one()
        job = db.execute('SELECT state,result,error FROM jobs WHERE id=?', (target,)).fetchone()
        self.assertEqual((job['state'],job['error']), ('needs_review','deferred_input_window'))
        self.assertEqual(json.loads(job['result']), prior)
        self.assertEqual(self.calls, [])
