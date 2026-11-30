"""Catalog revisions, source events and fresh governed results in the existing runtime."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime, ConflictError, markdown, parse_note
from admission import review
from admission_fixture import admit_note


class IncrementalCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / 'vault'
        self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, self.root / 'state.sqlite', use_models=False, catalog_events=True)
        self.addCleanup(self.memory.close)

    def source(self, name, text, *, approve=True, **fields):
        path = self.vault / (name + '.md')
        path.write_text(markdown({'title': name, 'permalink': 'main/' + name,
                                 'scope': 'D:/catalog-project', **fields}, text), encoding='utf-8')
        if approve:
            admit_note(self.memory, path)
        self.memory.catalog_changed(path)
        return path

    def recall(self, query='ORBIT', **options):
        return self.memory.recall(query, scope='D:/catalog-project', mode='text', **options)['results']

    def test_revision_stays_small_as_the_vault_grows(self):
        for i in range(24):
            self.source('rule-' + str(i), 'ORBIT rule ' + str(i) + ' preserves its exact original evidence.')
        self.assertEqual(len(self.recall(limit=30)), 24)
        revision = self.memory.query_revision()
        self.assertLessEqual(len(json.dumps(revision).encode('utf-8')), 512,
                             'A revision response must not serialize the complete catalog and governance graph.')

    def test_warm_service_reads_do_not_enumerate_unrelated_vault_directories(self):
        self.source('refund', 'ORBIT refund is idempotent.')
        self.assertIn('idempotent', self.recall()[0]['excerpt'])
        revision = self.memory.query_revision()
        original = Path.rglob
        def no_catalog_walk(path, *args, **kwargs):
            if path == self.vault:
                raise AssertionError('An indexed warm read enumerated the complete vault again.')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'rglob', no_catalog_walk):
            self.assertEqual(self.memory.query_revision(), revision)
            self.assertIn('idempotent', self.recall()[0]['excerpt'])

    def test_changed_and_removed_sources_replace_search_results(self):
        path = self.source('refund', 'ORBIT refund legacy policy.')
        first = self.memory.query_revision()
        self.assertIn('legacy policy', self.recall()[0]['excerpt'])
        self.source('refund', 'ORBIT refund compensation policy.')
        self.assertNotEqual(self.memory.query_revision(), first)
        self.assertIn('compensation policy', self.recall()[0]['excerpt'])
        path.unlink()
        self.memory.catalog_changed(path)
        self.assertEqual(self.recall(), [])

    def test_selected_source_is_revalidated_even_before_its_event_arrives(self):
        path = self.source('refund', 'ORBIT reviewed policy.')
        self.assertIn('reviewed policy', self.recall()[0]['excerpt'])
        path.write_text(markdown({'title': 'refund', 'permalink': 'main/refund',
                                 'scope': 'D:/catalog-project'}, 'ORBIT unreviewed edit.'), encoding='utf-8')
        self.assertEqual(self.recall(), [])
        self.assertIn('unreviewed edit', self.recall(include_history=True)[0]['excerpt'])

    def test_admission_change_invalidates_revision_without_changing_the_file(self):
        path = self.source('refund', 'ORBIT reviewed policy.')
        self.assertTrue(self.recall())
        first = self.memory.query_revision()
        review(self.memory.db, parse_note(path, self.vault), 'rejected', 'D:/catalog-project',
               'The previous conclusion has been withdrawn', {'reason': 'explicit review'})
        self.assertNotEqual(self.memory.query_revision(), first)
        self.assertEqual(self.recall(), [])

    def test_chinese_tokens_retain_exact_source_and_scope(self):
        self.source('支付约束', '退款业务必须幂等，同一业务只产生一次扣款。')
        found = self.recall('退款 幂等')
        self.assertEqual(found[0]['permalink'], 'main/支付约束')
        self.assertIn('只产生一次扣款', found[0]['excerpt'])
        self.assertEqual(self.memory.recall('退款 幂等', scope='D:/other', mode='text')['results'], [])

    def test_temporal_boundary_changes_revision_and_withholds_expired_evidence(self):
        start = datetime.now(timezone.utc)
        expiry = start + timedelta(seconds=5)
        self.source('short-lived', 'ORBIT temporary procedure.', valid_until=expiry.isoformat())
        with patch('note_catalog.utcnow', return_value=start):
            first = self.memory.query_revision()
            self.assertTrue(self.recall())
        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return expiry + timedelta(seconds=1)
        with patch('note_catalog.utcnow', return_value=Later.now()), patch('knowledge_lifecycle.datetime', Later):
            self.assertNotEqual(self.memory.query_revision(), first)
            self.assertEqual(self.recall(), [])
            self.assertIn('temporary procedure', self.recall(include_history=True)[0]['excerpt'])

    def test_other_owner_updates_invalidate_a_warm_reader(self):
        path = self.source('refund', 'ORBIT original reviewed procedure.')
        self.assertTrue(self.recall())
        first = self.memory.query_revision()
        other = MemoryRuntime(self.vault, self.root / 'state.sqlite', use_models=False, catalog_events=True)
        self.addCleanup(other.close)
        path.write_text(markdown({'title': 'refund', 'permalink': 'main/refund', 'scope': 'D:/catalog-project'},
                                 'ORBIT reviewed replacement procedure.'), encoding='utf-8')
        admit_note(other, path)
        other.catalog_changed(path)
        self.assertNotEqual(self.memory.query_revision(), first)
        self.assertIn('replacement procedure', self.recall()[0]['excerpt'])

    def test_reopened_service_reconciles_sources_changed_while_it_was_offline(self):
        path = self.source('refund', 'ORBIT previously reviewed procedure.')
        self.assertTrue(self.recall())
        path.unlink()
        with_memory = MemoryRuntime(self.vault, self.root / 'state.sqlite', use_models=False, catalog_events=True)
        self.addCleanup(with_memory.close)
        self.assertEqual(with_memory.recall('ORBIT', scope='D:/catalog-project', mode='text')['results'], [])

    def test_unwatched_reader_discovers_new_source_without_an_event(self):
        direct = MemoryRuntime(self.vault, self.root / 'state.sqlite', use_models=False)
        self.addCleanup(direct.close)
        self.assertEqual(direct.recall('ORBIT', mode='text')['results'], [])
        path = self.vault / 'new.md'
        path.write_text(markdown({'title': 'new', 'scope': 'D:/catalog-project'},
                                 'ORBIT externally added procedure.'), encoding='utf-8')
        admit_note(direct, path)
        self.assertIn('externally added', direct.recall('ORBIT', mode='text')['results'][0]['excerpt'])

    def test_page_retains_source_binding_and_detects_an_unannounced_source_edit(self):
        path = self.source('refund', 'ORBIT refund has one business effect.')
        page = self.memory.page('refund-rule', 'ORBIT', scope='D:/catalog-project', refresh=True)
        self.assertEqual(page['status'], 'current', page)
        self.assertEqual(page['source_bindings'][0]['source'], 'main/refund')
        self.assertTrue(page['source_bindings'][0]['version'])
        path.write_text(markdown({'title': 'refund', 'scope': 'D:/catalog-project'},
                                 'ORBIT unreviewed replacement.'), encoding='utf-8')
        changed = self.memory.page('refund-rule', 'ORBIT', scope='D:/catalog-project')
        self.assertEqual(changed['status'], 'stale')
        self.assertIsNone(changed['content'])

    def test_prepared_hook_rechecks_its_sources_before_replaying_cached_context(self):
        from memory_integration import prepare_hook
        path = self.source('refund', 'ORBIT refund has one business effect.')
        payload = {'session_id': 'catalog-chat', 'cwd': 'D:/catalog-project', 'prompt': 'ORBIT'}
        first = prepare_hook(self.memory, payload)
        self.assertIn('one business effect', first['output']['hookSpecificOutput']['additionalContext'])
        path.write_text(markdown({'title': 'refund', 'scope': 'D:/catalog-project'},
                                 'ORBIT unreviewed replacement.'), encoding='utf-8')
        self.assertEqual(prepare_hook(self.memory, payload)['output'], {})

    def test_existing_event_identity_is_protected_when_derived_catalog_is_rebuilt(self):
        claim = {'subject': 'refund', 'predicate': 'rule', 'value': 'one effect',
                 'quote': 'Use one effect.', 'source': 'user', 'scope': 'D:/catalog-project', 'kind': 'preference'}
        self.memory.retain('refund-event', [claim], {'user': 'Use one effect.', 'final': ''})
        rebuilt = MemoryRuntime(self.vault, self.root / 'rebuilt.sqlite', use_models=False, catalog_events=True)
        self.addCleanup(rebuilt.close)
        changed = {**claim, 'value': 'two effects', 'quote': 'Use two effects.'}
        with self.assertRaises(ConflictError):
            rebuilt.retain('refund-event', [changed], {'user': 'Use two effects.', 'final': ''})

    def test_exact_retain_retry_does_not_invalidate_delivered_source_versions(self):
        claim = {'subject': 'refund', 'predicate': 'rule', 'value': 'one effect',
                 'quote': 'Use one effect.', 'source': 'user', 'scope': 'D:/catalog-project', 'kind': 'preference'}
        self.memory.retain('refund-event', [claim], {'user': 'Use one effect.', 'final': ''})
        before = self.memory.query_revision()
        retry = self.memory.retain('refund-event', [claim], {'user': 'Use one effect.', 'final': ''})
        self.assertTrue(retry['duplicate'])
        self.assertEqual(self.memory.query_revision(), before)

    def test_malformed_unreviewed_event_cannot_disable_other_current_knowledge(self):
        self.source('valid', 'ORBIT valid refund rule.')
        self.source('malformed', 'Unreviewed malformed event.', approve=False,
                    memory_event='bad-event', memory_payload={'claims': 3})
        self.assertEqual(self.recall()[0]['permalink'], 'main/valid')

    def test_mutating_a_returned_receipt_cannot_poison_the_next_citation(self):
        self.source('refund', 'ORBIT reviewed rule.')
        first = self.recall()[0]
        first['evidence_sources'].append('main/forged')
        first['governance']['source'] = 'main/forged'
        second = self.recall()[0]
        self.assertEqual(second['evidence_sources'], ['main/refund'])
        self.assertEqual(second['governance']['source'], 'main/refund')

    def test_removed_duplicate_proof_is_not_cited_before_its_event_arrives(self):
        self.source('older', 'ORBIT one exact reviewed assertion.')
        self.source('newer', 'ORBIT one exact reviewed assertion.')
        first = self.recall()[0]
        self.assertEqual(set(first['evidence_sources']), {'main/older', 'main/newer'})
        # Remove whichever proof is not the representative selected for the answer.
        removed = self.vault / ('newer.md' if first['path'] == 'older.md' else 'older.md')
        removed.unlink()
        second = self.recall()[0]
        self.assertNotIn('main/' + removed.stem, second['evidence_sources'])

    def test_same_size_edit_with_preserved_timestamp_cannot_reuse_source_admission(self):
        path = self.source('refund', 'ORBIT reviewed policy.')
        self.assertTrue(self.recall())
        before = path.stat()
        path.write_text(path.read_text(encoding='utf-8').replace('reviewed', 'unvetted'), encoding='utf-8')
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.recall(), [])
        self.assertIn('unvetted', self.recall(include_history=True)[0]['excerpt'])

    def test_unowned_markdown_payload_does_not_create_a_managed_event(self):
        claim = {'subject': 'refund', 'predicate': 'rule', 'value': 'one effect', 'quote': 'Use one effect.',
                 'source': 'user', 'scope': 'D:/catalog-project', 'kind': 'preference'}
        self.source('external-payload', 'Use one effect.', memory_event='outside',
                    memory_payload={'claims': [claim], 'sources': {'user': 'Use one effect.'},
                                    'occurred_at': '2026-11-30T00:00:00+00:00'})
        self.assertEqual(self.memory.observations('D:/catalog-project'), [])

    def test_invalid_query_is_rejected_before_touching_vault_sources(self):
        with patch.object(Path, 'rglob', side_effect=AssertionError('Invalid input reached the source filesystem')):
            with self.assertRaises(ValueError):
                self.memory.recall('')
