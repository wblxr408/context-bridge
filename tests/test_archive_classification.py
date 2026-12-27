"""Archive consumer results after the real listener consumes file and review changes."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import listener
from admission import review
from memory_runtime import markdown, parse_note


class ArchiveResults(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name)
        self.vault = self.home / 'vault'
        self.vault.mkdir()
        self.file = self.home / 'archive-classification.json'
        self.service = listener.Service(self.home, {
            'vault': str(self.vault), 'service_home': str(self.home), 'memory_models': False,
            'model': 'explicit-fixture-model', 'sources': [], 'reconcile_seconds': 60})
        self.addCleanup(self.service.store.db.close)
        self.memory = self.service.catalog = self.service.memory
        self.addCleanup(self.memory.close)
        self.memory.catalog_reconcile()

    def save(self, path, body='测试范围有明确边界。', **meta):
        p = self.vault/path
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_text(markdown(dict({'title':p.stem, 'type':'note'}, **meta), body), encoding='utf8')
        self.service.changed(p)
        return p

    def read(self):
        self.service.flush_events()
        return json.loads(self.file.read_bytes())['entries'] if self.file.is_file() else {}

    def test_published_capture_is_bound_to_its_real_workspace(self):
        name='40-Automatic/a.md'
        p=self.save(name,'## Lesson\n\n逐题作答。\n\n## Evidence\n\n旧的聊天例子',automatic_capture=True,source_event='abc')
        with self.service.store.db as db:
            db.execute('INSERT INTO jobs(id,payload,state,files) VALUES(?,?,?,?)',
                       ('abc',json.dumps({'cwd':r'D:\资料\本科就业'}),'saved',json.dumps([{'path':str(p)}])))
        self.save('40-Automatic/unrelated.md',automatic_capture=True,source_event='abc')
        items=self.read()
        self.assertEqual(items.get(name,{}).get('scope_label'),'本科就业')
        self.assertEqual(items[name]['display_content'],'逐题作答。')
        self.assertEqual(items['40-Automatic/unrelated.md']['memory_scope'],'unknown')

    def test_session_replacement_and_restore_do_not_close_other_projects(self):
        def save(path,time,root):
            return self.save(path,'## Summary\n\n答题卡片已复核。',type='codex_session',
                             session_id='same',cwd=root,started='2026-09-15T'+time+'Z')
        a='codex/workshop/a.md'
        b='codex/workshop/b.md'
        save(a,'13:28:00',r'D:\\workshop')
        latest=save(b,'13:29:00','D:/workshop')
        save('codex/other/c.md','13:31:00','E:/workshop')
        items=self.read()
        self.assertEqual(items.get(a,{}).get('archive_kind'),'snapshot')
        self.assertNotEqual(items[b]['project_key'],items['codex/other/c.md']['project_key'])
        self.assertFalse(items[b].get('archived'))
        latest.unlink()
        self.service.changed(latest)
        items=self.read()
        self.assertFalse(items[a].get('archived'))
        self.assertNotIn(b,items)

    def test_reviewed_conclusion_follows_review_not_raw_or_old_version(self):
        name='projects/示例/one.md'
        p=self.save(name,'项目用甲。\n\n- [source] 私有证据编号',scope='project:示例')
        self.assertEqual(self.read().get(name,{}).get('scope_label'),'示例')
        review(self.memory.db,parse_note(p,self.vault),'accepted','project:示例',
               'Owner review',{'current_spans':['项目用甲。']})
        self.assertEqual(self.read()[name]['display_content'],'项目用甲。')
        self.save(name,'新资料待审。',scope='project:其他')
        changed=self.read()[name]
        self.assertEqual(changed['scope_label'],'其他')
        self.assertNotIn('用甲',changed.get('display_content',''))
        self.assertFalse(self.memory.recall('用甲',scope='project:示例',mode='text')['results'])

    def test_folder_and_cross_project_lesson_are_not_permissions(self):
        self.save('projects/蓝图/规格.md')
        method='engineering/cross-project-methods/check.md'
        self.save(method,'导出时核对页码。',type='reusable_method',scope='global',status='reference',
                  managed_by='engineering-memory',auto_inject=False)
        items=self.read()
        self.assertEqual(items.get('projects/蓝图/规格.md',{}).get('scope_label'),'蓝图')
        self.assertEqual(items[method]['memory_scope'],'global')
        self.assertFalse(self.memory.recall('核对页码',scope='D:/other',mode='text')['results'])

    def test_derived_pages_excluded_from_recall_keep_their_archive_cards(self):
        name='engineering/knowledge-pages/group/notes.md'
        p=self.save(name,'组合资料含原始索引。',type='knowledge_page',managed_by='engineering-memory')
        row={'memory_scope':'project','scope_label':'工具','project_key':'project:tools',
             'mtime_ns':p.stat().st_mtime_ns,'size':p.stat().st_size,'display_content':'已核对的资料。'}
        self.file.write_text(json.dumps({'version':1,'vault':str(self.vault),'entries':{name:row}}))
        self.save('projects/工具/one.md')
        self.assertEqual(self.read().get(name),row)
        self.assertFalse(self.memory.recall('原始索引',scope='D:/other',mode='text')['results'])

    def test_preserve_manual_card_and_reject_conflicting_or_ambiguous_roots(self):
        p=self.save('codex/lab/one.md',cwd='D:/')
        row={'memory_scope':'project','scope_label':'实验室','project_key':'d:/lab',
             'mtime_ns':p.stat().st_mtime_ns,'size':p.stat().st_size,'display_content':'归档后的摘要。'}
        self.file.write_text(json.dumps({'version':1,'vault':str(self.vault),'entries':{'codex/lab/one.md':row}}))
        self.save('codex/lab/other.md',cwd='D:/')
        self.save('unattached.md',cwd='C:/Users/example/Desktop')
        self.save('conflict.md',scope='project:one',project_scope='project:two')
        items=self.read()
        self.assertEqual(items['codex/lab/one.md']['display_content'],'归档后的摘要。')
        self.assertEqual(items.get('codex/lab/other.md',{}).get('project_key'),'d:/lab')
        self.assertEqual(items['unattached.md']['memory_scope'],'unknown')
        self.assertEqual(items['conflict.md']['memory_scope'],'unknown')

    def test_new_format_capture_and_renamed_legacy_capture_keep_real_lesson(self):
        name='40-Automatic/flat.md'
        value='该题库只将与原题对应的内容标作答案。'
        self.save(name,value,automatic_capture=True,cwd='D:/题库',value=value)
        self.assertEqual(self.read()[name]['display_content'],value)
        self.save(name,'## Lesson\n\n'+value+'\n\n## Evidence\n\n- [user] 隐私原话',
                  automatic_capture=True,cwd='E:/题库')
        self.assertEqual(self.read()[name]['display_content'],value)
        self.assertEqual(self.read()[name]['project_key'],'e:/题库')

    def test_late_workspace_and_distinct_owner_labels_are_resolved_by_the_existing_listener(self):
        p=self.save('40-Automatic/delta.md','## Lesson\n\n检查页面顺序。',automatic_capture=True,source_event='late')
        self.save('projects/second/n.md',cwd='E:/设计/站点')
        self.assertEqual(self.read()['40-Automatic/delta.md']['memory_scope'],'unknown')
        with self.service.store.db as db:
            db.execute('INSERT INTO jobs(id,payload,state,files) VALUES(?,?,?,?)',
                       ('late',json.dumps({'cwd':'D:/站点'}),'saved',json.dumps([{'path':str(p)}])))
        self.service._refresh_archive(reconcile=True)
        items=self.read()
        first,second=items['40-Automatic/delta.md'],items['projects/second/n.md']
        self.assertEqual(first['memory_scope'],'project')
        self.assertNotEqual(first['scope_label'],second['scope_label'])

    def test_automatic_repeat_is_archived_only_within_the_same_scope_and_qualifiers(self):
        for i,(root,limit) in enumerate([('D:/lab','只读'),('D:/lab','只读'),('D:/lab','可写'),('E:/lab','只读')]):
            self.save('40-Automatic/'+str(i)+'.md','每次对照原页复核序号。',type='preference',
                      value='每次对照原页复核序号。',subject='幻灯',predicate='核对',limitations=limit,
                      date='2026-10-0'+str(i+1),automatic_capture=True,cwd=root)
        entries=self.read()
        self.assertEqual([k for k,v in entries.items() if v.get('archived')],['40-Automatic/0.md'])
        self.assertEqual(entries['40-Automatic/0.md']['archive_kind'],'snapshot')
        # Both sources remain available to history and no review is fabricated.
        self.assertEqual(len(entries),4)
        self.assertFalse(self.memory.recall('复核序号',scope='D:/lab',mode='text')['results'])
