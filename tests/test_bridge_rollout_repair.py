"""Deployment failures use isolated transports and an in-memory scheduler."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'app')]
import adapter_reconcile as sdk
import deployment
import install
import runtime_deployment as rt


class Rollout(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.home = base / 'service'
        self.source = {}
        for i in range(1,5):
            root = self.home if i == 1 else base / str(i)
            self.source[i] = root
            (root/'app').mkdir(parents=True)
            (root/'app/policy.json').write_text(str(i))
            (root/'basic-memory-mcp-bridge.py').write_text(str(i))
        self.transport = self.home/'basic-memory-mcp-bridge.py'

    def deploy(self, n, **options):
        return Path(rt.activate(self.home, self.source[n],transport=self.transport,**options)['receipt'])

    def test_d01_fallback_has_an_independent_owner(self):
        old = self.deploy(2)
        last = self.deploy(3, fallback_source=self.source[4])
        rt.rollback(self.home, last)
        rt.rollback(self.home, last)
        active = Path(rt.pointer(self.home)['receipt'])
        self.assertEqual(json.loads(active.read_text())['source'],str(self.source[4]))
        self.assertEqual((json.loads((self.home/'app/policy.json').read_text()),
                          json.loads(self.transport.read_text())),(4,4))
        with self.assertRaises(ValueError):
            rt.rollback(self.home,old)
        rt.rollback(self.home,active)
        self.assertEqual(json.loads(self.transport.read_text()),2)

    def test_d02_crash_after_replacing_transport_preserves_manual_edit(self):
        real = os.replace
        def crash(src,dst):
            real(src,dst)
            if Path(dst) == self.transport:
                raise KeyboardInterrupt
        with mock.patch.object(os,'replace',crash), self.assertRaises(KeyboardInterrupt):
            self.deploy(2)
        self.transport.write_text('9')
        with self.assertRaises(ValueError):
            rt.rollback(self.home,rt.pointer(self.home)['receipt'])
        self.assertEqual(int(self.transport.read_text()),9)

    def test_d02_partial_restore_can_retry(self):
        receipt = self.deploy(2)
        real = deployment.shutil.copy2
        def partial(src, target, *args, **kwargs):
            Path(target).write_text('0')
            raise OSError('simulated disk-full')
        with mock.patch.object(deployment.shutil,'copy2',partial), self.assertRaises(rt.UpgradeFailure):
            rt.rollback(self.home, receipt)
        self.assertEqual(int(self.transport.read_text()),2)
        rt.rollback(self.home,receipt)
        self.assertEqual(int(self.transport.read_text()),1)

    def test_d03_resume_original_schedule_and_preserve_disabled(self):
        args = SimpleNamespace(home=self.home,already_stopped=False,runtime_restore=self.deploy(2))
        state = ['Running']
        starts = []
        def schedule(script):
            if 'Disable-ScheduledTask' in script:
                state[0]='Disabled'
            if 'Enable-ScheduledTask' in script:
                state[0]='Ready'
            if 'Start-ScheduledTask' in script:
                starts.append(1)
                state[0]='Running'
            return state[0]
        with mock.patch.object(install,'SERVICE',self.home), mock.patch.object(install,'powershell',schedule):
            with mock.patch.object(rt,'restore',side_effect=PermissionError), self.assertRaises(rt.UpgradeFailure):
                rt.run(args)
            self.assertEqual(state[0],'Disabled')
            rt.run(args)
            self.assertEqual(starts,[1])
            state[0]='Disabled'
            args.runtime_restore=self.deploy(3)
            rt.run(args)
            self.assertEqual(state[0],'Disabled')

    def test_d05_partial_sdk_update_is_reverted(self):
        pkg=self.home/'pkg'
        (pkg/'mcp/tools').mkdir(parents=True)
        (pkg/'cli/commands').mkdir(parents=True)
        (pkg/'cli/commands/hook.py').write_text('pass')
        originals={}
        for module,name in sdk.TARGETS.items():
            path=pkg/'mcp/tools'/(module+'.py')
            originals[path]=f'async def {name}(query,page,page_size,identifier,project,output_format,content): return 8'
            path.write_text(originals[path])
        replace=sdk.replace
        def locked(path,*args):
            if path.name == 'write.py':
                raise PermissionError('busy')
            return replace(path,*args)
        with mock.patch.object(sdk,'replace',locked):
            failed=sdk.reconcile(self.home,pkg,[])
        self.assertTrue(failed['blocked'])
        self.assertEqual(failed['changed'],[])
        self.assertTrue(all(path.read_text()==old for path,old in originals.items()))
        self.assertFalse(sdk.reconcile(self.home,pkg,[])['blocked'])

    def test_b09_release_identifies_selected_source_and_companion(self):
        def active_release():
            path = Path(rt.pointer(self.home)['receipt'])
            return json.loads(path.read_text(encoding='utf-8'))['release']

        for index, companion in ((2, 'rail-stable'), (3, 'rail-next')):
            (self.source[index]/'requirements.txt').write_text(
                f'contextrail @ git+https://example.org/rail.git@{companion}\n')
            receipt = self.deploy(index)
            self.assertEqual(active_release()['rail_revision'], companion)
        rt.rollback(self.home, receipt)
        self.assertEqual(active_release()['rail_revision'], 'rail-stable')
        self.assertEqual(json.loads(self.transport.read_text()), 2)

        result=rt.activate(self.home,ROOT)
        record=json.loads(Path(result['receipt']).read_text(encoding='utf-8'))
        self.assertTrue(record.get('release',{}).get('revision'))
        self.assertEqual(Path(active_release()['source']), ROOT)
        self.assertTrue(active_release()['rail_revision'])
        rt.rollback(self.home, Path(result['receipt']))
        self.assertEqual(active_release()['rail_revision'], 'rail-stable')
