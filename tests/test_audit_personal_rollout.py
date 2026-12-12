"""Recovery across adapter, runtime and scheduler ownership boundaries."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

import test_bridge_rollout_repair as fixture

rt, sdk, install = fixture.rt, fixture.sdk, fixture.install


class Recovery(TestCase):
    def setUp(self):
        self.f = fixture.Rollout()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.home = self.f.home
        self.state = 'Running'
        self.starts = 0
        for p in (mock.patch.object(install,'SERVICE',self.home),mock.patch.object(install,'powershell',self.schedule)):
            p.start()
            self.addCleanup(p.stop)

    def schedule(self,command):
        if 'Disable-ScheduledTask' in command:self.state = 'Disabled'
        if 'Enable-ScheduledTask' in command:self.state = 'Ready'
        if 'Start-ScheduledTask' in command:
            self.state = 'Running'
            self.starts += 1
        return self.state

    def policy(self):
        return (json.loads((self.home/'app/policy.json').read_text()),int(self.f.transport.read_text()))

    def checkpoint_clients(self):
        roots=[]
        for folder in ('.codex','.agents'):
            root = self.home/'user'/folder/'skills/context-bridge'
            roots.append(root)
            self.replace_policies(root,1)
            self.policy_module(root,'local.py',71)
        for revision in (2,3,4):
            self.replace_policies(self.f.source[revision]/'context-bridge',revision)
        return roots

    def policy_module(self,root,module,scale):
        (root/'scripts').mkdir(parents=True,exist_ok=True)
        (root/'scripts'/module).write_text(f'def quantity(n): return {scale} * n\n')

    def replace_policies(self,root,scale):
        self.policy_module(root,'requirements.py',scale)
        self.policy_module(root,'retention.py',scale+10)

    def apply_policies(self,root):
        def consume(module):
            namespace = {}
            exec((root/'scripts'/module).read_text(),namespace)
            return namespace['quantity'](3)
        return tuple(consume(module) for module in ('requirements.py','retention.py','local.py'))

    def select(self,version,roots,**options):
        try:return self.f.deploy(version,checkpoint_roots=roots,**options)
        except TypeError as exc:self.fail(f'Cannot deploy handoff policies with this runtime: {exc}')

    def test_b09_handoff_policies_and_fallback_travel_with_runtime(self):
        roots = self.checkpoint_clients()
        first = self.select(2,roots)
        second = self.select(3,roots,fallback_source=self.f.source[4])
        for root in roots:self.assertEqual(self.apply_policies(root),(9,39,213))
        self.policy_module(roots[0],'local.py',73)
        rt.rollback(self.home,second)
        self.assertEqual([self.apply_policies(r) for r in roots],[(12,42,219),(12,42,213)])
        rt.rollback(self.home,rt.pointer(self.home)['receipt'])
        self.assertEqual([self.apply_policies(r) for r in roots],[(6,36,219),(6,36,213)])
        rt.rollback(self.home,first)
        self.assertEqual([self.apply_policies(r) for r in roots],[(3,33,219),(3,33,213)])

    def test_b09_manual_script_change_pauses_restore(self):
        roots = self.checkpoint_clients()
        receipt = self.select(2,roots)
        self.policy_module(roots[1],'retention.py',99)
        with self.assertRaises(ValueError):rt.rollback(self.home,receipt)
        self.assertEqual(self.policy(),(2,2))
        self.assertEqual(self.apply_policies(roots[1]),(6,297,213))

    def test_b09_new_install_preserves_a_local_change_to_an_owned_script(self):
        roots = self.checkpoint_clients()
        self.select(2,roots)
        self.policy_module(roots[0],'requirements.py',87)
        with self.assertRaises(rt.UpgradeFailure) as failure:self.select(3,roots)
        self.assertTrue(failure.exception.recovered)
        self.assertEqual(self.policy(),(2,2))
        self.assertEqual(self.apply_policies(roots[0]),(261,36,213))

    def test_b09_unwritable_second_root_rolls_back_other_clients(self):
        import os
        roots = self.checkpoint_clients()
        last = roots[1]/'scripts/retention.py'
        replace = os.replace
        def busy(src,dst):
            if Path(dst)==last and Path(src).suffix=='.tmp':raise PermissionError('occupied')
            replace(src,dst)
        with mock.patch.object(os,'replace',busy),self.assertRaises(rt.UpgradeFailure) as failed:
            self.select(2,roots)
        self.assertTrue(failed.exception.recovered)
        self.assertEqual(self.policy(),(1,1))
        self.assertEqual([self.apply_policies(r) for r in roots],[(3,33,213),(3,33,213)])

    def test_d02_d05_deployment_owns_the_only_sdk_rollback(self):
        pkg = self.home/'sdk'
        (pkg/'mcp/tools').mkdir(parents=True)
        (pkg/'cli/commands').mkdir(parents=True)
        (pkg/'cli/commands/hook.py').write_text('pass')
        shared = pkg/'engineering_memory_admission.py'
        shared.write_text('5')
        for module,name in sdk.TARGETS.items():
            (pkg/'mcp/tools'/(module+'.py')).write_text(
                f'async def {name}(query,page,page_size,identifier,project,output_format,content):return 8')
        original = sdk.replace
        def locked(path,*args):
            if path.name=='write.py':raise PermissionError('SDK module locked')
            return original(path,*args)
        with mock.patch.object(sdk,'replace',locked),self.assertRaises(rt.UpgradeFailure) as failure:
            self.f.deploy(2,package=pkg)
        self.assertTrue(failure.exception.recovered)
        self.assertEqual((self.policy(),int(shared.read_text())),((1,1),5))

    def test_d01_d02_fallback_can_resume_before_or_after_initial_backup_record(self):
        self.f.deploy(2)
        for phase in ('new_directory','first_manifest'):
            with self.subTest(phase=phase):
                receipt = self.f.deploy(3,fallback_source=self.f.source[4])
                original = rt.AdapterBackup.remember
                def interrupt(backup,path):
                    if phase=='first_manifest':original(backup,path)
                    raise KeyboardInterrupt
                with mock.patch.object(rt.AdapterBackup,'remember',interrupt),self.assertRaises(KeyboardInterrupt):
                    rt.rollback(self.home,receipt)
                try:
                    rt.rollback(self.home,receipt)
                    self.assertEqual(self.policy(),(4,4))
                    rt.rollback(self.home,rt.pointer(self.home)['receipt'])
                except (rt.UpgradeFailure,ValueError) as exc:
                    self.fail(str(exc))
                self.assertEqual(self.policy(),(2,2))

    def test_d03_scheduler_stays_disabled_if_restore_retry_fails_validation(self):
        args = SimpleNamespace(home=self.home,already_stopped=False,runtime_restore=self.f.deploy(2))
        with mock.patch.object(rt,'restore',side_effect=PermissionError),self.assertRaises(rt.UpgradeFailure):
            rt.run(args)
        self.f.transport.write_text('9')
        with self.assertRaises(ValueError):rt.run(args)
        self.assertEqual((self.state,self.starts),('Disabled',0))
        self.f.transport.write_text('2')
        rt.run(args)
        self.assertEqual((self.policy(),self.state,self.starts),((1,1),'Running',1))

    def test_d03_interrupt_after_swap_suspends_schedule_until_recovery(self):
        args = SimpleNamespace(home=self.home,already_stopped=False,runtime_restore=self.f.deploy(2))
        with mock.patch.object(rt,'restore',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):
            rt.run(args)
        self.assertEqual((self.state,self.starts),('Disabled',0))
        rt.run(args)
        self.assertEqual((self.policy(),self.state,self.starts),((1,1),'Running',1))

    def test_d03_lock_timeout_retry_preserves_an_external_stop_request(self):
        args = SimpleNamespace(home=self.home,already_stopped=False,runtime_restore=self.f.deploy(2))
        stop = self.home/'stop'
        stop.write_text('17')
        with mock.patch.object(install,'time',SimpleNamespace(monotonic=mock.Mock(side_effect=[0,181]))), \
                self.assertRaises(RuntimeError):
            rt.run(args)
        self.assertEqual((self.state,self.policy()),('Disabled',(2,2)))
        rt.run(args)
        self.assertEqual((self.policy(),self.state,self.starts,int(stop.read_text())),((1,1),'Ready',0,17))

    def managed(self):
        self.checkpoint_clients()
        user=self.home/'user'
        self.f.transport=user/'.codex/bin/basic-memory-mcp-bridge.py'
        self.f.transport.parent.mkdir()
        self.f.transport.write_text('1')
        for p in (mock.patch.object(install,'USER',user),
                  mock.patch.object(sdk,'reconcile',return_value={'blocked':[]})):
            p.start()
            self.addCleanup(p.stop)
        return self.f.deploy(2)

    def request(self,n=3,restore=None):
        return SimpleNamespace(home=self.home,already_stopped=False,
                               source=self.f.source[n],rollback_source=None,runtime_restore=restore)

    def test_d03_interruption_before_pointer_cannot_undo_an_older_install(self):
        prior=self.managed()
        real=rt.atomic_json
        pending=[]
        def interrupt(path,value):
            if path==self.home/'runtime-deployment.json':
                pending.append(value['receipt'])
                raise KeyboardInterrupt
            real(path,value)
        with mock.patch.object(rt,'atomic_json',interrupt),self.assertRaises(KeyboardInterrupt):
            rt.run(self.request())
        with self.assertRaises(ValueError):rt.run(self.request(restore=prior))
        self.assertEqual((self.policy(),self.state,self.starts),((3,2),'Disabled',0))
        rt.run(self.request(restore=pending[0]))
        self.assertEqual((self.policy(),self.state,self.starts),((2,2),'Running',1))

    def test_d03_interruption_after_pointer_cannot_become_the_next_baseline(self):
        self.managed()
        write=rt.AdapterBackup.write
        def interrupt(backup,path,text):
            write(backup,path,text)
            if path.name=='requirements.py':raise KeyboardInterrupt
        with mock.patch.object(rt.AdapterBackup,'write',interrupt),self.assertRaises(KeyboardInterrupt):
            rt.run(self.request())
        receipt=rt.pointer(self.home)['receipt']
        with self.assertRaises(ValueError):rt.run(self.request(4))
        self.assertEqual((self.policy(),self.state,self.starts),((3,3),'Disabled',0))
        rt.run(self.request(restore=receipt))
        next_release=rt.run(self.request(4))
        self.assertEqual(self.policy(),(4,4))
        rt.run(self.request(restore=next_release['receipt']))
        self.assertEqual((self.policy(),self.state),((2,2),'Running'))

    def test_d03_interrupted_restore_rejects_the_already_selected_earlier_receipt(self):
        prior=self.managed()
        latest=rt.run(self.request())['receipt']
        real=rt.atomic_json
        def interrupt(path,value):
            if value.get('state')=='restored':raise KeyboardInterrupt
            real(path,value)
        with mock.patch.object(rt,'atomic_json',interrupt),self.assertRaises(KeyboardInterrupt):
            rt.run(self.request(restore=latest))
        with self.assertRaises(ValueError):rt.run(self.request(restore=prior))
        self.assertEqual((self.policy(),self.state,self.starts),((2,2),'Disabled',1))
        rt.run(self.request(restore=latest))
        self.assertEqual((self.policy(),self.state,self.starts),((2,2),'Running',2))
