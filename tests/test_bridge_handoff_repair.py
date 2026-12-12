"""Business cases B01–B08. All writers run in isolated task roots."""
from datetime import timedelta
from pathlib import Path
from unittest import TestCase, mock
import json
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "context-bridge/scripts")]
import requirements
import retention
import hook_delivery
import test_retention as bundles
import test_checkpoint_lifecycle as history


class BundleCases(TestCase):
    setUp = bundles.Retention.setUp
    save = bundles.Retention.save
    tearDown = bundles.Retention.tearDown

    def apply(self, plan):
        path = self.base / 'plan.json'
        path.write_text(json.dumps(plan), encoding='utf-8')
        return retention.apply_plan(self.root, path, plan['plan_id'], self.now)

    def test_b01_dependency_remains_recoverable_at_each_stage(self):
        older = self.root / 'older'
        shutil.copytree(self.root / 'cp-1', older)
        ledger = requirements.check(older)
        ledger['snapshot_id'] = 'task/older'
        (older/'requirements.json').write_text(json.dumps(ledger), encoding='utf-8')
        row = self.registration['items'][0]
        self.registration['items'].append(dict(row, id='older', snapshot_id='task/older'))
        row['depends_on'] = ['older']
        self.save()
        for expected in ['cp-1', 'cp-1', 'older', 'older']:
            plan = retention.make_plan(self.root, self.now)
            self.assertEqual([a['id'] for a in plan['actions']], [expected])
            self.apply(plan)
            self.now += timedelta(days=8)
        self.assertEqual(retention.make_plan(self.root, self.now)['actions'], [])

    def test_b01_previously_quarantined_bundle_requires_fresh_review(self):
        self.apply(retention.make_plan(self.root,self.now))
        self.registration=retention.load(self.root)[0]
        self.registration['items'][0].pop('quarantined_entries',None)
        self.save()
        self.now+=timedelta(days=9)
        history=retention.make_plan(self.root,self.now)
        self.assertEqual([a['action'] for a in history['actions']],['review_quarantine'])
        self.apply(history)
        self.assertEqual(retention.make_plan(self.root,self.now)['actions'],[])
        self.now+=timedelta(days=9)
        self.assertEqual(retention.make_plan(self.root,self.now)['actions'][0]['action'],'purge')

    def test_b04_unreviewed_material_stays_live(self):
        plan = retention.make_plan(self.root, self.now)
        (self.root/'cp-1'/'new').mkdir()
        with self.assertRaises(ValueError):
            self.apply(plan)
        self.assertEqual(retention.load(self.root)[1]['cp-1']['lifecycle'], 'retired')

    def test_b04_edits_during_or_after_review_do_not_enter_purge(self):
        note = self.root/'cp-1'/'note.md'
        note.write_text('draft')
        plan = retention.make_plan(self.root, self.now)
        new = self.base/'edited'
        new.write_text('final')
        new.replace(note)
        with self.assertRaises(ValueError):
            self.apply(plan)
        plan = retention.make_plan(self.root, self.now)
        rename = retention.os.rename
        def concurrent(source, target):
            rename(source, target)
            (target/'update.md').write_text('unapproved')
        with mock.patch.object(retention.os, 'rename', concurrent):
            with self.assertRaises(ValueError):
                self.apply(plan)
        self.assertEqual((note.parent/'update.md').read_text(), 'unapproved')

    def test_b08_legacy_read_and_delivery_identity(self):
        cp = self.root/'cp-1'
        doc = requirements.check(cp)
        doc.pop('snapshot_id')
        (cp/'requirements.json').write_text(json.dumps(doc))
        self.assertEqual(requirements.brief(cp, 'global')['task_id'], 'task')
        with self.assertRaises(ValueError):
            requirements.check(cp)

    def test_b08_reissued_snapshot_cannot_change_evidence(self):
        cp = self.root/'cp-1'
        revised = self.root/'cp-2'
        ledger = requirements.check(cp)
        shutil.copyfile(cp/'requirements.json', revised/'requirements.json')
        self.assertEqual(requirements.check(revised, cp), ledger)
        with (revised/'source.md').open('a', encoding='utf-8') as out:
            out.write('补充约束')
        with self.assertRaises(ValueError):
            requirements.check(revised, cp)
        ledger['snapshot_id'] = 'task/new'
        (revised/'requirements.json').write_text(json.dumps(ledger))
        self.assertEqual(requirements.check(revised, cp), ledger)


class LifecycleCases(TestCase):
    setUp = history.LifecycleBehavior.setUp
    def tearDown(self):
        self.doCleanups()
        self.temp.cleanup()
    note = history.LifecycleBehavior.note
    review = history.LifecycleBehavior.review
    draft = history.LifecycleBehavior.draft

    def retire(self, **options):
        plan = self.engine.plan(review=self.review(), lane='fast', **options)
        self.engine.apply(plan, self.draft(plan))
        return plan

    def test_b02_resync_failed_restore_exactly_once(self):
        self.retire()
        sync = mock.Mock(side_effect=[RuntimeError('offline'), None])
        self.engine.native_sync = sync
        with self.assertRaises(RuntimeError):
            self.engine.restore('main/n0')
        self.assertNotEqual(self.engine.read('main/n0')['state'], 'restored')
        for _ in range(2):
            self.assertEqual(self.engine.restore('main/n0')['state'], 'restored')
        self.assertEqual(sync.call_count, 2)

    def test_b03_unrelated_hook_remains_acknowledged(self):
        self.engine.home.mkdir()
        db = sqlite3.connect(self.engine.home/'state.sqlite')
        self.addCleanup(db.close)
        with db:
            hook_delivery._table(db)
            for source in ('n0','n4'):
                binding = [dict(source='main/'+source, path=source+'.md', version=1)]
                db.execute("INSERT INTO memory_hook_deliveries(identity,receipt,phase,lane,bindings) VALUES(?,?,'flushed','test',?)",
                           (source,source,json.dumps(binding)))
                db.execute("INSERT INTO memory_hook_spans VALUES(?,?,0,'fact')", (source, source))
        self.retire()
        self.assertEqual(list(hook_delivery._unseen(db,'test','n4',0,'fact')), [])
        self.assertEqual(db.execute('select receipt from memory_hook_spans').fetchall(), [('n4',)])

    def test_b05_duplicate_title_returns_choices_only(self):
        self.note('n1',1,title='n0')
        self.retire()
        result = self.engine.read('n0')
        self.assertNotIn('content', result)
        self.assertEqual({c['permalink'] for c in result['candidates']}, {'main/n0','main/n1'})
        self.assertEqual(self.engine.read('main/n1')['permalink'], 'main/n1')

    def test_b06_owner_release_protects_latest(self):
        plan = self.retire(active_sessions=['s'])
        self.clock[0] += 86400 * 365
        self.assertEqual(len(self.engine.plan(review=self.review(),lane='fast')['candidates']), 4)
        with self.assertRaises(ValueError):
            self.engine.release('s','another-operator','readers done')
        self.engine.release('s',plan['operation_id'],'last reader exited')
        current = self.engine.plan(review=self.review(),lane='fast')
        self.assertEqual(len(current['candidates']), 4)
        self.assertIn('main/n4',current['protected'])

    def test_b06_legacy_session_has_an_explicit_reviewable_exit(self):
        data=self.engine.load()
        data['active_sessions']=['s']
        self.engine.save(data)
        plan=self.engine.plan(review=self.review(),lane='fast')
        self.assertEqual(plan['candidates'],[])
        self.assertIn('s',plan.get('reader_owners',{}))
        self.engine.release('s',plan['reader_owners']['s'][0],'old session finished')
        self.assertEqual(len(self.engine.plan(review=self.review(),lane='fast')['candidates']),4)

    def test_b07_empty_maintenance_reads_no_notes(self):
        with mock.patch.object(self.engine, 'inventory', wraps=self.engine.inventory) as scan:
            self.assertEqual(self.engine.purge()['purged'], 0)
            self.assertEqual(scan.call_count, 0)
