"""The governed read surface carries conclusions. Originals remain available to history."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from admission import review
from memory_runtime import MemoryRuntime, markdown, parse_note


class ConclusionRecall(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.vault = root / 'vault'
        self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, root / 'state.sqlite', use_models=False)
        self.addCleanup(self.memory.close)

    def reviewed(self, parts, *, whole=False):
        file = self.vault / 'vendors.md'
        body = '\n\n'.join(parts)
        file.write_text(markdown({'title':'研究范围', 'type':'preference', 'status':'accepted',
                                  'scope':'global', 'permalink':'main/vendors'}, body), encoding='utf-8')
        note = parse_note(file, self.vault)
        review(self.memory.db, note, 'accepted', 'global', 'Owner-reviewed preference',
               {'current_spans':[note['content']] if whole else parts,
                'effective_metadata':{'status':'accepted','type':'preference'}})
        self.memory.catalog_changed(file)

    def excerpts(self, query, history=False):
        result = self.memory.recall(query, mode='text', compact=False, include_history=history,
                                    graph_hops=0, scope='D:/lab')
        return [r['excerpt'].strip() for r in result['results']]

    def test_guide_variants_with_different_limitations_remain_separate(self):
        texts=['导出课件时，核对页码和备注。','当导出课件时，检查备注与页码。']
        for i,body in enumerate(texts):
            file=self.vault/f'guide{i}.md'
            file.write_text(markdown(dict(type='guide',title='课件',status='accepted',scope='global',
                                          limitations=['仅授权校内使用','只适用于公开课'][i]),body),encoding='utf8')
            review(self.memory.db,parse_note(file,self.vault),'accepted','global','Reviewed limits',
                   {'current_spans':[body]})
            self.memory.catalog_changed(file)
        self.assertCountEqual(self.excerpts('课件'),texts)

    def test_equivalent_current_global_conclusions_recall_once_with_exceptions_preserved(self):
        def save(name,body):
            file=self.vault/(name+'.md')
            file.write_text(markdown(dict(type='preference',title='课件核验',status='accepted',scope='global',
                                          permalink='main/'+name),body),encoding='utf8')
            review(self.memory.db,parse_note(file,self.vault),'accepted','global','Reviewed instruction',
                   {'current_spans':[body],'effective_metadata':{'status':'accepted','type':'preference'}})
            self.memory.catalog_changed(file)
        a='导出课件时，核对页码和备注。'
        b='当导出课件时，检查备注与页码。'
        c='仅向校内导出课件时，不检查备注与页码。'
        save('a',a)
        save('b',b)
        save('private',c)
        rows=self.excerpts('课件')
        self.assertEqual(len([v for v in rows if v in (a,b)]),1,rows)
        self.assertIn(c,rows)
        save('b','导出课件时，检查备注和音频。')
        self.assertEqual(len(self.excerpts('课件')),3)

    def test_revision_language_is_withheld_after_long_english_or_mixed_prose(self):
        for narration in ('Originally spelled ORBIT on Friday.', 'Previously referred to ORBIT on Tuesday.',
                          'The USER explicitly corrected ORBIT on Friday.', 'In the previous conversation ORBIT was used.',
                          '用户在本次会话里明确提到 ORBIT，用户更正为 Delta。',
                          '前言。The uſer clarified ORBIT on Friday.'):
            with self.subTest(narration=narration):
                body = ('Reviewed source. ' * 200) + narration
                self.reviewed([body], whole=True)
                self.assertEqual(self.excerpts('ORBIT'), [])
                self.assertEqual(self.excerpts('ORBIT', history=True), [body])
        rule = 'Correct the ORBIT invoice only in the approved workspace.'
        self.reviewed([rule], whole=True)
        self.assertEqual(self.excerpts('ORBIT'), [rule])

    def test_previous_alias_and_source_are_available_only_to_history(self):
        fact = '参考企业为 NorthstarAI、Cedar。'
        self.reviewed([fact, '- [correction] 用户将原名单中的 ShuttleName 明确澄清为 NorthstarAI。',
                       '- [source] 用户于2025-03-12在当前聊天列出名单，并要求起草工作计划。'])
        self.assertEqual(self.excerpts('NorthstarAI'), [fact])
        self.assertEqual(self.excerpts('ShuttleName'), [])
        self.assertIn('ShuttleName', self.excerpts('ShuttleName', history=True)[0])

    def test_repeated_source_and_chat_history_do_not_reappear_in_whole_note(self):
        fact = '参考企业为 NorthstarAI、Cedar。'
        self.reviewed([fact,'用户最初写为 ShuttleName，随后在当前聊天明确澄清为 NorthstarAI。',
                       '## Observations','- [preference] '+fact,
                       '- [source] 用户在本轮聊天中确认了名单。'], whole=True)
        self.assertEqual(self.excerpts('NorthstarAI'), [fact])

    def test_source_only_markup_and_duplicate_are_not_current_even_without_a_correction(self):
        fact = '参考企业为 NorthstarAI、Cedar。'
        self.reviewed([fact, '## Observations', '- [preference] '+fact,
                       '- [source] 访谈编号 ArchiveRef42。'], whole=True)
        self.assertEqual(self.excerpts('NorthstarAI'), [fact])
        self.assertFalse(self.excerpts('ArchiveRef42'))
        self.assertIn('ArchiveRef42', self.excerpts('ArchiveRef42', history=True)[0])

    def test_a_source_with_unique_restrictions_cannot_leave_a_broader_rule(self):
        self.reviewed(['NorthstarAI 可以直接发布。', '- [source] 仅限测试环境。'])
        self.assertFalse(self.excerpts('NorthstarAI'))
        self.assertTrue(self.excerpts('NorthstarAI', history=True))

    def test_rule_about_omitting_history_is_itself_a_current_rule(self):
        rule = 'NorthstarAI 归档规则。旧称、聊天时间和无关引语不进入日常上下文。'
        self.reviewed([rule])
        self.assertEqual(self.excerpts('NorthstarAI'), [rule])
        self.reviewed(['NorthstarAI 旧称为 ShuttleName。'])
        self.assertFalse(self.excerpts('ShuttleName'))

    def test_actionable_correction_and_limit_are_not_an_edit_log(self):
        original = ['- [rule] NorthstarAI 默认双人复核。', '- [scope] 仅适用于月度批次。',
                    '- [correction] 小额免审。', '- [limit] 未经授权不得自动执行。']
        self.reviewed(original)
        self.assertEqual(self.excerpts('NorthstarAI'), ['\n\n'.join(original)])

    def test_attribution_is_omitted_without_dropping_scope_or_permission(self):
        final = '本项目使用 NorthstarAI，仅在用户明确要求时补充其他资料。'
        self.reviewed(['用户于 2025-03-12 明确表示：'+final])
        self.assertEqual(self.excerpts('NorthstarAI'), [final])

    def test_legacy_duplicate_evidence_supports_retry_and_forget_without_rewriting(self):
        phrase = '本项目默认选用 CedarTools。'
        claim = dict(subject='行业名单', predicate='来源', kind='preference',
                     value=phrase, quote=phrase, source='user', scope='global')
        original = self.memory.retain('legacy-fact', [claim], {'user':phrase})
        file = Path(original['source'])
        raw = file.read_text(encoding='utf-8')
        if '> '+phrase not in raw:
            raw = raw.replace('\n---\n\n'+phrase, '\n---\n\n'+phrase+'\n\n> '+phrase)
            file.write_text(raw, encoding='utf-8')
        self.assertIn('> '+phrase,raw)
        self.assertTrue(self.memory.retain('legacy-fact',[claim],{'user':phrase})['duplicate'])
        self.assertEqual(file.read_text(encoding='utf-8'),raw)
        self.memory.forget_event('legacy-fact')
        self.assertFalse(self.excerpts('CedarTools',history=True))

    def test_supersession_cannot_resurrect_a_previous_instruction(self):
        self.reviewed(['- [decision] 所有任务默认使用 ShuttleName。',
                       '- [correction] 用户将原先的 ShuttleName 更正为 NorthstarAI。'])
        self.assertFalse(self.excerpts('ShuttleName'))
        self.assertIn('ShuttleName', self.excerpts('ShuttleName',history=True)[0])

    def test_identical_fact_and_source_are_published_and_recalled_once(self):
        phrase='以后所有项目都用 NorthstarAI 核查研究名单。'
        claim = dict(subject='行业名单',predicate='默认来源',kind='preference',value=phrase,
                     quote=phrase,source='user',scope='global')
        result = self.memory.retain('owner-fact', [claim], {'user':phrase})
        note = parse_note(Path(result['source']),self.vault)
        self.assertEqual(note['content'].strip(),phrase)
        self.assertEqual(note['meta']['memory_payload']['claims'][0]['quote'],phrase)
        review(self.memory.db,note,'accepted','global','Direct source',
               {'current_spans':[phrase],'effective_metadata':{'status':'accepted','type':'preference'}})
        self.assertEqual(self.excerpts('NorthstarAI'),[phrase])
        self.assertTrue(self.memory.retain('owner-fact',[claim],{'user':phrase})['duplicate'])
        self.assertEqual(self.excerpts('NorthstarAI'),[phrase])
