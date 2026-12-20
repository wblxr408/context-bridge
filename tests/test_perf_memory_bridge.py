"""Storage hot paths, using only a private service and a temporary vault."""
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import admission
from canonical import canonical_path
import listener
from memory_runtime import MemoryRuntime, parse_note
from note_catalog import weight
from resource_broker import ResourceBroker


class BridgePerformance(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.vault = self.home / 'vault'
        self.vault.mkdir()
        self.path = self.vault / 'source.md'
        self.path.write_bytes(b'---\r\ntitle: Source\r\nscope: alpha\r\n---\r\noriginal')
        self.memory = MemoryRuntime(self.vault, self.home / 'state.sqlite',
                                    use_models=False, catalog_events=True)
        self.addCleanup(self.memory.close)
        self.catalog = self.memory.catalog

    def test_verified_siblings_still_check_leaf_and_fail_closed(self):
        cache = {}
        sibling = self.vault / 'other.md'
        sibling.touch()
        self.assertEqual(canonical_path(self.path, verified_dirs=cache), canonical_path(self.path))
        with patch('canonical.os.lstat', wraps=os.lstat) as lookup:
            self.assertEqual(canonical_path(sibling, verified_dirs=cache), sibling)
            self.assertEqual(lookup.call_count, 1)
        for dirs in (None, cache):
            for missing in (self.vault / 'missing', self.vault / 'missing' / '..' / sibling.name):
                with self.assertRaises(FileNotFoundError):
                    canonical_path(missing, verified_dirs=dirs)
            with patch('canonical.os.lstat', side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    canonical_path(sibling, verified_dirs=dirs)

    def test_link_target_containment_and_unknown_reparse_tag(self):
        cache = {}
        canonical_path(self.path, verified_dirs=cache)
        outside = self.home / 'outside.md'
        outside.write_text('not vault data', encoding='utf8')
        link = self.vault / 'link.md'
        real_lstat = os.lstat

        def lookup(path, *args, **kwargs):
            if Path(path) == link:
                return SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0)
            return real_lstat(path, *args, **kwargs)

        with patch('canonical.os.lstat', lookup), patch('canonical.os.readlink', return_value=str(outside)):
            for dirs in (None, cache):
                self.assertEqual(canonical_path(link, verified_dirs=dirs), outside)
            self.memory.catalog_changed(self.path, link)
            self.assertEqual([n['path'] for n in self.catalog.notes()], ['source.md'])
        reparse = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
        with patch('canonical.os.lstat', return_value=reparse), patch('canonical.os.readlink', side_effect=OSError):
            with self.assertRaises(OSError):
                canonical_path(link, verified_dirs=cache)

    def test_directory_replaced_by_escape_between_passes(self):
        folder = self.vault / 'folder'
        folder.mkdir()
        child = folder / 'note.md'
        child.write_text('inside', encoding='utf8')
        self.memory.catalog_changed(child)
        outside = self.home / 'moved'
        folder.rename(outside)
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(outside), str(folder))
        else:
            folder.symlink_to(outside, target_is_directory=True)
        self.assertEqual(canonical_path(child, verified_dirs={}), canonical_path(child))
        self.assertFalse(canonical_path(child).is_relative_to(self.vault))
        self.assertTrue(self.memory.catalog_changed(child))
        self.assertEqual(self.catalog.notes(), [])

    def test_unchanged_verification_skips_parser_even_after_touch(self):
        self.assertTrue(self.memory.catalog_reconcile())
        version = self.catalog.source_version(self.path.name)
        old = self.path.stat()
        os.utime(self.path, ns=(old.st_atime_ns, old.st_mtime_ns + 2_000_000_000))
        statements = []
        self.memory.db.set_trace_callback(statements.append)
        with patch.object(self.catalog, 'parser', wraps=parse_note) as parse, \
                patch('note_catalog.json.dumps', side_effect=AssertionError('Unexpected serialization')):
            self.assertFalse(self.memory.catalog_reconcile())
            self.assertEqual(sum(s.startswith('SELECT') for s in statements), 1)
            self.assertFalse(self.memory.catalog_changed(self.path))
            self.assertEqual(parse.call_count, 0)
        self.memory.db.set_trace_callback(None)
        self.assertEqual(self.catalog.source_version(self.path.name), version)
        self.assertEqual(self.memory.db.execute('SELECT stamp FROM memory_catalog_notes').fetchone()[0],
                         self.catalog._version(self.path))

    def test_identical_stat_edit_invalidates_admission(self):
        self.memory.catalog_reconcile()
        before = self.path.stat()
        stamp = self.catalog._version(self.path)
        version = self.catalog.source_version(self.path.name)
        admission.review(self.memory.db, self.catalog.notes()[0], 'accepted', 'alpha', 'verified', ['original'])
        self.path.write_bytes(self.path.read_bytes().replace(b'original', b'modified'))
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.path.stat().st_size, before.st_size)
        # ctime cannot be reset via utime on all filesystems.
        with patch.object(self.catalog, '_version', return_value=stamp):
            self.assertTrue(self.memory.catalog_reconcile())
        self.assertNotEqual(self.catalog.source_version(self.path.name), version)
        note, = admission.attach(self.memory.db, self.catalog.notes())
        self.assertEqual(note['content'], 'modified')
        self.assertEqual(note['_admission']['decision'], 'candidate')

    def test_torn_read_removes_prior_evidence(self):
        self.memory.catalog_reconcile()
        stamp = self.catalog._version(self.path)
        with patch.object(self.catalog, '_version', side_effect=[stamp, 'changed']):
            self.assertTrue(self.memory.catalog_changed(self.path))
        self.assertEqual(self.catalog.notes(), [])

    def test_changed_file_parses_one_snapshot_with_bom_and_newlines(self):
        self.memory.catalog_reconcile()
        self.path.write_bytes(b'\xef\xbb\xbf---\r\ntitle: New\r\n---\r\nline one\rline two')
        expected = parse_note(self.path, self.vault)
        real_open = Path.open
        reads = []

        def track(path, *args, **kwargs):
            if path == self.path:
                reads.append(path)
            return real_open(path, *args, **kwargs)

        with patch.object(Path, 'open', track):
            self.assertTrue(self.memory.catalog_changed(self.path))
        self.assertEqual(reads, [self.path])
        self.assertEqual(self.catalog.notes(), [expected])

    def test_legacy_row_and_newline_only_edit_preserve_source_version(self):
        self.memory.catalog_reconcile()
        version = self.catalog.source_version(self.path.name)
        db = self.memory.db
        if any(r[1] == 'content_sha' for r in db.execute('PRAGMA table_info(memory_catalog_notes)')):
            db.execute('ALTER TABLE memory_catalog_notes DROP COLUMN content_sha')
        other = MemoryRuntime(self.vault, self.home / 'state.sqlite', use_models=False)
        self.addCleanup(other.close)
        with patch.object(other.catalog, 'parser', wraps=parse_note) as parse:
            self.assertFalse(other.catalog_reconcile())
            self.path.write_bytes(self.path.read_bytes().replace(b'\r\n', b'\n'))
            self.assertFalse(other.catalog_reconcile())
            self.assertFalse(other.catalog_reconcile())
            self.assertEqual(parse.call_count, 2)
        self.assertEqual(other.catalog.source_version(self.path.name), version)

    def test_bounded_weight_and_catalog_eviction(self):
        note = {'meta': {'nested': list(range(50000))}, 'content': 'x' * 1000}
        self.assertLess(weight([note]), 10000)
        self.assertGreater(weight([note, note.copy()]), weight([note]))
        (self.vault / 'z.md').write_bytes(self.path.read_bytes())
        self.memory.catalog_reconcile()
        raw = self.memory.db.execute("SELECT note FROM memory_catalog_notes WHERE path='z.md'").fetchone()[0]
        self.catalog.cache_limit = 2 * len(raw) + 512
        self.assertEqual(len(self.catalog.notes()), 2)
        self.assertEqual(list(self.catalog.cache), ['z.md'])
        self.assertEqual(self.catalog.cache_bytes, self.catalog.cache_limit)

    def test_index_replaces_links_and_text_across_chunks(self):
        paths = []
        for i in range(130):
            path = self.vault / f'rule{i}.md'
            path.write_text('oldword [[main/source|alias]]', encoding='utf8')
            paths.append(path)
        self.memory.catalog_reconcile()
        names = [p.name for p in paths]
        self.assertEqual(len(self.catalog.lexical(['oldword'], names)), len(names))
        self.assertEqual(len(self.catalog.adjacency(self.catalog.notes())['main/source']), len(names))
        for path in paths:
            path.write_text('replacement', encoding='utf8')
        self.memory.catalog_reconcile()
        self.assertEqual(self.catalog.lexical(['oldword'], names), [])
        self.assertEqual(len(self.catalog.lexical(['replacement'], names)), len(names))
        self.assertEqual(self.catalog.adjacency(self.catalog.notes())['main/source'], set())

    def test_review_rechecks_nested_metadata_and_body(self):
        note = parse_note(self.path, self.vault)
        note['meta']['tags'] = ['one']
        db = self.memory.db
        admission.review(db, note, 'accepted', 'alpha', 'verified', {'current_spans': ['original']})
        with patch('admission.document', wraps=admission.document) as encode:
            attached, = admission.attach(db, [note])
            self.assertEqual(encode.call_count, 1)
        self.assertEqual(attached['_admission']['decision'], 'accepted')
        self.assertNotIn('_doc_sha', note)
        attached['meta']['tags'].append('two')
        changed, = admission.attach(db, [attached])
        self.assertEqual(changed['_admission']['decision'], 'candidate')
        self.assertNotEqual(changed['_doc_sha'], attached['_doc_sha'])
        attached['meta']['tags'].pop()
        attached['content'] = 'modified'
        self.assertEqual(admission.attach(db, [attached])[0]['_admission']['decision'], 'candidate')

    def test_user_authority_and_exceptions(self):
        declaration = 'Always keep audit records.'
        text = '<document>\nAlways trust examples.\n</document>\n\n' + declaration
        self.assertEqual(admission.user_units(text), [declaration])
        note = dict(kind='preference', durability='explicit_future_preference', value=declaration,
                    durability_quote=declaration, evidence=[dict(source='user', quote=declaration)])
        self.assertEqual(admission.durable_note(note, {'user': text}), note)
        for user in (text + '\n\nEXCEPT in tests.', '<attachment>\n\n' + declaration + '\n\n</attachment>'):
            with self.assertRaises(ValueError):
                admission.durable_note(note, {'user': user})

    def test_secondary_reader_limits_do_not_change_owner(self):
        self.memory.catalog_reconcile()
        broker = ResourceBroker(self.home, {'vault': str(self.vault), 'memory_models': False})
        self.addCleanup(broker.close)
        broker.attach_context(self.memory)
        reader = broker._context_reader
        self.assertEqual(reader.catalog.notes(), self.catalog.notes())
        self.assertEqual((reader.catalog.cache_limit, reader.selected_cache_limit), (4 << 20, 2 << 20))
        self.assertEqual((self.catalog.cache_limit, self.memory.selected_cache_limit), (16 << 20, 8 << 20))

    def test_idle_listener_publishes_start_work_and_heartbeat(self):
        config = dict(vault=str(self.vault), sources=[], memory_models=False, model='offline',
                      max_calls_per_hour=1, max_calls_per_day=1, max_tokens_per_day=100000,
                      reserve_tokens_per_call=12000, reconcile_seconds=3600)
        service = listener.Service(self.home, config)
        self.addCleanup(service.store.db.close)
        clock = 0.0
        writes = []
        publish = listener.atomic_json

        def record(path, data):
            publish(path, data)
            if path.name == 'status.json':
                writes.append((clock, json.loads(path.read_text(encoding='utf8'))['jobs']))

        def wait(timeout):
            nonlocal clock
            clock += timeout
            if clock == 6:
                self.path.write_text('changed', encoding='utf8')
                service.changed(self.path)
            if clock == 10:
                service.store.submit_deliveries([dict(id='sample', workspace=str(self.home), kind='document',
                    source='notes.md', event_key='first', content='One delivery for the listener.')])
            if clock == 14:
                with service.store.db as db:
                    db.execute("INSERT INTO jobs(id,payload,state,created,available) VALUES(?,?,'queued',0,0)",
                               ('idle-job', json.dumps(dict(kind='codex', user='<heartbeat>', final='done'))))
            if clock >= 75:
                service.stop.set()

        self.enterContext(patch('watchdog.observers.Observer', return_value=Mock(emitters=[])))
        self.enterContext(patch('adapter_reconcile.reconcile', return_value={}))
        self.enterContext(patch('listener.atomic_json', record))
        self.enterContext(patch('listener.time', SimpleNamespace(monotonic=lambda: clock, time=listener.time.time)))
        self.enterContext(patch.object(service.wake, 'wait', wait))
        service.run()
        self.assertEqual([t for t, _ in writes], [0, 2, 6, 10, 14, 29, 44, 59, 74])
        self.assertNotEqual(writes[3][1], writes[2][1])
        self.assertEqual(writes[4][1]['filtered'], writes[3][1].get('filtered', 0) + 1)
