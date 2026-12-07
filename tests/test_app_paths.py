from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import os

from dotenv import dotenv_values

from mini_core import app_paths


class AppPathsTests(unittest.TestCase):
    def test_stock_defaults_and_exchange_legacy_password_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            resources, data = Path(tmp) / 'resources', Path(tmp) / 'data'
            resources.mkdir(); data.mkdir()
            (resources / '.env.example').write_text('REGISTER_PASSWORD=qa0000\n')
            (resources / '.env.stock.example').write_text('STOCK_REGISTER_PASSWORD=qa0000\n')
            (resources / '.env.stock.sit').write_text('STOCK_ADMIN_USERNAME=stock-user\nSTOCK_ADMIN_PASSWORD=stock-password\n')
            (data / '.env.sit').write_text('REGISTER_PASSWORD=abc123\nADMIN_PASSWORD=keep-custom\n')
            (data / '.env.qat').write_text('REGISTER_PASSWORD=custom-new-password\n')
            with patch.object(app_paths, 'BUNDLED', True), patch.object(app_paths, 'RESOURCE_ROOT', resources), patch.object(app_paths, 'DATA_ROOT', data):
                app_paths.ensure_user_settings()
            self.assertEqual(dotenv_values(data / '.env.sit')['REGISTER_PASSWORD'], 'qa0000')
            self.assertEqual(dotenv_values(data / '.env.sit')['ADMIN_PASSWORD'], 'keep-custom')
            self.assertEqual(dotenv_values(data / '.env.qat')['REGISTER_PASSWORD'], 'custom-new-password')
            self.assertEqual(dotenv_values(data / '.env.stock.sit')['STOCK_ADMIN_USERNAME'], 'stock-user')
            self.assertEqual((data / '.env.stock.sit').stat().st_mode & 0o777, 0o600)

    def test_packaged_reports_are_beside_app_not_inside_signed_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / 'Mini Tool.app' / 'Contents' / 'MacOS' / 'Mini Tool'
            with patch.dict(os.environ, {}, clear=True), patch.object(app_paths, 'BUNDLED', True), patch.object(app_paths.sys, 'executable', str(executable)):
                folder = app_paths.results_directory()
                self.assertEqual(folder, Path(tmp).resolve() / 'results')
                self.assertTrue(folder.is_dir())

    def test_packaged_settings_are_created_without_overwriting_user_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            resources, data = root / 'resources', root / 'data'
            resources.mkdir()
            (resources / '.env.example').write_text('ADMIN_PASSWORD=\nREGISTER_PASSWORD=\n')
            with patch.object(app_paths, 'BUNDLED', True), patch.object(app_paths, 'RESOURCE_ROOT', resources), patch.object(app_paths, 'DATA_ROOT', data):
                app_paths.ensure_user_settings()
                self.assertEqual((data / '.env.sit').read_text(), 'ADMIN_PASSWORD=\nREGISTER_PASSWORD=\n')
                self.assertEqual((data / '.env.qat').stat().st_mode & 0o777, 0o600)
                (data / '.env.sit').write_text('REGISTER_PASSWORD=user-setting\n')
                app_paths.ensure_user_settings()
                self.assertEqual((data / '.env.sit').read_text(), 'REGISTER_PASSWORD=user-setting\n')

    def test_bundled_defaults_fill_blank_settings_and_preserve_custom_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            resources, data = Path(tmp) / 'resources', Path(tmp) / 'data'
            resources.mkdir()
            data.mkdir()
            (resources / '.env.sit').write_text("REGISTER_PASSWORD='bundled sit'\nADMIN_PASSWORD='bundled admin'\nFRONT_BASE_URL=https://bundled.invalid\nOPTIONAL=\n")
            (resources / '.env.qat').write_text('REGISTER_PASSWORD=qat-secret\n')
            (data / '.env.sit').write_text('REGISTER_PASSWORD=\nFRONT_BASE_URL=https://custom.invalid\n')
            with patch.object(app_paths, 'BUNDLED', True), patch.object(app_paths, 'RESOURCE_ROOT', resources), patch.object(app_paths, 'DATA_ROOT', data):
                app_paths.ensure_user_settings()
                values = dotenv_values(data / '.env.sit')
                self.assertEqual(values['REGISTER_PASSWORD'], 'bundled sit')
                self.assertEqual(values['ADMIN_PASSWORD'], 'bundled admin')
                self.assertEqual(values['FRONT_BASE_URL'], 'https://custom.invalid')
                self.assertEqual(dotenv_values(data / '.env.qat')['REGISTER_PASSWORD'], 'qat-secret')
                before = (data / '.env.sit').read_bytes()
                app_paths.ensure_user_settings()
                self.assertEqual((data / '.env.sit').read_bytes(), before)
                self.assertEqual((data / '.env.sit').stat().st_mode & 0o777, 0o600)

    def test_frozen_worker_dispatch_uses_application_executable_arguments(self):
        with patch.object(app_paths, 'BUNDLED', True):
            self.assertEqual(app_paths.worker_arguments(['-u', '/any/path/worker.py', '--env', 'sit']), ['--worker', 'worker', '--env', 'sit'])
            self.assertEqual(app_paths.worker_arguments(['-u', '/any/path/hierarchy_worker.py', '--levels', '20']), ['--worker', 'hierarchy_worker', '--levels', '20'])
