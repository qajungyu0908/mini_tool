import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from mini_core.stock import StockRegistration
from mini_core.stock_hierarchy import build_chain, StockHierarchyAdmin, UPDATE_PARENT
from mini_core.hierarchy import levels_value
from mini_core.http import ApiSession
import test_stock


class StockHierarchyTests(unittest.TestCase):
    setUp = test_stock.StockTests.setUp
    tearDown = test_stock.StockTests.tearDown
    login = test_stock.StockTests.login

    def run_chain(self, levels=20, stop_after_binding=None, mode='phone'):
        cookies = self.login()
        service = StockRegistration(self.settings, cookies, self.stopped, mode=mode)
        saved, checkpoints, events = [], [], []
        self.server.barrier = threading.Barrier(10) if levels >= 9 else None

        def operation(index):
            account = f'qa{index:08x}@qa.qa' if mode == 'email' else str(2000000000 + index)
            row = dict(index=index, account=account, password='qa0000', status='待確認', message='')
            try:
                member = service.create(account)
                row.update(member_id=str(member['serial']), internal_id=str(member['id']),
                           backend_account=member['username'], status='成功', message='註冊成功')
            except Exception as exc:
                row['message'] = str(exc)
            return row

        def progress(**event):
            events.append(event)
            if (stop_after_binding is not None and event.get('stage') == '設定股票上下級中'
                    and event.get('completed') == stop_after_binding and event.get('active') == 0):
                self.stopped.set()

        with contextlib.redirect_stdout(io.StringIO()):
            result = build_chain(service, levels, operation, self.stopped,
                                 lambda row: saved.append(dict(row)), lambda row: checkpoints.append(dict(row)),
                                 lambda _: None, progress=progress)
        return result, saved, checkpoints, events

    def test_twenty_levels_create_twenty_one_accounts_and_patch_canonical_parent_names_in_order(self):
        result, rows, checkpoints, _ = self.run_chain()
        self.assertEqual(result[:2], (21, 0))
        self.assertEqual(self.server.peak, 10)
        self.assertEqual(len(self.server.logins), 1)
        self.assertEqual(len(checkpoints), 21)
        self.assertEqual([row['depth'] for row in rows], list(range(21)))
        self.assertTrue(all(row['status'] == '成功' for row in rows))
        self.assertEqual(result[2]['backend_account'], rows[0]['backend_account'])
        self.assertEqual(len(self.server.patches), 20)
        for index, payload in enumerate(self.server.patches, start=1):
            self.assertEqual(payload, dict(serial=int(rows[index]['member_id']),
                                           username=rows[index]['backend_account'],
                                           agentUsername=rows[index-1]['backend_account']))
            self.assertEqual(rows[index]['parent_account'], rows[index-1]['backend_account'])
        self.assertTrue(all(row['status'] == '待綁定' for row in checkpoints))

    def test_one_layer_means_one_root_plus_one_child(self):
        result, rows, _, _ = self.run_chain(1)
        self.assertEqual(result[:2], (2, 0))
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(self.server.patches), 1)
        for value in ('0', '21', 'abc', ''):
            with self.assertRaises(ValueError):
                levels_value(value)

    def test_email_hierarchy_uses_parent_email_and_creates_only_email_accounts(self):
        result, rows, _, _ = self.run_chain(2, mode='email')
        self.assertEqual(result[:2], (3, 0))
        self.assertTrue(all(row['backend_account'].endswith('@qa.qa') for row in rows))
        self.assertTrue(all(payload['registerType']==2 and 'gecCode' not in payload for payload in self.server.creates))
        self.assertEqual([payload['agentUsername'] for payload in self.server.patches], [row['backend_account'] for row in rows[:-1]])

    def test_patch_failure_stops_following_writes_and_retains_all_accounts(self):
        self.server.fail_patch_at = 2
        result, rows, _, _ = self.run_chain(4)
        self.assertEqual(result[:2], (2, 3))
        self.assertEqual(len(self.server.patches), 2)
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(row['backend_account'] and row['password'] for row in rows))
        self.assertTrue(all(row['status'] == '待確認' for row in rows[2:]))

    def test_registration_failure_performs_no_relationship_writes(self):
        self.server.fail_create = True
        result, rows, _, _ = self.run_chain(4)
        self.assertEqual(result[0], 0)
        self.assertEqual(len(self.server.patches), 0)
        self.assertTrue(rows)
        self.assertTrue(all(row['status'] == '待確認' for row in rows))

    def test_stop_after_first_child_does_not_patch_remaining_children(self):
        result, rows, _, _ = self.run_chain(4, stop_after_binding=2)
        self.assertEqual(result[:2], (2, 3))
        self.assertEqual(len(self.server.patches), 1)
        self.assertEqual(len(rows), 5)

    def test_relation_is_verified_and_unconfirmed_patch_is_not_repeated(self):
        cookies = self.login()
        service = StockRegistration(self.settings, cookies, self.stopped)
        rows = []
        for number in range(2):
            member = service.create(str(3000000000+number))
            rows.append(dict(member_id=str(member['serial']), internal_id=str(member['id']), backend_account=member['username']))
        self.server.ignore_parent_update = True
        with ApiSession(self.settings.base_url, 'zh_CN') as api:
            api.cookies.update(cookies)
            hierarchy = StockHierarchyAdmin(service, api, rows)
            with self.assertRaisesRegex(ValueError, '尚未確認'):
                hierarchy.set_parent(rows[1], rows[0], timeout=0)
            self.assertEqual(len(self.server.patches), 1)
            tampered = dict(rows[1], backend_account='1-9999999999')
            with self.assertRaisesRegex(ValueError, '本次新建'):
                hierarchy.set_parent(tampered, rows[0])
            self.assertEqual(len(self.server.patches), 1)


class StockHierarchyGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_stock_hierarchy_uses_levels_hides_exchange_amount_and_shows_root_first(self):
        import main
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, 'ROOT', Path(tmp)):
            root = Path(tmp)
            events = [
                dict(type='result', project='股票', index=2, depth=1, account='2222222222', backend_account='1-2222222222', member_id='222', password='qa0000', status='成功', message='第 1 層 · 上級設定成功'),
                dict(type='result', project='股票', index=1, depth=0, account='1111111111', backend_account='1-1111111111', member_id='111', password='qa0000', status='成功', message='最上級 · 建立成功'),
                dict(type='done', total=2, success=2, failed=0, stopped=False, root_account='1-1111111111', root_member_id='111', elapsed_seconds=1.0),
            ]
            (root/'stock_worker.py').write_text('import sys,json\nfrom pathlib import Path\nPath("args.json").write_text(json.dumps(sys.argv[1:]))\nfor event in '+repr(events)+':\n print(json.dumps(event),flush=True)\n')
            window = main.Window()
            try:
                window.project.setCurrentIndex(1)
                window.task.setCurrentIndex(window.task.findData('hierarchy'))
                self.assertEqual(window.task.currentData(), 'hierarchy')
                self.assertFalse(window.form.isRowVisible(window.amount))
                self.assertTrue(window.form.isRowVisible(window.levels))
                window.amount.setText('invalid-unused-exchange-amount')
                for value in ('0', '21', ''):
                    window.levels.setText(value)
                    window.start_batch()
                    self.assertIsNone(window.process)
                window.levels.setText('1')
                window.start_batch()
                self.assertIsNotNone(window.process)
                deadline = time.monotonic()+5
                while window.process.state() != main.QProcess.ProcessState.NotRunning and time.monotonic()<deadline:
                    self.app.processEvents();time.sleep(0.005)
                self.app.processEvents()
                self.assertEqual(json.loads((root/'args.json').read_text()), ['--env','sit','--mode','phone','--levels','1'])
                self.assertEqual(window.table.rowCount(), 2)
                self.assertEqual(window.table.item(0, 1).text(), '111')
                self.assertEqual(window.table.item(0, 2).text(), '1-1111111111')
                self.assertIn('最上級帳號：1-1111111111',window.status.text())
                self.assertEqual(window.progress.maximum(),2)
            finally:
                window.close()
