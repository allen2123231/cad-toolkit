"""Prove notification preflight can retry reads but never retry SendCommand."""
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'engine'))
from autocad_session import guarded_backend
from autocad_channel import NotSent


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self.frame=dict(kind='autocad',product='AutoCAD',pid=1,hwnd=42,processStart=1)
        self.sender=guarded_backend(object,None)();self.sender._toolkit_frame=self.frame
        self.app=Mock();self.app.HWND=42;self.app.ActiveDocument.GetVariable.return_value=0
        self.client=Mock();self.client.GetActiveObject.return_value=self.app
        com=types.ModuleType('win32com');com.__path__=[];com.client=self.client
        self.co=Mock()
        self.modules=patch.dict(sys.modules,{'pythoncom':self.co,'win32com':com,'win32com.client':self.client})
        self.modules.start();self.addCleanup(self.modules.stop)
        scan=patch('autocad_session.window_scan.scan',return_value=[self.frame]);scan.start();self.addCleanup(scan.stop)

    def test_busy_preflight_does_not_send_or_create_uncertainty(self):
        self.app.ActiveDocument.GetVariable.return_value=1
        with self.assertRaises(NotSent) as error:self.sender._post_text('(c:mcp-dispatch)')
        self.assertEqual(error.exception.code,'CAD_BUSY')
        self.app.ActiveDocument.SendCommand.assert_not_called()
        self.co.CoUninitialize.assert_called_once()

    def test_hwnd_failure_is_proven_not_sent_with_phase(self):
        self.app.HWND=99
        with self.assertRaises(NotSent):self.sender._post_text('(c:mcp-dispatch)')
        self.app.ActiveDocument.SendCommand.assert_not_called()

    def test_full_without_matching_com_uses_only_its_verified_mdi_child(self):
        with (patch('autocad_session.matching_full_application', return_value=None),
              patch('window_scan.autocad_mdi_client', return_value=43, create=True) as mdi,
              patch('ctypes.WinDLL', create=True) as api):
            api.return_value.PostMessageW.return_value=True
            self.sender._post_text('(c:mcp-read)')
        mdi.assert_called_once_with(self.frame)
        calls=api.return_value.PostMessageW.call_args_list
        self.assertEqual([args.args for args in calls],
                         [(43, 0x0102, ord(char), 0) for char in '(c:mcp-read)\r'])
        self.app.ActiveDocument.SendCommand.assert_not_called()

    def test_failed_send_is_uncertain_and_is_never_retried(self):
        self.app.ActiveDocument.SendCommand.side_effect=OSError('connection lost after invocation')
        with self.assertRaises(OSError):self.sender._post_text('(c:mcp-dispatch)')
        self.app.ActiveDocument.SendCommand.assert_called_once_with('(c:mcp-dispatch)\n')

    def test_temporary_property_failure_only_retries_preflight(self):
        class Application:
            calls=0
            @property
            def HWND(self):
                self.calls+=1
                if self.calls==1:raise AttributeError('busy lookup')
                return 42
        app=Application();app.ActiveDocument=self.app.ActiveDocument
        self.client.GetActiveObject.return_value=app
        with patch('time.sleep'):
            self.sender._post_text('(c:mcp-read)')
        self.assertEqual(app.calls,2)
        self.app.ActiveDocument.SendCommand.assert_called_once_with('(c:mcp-read)\n')


class ClosedBindingToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_bound_tool_stops_before_upstream_backend_initialization(self):
        from autocad_session import Conversation, guard_bound_tool
        import json
        from unittest.mock import AsyncMock

        conversation = Conversation(".")
        conversation.request_id = "old-request"
        conversation.binding_id = "old-binding"
        old = {"hwnd": 42, "pid": 1, "processStart": 1}
        vendor_tool = AsyncMock(side_effect=AssertionError("reached upstream backend"))
        with (patch('autocad_session.Store') as store,
              patch('window_scan.valid', return_value=False)):
            store.return_value.binding.return_value = {"window": old}
            managed_tool = guard_bound_tool(conversation, lambda _: lambda fn: fn, json.dumps)("drawing")(vendor_tool)
            reply = json.loads(await managed_tool(operation="info"))
        self.assertEqual(reply["code"], "BINDING_DISCONNECTED")
        self.assertFalse(reply["retry_automatically"])
        vendor_tool.assert_not_awaited()


if __name__=='__main__':unittest.main()
