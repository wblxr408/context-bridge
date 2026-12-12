"""Catalog consumers across a live WAL writer and earlier database layouts."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from admission_fixture import admit_note
from memory_runtime import MemoryRuntime, markdown, parse_note, tokens
from note_catalog import NoteCatalog


class CatalogOwner(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = Path(folder.name) / 'state.sqlite'
        self.vault = Path(folder.name) / 'vault'
        self.vault.mkdir()
        self.source = self.vault / 'refund.md'
        self.source.write_text(markdown({'title': 'refund', 'permalink': 'main/refund',
                                         'scope': 'D:/billing'}, 'ORBIT refunds require approval.'),
                               encoding='utf-8')

    def test_attaching_during_scan_reads_committed_version_until_removal_commits(self):
        with closing(MemoryRuntime(self.vault, self.db_path, use_models=False, catalog_events=True)) as owner:
            admit_note(owner, self.source)
            owner.catalog_reconcile()
            published = owner.source_bindings(['main/refund'])
            revision = owner.catalog.revision()
            self.assertEqual([item['source'] for item in published], ['main/refund'])
            with closing(sqlite3.connect(self.db_path, timeout=0)) as db:
                db.row_factory = sqlite3.Row
                with owner.catalog.transaction():
                    self.source.unlink()
                    owner.catalog_changed(self.source)
                    try:
                        reader = NoteCatalog(db, owner.vault, parse_note, tokens)
                        visible = reader.bindings(['main/refund'])
                    except sqlite3.OperationalError as error:
                        self.fail(f'Cannot read committed source while removal is pending: {error}')
                    self.assertEqual(visible, published)
                    self.assertEqual(reader.revision(), revision)
                self.assertEqual(reader.bindings(['main/refund']), [])
                self.assertNotEqual(reader.revision(), revision)

    def test_legacy_source_keeps_its_version_and_vault_boundary(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('CREATE TABLE memory_catalog_notes(path TEXT PRIMARY KEY, version TEXT NOT NULL, '
                       'note TEXT NOT NULL, event_id TEXT)')
            db.execute('INSERT INTO memory_catalog_notes VALUES(?,?,?,NULL)', (
                self.source.name, 'legacy-version', json.dumps(parse_note(self.source, self.vault), default=str)))
        with closing(MemoryRuntime(self.vault, self.db_path, use_models=False, catalog_events=True)) as owner:
            admit_note(owner, self.source)
            self.assertEqual(owner.source_bindings(['main/refund']), [
                {'path': 'refund.md', 'source': 'main/refund', 'version': 'legacy-version'}])
            rows = owner.recall('ORBIT', scope='D:/billing', mode='text')['results']
            self.assertEqual([row['permalink'] for row in rows], ['main/refund'])
            with closing(sqlite3.connect(self.db_path)) as other:
                with self.assertRaises(ValueError):
                    NoteCatalog(other, owner.vault.parent / 'another-vault', parse_note, tokens)

    def runtime(self):
        instance = MemoryRuntime(self.vault, self.db_path, use_models=False, catalog_events=True)
        self.addCleanup(instance.close)
        instance.db.execute('PRAGMA busy_timeout=0')
        return instance

    def published_owner(self):
        owner = self.runtime()
        admit_note(owner, self.source)
        self.assertTrue(owner.governance('main/refund', refresh=True)['usable_as_current'])
        return owner

    def check_cold_governance(self, owner):
        with owner.catalog.transaction():
            reader = self.runtime()
            try:
                result = reader.governance('main/refund', refresh=True)
            except sqlite3.OperationalError as error:
                self.fail(f'Governance failed on unchanged reviewed evidence: {error}')
            self.assertTrue(result['usable_as_current'])
        return reader

    def test_first_governance_can_verify_unchanged_sources_during_a_writer(self):
        self.check_cold_governance(self.published_owner())

    def test_already_excluded_invalid_document_does_not_block_reviewed_sources(self):
        (self.vault / 'invalid.md').write_text('---\ninvalid: [\n---\n', encoding='utf-8')
        self.check_cold_governance(self.published_owner())

    def test_first_governance_can_read_a_synchronized_retained_event_during_a_writer(self):
        owner = self.published_owner()
        claim = {'subject': 'retries', 'predicate': 'rule', 'value': 'one effect',
                 'quote': 'Use one effect.', 'source': 'user', 'scope': 'D:/billing', 'kind': 'preference'}
        event = owner.retain('billing-event', [claim], {'user': 'Use one effect.', 'final': ''})
        path = self.vault / event['source'].removeprefix('main/')
        admit_note(owner, path)
        self.assertEqual([item['current'] for item in owner.observations()], ['one effect'])
        reader = self.check_cold_governance(owner)
        self.assertEqual([item['current'] for item in reader.observations()], ['one effect'])

    def test_changed_evidence_cannot_reuse_an_approval_when_a_writer_blocks_publication(self):
        owner = self.published_owner()
        reader = self.runtime()
        self.source.write_text(markdown({'title': 'refund', 'permalink': 'main/refund',
                                        'scope': 'D:/billing'}, 'ORBIT refunds no longer require approval.'),
                               encoding='utf-8')
        with owner.catalog.transaction():
            with self.assertRaises(sqlite3.OperationalError):
                reader.governance('main/refund', refresh=True)
        self.assertFalse(reader.governance('main/refund', refresh=True)['usable_as_current'])

    def test_concurrent_notification_during_initial_verification_rechecks_the_source(self):
        owner = self.published_owner()
        reader = self.runtime()
        self.source.write_text(markdown({'title': 'refund', 'permalink': 'main/refund',
                                        'scope': 'D:/billing'}, 'ORBIT replacement awaiting review.'),
                               encoding='utf-8')
        def parse_during_delivery(path, vault):
            reader.catalog.parser = parse_note
            owner.catalog_notify(path)
            return parse_note(path, vault)
        reader.catalog.parser = parse_during_delivery
        try:
            result = reader.governance('main/refund', refresh=True)
        except sqlite3.OperationalError as error:
            self.fail(f'Concurrent source notification prevented governance: {error}')
        self.assertFalse(result['usable_as_current'])
        self.assertEqual(reader.recall('ORBIT', mode='text', scope='D:/billing')['results'], [])

    def test_interrupted_notification_is_consumed_on_next_read_without_old_approval(self):
        owner = self.published_owner()
        reader = self.runtime()
        self.assertTrue(reader.governance('main/refund')['usable_as_current'])
        self.source.write_text(markdown({'title': 'refund', 'permalink': 'main/refund',
                                        'scope': 'D:/billing'}, 'An unreviewed change.'), encoding='utf-8')
        owner.catalog_notify(self.source)
        def interrupt(path, vault):
            reader.catalog.parser = parse_note
            raise RuntimeError('delivery interrupted')
        reader.catalog.parser = interrupt
        with self.assertRaises(RuntimeError):
            reader.governance('main/refund')
        self.assertFalse(reader.governance('main/refund')['usable_as_current'])
