import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import worker
import main
from PySide6.QtCore import QProcess
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication


class BatchTests(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(worker.count_value("1"), 1)
        self.assertEqual(worker.count_value("1000"), 1000)
        for value in ("0", "1001", "-1"):
            with self.assertRaises(argparse.ArgumentTypeError):
                worker.count_value(value)

    def test_thousand_results_include_password_for_display(self):
        rows = []
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = worker.run_batch(1000, lambda i: dict(index=i, account=f"qa{i}", password="secret", status="成功", message="ok"), rows.append, threading.Event())
        self.assertEqual(result, (1000, 0))
        self.assertEqual(len(rows), 1000)
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        results = [event for event in events if event["type"] == "result"]
        self.assertEqual(len(results), 1000)
        self.assertTrue(all(event["password"] == "secret" for event in results))
        self.assertEqual(rows[-1]["password"], "secret")
        self.assertTrue(all(row["elapsed_seconds"] >= 0 for row in rows))

    def test_failure_stops_dispatch_and_drains_ten_running_tasks(self):
        calls, rows = [], []
        barrier = threading.Barrier(10, timeout=3)
        def operation(i):
            calls.append(i)
            barrier.wait()
            if i == 1:
                raise RuntimeError("未知註冊結果")
            # Keep peers busy until the coordinator has observed the failure.
            import time
            time.sleep(0.1)
            return dict(index=i, account=f"qa{i}", password="secret", status="成功", message="ok")
        with contextlib.redirect_stdout(io.StringIO()):
            result = worker.run_batch(20, operation, rows.append, threading.Event())
        self.assertEqual(sorted(calls), list(range(1, 11)))
        self.assertEqual(result, (9, 1))
        self.assertEqual(len(rows), 10)

    def test_stop_preserves_all_inflight_results(self):
        stopped = threading.Event()
        barrier = threading.Barrier(10, timeout=3)
        rows = []
        def operation(i):
            barrier.wait()
            stopped.set()
            return dict(index=i, account=f"qa{i}", password="secret", status="成功", message="ok")
        with contextlib.redirect_stdout(io.StringIO()):
            result = worker.run_batch(10, operation, rows.append, stopped)
        self.assertEqual(result, (10, 0))
        self.assertEqual(len(rows), 10)

    def test_error_redacts_password_and_call_log(self):
        with patch.dict(os.environ, {"REGISTER_PASSWORD": "sensitive-value"}):
            message = worker.safe_error(Exception("bad sensitive-value\nCall log:\npassword filled"))
        self.assertNotIn("sensitive-value", message)
        self.assertNotIn("password filled", message)


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_process_integration_and_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events = [
                dict(type="current", index=1, total=1),
                dict(type="result", index=1, member_id="1234567890", account="qa-example@qa.qa", password="example-password", status="成功", message="註冊成功", elapsed_seconds=2.35),
                dict(type="done", success=1, failed=0, stopped=False, total=1, elapsed_seconds=4.56),
            ]
            (root / "worker.py").write_text("import json\nfor event in " + repr(events) + ":\n print(json.dumps(event), flush=True)\n")
            with patch.object(main, "ROOT", root):
                window = main.Window()
                self.assertFalse(hasattr(window, "source"))
                self.assertEqual(window.count.text(), "")
                self.assertEqual(window.count.placeholderText(), "1～1000")
                window.start.click()
                self.assertIsNone(window.process)
                window.count.setText("0")
                self.assertFalse(window.count.hasAcceptableInput())
                window.count.setText("1001")
                self.assertFalse(window.count.hasAcceptableInput())
                window.count.setText("1000")
                self.assertTrue(window.count.hasAcceptableInput())
                window.count.setText("1")
                window.start.click()
                self.assertFalse(window.start.isEnabled())
                for _ in range(250):
                    QTest.qWait(20)
                    if window.process.state() == QProcess.ProcessState.NotRunning and window.start.isEnabled():
                        break
                self.assertEqual(window.table.rowCount(), 1)
                self.assertEqual(window.table.item(0, 1).text(), "1234567890")
                self.assertEqual(window.table.item(0, 2).text(), "qa-example@qa.qa")
                self.assertEqual(window.table.item(0, 3).text(), "example-password")
                self.assertEqual(window.table.item(0, 5).text(), "註冊成功")
                self.assertIn("執行 4.56 秒", window.status.text())
                self.assertIn("成功 1", window.status.text())
                self.assertEqual(window.progress.value(), 1)
                self.assertTrue(window.start.isEnabled())
                self.assertFalse(window.stop.isEnabled())
                window.close()


class StandaloneTests(unittest.TestCase):
    def test_relocated_package_uses_only_its_own_code_and_settings(self):
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(source / "mini_core", root / "mini_core", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy2(source / "worker.py", root / "worker.py")
            (root / ".env.sit").write_text("ADMIN_USERNAME=local-admin\nADMIN_PASSWORD=local-secret\nREGISTER_PASSWORD=sit-secret\nREGISTER_INVITATION_CODE=local-code\n")
            (root / ".env.qat").write_text("ADMIN_USERNAME=qat-admin\nADMIN_PASSWORD=qat-secret\nREGISTER_PASSWORD=qat-register\n")
            code = '''
import os
from pathlib import Path
import mini_core.registration, mini_core.admin_client, mini_core.http
from mini_core import settings
root = Path.cwd()
assert settings.PROJECT_ROOT == root
settings.configure_environment('sit')
assert settings.load_admin_settings().username == 'local-admin'
assert os.environ['REGISTER_PASSWORD'] == 'sit-secret'
settings.configure_environment('qat')
assert settings.load_admin_settings().username == 'qat-admin'
assert os.environ['REGISTER_PASSWORD'] == 'qat-register'
assert 'REGISTER_INVITATION_CODE' not in os.environ
for module in (mini_core.registration, mini_core.admin_client, mini_core.http, settings):
    assert Path(module.__file__).is_relative_to(root)
# Missing local configuration must fail rather than read the original project.
(root / '.env.sit').unlink()
try:
    settings.configure_environment('sit')
except ValueError:
    pass
else:
    raise AssertionError('missing local configuration unexpectedly accepted')
print('standalone configuration and imports passed')
'''
            result = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("standalone", result.stdout)
            result = subprocess.run([sys.executable, "worker.py", "--help"], cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("--source", result.stdout)
            self.assertNotIn("--headed", result.stdout)


if __name__ == "__main__":
    unittest.main()
