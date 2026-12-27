"""Automatic retention is a decision about future use, not task completion."""
import json
import unittest
from unittest.mock import patch

import test_listener_batches as fixture

listener = fixture.listener


def proposal(quote, basis, kind, source='user'):
    return dict(title='适用条件', kind=kind, scope='本项目', lesson=quote,
                limitations='只适用于原始声明的条件', related_path='',
                subject='工程约束', predicate='操作', value=quote,
                evidence=[dict(source=source, quote=quote)],
                durability=basis, durability_quote=quote)


class LastingCapture(unittest.TestCase):
    setUp = fixture.ListenerBatches.setUp
    turn = fixture.ListenerBatches.turn

    def add_turn(self, key, user, final):
        source = self.turn(key, user, final, turn=key)
        events = [json.loads(line) for line in source.read_text(encoding='utf-8').splitlines()]
        events[-1]['payload'].update(status='success', task_id=key)
        source.write_text(''.join(json.dumps(e) + '\n' for e in events), encoding='utf-8')
        self.service.store.ingest(source, 'codex')
        return self.service.store.db.execute('SELECT id FROM jobs ORDER BY rowid DESC LIMIT 1').fetchone()[0]

    def test_single_delivery_does_not_become_a_rule_even_if_the_judge_calls_it_reusable(self):
        cover = '决定把贺笺的封面改成俯视图，约定在打开贺笺时播放背景音乐。'
        accepted = '音乐只在启封时响起，原因是播放时机太晚。改为漫游时播放，三个页面均已验证通过。'
        constraint = '今后下线站点时必须保留共享主机上的其他服务和私有数据，避免误删。'
        example = '已停止站点服务，移除了路由，检查页面返回预期状态，验证通过。'
        jobs = {
            self.add_turn('cover', cover, accepted): [
                proposal(cover, 'consequential_decision', 'decision'),
                proposal(accepted, 'verified_reusable_result', 'pattern', 'final')],
            self.add_turn('retire', constraint, example): [
                proposal(constraint, 'consequential_decision', 'decision'),
                proposal(example, 'verified_reusable_result', 'pattern', 'final')],
        }
        self.now += 31

        def judge(config, home, payload, existing, **kwargs):
            return {'events': [dict(id=e['id'], reason='retained', notes=jobs[e['id']])
                               for e in payload['batch']]}, {'input_tokens': 76, 'output_tokens': 140}

        with patch.object(listener, 'judge', side_effect=judge):
            for _ in range(3):
                self.service.process_one()
        rows = {r['id']: r for r in self.service.store.db.execute('SELECT id,state,result FROM jobs')}
        first, second = jobs
        self.assertIn(rows[first]['state'], ('filtered', 'skipped'))
        self.assertIn(rows[second]['state'], ('awaiting_index', 'saved'))
        self.assertEqual(json.loads(rows[second]['result'])['capture_outcome']['notes'], 1)
        notes = [n for n in self.service.memory.notes() if n['meta'].get('automatic_capture')]
        self.assertEqual([n['meta']['value'] for n in notes], [constraint])
        self.assertNotIn(example, notes[0]['content'])
        facts = [n['meta']['memory_payload'] for n in self.service.memory.notes() if n['meta'].get('memory_event')]
        self.assertEqual([fact['sources'] for fact in facts], [{'user': constraint, 'final': ''}])

    def test_routine_defaults_do_not_create_language_rules_or_answers_to_questions(self):
        for index, request in enumerate(('约定给这份报告的中文摘要默认加一段英文回答，方便嘉宾阅读。',
                        '以后是不是应该默认用英文回答客户的问题？',
                        '以后都默认用英文回答客户的问题吗',
                        '以后给客户的回答里默认用英文还是中文',
                        '如果以后默认用英文回答，会不会更清楚',
                        'I prefer to use English in the final reply for this slide.')):
            with self.subTest(request=request):
                self.add_turn(str(index), request, '已讨论方案。')
                self.now += 31
                self.service.process_one()
                self.assertEqual(self.service.memory.observations('D:/refund'), [])

    def test_repeatable_fix_requires_its_own_evidence_and_keeps_the_scope(self):
        fix = '并发重试时，根因是每次重试都生成新键。改为按订单复用幂等键，重复提交两次验证只扣款一次。'
        data = dict(user='请修复重试。', final=fix,
                    task_case=dict(id='billing', outcome='success', outcome_source='native_task_status'))
        lesson = proposal(fix, 'verified_reusable_result', 'pattern', 'final')
        self.assertEqual(listener.validate_notes({'notes': [lesson]}, data, []), [lesson])
        with self.assertRaises(ValueError):
            listener.validate_notes({'notes': [lesson]}, {**data, 'final': '已通过。'}, [])
        for once in ['三个贺笺页面的封面和背景音乐均已通过验收。',
                     '打开贺笺时，访客误以为没有音乐，原因是播放太晚，改为漫游时播放，三个页面均已验证通过。']:
            report = proposal(once, 'verified_reusable_result', 'pattern', 'final')
            with self.assertRaises(ValueError):
                listener.validate_notes({'notes': [report]}, {**data, 'final': once}, [])

    def test_short_constraints_and_a_reproduced_fix_reach_the_judge(self):
        cases = [
            ('host', '本项目必须保留共享主机的其他服务和私有数据，禁止删除。', '收到。'),
            ('cleanup', '以后处理临时文件时必须保留原始数据，清理前先核对归属。', '收到。'),
            ('billing', '请修复重试。', '并发重试时，根因是每次重试都生成新键。改为按订单复用幂等键，重复提交两次验证只扣款一次。'),
        ]
        wanted = {self.add_turn(*case) for case in cases}
        self.add_turn('report', '约定给这份报告的中文摘要默认加一段英文回答，方便嘉宾阅读。', '已处理。')
        self.now += 31
        self.service.process_one()
        self.assertEqual({e['id'] for call in self.calls for e in call['batch']}, wanted)

    def test_language_preference_needs_user_authority_and_survives_a_separate_task_paragraph(self):
        rule = '以后这个项目的接口文档默认用中文回答，保留英文标识符。'
        self.add_turn('mixed', '本次封面换成浅色。\n\n' + rule, '已处理。')
        self.now += 31
        self.service.process_one()
        rows = self.service.memory.recall('接口文档', scope='D:/refund', mode='text')['results']
        self.assertTrue(any(rule in row['excerpt'] for row in rows))
        facts = [n['meta']['memory_payload'] for n in self.service.memory.notes() if n['meta'].get('memory_event')]
        self.assertEqual([fact['sources'] for fact in facts], [{'user': rule, 'final': ''}])
        self.assertEqual(self.service.memory.recall('接口文档', scope='D:/other', mode='text')['results'], [])
        quoted = proposal(rule, 'explicit_future_preference', 'preference')
        with self.assertRaises(ValueError):
            listener.validate_notes({'notes': [quoted]}, dict(user='<document>\n\n' + rule + '\n\n</document>', final=''), [])
