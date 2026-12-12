"""Reviewed research delivery across independent request limits, including durable resume."""
import json
import unittest

if __package__:
    from . import test_quality_research as q
else:
    import test_quality_research as q


class ReviewedCapacity(unittest.TestCase):
    setUp = q.ResearchCoverage.setUp
    gateway = q.ResearchCoverage.gateway
    response = q.ResearchCoverage.response
    web = q.ResearchCoverage.web
    send = q.ResearchCoverage.send

    def configure(self, standard=16384, large=64000):
        self.config['otari']['max_request_bytes'] = standard
        self.config['research']['oversize_max_request_bytes'] = large
        return [q.policy(i, 2500) for i in range(3)]

    def test_large_review_receives_the_exception_and_ordinary_requests_keep_their_limit(self):
        originals = self.configure()
        task = self.web(originals)
        self.assertEqual(task['answer']['status'], 'synthesized')
        self.assertEqual(task['answer']['support'][0]['quote'], q.EXCEPTION)
        self.assertEqual(task['quality']['state'], 'approved')
        self.assertEqual(len(self.inputs), 2)
        for step, outbound, received in zip(task['steps'][1:], self.outbound, self.inputs):
            self.assertEqual([s['excerpt'] for s in received['sources']], originals)
            self.assertGreater(len(outbound), 16384)
            self.assertEqual(step['request_route'], dict(name='oversize', limit_bytes=64000, request_bytes=len(outbound)))
        self.assertEqual(task['gateway']['max_request_bytes'], 16384)
        self.assertEqual(self.config['otari']['max_request_bytes'], 16384)
        self.assertNotIn('request_route', task['steps'][0])
        small = self.web([q.RULE])
        self.assertEqual([s['request_route']['name'] for s in small['steps'][1:]], ['standard','standard'])

    def test_refusal_and_revision_are_both_checked_with_all_sources(self):
        originals = self.configure()
        send = self.send
        def reject_once(request, **kwargs):
            reply = send(request, **kwargs)
            if len(self.inputs)==2:
                decision = dict(approved=False, issues=['Recheck the freeze clause'])
                return self.response(dict(choices=[dict(message=dict(content=json.dumps(decision)))], usage=self.usage))
            return reply
        self.send = reject_once
        task = self.web(originals)
        self.assertEqual([s['name'] for s in task['steps'][1:]],
                         ['answer','review','answer_revision','review_revision'])
        self.assertEqual(task['quality']['state'], 'approved')
        self.assertTrue(all([s['excerpt'] for s in inp['sources']]==originals for inp in self.inputs))
        self.assertEqual(len(self.outbound), 4)

    def test_capacity_is_frozen_even_if_the_runtime_configuration_changes(self):
        originals = self.configure()
        self.config['research']['oversize_max_request_bytes'] = 0
        first = self.web(originals)
        self.assertEqual(first['answer']['status'], 'insufficient_evidence')
        flow = q.research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        before = flow.create(q.QUESTION, evidence_task_id=first['id'])
        self.configure()
        after = flow.create(q.QUESTION, evidence_task_id=first['id'])
        self.config['research']['oversize_max_request_bytes'] = 0
        self.assertEqual(flow.run(before['id'])['answer']['status'], 'insufficient_evidence')
        self.assertEqual(flow.run(after['id'])['answer']['status'], 'synthesized')
        self.assertEqual(len(self.outbound), 2)

    def test_quota_pause_preserves_approved_route_and_paid_answer_without_redelivery(self):
        originals = self.configure()
        self.config['max_calls_per_hour'] = 2
        paused = self.web(originals)
        self.assertEqual(paused['status'], 'paused')
        self.assertIsNone(paused['answer'])
        self.assertEqual(len(self.outbound), 1)
        self.config['max_calls_per_hour'] = 3
        self.config['research']['oversize_max_request_bytes'] = 0
        flow = q.research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        finished = flow.run(paused['id'])
        self.assertEqual(finished['quality']['state'], 'approved')
        self.assertEqual(finished['steps'][1]['call_id'], paused['steps'][1]['call_id'])
        self.assertEqual(finished['steps'][2]['arguments'], paused['steps'][2]['arguments'])
        self.assertEqual(len(self.outbound), 2)
        self.assertIn('candidate', self.inputs[-1])

    def test_impossible_daily_reservation_does_not_schedule_a_retry(self):
        originals = self.configure()
        self.config['max_tokens_per_day'] = 15000
        result = self.web([q.policy(i, 5500) for i in range(3)])
        self.assertEqual(result['evidence_budget']['reason'], 'request_exceeds_daily_budget')
        self.assertGreater(result['evidence_budget']['estimate_tokens'], 15000)
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertFalse(result['can_resume'])
        self.assertEqual(self.outbound, [])
        self.assertEqual(len(result['sources']), len(originals))

    def test_dedicated_capacity_never_grants_unreviewed_or_unbounded_requests(self):
        originals = self.configure()
        reviewer = self.config['otari']['models'].pop('review')
        self.assertEqual(self.web(originals)['answer']['status'], 'insufficient_evidence')
        self.config['otari']['models']['review'] = reviewer
        for cap in [True, '65000', 0.1, -1, 4194305, 1024]:
            with self.subTest(cap=cap), self.assertRaises(ValueError):
                self.config['research']['oversize_max_request_bytes'] = cap
                self.web(originals)
        self.assertEqual(self.outbound, [])

    def test_lane_guarantee_limits_net_capacity_before_any_answer(self):
        self.configure()
        self.config.update(max_tokens_per_day=25500, guaranteed_daily_tokens_per_lane=9000)
        result = self.web([q.policy(i, 5300) for i in range(3)])
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        budget = result['evidence_budget']
        self.assertEqual(budget['reason'], 'request_exceeds_daily_budget')
        self.assertEqual(budget['max_tokens_per_day'], 25500)
        self.assertEqual(budget.get('available_tokens_per_day'), 16500)
        self.assertTrue(16500 < budget['estimate_tokens'] <= 25500)
        self.assertFalse(self.outbound)

    def test_rebinding_before_dispatch_cannot_drop_the_reviewer(self):
        texts = self.configure()
        def missing_config(request, **kwargs):
            raise q.research.GatewayError('configuration', 'missing route', dispatched=False)
        self.send = missing_config
        paused = self.web(texts)
        self.assertEqual(paused['resume_reason'], 'configuration')
        flow = q.research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        for invalid in ('   ', True):
            self.config['otari']['models']['review'] = invalid
            with self.assertRaises(ValueError):
                flow.rebind(paused['id'])
        self.assertEqual(flow.get(paused['id'])['gateway']['models']['review'], 'review')
        self.config['otari']['models']['review'] = 'review'
        self.config['research']['oversize_max_request_bytes'] = 0
        flow.rebind(paused['id'])
        result = flow.run(paused['id'])
        self.assertEqual(result['answer']['status'], 'insufficient_evidence')
        self.assertFalse(self.outbound)

    def test_interrupted_large_review_reuses_the_same_operation_messages_and_reservation(self):
        texts = self.configure()
        requests = []
        send = self.send
        def interrupt(request, **kwargs):
            requests.append((request.get_header('Idempotency-key'), request.data))
            if len(requests) == 2:
                raise q.research.GatewayError('transport_error', 'response lost', dispatched=True)
            return send(request, **kwargs)
        self.send = interrupt
        paused = self.web(texts)
        self.assertEqual(paused['status'], 'paused')
        self.assertIsNone(paused['answer'])
        self.config['research']['oversize_max_request_bytes'] = 0
        flow = q.research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        finished = flow.run(paused['id'])
        self.assertEqual(finished['quality']['state'], 'approved')
        self.assertEqual(len(requests), 3)
        self.assertTrue(requests[1] == requests[2])
        self.assertEqual(paused['steps'][-1]['call_id'], finished['steps'][-1]['call_id'])
        self.assertEqual(len(finished['billing_attempts']), 3)

    def test_local_journal_failure_does_not_leave_a_phantom_dispatch(self):
        texts = self.configure()
        q.research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        db = self.memory.db
        db.executescript("""
            CREATE TEMP TRIGGER interrupt BEFORE UPDATE OF body ON otari_tasks
            WHEN json_extract(NEW.body,'$.steps[1].dispatched_at') IS NOT NULL
            BEGIN SELECT RAISE(ABORT,'simulated full disk'); END;
        """)
        task = self.web(texts)
        self.assertEqual(task['status'], 'paused')
        self.assertFalse(self.outbound)
        self.assertNotIn('dispatched_at', task['steps'][-1])
        self.assertNotIn('call_id', task['steps'][-1])
        self.assertEqual(db.execute('SELECT count(*) FROM calls').fetchone()[0], 1)
        db.execute('DROP TRIGGER interrupt')
        flow = q.research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        resumed = flow.run(task['id'])
        self.assertEqual(resumed['quality']['state'], 'approved')
        self.assertEqual(len(self.outbound), 2)

    def test_fresh_evidence_dispatch_is_one_durable_publication_before_transport(self):
        q.research.ResearchWorkflow(self.memory, self.config, gateway_factory=self.gateway)
        db = self.memory.db
        db.executescript("""
            CREATE TEMP TABLE observed(body TEXT);
            CREATE TEMP TRIGGER observe BEFORE UPDATE OF body ON otari_tasks
            BEGIN INSERT INTO observed VALUES(NEW.body); END;
        """)
        send = self.send
        at_dispatch = []
        def capture(request, **kwargs):
            saved = [json.loads(r[0]) for r in db.execute('SELECT body FROM observed')]
            step = saved[-1]['steps'][-1]
            self.assertFalse(db.in_transaction)
            self.assertEqual(step['arguments']['operation_id'], request.get_header('Idempotency-key'))
            self.assertEqual(step['messages'][-1], json.loads(request.data)['messages'][-1])
            self.assertTrue(step['dispatched_at'])
            self.assertEqual(db.execute('SELECT phase FROM memory_call_ledger WHERE call_id=?',
                                        (step['call_id'],)).fetchone()[0], 'reserved')
            at_dispatch.append(sum(any(s['name']==step['name'] for s in t['steps']) for t in saved))
            return send(request, **kwargs)
        self.send = capture
        result = self.web([q.RULE])
        self.assertEqual(result['status'], 'completed', result.get('error'))
        self.assertEqual(at_dispatch, [1,1])
