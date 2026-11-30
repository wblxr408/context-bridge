"""Optional memory delivery is scoped, retryable, and acknowledged after transport."""
import json
import io
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from memory_runtime import MemoryRuntime, markdown
import memory_integration as integration
from admission_fixture import admit_note


class HookDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / 'vault'
        self.vault.mkdir()
        self.memory = MemoryRuntime(self.vault, self.root / 'state.sqlite', use_models=False)
        self.addCleanup(self.memory.close)
        self.payload = {'session_id': 'one-chat', 'task_id': 'refund-task',
                        'context_generation': 'generation-1', 'cwd': 'D:/refund-app',
                        'prompt': 'ORBIT refund'}
        self.source = self.vault / 'refund.md'
        self.write('ORBIT refund must have one business effect.')
        self.lookups = 0
        real = self.memory.recall
        def counted(*args, **kwargs):
            self.lookups += 1
            return real(*args, **kwargs)
        self.memory.recall = counted

    def write(self, text):
        self.source.write_text(markdown({'title': 'Refund', 'scope': 'D:/refund-app',
                                        'permalink': 'main/refund'}, text), encoding='utf-8')
        admit_note(self.memory, self.source)

    def prepare(self, **changes):
        payload = {**self.payload, **changes}
        return integration.prepare_hook(self.memory, payload)

    def flush(self, prepared):
        receipt = prepared['receipt']
        if receipt is not None:
            integration.acknowledge_hook(self.memory, receipt)

    def context(self, prepared):
        return prepared['output'].get('hookSpecificOutput', {}).get('additionalContext', '')

    def test_flushed_duplicate_skips_recall_and_does_not_repeat_context(self):
        first = self.prepare()
        self.assertIn('one business effect', self.context(first))
        self.flush(first)
        second = self.prepare()
        self.assertEqual(second['output'], {})
        self.assertEqual(self.lookups, 1, 'A delivered duplicate must stop before another expensive recall.')

    def test_prepared_but_unflushed_output_remains_retryable_without_another_recall(self):
        first = self.prepare()
        retry = self.prepare()
        self.assertEqual(self.context(retry), self.context(first))
        self.assertIn('one business effect', self.context(retry))
        self.assertEqual(self.lookups, 1)
        self.flush(retry)
        self.assertEqual(self.prepare()['output'], {})

    def test_new_task_or_context_generation_receives_its_own_context(self):
        first = self.prepare()
        self.flush(first)
        for changes in ({'task_id': 'another-task'}, {'context_generation': 'generation-2'}):
            next_turn = self.prepare(**changes)
            self.assertIn('one business effect', self.context(next_turn))
            self.flush(next_turn)

    def test_source_change_invalidates_the_delivered_context(self):
        self.flush(self.prepare())
        self.write('ORBIT refund has a newly reviewed compensation rule.')
        updated = self.prepare()
        self.assertIn('newly reviewed compensation', self.context(updated))
        self.assertNotIn('one business effect', self.context(updated))
        self.assertEqual(self.lookups, 2)

    def test_flushed_source_is_removed_from_a_partially_overlapping_answer(self):
        other=self.vault/'credits.md'
        other.write_text(markdown({'title':'Credits','scope':self.payload['cwd'],'permalink':'main/credits'},
                                  'Settlement credits require ledger review.'),encoding='utf-8')
        admit_note(self.memory,other)
        first=self.prepare()
        self.flush(first)
        overlap=self.prepare(prompt='"ORBIT" OR "Settlement"')
        self.assertIn('ledger review',self.context(overlap))
        self.assertNotIn('one business effect',self.context(overlap))
        self.assertEqual(self.context(self.prepare(prompt='"ORBIT" OR "Settlement"')),self.context(overlap))
        self.flush(overlap)
        fresh=self.prepare(prompt='"ORBIT" OR "Settlement"',context_generation=2)
        self.assertIn('one business effect',self.context(fresh))
        self.assertIn('ledger review',self.context(fresh))

    def test_overlapping_excerpts_preserve_the_undelivered_literal_suffix(self):
        body='alpha ' + 'abc ' * 235 + 'overlap proof ' + 'xyz ' * 85 + 'omega remaining evidence.'
        self.write(body)
        first=self.prepare(prompt='alpha')
        self.assertIn('overlap proof',self.context(first))
        self.assertNotIn('remaining evidence',self.context(first))
        self.flush(first)
        second=self.prepare(prompt='omega')
        self.assertIn('remaining evidence',self.context(second))
        self.assertIn('main/refund',self.context(second))
        self.assertNotIn('overlap proof',self.context(second))

    def test_prepared_answer_is_trimmed_after_another_receipt_flushes(self):
        both=self.prepare(prompt='"ORBIT" OR "unseen"')
        first=self.prepare()
        self.assertIn('one business effect',self.context(both))
        self.flush(first)
        self.assertEqual(self.prepare(prompt='"ORBIT" OR "unseen"')['output'],{})

    def test_changed_prompt_does_not_repeat_identical_already_delivered_evidence(self):
        self.flush(self.prepare())
        second = self.prepare(prompt='ORBIT refund review')
        self.assertEqual(second['output'], {})
        self.assertEqual(self.lookups, 2, 'A new query can search, but identical evidence must not be injected twice.')

    def test_unrelated_catalog_change_does_not_redeliver_an_unchanged_source(self):
        self.flush(self.prepare())
        foreign = self.vault / 'another-project.md'
        for change in range(2):
            foreign.write_text(markdown({'title': 'Other project', 'scope': 'D:/other',
                                         'permalink': 'main/other'}, 'ORBIT refund has another rule: '+str(change)), encoding='utf-8')
            admit_note(self.memory, foreign)
            suppressed = self.prepare()
            self.assertEqual(suppressed['output'], {},
                             'Another project changing must not cause duplicate injection of the same original evidence.')
            self.flush(suppressed)
        # Identical displayed words from a new reviewed source version still need
        # fresh delivery: suppression must bind the actual original, not just text.
        self.source.write_text(markdown({'title': 'Refund', 'scope': 'D:/refund-app',
                                         'permalink': 'main/refund', 'source_revision': 2},
                                        'ORBIT refund must have one business effect.'), encoding='utf-8')
        admit_note(self.memory, self.source)
        self.assertIn('one business effect', self.context(self.prepare()))

    def test_failed_recall_does_not_poison_the_next_attempt(self):
        original = self.memory.recall
        def fail(*args, **kwargs):
            raise TimeoutError('Retrieval deadline exceeded')
        self.memory.recall = fail
        with self.assertRaises(TimeoutError):
            self.prepare()
        self.memory.recall = original
        self.assertIn('one business effect', self.context(self.prepare()))

    def register_cli_session(self):
        from listener import Store
        store=Store(self.root)
        self.addCleanup(store.db.close)
        transcript=self.root/'chat.jsonl'
        record={'type':'session_meta','payload':{'id':self.payload['session_id'],'cwd':self.payload['cwd']}}
        transcript.write_text(json.dumps(record)+'\n',encoding='utf-8')
        store.ingest(transcript,'codex')
        return store,transcript

    def test_cli_acknowledges_only_after_emitting_business_context(self):
        self.register_cli_session()
        (self.root / 'config.json').write_text(json.dumps({'vault': str(self.vault), 'memory_models': False}), encoding='utf-8')
        command = [sys.executable, '-X', 'utf8', str(ROOT / 'app/memory_cli.py'), 'hook', '--home', str(self.root)]
        first = subprocess.run(command, input=json.dumps(self.payload), capture_output=True,
                               text=True, encoding='utf-8', timeout=15)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn('one business effect', json.loads(first.stdout)['hookSpecificOutput']['additionalContext'])
        second = subprocess.run(command, input=json.dumps(self.payload), capture_output=True,
                                text=True, encoding='utf-8', timeout=15)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout), {})

    def test_codex_cli_resets_only_for_its_own_native_compaction(self):
        store,transcript = self.register_cli_session()
        (self.root/'config.json').write_text(json.dumps({'vault':str(self.vault),'memory_models':False}),encoding='utf-8')
        def record(path, kind, payload, ingest=True):
            with path.open('a',encoding='utf-8') as stream:
                stream.write(json.dumps({'type':kind,'payload':payload})+'\n')
            if ingest:store.ingest(path,'codex')
        def submit(**changes):
            payload = {'session_id':'one-chat','cwd':'D:/refund-app','prompt':'ORBIT refund',
                       'transcript_path':str(transcript),**changes}
            completed=subprocess.run([sys.executable,'-X','utf8',str(ROOT/'app/memory_cli.py'),
                'hook','--home',str(self.root)],input=json.dumps(payload),capture_output=True,
                text=True,encoding='utf-8',timeout=15,check=True)
            return json.loads(completed.stdout).get('hookSpecificOutput',{}).get('additionalContext','')

        self.assertIn('one business effect',submit())
        self.assertEqual(submit(),'')
        for file,session,cwd in [('other-session','other','D:/refund-app'),('other-workspace','one-chat','D:/other')]:
            path=self.root/(file+'.jsonl')
            record(path,'session_meta',{'id':session,'cwd':cwd})
            record(path,'compacted',{'window_id':'elsewhere'})
        self.assertEqual(submit(),'')
        record(transcript,'compacted',{'window_id':'first'})
        with self.subTest('indexed native compaction'):
            self.assertIn('one business effect',submit())
        self.assertEqual(submit(),'')
        record(transcript,'compacted',{'window_id':'second'},ingest=False)
        with self.subTest('listener has not committed the new event'):
            self.assertIn('one business effect',submit())
        with self.subTest('native payload cannot choose the delivery generation'):
            store.ingest(transcript,'codex')
            submit()
            self.assertEqual(submit(task_id='other-task',context_generation=999),'')
        with self.subTest('unindexed session never inherits an older flush'):
            self.assertIn('one business effect',submit(session_id='not-yet-indexed'))
            self.assertIn('one business effect',submit(session_id='not-yet-indexed'))

    def test_failed_stdout_delivery_can_be_retried_with_the_prepared_evidence(self):
        import memory_cli
        self.register_cli_session()
        (self.root / 'config.json').write_text(json.dumps({'vault': str(self.vault), 'memory_models': False}), encoding='utf-8')
        class DisconnectedOutput:
            def write(self, value):
                raise BrokenPipeError('Hook consumer disconnected')
        with patch.object(sys, 'argv', ['memory_cli.py', 'hook', '--home', str(self.root)]), \
                patch.object(sys, 'stdin', io.StringIO(json.dumps(self.payload))), \
                patch.object(sys, 'stdout', DisconnectedOutput()):
            with self.assertRaises(BrokenPipeError):
                memory_cli.main()
        retry = self.prepare(_native_codex_hook=True,task_id=None)
        self.assertIn('one business effect', self.context(retry))
        self.assertEqual(self.lookups, 0, 'Transport failure should reuse prepared evidence, not repeat retrieval.')

    def test_unscoped_request_cannot_emit_project_memory(self):
        unscoped = self.prepare(cwd=None)
        self.assertEqual(unscoped['output'], {})
        self.assertEqual(self.lookups, 0)

    def test_optional_context_obeys_utf8_byte_budget_without_cutting_the_citation(self):
        self.write('ORBIT refund 必须保留完整出处。' + '规则说明。' * 900)
        prepared = self.prepare()
        context = self.context(prepared)
        self.assertLessEqual(len(context.encode('utf-8')), 3072)
        self.assertIn('main/refund', context)
        self.assertNotIn('\ufffd', context)

    def test_tiny_body_allowance_cannot_overrun_the_budget_with_a_truncation_marker(self):
        from hook_delivery import prepare
        full = self.context(self.prepare())
        citation_prefix = full.rsplit('\n', 1)[0] + '\n'
        budget = len(citation_prefix.encode('utf-8')) + 1
        bounded = prepare(self.memory, self.payload, max_bytes=budget)
        self.assertLessEqual(len(self.context(bounded).encode('utf-8')), budget)
