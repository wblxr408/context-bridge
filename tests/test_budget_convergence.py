"""One budget owner must preserve installed and Otari consumer behavior."""

from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import model_synthesis as model
from otari_gateway import GatewayError


class BudgetConvergenceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.config = {'max_calls_per_day': 1, 'max_calls_per_hour': 1,
                       'max_tokens_per_day': 12000, 'reserve_tokens_per_call': 12000}

    def report(self):
        try:
            return model.budget_report(self.db, self.config)
        except AttributeError:
            self.fail('The shared budget must report actual, uncertain and released usage.')

    def test_listener_failure_before_inference_releases_capacity_for_the_next_job(self):
        call = model.reserve_call(self.db, self.config)
        error = RuntimeError('Worker refused execution before inference')
        error.inference_started = False
        model.settle_call(self.db, call, error=error)
        try:
            model.reserve_call(self.db, self.config)
        except model.BudgetExceeded:
            self.fail('A confirmed unsent inference must not consume the next job quota.')
        report = self.report()
        self.assertEqual(report['charged_calls'], 1)
        self.assertEqual(report['attempts_including_released'], 2)

    def test_unknown_usage_keeps_reservation_until_a_complete_provider_receipt_arrives(self):
        call = model.reserve_call(self.db, self.config)
        model.settle_call(self.db, call, usage={'input_tokens': 20})
        report = self.report()
        self.assertEqual(report['uncertain_tokens'], 12000)
        self.assertEqual(report['accounted_tokens'], 12000)
        with self.assertRaises(model.BudgetExceeded):
            model.reserve_call(self.db, self.config)
        model.settle_call(self.db, call, usage={'input_tokens': 20, 'output_tokens': 5})
        self.assertEqual(self.report()['actual_tokens'], 25)
        self.assertEqual(self.report()['uncertain_tokens'], 0)

    def test_ambiguous_otari_retry_reuses_one_reservation_and_keeps_gateway_cost(self):
        call = model.reserve_call(self.db, self.config, operation_id='one-reflection')
        model.settle_call(self.db, call, error=GatewayError('timeout', 'Response was lost', dispatched=True))
        self.assertEqual(model.reserve_call(self.db, self.config, operation_id='one-reflection'), call)
        model.settle_call(self.db, call, usage={'input_tokens': 10, 'output_tokens': 4,
            'otari': {'request_id': 'provider-request-1', 'operation_id': 'one-reflection', 'model': 'chosen-model',
                      'cost_usd': '0.00002', 'attempt_count': 1, 'idempotent_replay': True}})
        model.settle_call(self.db, call, usage={'input_tokens': 10, 'output_tokens': 4})
        report = self.report()
        self.assertEqual((report['charged_calls'], report['actual_tokens']), (1, 14))
        history = model.gateway_call_history(self.db)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['request_id'], 'provider-request-1')
        self.assertEqual(history[0]['cost_usd'], '0.00002')

    def test_unsent_otari_failure_releases_call_slot_and_reported_zero_is_not_unknown(self):
        call = model.reserve_call(self.db, self.config)
        model.settle_call(self.db, call, error=GatewayError('authentication', 'Credential rejected', dispatched=False))
        try:
            retry = model.reserve_call(self.db, self.config)
        except model.BudgetExceeded:
            self.fail('Confirmed undispatched Otari failure must release both call and token capacity.')
        model.settle_call(self.db, retry, usage={'input_tokens': 0, 'output_tokens': 0})
        report = self.report()
        self.assertEqual(report['uncertain_tokens'], 0)
        self.assertEqual(report['accounted_tokens'], 0)
        self.assertEqual(report['charged_calls'], 1)

    def test_preexisting_reservations_remain_charged_without_inventing_actual_usage(self):
        import time
        self.db.execute('CREATE TABLE calls(id INTEGER PRIMARY KEY, started REAL, tokens INTEGER DEFAULT 0)')
        self.db.execute('INSERT INTO calls VALUES(1,?,12000)', (time.time(),))
        self.db.commit()
        report = self.report()
        self.assertEqual(report['charged_calls'], 1)
        self.assertEqual(report['uncertain_tokens'], 12000)
        self.assertEqual(report['actual_tokens'], 0)
        with self.assertRaises(model.BudgetExceeded):
            model.reserve_call(self.db, self.config)

    def test_replay_of_zero_usage_does_not_authorize_another_billable_operation(self):
        call = model.reserve_call(self.db, self.config, operation_id='cached-operation')
        model.settle_call(self.db, call, usage={'input_tokens': 0, 'output_tokens': 0})
        self.assertEqual(model.reserve_call(self.db, self.config, operation_id='cached-operation'), call)
        with self.assertRaises(model.BudgetExceeded):
            model.reserve_call(self.db, self.config, operation_id='another-operation')
        self.assertEqual(self.report()['accounted_tokens'], 0)

    def test_error_label_without_a_refusal_receipt_does_not_release_unknown_billing(self):
        call = model.reserve_call(self.db, self.config)
        model.settle_call(self.db, call, error=GatewayError(
            'budget_exceeded', 'Upstream failed after dispatch', status=500, dispatched=True))
        with self.assertRaises(model.BudgetExceeded):
            model.reserve_call(self.db, self.config)
        self.assertEqual(self.report()['accounted_tokens'], 12000)

    def test_confirmed_gateway_refusal_allows_retry_and_retains_attempt_history(self):
        call = model.reserve_call(self.db, self.config, operation_id='retry-reflection')
        model.settle_call(self.db, call, error=GatewayError(
            'rate_limited', 'Gateway refused dispatch', status=429, dispatched=True))
        retry = model.reserve_call(self.db, self.config, operation_id='retry-reflection')
        self.assertNotEqual(retry, call)
        model.settle_call(self.db, retry, usage={'input_tokens': 8, 'output_tokens': 2})
        report = self.report()
        self.assertEqual((report['charged_calls'], report['attempts_including_released']), (1, 2))
        self.assertEqual(report['actual_tokens'], 10)

    def test_background_queue_can_defer_until_hourly_capacity_reopens(self):
        config = dict(self.config, max_calls_per_day=2, max_tokens_per_day=24000)
        with patch.object(model.time, 'time', return_value=100000):
            model.reserve_call(self.db, config)
        with patch.object(model.time, 'time', return_value=100010):
            try:
                next_at = model.available_at(self.db, config)
            except AttributeError:
                self.fail('Background queue needs the shared budget capacity deadline.')
        self.assertGreaterEqual(next_at, 103600)
        self.assertLess(next_at, 103601)
        with patch.object(model.time, 'time', return_value=next_at):
            model.reserve_call(self.db, config)

    def test_installed_unknown_settlement_accepts_a_later_complete_receipt(self):
        import time
        self.db.executescript('''
            CREATE TABLE calls(id INTEGER PRIMARY KEY,started REAL,tokens INTEGER DEFAULT 0);
            CREATE TABLE memory_call_ledger(call_id INTEGER PRIMARY KEY,owner TEXT,phase TEXT,
                                            reserved INTEGER,actual INTEGER,reason TEXT);
        ''')
        with self.db:
            self.db.execute('INSERT INTO calls VALUES(1,?,12000)', (time.time(),))
            self.db.execute("INSERT INTO memory_call_ledger VALUES(1,'reflection','settled',12000,NULL,NULL)")
        model.settle_call(self.db, 1, usage={'input_tokens': 5, 'output_tokens': 3})
        report = self.report()
        self.assertEqual((report['actual_tokens'], report['uncertain_tokens']), (8, 0))
