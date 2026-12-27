"""Observe listener output with a temporary vault and replayed classifier responses."""
import json
import unittest
from unittest.mock import patch

import test_lasting_capture as fixture

listener = fixture.listener
HISTORY = '用户最初写为旧称星云，随后在当前聊天明确澄清为天穹。'
RULE = '以后仅在本项目做行业研究时，默认参考天穹的一手资料，禁止引用未经核实的转载。'


class ConclusionCapture(unittest.TestCase):
    setUp = fixture.LastingCapture.setUp
    turn = fixture.LastingCapture.turn
    add_turn = fixture.LastingCapture.add_turn

    def test_one_conclusion_with_a_separate_audit_trail_and_no_quoted_history(self):
        job = self.add_turn('research', HISTORY + '\n\n' + RULE, '收到。')
        self.now += 31
        proposal = fixture.proposal(RULE, 'explicit_future_preference', 'preference')
        proposal['title'] = '行业研究资料'
        proposal['lesson'] = HISTORY
        proposal['evidence'].insert(0, dict(source='user', quote=HISTORY))
        output = {'events': [dict(id=job, reason='retained', notes=[proposal])]}
        with patch.object(listener, 'judge', return_value=(output, {'input_tokens': 40, 'output_tokens': 86})):
            self.service.process_one()
            self.service.process_one()
        captured = [n for n in self.service.memory.notes() if n['meta'].get('automatic_capture')]
        self.assertEqual(len(captured), 1)
        note, = captured
        self.assertEqual(note['content'].strip(), RULE)
        self.assertEqual(note['meta']['source_event'], job)
        evidence = json.loads(self.service.store.db.execute(
            'SELECT evidence FROM admission_reviews WHERE path=? ORDER BY id DESC LIMIT 1', (note['path'],)
        ).fetchone()[0])
        self.assertEqual(evidence['quotes'], [{'source': 'user', 'quote': RULE}])
        self.assertTrue(evidence['source'])
        saved = json.loads(self.service.store.db.execute('SELECT result FROM jobs WHERE id=?', (job,)).fetchone()[0])
        self.assertNotIn('旧称星云', json.dumps(saved['judgment']['notes'], ensure_ascii=False))
        facts = [n['meta']['memory_payload'] for n in self.service.memory.notes() if n['meta'].get('memory_event')]
        self.assertEqual([fact['sources'] for fact in facts], [{'user': RULE, 'final': ''}])
        hits = self.service.memory.recall('行业研究', scope='D:/refund', mode='text')['results']
        self.assertTrue(any(RULE in r['excerpt'] for r in hits))
        self.assertFalse(any('旧称星云' in r['excerpt'] for r in hits))
        self.assertEqual(self.service.memory.recall('行业研究', scope='D:/other', mode='text')['results'], [])

    def test_rejected_metadata_cannot_leak_revision_history_or_discard_a_clean_sibling(self):
        clean = fixture.proposal(RULE, 'explicit_future_preference', 'preference')
        second = '以后本项目统一采用指定的文献格式，在正式发布前必须逐项核对。'
        data = dict(user=RULE + '\n\n' + second, final='')
        for field in ('title', 'subject', 'predicate', 'scope', 'limitations'):
            with self.subTest(field=field):
                contaminated = fixture.proposal(second, 'consequential_decision', 'decision')
                contaminated[field] = HISTORY
                out = listener.publication_judgment({'notes': [contaminated, clean]}, data, [])
                self.assertEqual(out['notes'], [clean])

    def test_standalone_attributions_are_not_lookup_keys_or_constraints(self):
        payload = dict(user=RULE, final='')
        decision = fixture.proposal(RULE, 'explicit_future_preference', 'preference')
        for field, attribution in (
            ('title', '用户明确要求以后默认采用一手资料'),
            ('limitations', '用户于 2026-11-02 明确表示必须用一手资料。'),
        ):
            with self.subTest(field=field):
                proposed = dict(decision, **{field: attribution})
                result = listener.publication_judgment({'notes': [proposed]}, payload, [])
                self.assertEqual(result['notes'], [])
        decision['limitations'] = '仅在用户明确要求时补充其他资料。'
        self.assertEqual(listener.publication_judgment({'notes': [decision]}, payload, [])['notes'], [decision])

    def test_language_shortcut_skips_a_mixed_paragraph_without_truncating_the_rule(self):
        mixed = HISTORY + '以后在本项目写行业报告时默认用中文回答。'
        self.add_turn('mixed', mixed, '知道了。')
        self.now += 31
        self.service.process_one()
        self.assertEqual(self.service.memory.observations('D:/refund'), [])
        self.assertFalse(self.calls, 'Inseparable revision history must not spend a judge call.')

    def test_language_shortcut_does_not_restore_the_statement_before_a_correction(self):
        old = '以后在本项目处理退款时默认用英文回答。'
        request = old + '\n\n我把英文更正为中文。'
        self.add_turn('superseded', request, '收到。')
        self.now += 31
        self.service.process_one()
        self.assertEqual(self.service.memory.observations('D:/refund'), [])
        self.assertFalse(self.calls)

    def test_only_an_independent_post_correction_declaration_reaches_consumers(self):
        old = '以后在本项目处理退款时默认用英文回答。'
        new = '以后在本项目处理退款时默认用中文回答，保留交易标识符。'
        request = old + '\n\n我把英文更正为中文。\n\n' + new
        self.add_turn('revised', request, '收到。')
        self.now += 31
        self.service.process_one()
        captures = [n['content'].strip() for n in self.service.memory.notes() if n['meta'].get('automatic_capture')]
        self.assertEqual(captures, [new])
        self.assertFalse(self.calls)
        notes = [fixture.proposal(value, 'explicit_future_preference', 'preference') for value in (old, new)]
        published = listener.publication_judgment({'notes': notes}, dict(user=request, final=''), [])
        self.assertEqual([n['value'] for n in published['notes']], [new])

    def test_a_new_condition_and_real_exceptions_stay_in_the_preference(self):
        quote = '以后在本项目修正订单时默认用中文回答，除非客户明确要求英文，禁止删改原始凭证。'
        self.add_turn('language', quote, '收到。')
        self.now += 31
        self.service.process_one()
        notes = [n for n in self.service.memory.notes() if n['meta'].get('automatic_capture')]
        self.assertEqual([n['content'].strip() for n in notes], [quote])
        self.assertFalse(self.calls)

    def test_provenance_is_validated_before_any_extra_evidence_is_discarded(self):
        item = fixture.proposal(RULE, 'explicit_future_preference', 'preference')
        item['evidence'].append({'source': 'user', 'quote': HISTORY})
        with self.assertRaises(ValueError):
            listener.publication_judgment({'notes': [item]}, dict(user=RULE, final=''), [])
