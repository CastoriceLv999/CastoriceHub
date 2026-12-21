"""Launch receipts use a fake clock and synthetic windows. No application starts."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace

from agent.desktop import AppQuery, desktop_tools
from agent.windows_apps import _environment, file_target
from agent.windows_launch import _observe, _run, _clean_worker, start_application


class Observation(unittest.TestCase):
    def inspect(self, windows, exit_code, pid=41, before=None):
        now = 0
        def wait(seconds):
            nonlocal now
            now += seconds
        result = _observe(before or set(),pid,lambda: windows(now),lambda: exit_code(now),lambda:now,wait)
        self.assertLessEqual(now,11)
        return result

    def test_startup_crash_even_after_splash(self):
        result = self.inspect(lambda t:{(41,3)} if t<2 else set(),lambda t:0x80000003 if t>=2 else None)
        self.assertEqual(result,{'status':'exited','exit_code':0x80000003})

    def test_hand_off_or_existing_window(self):
        self.assertEqual(self.inspect(lambda t:set(),lambda t:0)['status'],'handoff')
        self.assertEqual(self.inspect(lambda t:{(12,4)},lambda t:0,before={(12,4)})['status'],'existing')
        self.assertEqual(self.inspect(lambda t:{(50,6)} if t>1 else set(),lambda t:0)['status'],'window')

    def test_stable_visible_process_and_background(self):
        self.assertEqual(self.inspect(lambda t:{(41,3)} if t>2 else set(),lambda t:None)['status'],'window')
        self.assertEqual(self.inspect(lambda t:set(),lambda t:None)['status'],'running')
        self.assertEqual(self.inspect(lambda t:set(),lambda t:None,pid=0)['status'],'unconfirmed')
        self.assertEqual(self.inspect(lambda t:{(41,3)} if t>9 else set(),lambda t:None)['status'],'running')

    def test_environment_is_filtered_without_modifying_hub(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundled=str(Path(tmp)/'bundle')
            other=str(Path(tmp)/'bundle-other')
            before=os.pathsep.join([bundled,str(Path(bundled)/'bin'),other])
            with patch.object(sys,'_MEIPASS',bundled,create=True), patch.dict(os.environ,{
                'PATH':before,'MODEL_BEST':'dummy','DASHSCOPE_API_KEY':'dummy','QTWEBENGINE_RESOURCES_PATH':'dummy',
                'QT_PLUGIN_PATH':'dummy','ICU_DATA':'dummy','_PYI_APPLICATION_HOME_DIR':'dummy','CASTORICE_DATA_DIR':'dummy',
                'PYTHONPATH':'dummy','ELECTRON_RUN_AS_NODE':'1','NODE_OPTIONS':'ignore'},clear=True):
                self.assertEqual(_environment(),{'PATH':other})
                self.assertEqual(os.environ['PATH'],before)
                self.assertEqual(os.environ['MODEL_BEST'],'dummy')

    def test_dll_reset_never_runs_in_main_process(self):
        with patch('agent.windows_launch.multiprocessing.parent_process',return_value=None), self.assertRaises(RuntimeError):
            _clean_worker()

    @unittest.skipUnless(os.name=='nt','Windows target validation')
    def test_changed_executable_is_not_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'Fixture.exe'
            path.write_bytes(b'old')
            target=file_target('Fixture',path,folder=False)
            path.write_bytes(b'replaced')
            with patch('agent.windows_launch._visible_windows',return_value=set()),patch('agent.windows_launch._shell_open') as launch:
                self.assertEqual(_run(target)['status'],'changed')
                launch.assert_not_called()


class Control(unittest.IsolatedAsyncioTestCase):
    async def test_worker_waits_for_fresh_consent(self):
        with patch('agent.windows_launch.multiprocessing.get_context') as mp:
            ctx=mp.return_value
            rx,tx=Mock(),Mock()
            rx.recv.return_value='ready'
            ctx.Pipe.return_value=(rx,tx)
            report=await start_application(Mock(),lambda:False)
            rx.send.assert_not_called()
            self.assertEqual(report['status'],'changed')
            rx.recv.side_effect=['ready',EOFError()]
            report=await start_application(Mock(),lambda:True)
            rx.send.assert_called_once_with('launch')
            self.assertEqual(report['status'],'unconfirmed')

    async def test_bad_exit_is_not_rendered_as_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'Fixture.exe'
            path.touch()
            target=file_target('Fixture',path,folder=False)
            dispatch=AsyncMock(return_value={'status':'exited','exit_code':0x80000003})
            popup=Mock(persist=True)
            popup.valid=AsyncMock(return_value=True)
            popup.reusable=AsyncMock(return_value=False)
            ctx=SimpleNamespace(user_prompt='打开Fixture',lang='zh-CN',turn_state={'paired.launch':popup},
                                approve=AsyncMock(return_value='once'))
            spec=next(t for t in desktop_tools(lambda:(),catalog=lambda:[target],dispatch=dispatch) if t.name=='launch_app')
            out=await spec.handler(ctx,AppQuery(name='Fixture'))
            receipt=spec.rendered(out,{'name':'Fixture'},'zh-CN')
            self.assertTrue(receipt.failed)
            self.assertIn('0x80000003',receipt.summary)
            self.assertNotIn('已向 Windows 提交',receipt.summary)
            popup.save.assert_not_called()
            self.assertEqual((await spec.handler(ctx,AppQuery(name='Fixture')))['status'],'duplicate')
            dispatch.assert_awaited_once_with(target)
