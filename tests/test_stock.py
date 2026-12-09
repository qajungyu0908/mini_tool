import base64
import contextlib
import csv
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from PySide6.QtCore import QBuffer, QIODevice, QTimer
from PySide6.QtGui import QPixmap, QColor
from PySide6.QtWidgets import QApplication, QLineEdit, QDialogButtonBox

from mini_core import stock

IMAGE = b'unit-test-captcha-image'


class Server(ThreadingHTTPServer):
    request_queue_size = 128


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, data=None, code=200, status=200, cookie=None, detail=None):
        body = json.dumps(dict(code=code, data=data, errorDetail=detail)).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        server = self.server
        path = urlsplit(self.path).path
        if path == stock.CAPTCHA:
            server.challenges += 1
            value = str(server.challenges)
            self.reply(dict(captchaId='challenge-'+value, image='data:image/png;base64,'+base64.b64encode(IMAGE).decode()), cookie='XSRF-TOKEN=csrf'+value+'; Path=/')
        elif path == stock.MEMBERS:
            username = parse_qs(urlsplit(self.path).query)['usernames'][0]
            with server.lock:
                row = next((row for row in server.members.values() if row['username'] == username or row['mobile'] == username), None)
            self.reply(dict(content=[row] if row else []))
        else:
            self.reply(code=404, status=404)

    def do_POST(self):
        server = self.server
        body = self.rfile.read(int(self.headers['Content-Length']))
        if self.path == stock.LOGIN:
            message = BytesParser(policy=default).parsebytes(('Content-Type: '+self.headers['Content-Type']+'\r\n\r\n').encode()+body)
            fields = {part.get_param('name', header='content-disposition'): part.get_payload(decode=True).decode() for part in message.iter_parts()}
            server.logins.append(fields)
            expected_csrf = 'csrf' + fields['captchaId'].split('-')[-1]
            if self.headers.get('X-XSRF-TOKEN') != expected_csrf:
                self.reply(code=403, status=403)
            elif fields['captcha'] != getattr(server, 'captcha_digits', '0123'):
                self.reply(code=400, status=400, detail=dict(errorCode=10004, errorMessage='验证码错误'))
            elif fields['password'] != 'backend-secret':
                self.reply(code=400, status=400, detail=dict(errorCode=10001, errorMessage='帳號或密碼錯誤'))
            else:
                self.reply(dict(googleState=1), cookie='access_token=unit-test-session; Path=/')
            return
        if 'access_token=unit-test-session' not in self.headers.get('Cookie', ''):
            self.reply(code=401, status=401)
            return
        if self.path == stock.VERIFY:
            server.verifies += 1
            self.reply({})
        elif self.path == stock.CREATE:
            payload = json.loads(body)
            if payload.get('registerType') == 2 and 'gecCode' in payload:
                self.reply(code=400, status=400)
                return
            with server.lock:
                server.creates.append(payload)
                number = len(server.creates)
                server.active += 1
                server.peak = max(server.peak, server.active)
                phone = payload.get('registerType') == 1
                server.members[payload['username']] = dict(id=number, serial=700000+number,
                    username='1-'+payload['username'] if phone else payload['username'],
                    mobile=payload['username'] if phone else '', mail='' if phone else payload['username'],
                    areaCode='+1' if phone else '')
            if server.barrier and number <= 10:
                server.barrier.wait(timeout=5)
            time.sleep(0.03)
            with server.lock:
                server.active -= 1
            if server.fail_create:
                self.reply(code=500, status=500)
            else:
                self.reply()
        else:
            self.reply(code=404, status=404)

    def do_PATCH(self):
        from mini_core.stock_hierarchy import UPDATE_PARENT
        server = self.server
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if (self.path != UPDATE_PARENT or 'access_token=unit-test-session' not in self.headers.get('Cookie', '')
                or self.headers.get('X-XSRF-TOKEN') != 'csrf'+str(server.challenges)):
            self.reply(code=403, status=403)
            return
        with server.lock:
            server.patches.append(payload)
            children = [row for row in server.members.values() if row['serial'] == payload.get('serial') and row['username'] == payload.get('username')]
            parents = [row for row in server.members.values() if row['username'] == payload.get('agentUsername')]
            if set(payload) != {'serial', 'username', 'agentUsername'} or len(children) != 1 or len(parents) != 1:
                self.reply(code=400, status=400)
                return
            if server.fail_patch_at == len(server.patches):
                self.reply(code=500, status=500)
                return
            if not getattr(server, 'ignore_parent_update', False):
                children[0]['agentId'] = parents[0]['id']
        self.reply()


class StockTests(unittest.TestCase):
    def setUp(self):
        self.server = Server(('127.0.0.1', 0), Handler)
        self.server.lock = threading.Lock()
        self.server.logins, self.server.creates, self.server.members = [], [], {}
        self.server.challenges = self.server.verifies = self.server.active = self.server.peak = 0
        self.server.barrier = None
        self.server.fail_create = False
        self.server.patches = []
        self.server.fail_patch_at = None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.settings = stock.StockSettings(f'http://127.0.0.1:{self.server.server_port}', 'api', 'backend-secret')
        self.stopped = threading.Event()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def login(self, ocr=None, manual=None):
        return stock.login(self.settings, self.stopped, manual=manual,
                           ocr_factory=lambda: ocr or (lambda _: '0123'))

    def test_stock_settings_are_separate_and_reject_unconfigured_qat(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / '.env.sit').write_text('ADMIN_USERNAME=wrong-project\nADMIN_PASSWORD=wrong-password\n')
            (Path(tmp) / '.env.stock.sit').write_text('STOCK_ADMIN_USERNAME=stock-user\nSTOCK_ADMIN_PASSWORD=stock-secret\n')
            with patch.dict('os.environ'):
                settings = stock.load_settings(tmp)
                self.assertEqual(settings.username, 'stock-user')
                self.assertEqual(settings.register_password, 'qa0000')
                with self.assertRaisesRegex(ValueError, '僅提供 SIT'):
                    stock.load_settings(tmp, 'qat')

    def test_digit_ocr_keeps_repeated_digits_separated_by_blank_and_pads_image(self):
        from PIL import Image
        image = io.BytesIO()
        Image.new('RGB', (100, 30), color='white').save(image, format='PNG')
        ocr = stock.DigitOCR.__new__(stock.DigitOCR)
        ocr.model = Mock()
        ocr.model.classification.return_value = dict(charsets=['', '0', '1'], probability=[
            [0, 1, 0], [0, 1, 0], [1, 0, 0], [0, 1, 0], [1, 0, 0], [0, 0, 1]])
        self.assertEqual(ocr(image.getvalue()), '001')
        args, kwargs = ocr.model.classification.call_args
        self.assertEqual(Image.open(io.BytesIO(args[0])).size, (116, 34))
        self.assertTrue(kwargs['probability'])

    def test_captcha_retry_preserves_matching_challenge_csrf_and_session(self):
        values = iter(['9999', '0123'])
        self.login(ocr=lambda _: next(values))
        self.assertEqual([value['captchaId'] for value in self.server.logins], ['challenge-1', 'challenge-2'])
        self.assertEqual(self.server.verifies, 1)

    def test_bad_credentials_are_not_retried(self):
        self.settings = stock.StockSettings(self.settings.base_url, 'api', 'incorrect-password')
        manual = Mock()
        with self.assertRaisesRegex(ValueError, '帳號或密碼'):
            self.login(manual=manual)
        self.assertEqual(len(self.server.logins), 1)
        manual.assert_not_called()

    def test_ten_ocr_failures_switch_to_fresh_manual_challenge(self):
        manual = Mock(return_value='0123')
        self.login(ocr=lambda _: '9999', manual=manual)
        self.assertEqual(len(self.server.logins), 11)
        self.assertEqual(self.server.challenges, 11)
        manual.assert_called_once_with(IMAGE)

    def test_tenth_ocr_attempt_can_succeed_without_manual_input(self):
        values = iter(['9999'] * 9 + ['0123'])
        manual = Mock()
        self.login(ocr=lambda _: next(values), manual=manual)
        self.assertEqual(len(self.server.logins), 10)
        self.assertEqual(self.server.challenges, 10)
        self.assertEqual(self.server.verifies, 1)
        manual.assert_not_called()

    def test_invalid_ocr_shape_never_posts_and_cancel_stops(self):
        with self.assertRaises(stock.StockStopped):
            self.login(ocr=lambda _: 'abc', manual=lambda _: None)
        self.assertEqual(len(self.server.logins), 0)
        self.assertEqual(self.server.challenges, 11)

    def test_create_failure_does_not_repeat_write(self):
        cookies = self.login()
        self.server.fail_create = True
        with self.assertRaises(ValueError):
            stock.StockRegistration(self.settings, cookies, self.stopped).create('1234567890')
        self.assertEqual(len(self.server.creates), 1)

    def test_email_creation_matches_provided_payload_without_country_code(self):
        cookies = self.login()
        service = stock.StockRegistration(self.settings, cookies, self.stopped, mode='email')
        member = service.create('qa01234567@qa.qa')
        self.assertEqual(member['username'], 'qa01234567@qa.qa')
        self.assertEqual(self.server.creates[0], dict(memberType=1, registerType=2,
                         username='qa01234567@qa.qa', password='qa0000', confirmPassword='qa0000', invitationCode=''))
        self.assertEqual(len(self.server.logins), 1)

    def test_worker_email_batch_reports_type_and_omits_phone_country(self):
        import stock_worker
        release_stdin = threading.Event()
        class Input:
            def __iter__(self):
                release_stdin.wait(8)
                return iter([])
        real_login = stock.login
        def login(settings, stopped, notify, manual):
            return real_login(settings, stopped, notify, manual, ocr_factory=lambda: lambda _: '0123')
        with tempfile.TemporaryDirectory() as tmp:
            try:
                out = io.StringIO()
                with patch.object(stock_worker, 'DATA_ROOT', Path(tmp)), patch.object(stock_worker, 'load_settings', return_value=self.settings), patch.object(stock_worker, 'login', side_effect=login), patch('sys.stdin', Input()), patch('sys.argv', ['stock_worker', '--env', 'sit', '--mode', 'email', '--count', '3']), contextlib.redirect_stdout(out):
                    stock_worker.main()
                events = [json.loads(line) for line in out.getvalue().splitlines()]
                self.assertEqual(next(e for e in events if e['type']=='done')['success'], 3)
                path = Path(next(e['path'] for e in events if e['type']=='file'))
                with path.open(encoding='utf-8-sig') as file:
                    rows = list(csv.DictReader(file))
                self.assertEqual(len({row['帳號'] for row in rows}), 3)
                self.assertTrue(all(row['帳號類型']=='郵箱' and row['國碼']=='' and row['帳號'].endswith('@qa.qa') for row in rows))
                self.assertTrue(all(payload['registerType']==2 and 'gecCode' not in payload for payload in self.server.creates))
            finally:
                release_stdin.set()

    def test_worker_registers_twelve_with_one_login_ten_way_concurrency_and_chinese_csv(self):
        import stock_worker
        self.server.barrier = threading.Barrier(10)
        release_stdin = threading.Event()
        class Input:
            def __iter__(self):
                release_stdin.wait(8)
                return iter([])
        real_login = stock.login
        def login(settings, stopped, notify, manual):
            return real_login(settings, stopped, notify, manual, ocr_factory=lambda: lambda _: '0123')
        with tempfile.TemporaryDirectory() as tmp:
            try:
                out = io.StringIO()
                with patch.object(stock_worker, 'DATA_ROOT', Path(tmp)), patch.object(stock_worker, 'load_settings', return_value=self.settings), patch.object(stock_worker, 'login', side_effect=login), patch('sys.stdin', Input()), patch('sys.argv', ['stock_worker', '--env', 'sit', '--count', '12']), contextlib.redirect_stdout(out):
                    stock_worker.main()
                events = [json.loads(line) for line in out.getvalue().splitlines()]
                done = next(event for event in events if event['type'] == 'done')
                self.assertEqual(done['success'], 12)
                self.assertEqual(self.server.peak, 10)
                self.assertEqual(len(self.server.logins), 1)
                path = Path(next(event['path'] for event in events if event['type'] == 'file'))
                with path.open(encoding='utf-8-sig') as file:
                    reader = csv.DictReader(file)
                    self.assertEqual(reader.fieldnames, ['序號', '專案', '環境', '帳號類型', '會員編號', '系統編號', '國碼', '帳號', '後台帳號', '密碼', '狀態', '說明'])
                    rows = list(reader)
                self.assertEqual(len(rows), 12)
                self.assertEqual(len({row['帳號'] for row in rows}), 12)
                self.assertTrue(all(row['密碼'] == 'qa0000' and row['狀態'] == '成功' for row in rows))
                for payload in self.server.creates:
                    self.assertEqual({key: value for key, value in payload.items() if key != 'username'}, dict(memberType=1, registerType=1, password='qa0000', gecCode='CA', confirmPassword='qa0000', invitationCode=''))
            finally:
                release_stdin.set()


class StockGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_project_selection_limits_stock_to_supported_functions_and_restores_exchange(self):
        import main
        window = main.Window()
        try:
            window.project.setCurrentIndex(1)
            self.assertEqual(window.project.currentData(), 'stock')
            self.assertEqual(window.task.count(), 2)
            self.assertEqual(window.env.count(), 1)
            self.assertEqual(window.mode.currentData(), 'phone')
            self.assertEqual(window.mode.count(), 2)
            self.assertTrue(window.form.isRowVisible(window.mode))
            window.mode.setCurrentIndex(0)
            self.assertEqual(window.mode.currentData(), 'email')
            window.busy(True)
            self.assertFalse(window.project.isEnabled())
            window.busy(False)
            window.project.setCurrentIndex(0)
            self.assertEqual(window.task.count(), 5)
            self.assertEqual(window.env.count(), 2)
            self.assertEqual(window.mode.count(), 2)
        finally:
            window.close()

    def test_manual_captcha_preserves_leading_zero_and_sends_response_to_worker(self):
        import main
        window = main.Window()
        process = Mock()
        process.state.return_value = main.QProcess.ProcessState.Running
        window.process = process
        image = QPixmap(50, 20)
        image.fill(QColor('white'))
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, 'PNG')
        def enter():
            dialog = QApplication.activeModalWidget()
            field = dialog.findChild(QLineEdit)
            field.setText('0123')
            self.assertTrue(field.hasAcceptableInput())
            self.assertTrue(dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).isEnabled())
            dialog.accept()
        try:
            QTimer.singleShot(0, enter)
            window.enter_stock_captcha(dict(request_id='request-1', image=base64.b64encode(bytes(buffer.data())).decode()))
            sent = json.loads(process.write.call_args.args[0])
            self.assertEqual(sent, dict(type='captcha_response', request_id='request-1', value='0123'))
        finally:
            window.process = None
            window.close()
