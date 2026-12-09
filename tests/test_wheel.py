import csv
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import requests
from PySide6.QtWidgets import QApplication

from mini_core.wheel import WheelService, draw_count, statistics


class Api:
    def __init__(self):
        self.chances = 3
        self.posts = []
        self.fail_spin = False
        self.fail_grant = False
        self.spin_count = 0
        self.prizes = [dict(id=1, name='獎金', prizeType='AWARD_MONEY', prizeAmount=11),
                       dict(id=2, name='禮品', prizeType='AWARD_MONEY', prizeAmount=33)]

    def response(self, data):
        response = Mock(status_code=200)
        response.json.return_value = dict(code=200, data=data)
        return response

    def get(self, path, params=None):
        if path.endswith('activity-list'):
            return self.response(dict(content=[dict(id=3, enabled=1, activityType='SPIN_WHEEL')]))
        if path.endswith('checkActivityOpen'):
            return self.response(True)
        if path.endswith('prize-list'):
            return self.response(self.prizes)
        if path == '/uc/info':
            return self.response(dict(id=123, activityDrawCount=self.chances))
        raise AssertionError(path)

    def post(self, path, **kwargs):
        self.posts.append((path, kwargs))
        if path.endswith('spin-wheel-add'):
            self.chances += kwargs['json']['changedDraws']
            if self.fail_grant:
                raise requests.Timeout('grant outcome unknown')
            return self.response(None)
        if path == '/uc/activity/spin':
            self.chances -= 1
            self.spin_count += 1
            if self.fail_spin:
                raise requests.Timeout('spin outcome unknown')
            return self.response(self.prizes[(self.spin_count-1) % 2])
        raise AssertionError(path)


class WheelTests(unittest.TestCase):
    def setUp(self):
        self.api = Api()
        self.saved = {}
        def record(row):
            self.saved[(row['record_type'], row['index'])] = dict(row)
        self.service = WheelService(self.api, self.api, record)
        self.login = patch('mini_core.wheel.login', return_value={'id': 123}).start()
        self.addCleanup(patch.stopall)
        self.stop = threading.Event()

    def run_service(self, count=3):
        with patch.object(self.stop, 'wait', return_value=False):
            self.service.run('test@qa.qa', 'secret', 'email', '', count, self.stop)

    def test_grants_in_chunks_of_ten_then_draws_exact_count_and_preserves_old_chances(self):
        self.run_service(23)
        grants = [r[1]['json']['changedDraws'] for r in self.api.posts if r[0].endswith('spin-wheel-add')]
        self.assertEqual(grants, [10, 10, 3])
        self.assertEqual(self.api.spin_count, 23)
        self.assertEqual(self.api.chances, 3)
        stats = statistics(self.service.catalog, self.service.results)
        self.assertEqual([r['count'] for r in stats], [12, 11])
        self.assertAlmostEqual(sum(r['percentage'] for r in stats), 100)

    def test_spin_timeout_is_not_retried_and_unknown_result_is_excluded_from_statistics(self):
        self.api.fail_spin = True
        with self.assertRaises(requests.Timeout):
            self.run_service()
        self.assertEqual(self.api.spin_count, 1)
        self.assertEqual(self.saved[('抽獎', 1)]['status'], '待確認')
        self.assertTrue(all(r['count'] == 0 for r in statistics(self.service.catalog, self.service.results)))

    def test_grant_timeout_is_not_retried_and_no_draw_is_sent(self):
        self.api.fail_grant = True
        with self.assertRaises(requests.Timeout):
            self.run_service(23)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.api.spin_count, 0)

    def test_spin_interval_is_half_a_second(self):
        with patch.object(self.stop, 'wait', return_value=False) as wait:
            self.service.run('test@qa.qa', 'secret', 'email', '', 2, self.stop)
        wait.assert_any_call(0.5)
        self.assertEqual(self.api.spin_count, 2)

    def test_spin_throttle_retries_same_draw_without_double_counting(self):
        original = self.api.post
        calls = []
        def post(path, **kwargs):
            if path.endswith('/spin'):
                calls.append(kwargs)
                if len(calls) == 1:
                    response = Mock(status_code=400)
                    response.json.return_value = dict(code=400, message='請勿頻繁提交')
                    return response
            return original(path, **kwargs)
        self.api.post = post
        with patch.object(self.stop, 'wait', return_value=False) as wait:
            self.service.run('test@qa.qa', 'secret', 'email', '', 1, self.stop)
        wait.assert_any_call(2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.api.spin_count, 1)
        self.assertEqual(self.api.chances, 3)
        self.assertEqual(len(self.service.results), 1)

    def test_spin_throttle_after_chance_change_never_retries(self):
        original = self.api.post
        def post(path, **kwargs):
            if path.endswith('/spin'):
                self.api.chances -= 1
                response = Mock(status_code=400)
                response.json.return_value = dict(code=400, message='請勿頻繁提交')
                return response
            return original(path, **kwargs)
        self.api.post = Mock(side_effect=post)
        with self.assertRaisesRegex(ValueError, '抽獎次數已變動'):
            self.run_service(1)
        self.assertEqual(sum(c.args[0].endswith('/spin') for c in self.api.post.call_args_list), 1)

    def test_only_explicit_throttle_rejection_with_unchanged_chances_is_retried(self):
        original = self.api.post
        calls = []
        def post(path, **kwargs):
            if path.endswith('spin-wheel-add'):
                calls.append(kwargs)
                if len(calls) == 1:
                    response = Mock(status_code=400)
                    response.json.return_value = dict(code=400, message='请勿频繁提交')
                    return response
            return original(path, **kwargs)
        self.api.post = post
        with patch.object(self.stop, 'wait', return_value=False) as wait:
            self.service.run('test@qa.qa', 'secret', 'email', '', 1, self.stop)
        self.assertEqual(len(calls), 2)
        self.assertTrue(any(c.args[0] > 1.5 for c in wait.call_args_list))
        self.assertEqual(self.api.chances, 3)
        self.assertEqual(self.api.spin_count, 1)

    def test_throttle_with_changed_chances_does_not_repeat_grant(self):
        def post(path, **kwargs):
            self.api.chances += 10
            response = Mock(status_code=400)
            response.json.return_value = dict(code=400, message='请勿频繁提交')
            return response
        self.api.post = Mock(side_effect=post)
        with self.assertRaisesRegex(ValueError, '次數已變動'):
            self.run_service(1)
        self.api.post.assert_called_once()

    def test_cancel_during_grant_interval_does_not_submit_next_batch(self):
        with patch.object(self.stop, 'wait', return_value=True):
            self.service.run('test@qa.qa', 'secret', 'email', '', 20, self.stop)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.api.spin_count, 0)

    def test_stop_before_grants_sends_no_writes(self):
        self.stop.set()
        self.run_service()
        self.assertEqual(self.api.posts, [])

    def test_count_bounds(self):
        self.assertEqual(draw_count('1000'), 1000)
        for value in (0, 1001, '1.5', '-1', '', 'True'):
            with self.assertRaises(ValueError):
                draw_count(value)

    def test_worker_report_and_statistics_contain_no_password_or_token(self):
        import wheel_worker
        api = self.api
        api.cookies = {}
        api.__class__.__enter__ = lambda self: self
        api.__class__.__exit__ = lambda self, *args: None
        with tempfile.TemporaryDirectory() as tmp, patch('wheel_worker.configure_environment', return_value=Mock(name='config', front_base_url='front', admin_base_url='admin')) as config, \
                patch('wheel_worker.prepare_admin_session', return_value={'cookies': {}}), \
                patch('wheel_worker.ApiSession', return_value=api), \
                patch('wheel_worker.results_directory', return_value=Path(tmp)), \
                patch('mini_core.wheel.time.sleep'):
            config.return_value.name = 'sit'
            events = []
            def send(kind, **data): events.append(dict(type=kind, **data))
            wheel_worker.execute(dict(env='sit', account='test@qa.qa', password='DO-NOT-EXPORT', mode='email', count=1), self.stop, send)
            self.assertEqual(events[-1]['success'], 1)
            reports = list(Path(tmp).glob('*.csv'))
            self.assertEqual(len(reports), 2)
            for report in reports:
                text = report.read_text(encoding='utf-8-sig')
                self.assertNotIn('DO-NOT-EXPORT', text)
                self.assertNotIn('登入權杖', text)
                self.assertNotIn('密碼', text)


class WheelGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app = QApplication.instance() or QApplication([])

    def test_result_panes_can_resize_without_overlapping_in_small_window(self):
        import main
        from PySide6.QtTest import QTest
        window = main.Window()
        try:
            window.task.setCurrentIndex(window.task.findData('activity'))
            window.resize(880, 720)
            window.show()
            window.handle_event(dict(type='wheel_statistics', samples=1, items=[]))
            QTest.qWait(50)
            self.assertGreaterEqual(window.table.height(), 150)
            self.assertGreaterEqual(window.log.y(), window.table.y() + window.table.height())
            self.assertGreaterEqual(window.mode.parentWidget().height(), window.form.minimumSize().height())
            self.assertTrue(window.page_scroll.widgetResizable())
            self.assertGreater(window.page_scroll.verticalScrollBar().maximum(), 0)
            window.results_splitter.setSizes([100, 320, 100])
            self.assertGreaterEqual(window.table.height(), 150)
            self.assertGreater(window.wheel_summary.maximumHeight(), 120)
            self.assertGreater(window.log.maximumHeight(), 115)
        finally:
            window.close()

    def test_activity_fields_validate_and_launch_worker_through_stdin(self):
        import main
        window = main.Window()
        try:
            window.task.setCurrentIndex(window.task.findData('activity'))
            self.assertFalse(window.activity_mode.isHidden())
            self.assertEqual(window.form.labelForField(window.activity_mode).text(), '選擇活動')
            self.assertEqual(window.form.getWidgetPosition(window.activity_mode)[0], window.form.getWidgetPosition(window.task)[0] + 1)
            mode_row = window.form.getWidgetPosition(window.mode)[0]
            self.assertEqual(window.form.getWidgetPosition(window.country_code)[0], mode_row + 1)
            self.assertEqual(window.form.getWidgetPosition(window.account)[0], mode_row + 2)
            self.assertEqual(window.form.getWidgetPosition(window.password)[0], mode_row + 3)
            self.assertFalse(window.account.isHidden())
            self.assertFalse(window.count.isHidden())
            self.assertTrue(window.amount.isHidden())
            window.account.setText('test@qa.qa')
            window.password.setText('secret')
            window.count.setText('2')
            with patch('main.QProcess') as factory:
                window.start.click()
                factory.return_value.started.connect.call_args.args[0]()
                payload = json.loads(factory.return_value.write.call_args.args[0])
                self.assertEqual(payload['count'], 2)
                self.assertEqual(payload['password'], 'secret')
                self.assertIn('wheel_worker.py', str(factory.return_value.start.call_args))
            window.handle_event(dict(type='wheel_result', index=1, prize_name='獎金', prize_type='AWARD_MONEY', prize_amount=11, status='成功', message='抽獎成功'))
            self.assertEqual(window.table.item(0, 1).text(), '獎金')
            window.handle_event(dict(type='wheel_statistics', samples=1, items=[dict(prize_name='獎金', count=1, percentage=100)]))
            self.assertIn('100.00%', window.wheel_summary.toPlainText())
        finally:
            window.process = None
            window.close()
