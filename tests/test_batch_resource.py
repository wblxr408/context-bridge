"""Hosted batch refusal and recovery through the actual shared worker transport."""
import copy
import json
import time
import unittest
from unittest.mock import patch

import test_resource_business as resource_fixture
import test_otari_gateway as gateway_fixture
import test_listener_convergence as transcript_fixture
from test_listener_batches import result_for
from model_synthesis import budget_report
import listener


class ResourceBatch(unittest.TestCase):
    setUp = resource_fixture.ResourceBusiness.setUp
    turn = transcript_fixture.ListenerConvergence.turn

    def test_gateway_refusal_through_worker_releases_then_retries_same_operation(self):
        gateway = gateway_fixture.GatewayContract();gateway.setUp();self.addCleanup(gateway.tearDown)
        self.sources = self.home / 'transcripts';self.sources.mkdir()
        self.config.update(copy.deepcopy(gateway.config), sources=[{'kind': 'codex', 'path': str(self.sources)}],
                           max_calls_per_day=100, max_calls_per_hour=100, max_tokens_per_day=1000000,
                           reserve_tokens_per_call=12000)
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        self.owner.start()
        service = listener.Service(self.home, self.config)
        self.addCleanup(service.store.db.close);self.addCleanup(service.memory.close)
        quote = '以后仅在本项目中重试退款时必须使用稳定业务幂等键，并保留原始请求和适用限制。'
        source = self.turn('refund', quote, '已记录原始声明，不扩大适用范围。')
        service.store.ingest(source, 'codex')
        now = time.time() + 31
        gateway.status = 429;gateway.raw = {'detail': 'budget limit'}
        with patch('time.time', return_value=now):service.process_one()
        state = service.store.db.execute('SELECT state FROM jobs').fetchone()[0]
        self.assertEqual(state, 'retry', 'Worker transport must preserve a definite refusal, allowing the same frozen request to retry.')
        self.assertEqual(budget_report(service.store.db, self.config)['charged_calls'], 0)
        original = gateway.requests[0]
        gateway.status = 200;gateway.raw = None
        payload = json.loads(original[2]['messages'][-1]['content'])['event'];gateway.output = result_for(payload)
        self.config['otari']['models']['extract'] = 'changed-after-refusal'
        with patch('time.time', return_value=now + 301):service.process_one()
        row = service.store.db.execute('SELECT state,result FROM jobs').fetchone()
        self.assertEqual(row['state'], 'ready_to_save')
        self.assertEqual(json.loads(row['result'])['judgment']['notes'][0]['value'], quote)
        self.assertEqual(len(gateway.requests), 2)
        self.assertEqual(original[2], gateway.requests[1][2])
        self.assertEqual(original[1]['Idempotency-Key'], gateway.requests[1][1]['Idempotency-Key'])
        report = budget_report(service.store.db, self.config)
        self.assertEqual(report['actual_tokens'], 28);self.assertEqual(report['charged_calls'], 1)
        self.assertEqual(report['uncertain_tokens'], 0)
