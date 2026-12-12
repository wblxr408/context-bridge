"""Manual pause belongs to the operator even during a managed runtime switch."""
from contextlib import redirect_stdout
import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import patch,Mock

import test_audit_personal_rollout as rollout
import listener

install=rollout.install


class OperatorPause(rollout.TestCase):
    setUp=rollout.Recovery.setUp
    schedule=rollout.Recovery.schedule

    def pause(self):
        with patch.object(sys,'argv',['listener.py','stop','--home',str(self.home)]):
            listener.main()

    def handoff(self,manual=False):
        previous,owner=install.quiesce()
        try:
            if manual:self.pause()
        finally:owner.close()
        install.resume_schedule(previous)

    def test_operator_pause_during_install_prevents_restart_across_handoffs(self):
        self.handoff(manual=True)
        self.assertEqual((self.state,self.starts),('Ready',0))
        self.state='Running'
        self.handoff()
        self.assertEqual((self.state,self.starts),('Ready',0))
        (self.home/'stop').unlink()
        self.state='Running'
        self.handoff()
        self.assertEqual((self.state,self.starts),('Running',1))

    def test_pause_during_lock_timeout_survives_retry(self):
        with patch.object(install,'time',SimpleNamespace(monotonic=Mock(side_effect=[0,181]))), \
                self.assertRaises(RuntimeError):
            install.quiesce()
        self.pause()
        self.handoff()
        self.assertEqual((self.state,self.starts),('Ready',0))

    def test_prior_external_pause_is_not_reassigned(self):
        stop=self.home/'stop'
        stop.write_text(json.dumps({'owner':73}))
        self.handoff(manual=True)
        self.assertEqual((self.state,self.starts,json.loads(stop.read_text())['owner']),('Ready',0,73))

    def test_cli_reports_paused_runtime_after_successful_restore(self):
        receipt=self.f.deploy(2)
        self.pause()
        output=io.StringIO()
        with patch.object(sys,'argv',['install.py','--runtime-restore',str(receipt)]),redirect_stdout(output):
            install.main()
        data=json.loads(output.getvalue())
        self.assertEqual((data['state'],data.get('schedule'),self.starts),('restored','paused_by_request',0))

    def test_previous_listener_touch_during_upgrade_preserves_pause(self):
        # Earlier owners used touch() for an explicit stop request.
        import os
        previous,owner=install.quiesce()
        owner.close()
        stop=self.home/'stop'
        later=stop.stat().st_mtime+5
        os.utime(stop,(later,later))
        install.resume_schedule(previous)
        self.assertEqual((self.state,self.starts),('Ready',0))
