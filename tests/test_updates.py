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
        newer = updates.check_latest('1.0.9', get=get)
        self.assertEqual(newer.version, '1.0.10')
        self.assertTrue(newer.download_url.endswith('/v1.0.10/MiniTool-macOS-1.0.10.zip'))
        self.assertNotIn('Authorization', get.call_args.kwargs['headers'])
        self.assertFalse(get.call_args.kwargs['allow_redirects'])
        self.assertIsNone(updates.check_latest('1.0.10', get=get))
        self.assertIsNone(updates.check_latest('2.0.0', get=get))

    def test_release_checksum_and_size_are_available_for_in_app_download(self):
        data = release('1.0.11')
        data['assets'][0].update(digest='sha256:'+'a'*64, size=12345)
        newer = updates.check_latest('1.0.10', get=Mock(return_value=response(data)))
        self.assertEqual(newer.sha256, 'a'*64)
        self.assertEqual(newer.size, 12345)

    def test_preview_and_draft_releases_are_ignored(self):
        for flag in ('draft', 'prerelease'):
            data = release()
            data[flag] = True
            self.assertIsNone(updates.check_latest('1.0.0', get=Mock(return_value=response(data))))

    def test_missing_or_untrusted_download_does_not_offer_an_update(self):
        for url in ('https://elsewhere.invalid/file.zip', '', updates.RELEASES_URL + '/download/v1.0.10/source.zip'):
            data = release()
            data['assets'][0]['browser_download_url'] = url
            with self.assertRaises(updates.UpdateError):
                updates.check_latest('1.0.0', get=Mock(return_value=response(data)))

    def test_auth_network_and_invalid_responses_have_safe_messages(self):
        for status in (401, 403, 404, 429, 500):
            with self.assertRaises(updates.UpdateError) as exc:
                updates.check_latest('1.0.0', get=Mock(return_value=response(status=status)))
            self.assertNotIn('sensitive-token', str(exc.exception))
        with self.assertRaises(updates.UpdateError) as exc:
            updates.check_latest('1.0.0', get=Mock(side_effect=requests.Timeout('sensitive-token')))
        self.assertNotIn('sensitive-token', str(exc.exception))
        for data in ([], {'tag_name': 'invalid'}, {'tag_name': 'v2.0.0', 'assets': None}):
            with self.assertRaises(updates.UpdateError):
                updates.check_latest('1.0.0', get=Mock(return_value=response(data)))

    def test_public_request_ignores_old_local_authorization(self):
        get = Mock(return_value=response())
        with patch.dict('os.environ', {'MINITOOL_GITHUB_TOKEN': 'old-secret'}), patch('subprocess.run') as subprocess_run:
            updates.check_latest('1.0.0', get=get)
        self.assertNotIn('Authorization', get.call_args.kwargs['headers'])
        subprocess_run.assert_not_called()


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
            with patch('mini_core.update_ui.check_latest', side_effect=check), patch('mini_core.update_ui.QMessageBox') as box, patch('mini_core.update_ui.QDesktopServices.openUrl') as open_url:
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
                open_url.assert_not_called()
                self.assertEqual([call.args[0] for call in box.return_value.addButton.call_args_list], ['稍後'])
                self.assertTrue(window.check_updates.isEnabled())
            with patch('mini_core.update_ui.check_latest', return_value=None), patch('mini_core.update_ui.QMessageBox') as box:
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
                with patch('mini_core.update_ui.check_latest', side_effect=updates.UpdateError('無法連線 GitHub')), patch('mini_core.update_ui.QMessageBox') as box:
                    window.updater.check(manual=False)
                    self.drain(lambda: window.updater.thread is None)
                    box.information.assert_not_called()
                    self.assertIn('無法連線 GitHub', window.log.toPlainText())
                    self.assertFalse(hasattr(window.updater, 'configure_token'))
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
        with patch('mini_core.update_ui.check_latest', side_effect=lambda *_: gate.wait(2) and None), patch('mini_core.update_ui.QMessageBox') as box:
            window.updater.check(manual=False)
            window.close()
            self.assertTrue(window.updater.closing)
            gate.set()
            self.drain(lambda: window.updater.thread is None)
            box.assert_not_called()

    def test_running_batch_blocks_download_and_install_without_stopping_work(self):
        import main
        from mini_core.updates import ReleaseInfo
        window = main.Window()
        process = Mock()
        process.state.return_value = main.QProcess.ProcessState.Running
        window.process = process
        window.updater.pending = Mock()
        try:
            with patch('mini_core.update_ui.QMessageBox') as box, patch('mini_core.update_ui.prepare_update') as prepare, patch('mini_core.update_ui.launch_installer') as launch:
                window.updater.start_download(ReleaseInfo('1.0.11', 'unused'))
                window.updater.install_now()
                self.assertEqual(box.information.call_count, 2)
                prepare.assert_not_called();launch.assert_not_called()
                process.write.assert_not_called()
        finally:
            window.process = None
            window.updater.pending = None
            window.close()

    def test_native_update_prompt_starts_in_app_download_instead_of_browser(self):
        import main
        window = main.Window()
        release = updates.ReleaseInfo('1.0.11', updates.RELEASES_URL+'/download/v1.0.11/MiniTool-macOS-1.0.11.zip', 'a'*64, 12345)
        try:
            with patch('mini_core.update_ui.application_bundle', return_value=Path('/fake/Mini Tool.app')), patch('mini_core.update_ui.QMessageBox') as box, patch.object(window.updater, 'start_download') as download, patch('mini_core.update_ui.QDesktopServices.openUrl') as browser:
                accept = object()
                box.return_value.addButton.side_effect = [accept, object(), object()]
                box.return_value.clickedButton.return_value = accept
                window.updater.handle_result(('ok', release))
                self.assertEqual([call.args[0] for call in box.return_value.addButton.call_args_list], ['下載更新', '稍後'])
                download.assert_called_once_with(release)
                browser.assert_not_called()
        finally:
            window.close()

    def test_native_download_runs_in_background_and_retains_prepared_update_for_later(self):
        import main
        from mini_core.updates import ReleaseInfo
        window = main.Window()
        gate = threading.Event()
        ready = Mock(version='1.0.11')
        def prepare(*args, **kwargs):
            gate.wait(2)
            kwargs['progress'](100)
            return ready
        try:
            with patch('mini_core.update_ui.application_bundle', return_value=Path('/fake/Mini Tool.app')), patch('mini_core.update_ui.prepare_update', side_effect=prepare), patch.object(window.updater, 'offer_install') as offer:
                window.updater.start_download(ReleaseInfo('1.0.11', 'unused', 'a'*64, 1234))
                self.assertTrue(window.updater.installing)
                self.assertFalse(window.start.isEnabled())
                self.assertFalse(window.update_progress.isHidden())
                self.assertTrue(window.progress.isHidden())
                window.update_task()
                self.assertTrue(window.progress.isHidden())
                self.assertEqual(window.update_progress.value(), 0)
                window.updater.download_progress(74)
                self.assertEqual(window.update_progress.value(), 74)
                self.assertEqual(window.update_progress.text(), '下載更新：74%')
                self.assertEqual(window.check_updates.text(), '取消下載')
                window.updater.download_progress(100)
                self.assertEqual(window.update_progress.value(), 100)
                self.assertIn('正在解壓與檢查', window.update_progress.text())
                self.app.processEvents()
                self.assertTrue(window.updater.download_thread.isRunning())
                gate.set()
                self.drain(lambda: window.updater.download_thread is None)
                self.assertFalse(window.updater.installing)
                self.assertTrue(window.update_progress.isHidden())
                self.assertFalse(window.progress.isHidden())
                self.assertTrue(window.start.isEnabled())
                self.assertEqual(window.check_updates.text(), '安裝更新')
                self.assertIs(window.updater.pending, ready)
                offer.assert_called_once()
        finally:
            window.updater.pending = None
            window.close()

    def test_cancelled_native_download_never_offers_install(self):
        import main
        from mini_core.updates import ReleaseInfo
        from mini_core.auto_update import UpdateCancelled
        window = main.Window()
        def prepare(*args, **kwargs):
            deadline = time.monotonic()+2
            while not kwargs['cancelled']() and time.monotonic()<deadline:
                time.sleep(0.005)
            raise UpdateCancelled('已取消下載更新。')
        try:
            with patch('mini_core.update_ui.application_bundle', return_value=Path('/fake/Mini Tool.app')), patch('mini_core.update_ui.prepare_update', side_effect=prepare), patch.object(window.updater, 'offer_install') as offer:
                window.updater.start_download(ReleaseInfo('1.0.11', 'unused', 'a'*64, 1234))
                window.updater.button_clicked()
                self.drain(lambda: window.updater.download_thread is None)
                offer.assert_not_called()
                self.assertIsNone(window.updater.pending)
                self.assertTrue(window.update_progress.isHidden())
                self.assertTrue(window.start.isEnabled())
                self.assertIn('已取消', window.log.toPlainText())
        finally:
            window.close()
