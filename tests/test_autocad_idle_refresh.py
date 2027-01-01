import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'engine'))
import autocad_session as session


class IdleRefreshTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.channel = Mock(root=Path(temp.name))
        self.channel.ipc = self.channel.root / 'ipc/window-42'
        self.channel.ipc.mkdir(parents=True)
        self.frame = dict(hwnd=42, product='AutoCAD')
        self.doc = dict(id='123.12-34', switch_serial=3, busy=True, cmdactive=0, command='', path='A.dwg')
        self.ctx = dict(phase='idle', document=self.doc)
        self.channel.target.return_value = self.frame, self.ctx, 'CAD_BUSY'
        self.app = Mock()
        self.app.GetAcadState.return_value.IsQuiescent = True
        self.active = self.app.ActiveDocument
        self.active.FullName = 'A.dwg'
        self.active.GetVariable.side_effect = {'CMDACTIVE':0,'CMDNAMES':''}.__getitem__
        self.active.SendCommand.side_effect = lambda _: setattr(self.channel.target,'return_value',(self.frame,self.ctx,None))
        for p in (patch.dict(sys.modules,pythoncom=Mock()),patch.object(session,'matching_full_application',return_value=self.app)):
            p.start()
            self.addCleanup(p.stop)

    def test_idle_refresh_only(self):
        self.assertTrue(session.refresh_idle_context(self.channel))
        self.active.SendCommand.assert_called_once()
        code = self.active.SendCommand.call_args.args[0]
        for part in ('123.12-34','switch-serial','CMDACTIVE','CMDNAMES','mcp-toolkit-command-end'):
            self.assertIn(part,code)

    def test_recovery_refresh_only_while_matching_mail_is_protected(self):
        from autocad_channel import atomic, identity
        self.frame.update(pid=7, processStart=1.0)
        self.channel.recovery = self.channel.ipc/"toolkit-recovery.json"
        self.channel.recovery_target.side_effect = lambda record: self.channel.target()
        atomic(self.channel.recovery, dict(request_id="old", frame=identity(self.frame)))
        pending = self.channel.ipc/"pcad-pending.json"
        atomic(pending, dict(request_id="new"))
        self.assertFalse(session.refresh_idle_context(self.channel, recovery_id="old"))
        atomic(pending, dict(request_id="old"))
        self.assertFalse(session.refresh_idle_context(self.channel, recovery_id="other"))
        self.active.SendCommand.assert_not_called()
        self.assertTrue(session.refresh_idle_context(self.channel, recovery_id="old"))
        self.assertTrue(self.channel.recovery.exists() and pending.exists())
        self.active.SendCommand.assert_called_once()

    def test_blocked(self):
        for obj,key,val in [(self.ctx,'modal',True),(self.ctx,'phase','executing'),
                            (self.frame,'product','AutoCAD LT'),(self.doc,'command','LINE'),
                            (self.doc,'cmdactive',1),(self.doc,'id','bad"id')]:
            with patch.dict(obj,{key:val}):
                self.assertFalse(session.refresh_idle_context(self.channel))
        for name in ['toolkit-recovery.json','pcad-pending.json','autocad_mcp_cmd_123.json']:
            path = self.channel.ipc / name
            path.touch()
            self.assertFalse(session.refresh_idle_context(self.channel))
            path.unlink()
        self.active.FullName = 'B.dwg'
        self.assertFalse(session.refresh_idle_context(self.channel))
        self.active.FullName = 'A.dwg'
        self.app.GetAcadState.return_value.IsQuiescent = False
        self.assertFalse(session.refresh_idle_context(self.channel))
        self.app.GetAcadState.return_value.IsQuiescent = True
        self.active.GetVariable.side_effect = lambda name: 1
        self.assertFalse(session.refresh_idle_context(self.channel))
        self.active.SendCommand.assert_not_called()
