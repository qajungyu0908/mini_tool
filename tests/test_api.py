"""Exercise the real requests transport against a local API, never live accounts."""
import contextlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from mini_core.registration import RegistrationService
from mini_core.rate_limit import verification_send_lock
from worker import run_batch


class TestServer(ThreadingHTTPServer):
    request_queue_size = 128


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, data, status=200):
        content = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Set-Cookie', 'XSRF-TOKEN=test%20token; Path=/')
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        path = urlsplit(self.path).path
        server = self.server
        if path == '/uc/tenant-config':
            self.reply(dict(code=200, data=[dict(itemKey='register', content=dict(emailRegister=True, phoneRegister=True, enNames=['Bahamas'])), dict(itemKey='verifyCode', content=dict(usedList=['register'] if server.verification else []))]))
        elif path == '/uc/country-list':
            self.reply(dict(code=200, data=[dict(enName='Bahamas', areaCode='+1242')]))
        elif path == '/uc/info':
            self.reply(dict(code=200, data=dict(id=1234567890)))
        elif path.endswith('/captcha'):
            self.reply(dict(code=200, data=dict(captchaId='challenge')))
        elif path == '/admin/system/employee/login':
            self.reply(dict(code=200, data={}))
        elif path == '/admin/system/tenant/config/one':
            self.reply(dict(code=200, data=dict(content=dict(usedList=['register']))))
        elif path == '/admin/system/verify-code/page-query':
            account = parse_qs(urlsplit(self.path).query)['verifySend'][0]
            with server.lock:
                rows = list(server.codes.get(account, []))
            self.reply(dict(code=200, data=dict(content=rows, totalPages=1)))
        else:
            self.reply(dict(code=404), 404)

    def do_POST(self):
        server = self.server
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.headers.get('X-XSRF-TOKEN') != 'test token':
            self.reply(dict(code=403, message='CSRF token missing'), 403)
            return
        if self.path == '/admin/system/employee/login':
            with server.lock:
                server.logins += 1
            self.reply(dict(code=200, data={}))
        elif self.path.startswith('/uc/verify-code/'):
            account = payload.get('email') or payload['phoneNumber']
            row = dict(id=account, verifySend=account, scene='REGISTER', verifyType='EMAIL' if 'email' in payload else 'PHONE', verifyCode='654321', createTime=datetime.now(timezone.utc).isoformat())
            with server.lock:
                server.codes[account] = [row]
                server.sends.append(payload)
            self.reply(dict(code=200, data={}))
        elif self.path.startswith('/uc/register/'):
            with server.lock:
                server.payloads.append(payload)
                server.active += 1
                server.peak = max(server.peak, server.active)
                number = len(server.payloads)
            if server.registration_barrier and number <= 10:
                server.registration_barrier.wait(timeout=5)
            time.sleep(0.04)
            with server.lock:
                server.active -= 1
            self.reply(dict(code=200, data={}))
        else:
            self.reply(dict(code=404), 404)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.server = TestServer(('127.0.0.1', 0), Handler)
        self.server.registration_barrier = None
        self.server.verification = False
        self.server.codes = {}
        self.server.sends = []
        self.server.payloads = []
        self.server.logins = self.server.active = self.server.peak = 0
        self.server.lock = threading.Lock()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        base = f'http://127.0.0.1:{self.server.server_port}'
        self.config = SimpleNamespace(front_base_url=base, admin_base_url=base, env_file=Path('.env.sit'))
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, dict(REGISTER_PASSWORD='test-password', REGISTER_EMAIL_DOMAIN='qa.qa', REGISTER_COUNTRY_CODE='1242', REGISTER_INVITATION_CODE='invite', REGISTER_TRADE_PASSWORD='trade-password'), clear=False)
        self.env.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()
        self.env.stop()

    def test_email_api_has_real_ten_way_concurrency_and_unique_accounts(self):
        self.server.registration_barrier = threading.Barrier(10)
        service = RegistrationService(self.config, 'email', self.tmp.name)
        rows = []
        def operation(index):
            account = service.new_account()
            service.register(account)
            return dict(index=index, account=account, password=service.password, status='成功', message='ok')
        with contextlib.redirect_stdout(io.StringIO()):
            result = run_batch(17, operation, rows.append, threading.Event())
        self.assertEqual(result, (17, 0))
        self.assertEqual(len(rows), 17)
        self.assertEqual(len({row['account'] for row in rows}), 17)
        self.assertTrue(all(len(row['account'].split('@')[0]) == 10 for row in rows))
        self.assertEqual(self.server.peak, 10)
        self.assertEqual(self.server.logins, 0)
        for payload in self.server.payloads:
            self.assertEqual(set(payload), {'email', 'password', 'promotion', 'verifyCode', 'tradePassword'})
            self.assertEqual(payload['password'], 'test-password')
            self.assertEqual(payload['verifyCode'], '')
            self.assertEqual(payload['promotion'], 'invite')

    def test_invitation_override_is_sent_without_changing_default(self):
        service = RegistrationService(self.config, 'email', self.tmp.name)
        original = service.invitation
        service.register(service.new_account(), invitation_code='PARENT-CODE')
        service.register(service.new_account())
        self.assertEqual(self.server.payloads[0]['promotion'], 'PARENT-CODE')
        self.assertEqual(self.server.payloads[1]['promotion'], original)
        self.assertEqual(service.invitation, original)

    def test_registration_can_return_member_id_for_result_display(self):
        service = RegistrationService(self.config, 'email', self.tmp.name)
        profile = service.register(service.new_account(), include_profile=True)
        self.assertEqual(profile['id'], 1234567890)

    def test_phone_payload_uses_country_name(self):
        service = RegistrationService(self.config, 'phone', self.tmp.name)
        account = service.new_account()
        service.register(account)
        payload = self.server.payloads[0]
        self.assertEqual(payload['phoneNumber'], account)
        self.assertEqual(payload['countryEnName'], 'Bahamas')
        self.assertEqual(len(account), 10)
        self.assertNotIn('email', payload)

    def test_enabled_verification_uses_admin_api_and_passes_code_to_registration(self):
        self.server.verification = True
        settings = SimpleNamespace(base_url=self.config.admin_base_url, username='local', password='local-password', google_code='', captcha='1111')
        with patch('mini_core.registration.load_admin_settings', return_value=settings):
            service = RegistrationService(self.config, 'phone', self.tmp.name)
        with patch('mini_core.registration.verification_send_lock', side_effect=lambda path: verification_send_lock(path, interval=0)):
            service.register(service.new_account())
        self.assertEqual(self.server.logins, 1)
        self.assertEqual(self.server.sends[0]['scene'], 'REGISTER')
        self.assertEqual(self.server.sends[0]['areaCode'], '+1242')
        self.assertEqual(self.server.payloads[0]['verifyCode'], '654321')
