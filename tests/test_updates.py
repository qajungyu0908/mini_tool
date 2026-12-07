from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import requests
from PySide6.QtWidgets import QApplication

from mini_core import updates


def release(version='1.0.10'):
    name = f'MiniTool-macOS-{version}.zip'
    return dict(tag_name=f'v{version}', draft=False, prerelease=False, assets=[
        dict(name=name, state='uploaded', browser_download_url=f'{updates.RELEASES_URL}/download/v{version}/{name}')])


def response(data=None, status=200):
    result = Mock(status_code=status)
    result.json.return_value = release() if data is None else data
    return result


class UpdateTests(unittest.TestCase):
    def test_versions_are_compared_numerically_and_download_matches_published_zip(self):
        get = Mock(return_value=response())
        newer = updates.check_latest('1.0.9', 'test-token', get=get)
        self.assertEqual(newer.version, '1.0.10')
        self.assertTrue(newer.download_url.endswith('/v1.0.10/MiniTool-macOS-1.0.10.zip'))
        self.assertEqual(get.call_args.kwargs['headers']['Authorization'], 'Bearer test-token')
        self.assertFalse(get.call_args.kwargs['allow_redirects'])
        self.assertIsNone(updates.check_latest('1.0.10', 'test-token', get=get))
        self.assertIsNone(updates.check_latest('2.0.0', 'test-token', get=get))

    def test_preview_and_draft_releases_are_ignored(self):
        for flag in ('draft', 'prerelease'):
            data = release()
            data[flag] = True
            self.assertIsNone(updates.check_latest('1.0.0', 'test-token', get=Mock(return_value=response(data))))

    def test_missing_or_untrusted_download_does_not_offer_an_update(self):
        for url in ('https://elsewhere.invalid/file.zip', '', updates.RELEASES_URL + '/download/v1.0.10/source.zip'):
            data = release()
            data['assets'][0]['browser_download_url'] = url
            with self.assertRaises(updates.UpdateError):
                updates.check_latest('1.0.0', 'test-token', get=Mock(return_value=response(data)))

    def test_auth_network_and_invalid_responses_have_safe_messages(self):
        for status in (401, 403, 404, 429, 500):
            with self.assertRaises(updates.UpdateError) as exc:
                updates.check_latest('1.0.0', 'test-token', get=Mock(return_value=response(status=status)))
            self.assertNotIn('sensitive-token', str(exc.exception))
        with self.assertRaises(updates.UpdateError) as exc:
            updates.check_latest('1.0.0', 'test-token', get=Mock(side_effect=requests.Timeout('sensitive-token')))
        self.assertNotIn('sensitive-token', str(exc.exception))
        for data in ([], {'tag_name': 'invalid'}, {'tag_name': 'v2.0.0', 'assets': None}):
            with self.assertRaises(updates.UpdateError):
                updates.check_latest('1.0.0', 'test-token', get=Mock(return_value=response(data)))

    def test_token_is_local_private_and_not_interpolated(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', {}, clear=True):
            token = 'test-token-${DO_NOT_EXPAND}'
            updates.save_token(tmp, token)
            self.assertEqual(updates.load_token(tmp), token)
            self.assertEqual((Path(tmp) / '.env.update').stat().st_mode & 0o777, 0o600)
            with patch.dict('os.environ', {'MINITOOL_GITHUB_TOKEN': 'override'}):
                self.assertEqual(updates.load_token(tmp), 'override')


class UpdateGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def drain(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(predicate())

    def test_background_check_stays_responsive_and_prompts_only_for_newer_version(self):
        import main
        from mini_core.updates import ReleaseInfo
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, 'ROOT', Path(tmp)):
            window = main.Window()
        controller = window.updater
        controller.schedule()
        self.assertTrue(controller.timer.isSingleShot())
        self.assertEqual(controller.timer.interval(), 1000)
        controller.timer.stop()
        gate = threading.Event()
        def check(*_):
            gate.wait(2)
            return ReleaseInfo('9.0.0', updates.RELEASES_URL + '/download/v9.0.0/MiniTool-macOS-9.0.0.zip')
        try:
            with patch('mini_core.update_ui.load_token', return_value='test-token'), patch('mini_core.update_ui.check_latest', side_effect=check), patch('mini_core.update_ui.QMessageBox') as box, patch('mini_core.update_ui.QDesktopServices.openUrl') as open_url:
                download = object()
                box.return_value.addButton.side_effect = [download, object()]
                box.return_value.clickedButton.return_value = download
                controller.check(manual=False)
                self.assertFalse(window.check_updates.isEnabled())
                self.app.processEvents()
                self.assertTrue(controller.thread.isRunning())
                gate.set()
                self.drain(lambda: controller.thread is None)
                box.return_value.exec.assert_called_once()
                self.assertEqual(open_url.call_args.args[0].toString(), updates.RELEASES_URL + '/download/v9.0.0/MiniTool-macOS-9.0.0.zip')
                self.assertTrue(window.check_updates.isEnabled())
            with patch('mini_core.update_ui.load_token', return_value='test-token'), patch('mini_core.update_ui.check_latest', return_value=None), patch('mini_core.update_ui.QMessageBox') as box:
                controller.check(manual=False)
                self.drain(lambda: controller.thread is None)
                box.assert_not_called()
                box.information.assert_not_called()
        finally:
            window.close()

    def test_network_failure_is_quiet_on_startup_and_explained_on_manual_check(self):
        import main
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, 'ROOT', Path(tmp)):
            window = main.Window()
            try:
                with patch('mini_core.update_ui.load_token', return_value='test-token'), patch('mini_core.update_ui.check_latest', side_effect=updates.UpdateError('無法連線 GitHub')), patch('mini_core.update_ui.QMessageBox') as box:
                    window.updater.check(manual=False)
                    self.drain(lambda: window.updater.thread is None)
                    box.information.assert_not_called()
                    self.assertIn('無法連線 GitHub', window.log.toPlainText())
                    self.assertTrue(hasattr(window.updater, 'configure_token'))
                    window.updater.check(manual=True)
                    self.drain(lambda: window.updater.thread is None)
                    box.information.assert_called_once()
            finally:
                window.close()

    def test_close_during_check_does_not_show_update_or_destroy_running_thread(self):
        import main
        gate = threading.Event()
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, 'ROOT', Path(tmp)):
            window = main.Window()
        with patch('mini_core.update_ui.load_token', return_value='test-token'), patch('mini_core.update_ui.check_latest', side_effect=lambda *_: gate.wait(2) and None), patch('mini_core.update_ui.QMessageBox') as box:
            window.updater.check(manual=False)
            window.close()
            self.assertTrue(window.updater.closing)
            gate.set()
            self.drain(lambda: window.updater.thread is None)
            box.assert_not_called()
