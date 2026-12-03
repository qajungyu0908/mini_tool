import contextlib
from decimal import Decimal
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from mini_core.deposit import DepositService, same_amount, parse_amount, prepare_admin_session, settlement_totals


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Set-Cookie', 'XSRF-TOKEN=local; Path=/')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s, path = self.server, urlsplit(self.path).path
        s.gets.append(path)
        params = parse_qs(urlsplit(self.path).query)
        if path == '/uc/tenant-config':
            data = [dict(itemKey='register', content=dict(enNames=['United States'])), dict(itemKey='verifyCode', content=dict(usedList=[]))]
        elif path == '/uc/country-list':
            data = [dict(enName='United States', areaCode='+1')]
        elif path == '/uc/info':
            data = dict(id=42, roleId=1, email='qa-local@qa.qa', phoneNumber='2345678')
        elif path == '/admin/system/employee/login':
            data = {}
        elif path.endswith('/captcha'):
            data = dict(captchaId='local')
        elif path == '/uc/staticIntro/page-query':
            data = dict(content=[dict(isRecharge=True, staticIntroDetails=[dict(title='QUICK_DEPOSIT')])])
        elif path == '/uc/payment/address-manage/getPaymentCurrencyAddressList':
            data = dict(trc=dict(cryptoCurrency='USDT_TRC20', address='TQA'))
        elif path == '/uc/memberWalletInfo':
            balance = s.available_after if s.credited else s.available_before
            ledger = s.ledger_after if s.credited else s.ledger_before
            data = dict(memberId=42, availableBalance=balance, walletInfo=dict(walletBalance=ledger, lockedBalance=s.locked_balance))
        elif path == '/admin/finance/wallet/page-query':
            data = dict(page=dict(content=[s.order] if s.order else [], totalPages=1))
        elif path == '/uc/deposit/page-query':
            row = dict(s.order) if s.order else None
            if row and s.bad_front_amount:
                row['currencyAmount'] = 776
            data = dict(content=[row] if row else [], totalPages=1)
        elif path == '/uc/transaction/page-query':
            rows = []
            if s.credited:
                before_deposit = Decimal(str(s.ledger_before)) + Decimal(str(s.bonus))
                rows.append(dict(id=501, depositOrderId=101, type='RECHARGE_ONLINE', symbol='USDT', amount=s.amount, beforeBalance=str(before_deposit), balance=s.ledger_after, txId='1', address='TQA'))
                if s.bonus:
                    rows.append(dict(id=500, depositOrderId=None, type='FIRST_DEPOSIT_REBATE', symbol='USDT', amount=s.bonus, coinPaid=s.bonus, fee=0, beforeBalance=s.ledger_before, balance=str(before_deposit)))
            data = dict(content=rows, totalPages=1)
        else:
            return self.reply(dict(code=404, message=path), 404)
        self.reply(dict(code=200, data=data))

    def do_POST(self):
        s = self.server
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        s.posts.append((self.path, payload))
        if self.headers.get('X-XSRF-TOKEN') != 'local':
            return self.reply(dict(code=403, message='CSRF'), 403)
        if self.path.startswith('/uc/login/'):
            if payload['password'] != 'test-password':
                return self.reply(dict(code=401, message='登入失敗'), 401)
        elif self.path == '/admin/system/employee/login':
            pass
        elif self.path == '/uc/udun-wallet/quick-deposit':
            s.amount = payload['amount']
            s.order = dict(id=101, memberId=42, emailOrPhone=s.account, currencyName='USDT_TRC20', currencyAmount=s.amount, realAmount=s.amount, rate=1, txId='1', address='TQA', type='RECHARGE_MEMBER_QUICK', status='PROCESSING', createTime=datetime.now(timezone.utc).isoformat())
        elif self.path == '/admin/finance/wallet/update':
            s.order['status'], s.credited = 'SUCCESS', True
        else:
            return self.reply(dict(code=404, message=self.path), 404)
        self.reply(dict(code=200, data={}))


class DepositTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        s = self.server
        s.order = None
        s.credited = s.bad_front_amount = False
        s.account = 'qa-local@qa.qa'
        s.available_before = s.ledger_before = 10
        s.available_after = s.ledger_after = 787
        s.locked_balance = 0
        s.bonus = 0
        s.posts = []
        s.gets = []
        self.thread = threading.Thread(target=s.serve_forever, daemon=True)
        self.thread.start()
        base = f'http://127.0.0.1:{s.server_port}'
        self.config = SimpleNamespace(front_base_url=base, admin_base_url=base)
        settings = SimpleNamespace(base_url=base, username='qa-admin', password='local-secret', google_code='', captcha='1111')
        self.settings = patch('mini_core.deposit.load_admin_settings', return_value=settings)
        self.settings.start()
        self.service = DepositService(self.config, amount=777)

    def tearDown(self):
        self.settings.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_existing_email_direct_review_and_settlement(self):
        message = self.service.run('qa-local@qa.qa', 'test-password', 'email', '', threading.Event())
        self.assertIn('充值成功', message)
        self.assertEqual(self.service.details['balance_before'], '10')
        self.assertEqual(self.service.details['balance_after'], '787')
        self.assertEqual(self.service.details['order_id'], '101')
        self.assertEqual(self.service.details['transaction_id'], '501')
        submissions = [p for path, p in self.server.posts if path == '/uc/udun-wallet/quick-deposit']
        self.assertEqual(len(submissions), 1)
        self.assertEqual(submissions[0]['amount'], 777)

    def test_existing_phone_uses_single_review_only(self):
        self.server.account = '2345678'
        self.service.run('2345678', 'test-password', 'phone', '1', threading.Event())
        paths = [path for path, _ in self.server.posts]
        self.assertEqual(paths.count('/admin/finance/wallet/update'), 1)
        self.assertFalse(any('/approval/' in path for path in paths + self.server.gets))
        self.assertNotIn('approval_id', self.service.details)
        login = self.server.posts[0][1]
        self.assertEqual(login['countryEnName'], 'United States')

    def test_prepared_admin_session_is_reused_without_another_login(self):
        session = prepare_admin_session(self.config)
        service = DepositService(self.config, amount=777, admin_session=session)
        service.run('qa-local@qa.qa', 'test-password', 'email', '', threading.Event())
        logins = [path for path, _ in self.server.posts if path == '/admin/system/employee/login']
        self.assertEqual(len(logins), 1)
        self.assertEqual(service.details['order_status'], 'SUCCESS')

    def test_rounded_front_balance_and_precise_ledger_both_settle(self):
        self.server.available_before = 450798337.828693
        self.server.ledger_before = 450798337.8286925
        self.server.available_after = 450799114.828693
        self.server.ledger_after = 450799114.8286925
        self.server.locked_balance = 3258
        message = self.service.run('qa-local@qa.qa', 'test-password', 'email', '', threading.Event())
        self.assertIn('充值成功', message)
        self.assertEqual(self.service.details['wallet_balance_expected'], '450799114.8286925')
        self.assertEqual(self.service.details['balance_after'], '450799114.828693')
        self.assertEqual(self.service.details['transaction_id'], '501')

    def test_real_ledger_difference_is_not_ignored(self):
        self.assertTrue(same_amount('450799114.8286925', '450799114.828693', places=6))
        self.assertFalse(same_amount('450799114.8286925', '450799114.828693'))
        self.assertFalse(same_amount('450799113.828693', '450799114.828693', places=6))

    def test_first_deposit_rebate_is_explained_by_continuous_ledger(self):
        self.server.available_before = self.server.ledger_before = 200000
        self.server.available_after = self.server.ledger_after = 200300.3
        self.server.bonus = 0.3
        service = DepositService(self.config, amount='300')
        service.run('qa-local@qa.qa', 'test-password', 'email', '', threading.Event())
        self.assertEqual(service.details['bonus_amount'], '0.3')
        self.assertEqual(Decimal(service.details['wallet_balance_expected']), Decimal('200300.3'))
        self.assertEqual(len([path for path, _ in self.server.posts if path == '/uc/udun-wallet/quick-deposit']), 1)

    def test_missing_rebate_evidence_is_not_treated_as_success(self):
        txn = dict(id=2, depositOrderId=101, type='RECHARGE_ONLINE', symbol='USDT', amount=300, beforeBalance='200000.3', balance='200300.3')
        with self.assertRaisesRegex(ValueError, '不連續'):
            settlement_totals([txn], set(), 101, Decimal('200000'), Decimal('300'))

    def test_blank_amount_defaults_to_100(self):
        self.server.available_after = self.server.ledger_after = 110
        service = DepositService(self.config)
        service.run('qa-local@qa.qa', 'test-password', 'email', '', threading.Event())
        self.assertEqual(service.details['amount'], '100')
        submission = next(payload for path, payload in self.server.posts if path == '/uc/udun-wallet/quick-deposit')
        self.assertEqual(submission['amount'], 100)

    def test_custom_decimal_amount_is_submitted_and_verified(self):
        self.server.available_after = self.server.ledger_after = 133.45
        service = DepositService(self.config, amount='123.45')
        service.run('qa-local@qa.qa', 'test-password', 'email', '', threading.Event())
        self.assertEqual(service.details['amount'], '123.45')
        submission = next(payload for path, payload in self.server.posts if path == '/uc/udun-wallet/quick-deposit')
        self.assertEqual(submission['amount'], 123.45)

    def test_invalid_amount_is_rejected_before_any_requests(self):
        for value in ('0', '-1', 'abc', 'NaN', 'Infinity', '1.123456789'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                DepositService(self.config, amount=value)
        self.assertEqual(parse_amount('   '), 100)
        self.assertEqual(self.server.posts, [])

    def test_wrong_password_cannot_submit_deposit(self):
        with self.assertRaisesRegex(ValueError, '登入失敗'):
            self.service.run('qa-local@qa.qa', 'wrong-password', 'email', '', threading.Event())
        self.assertIsNone(self.server.order)

    def test_front_order_mismatch_stops_before_review(self):
        self.server.bad_front_amount = True
        with self.assertRaisesRegex(ValueError, '金額或幣別不符'):
            self.service.run('qa-local@qa.qa', 'test-password', 'email', '', threading.Event())
        self.assertNotIn('/admin/finance/wallet/update', [path for path, _ in self.server.posts])
        self.assertFalse(self.server.credited)

    def test_stop_before_login_creates_nothing(self):
        stopped = threading.Event()
        stopped.set()
        with self.assertRaisesRegex(ValueError, '已停止'):
            self.service.run('qa-local@qa.qa', 'test-password', 'email', '', stopped)
        self.assertEqual(self.server.posts, [])


class DepositWorkerTests(unittest.TestCase):
    def run_worker(self, fail_registration=False, count=1, stop_after_first=False, force_concurrency=False):
        import deposit_worker
        events, calls, created = [], [], []
        lock = threading.Lock()
        barrier = threading.Barrier(10, timeout=3) if force_concurrency else None
        class Registration:
            password = 'new-secret'
            country_code = '1'
            admin_cookies = None
            def __init__(self, *_):
                pass
            def new_account(self):
                with lock:
                    account = 'qa-created@qa.qa' if not created else f'qa-created{len(created)+1}@qa.qa'
                    created.append(account)
                    return account
            def register(self, account):
                calls.append(('register', account))
                if fail_registration:
                    if barrier:
                        barrier.wait()
                    raise ValueError('註冊未完成')
        class Deposit:
            details = {'order_id': '101'}
            def __init__(self, *_, **kwargs):
                pass
            def run(self, account, password, mode, code, stopped):
                calls.append(('deposit', account, password))
                if barrier:
                    barrier.wait()
                if stop_after_first:
                    stopped.set()
                return '充值成功'
        payload = dict(task='deposit_new', env='sit', mode='email', count=count)
        with tempfile.TemporaryDirectory() as tmp, patch.object(deposit_worker, 'ROOT', Path(tmp)), patch.object(deposit_worker, 'configure_environment', return_value=SimpleNamespace()), patch.object(deposit_worker, 'RegistrationService', Registration), patch.object(deposit_worker, 'DepositService', Deposit), patch.object(deposit_worker, 'prepare_admin_session', return_value={'username':'qa','cookies':None}) as prepare_auth, patch.object(deposit_worker, 'emit', side_effect=lambda kind, **data: events.append(dict(type=kind, **data))), patch('sys.stdin', io.StringIO(json.dumps(payload)+'\n')), patch.dict(os.environ):
            deposit_worker.main()
            import csv
            with next((Path(tmp)/'results').glob('*.csv')).open(encoding='utf-8-sig') as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(len(rows), len(created))
            self.assertNotIn("elapsed_seconds", rows[0])
            self.assertIn("充值單編號", rows[0])
            self.assertIn('qa-created@qa.qa', {row['帳號'] for row in rows})
            prepare_auth.assert_called_once()
        return calls, events

    def test_new_account_registers_once_before_deposit(self):
        calls, events = self.run_worker()
        self.assertEqual(calls, [('register', 'qa-created@qa.qa'), ('deposit', 'qa-created@qa.qa', 'new-secret')])
        self.assertEqual([e for e in events if e['type']=='done'][0]['success'], 1)

    def test_registration_error_does_not_deposit(self):
        calls, events = self.run_worker(fail_registration=True)
        self.assertEqual(calls, [('register', 'qa-created@qa.qa')])
        result = [e for e in events if e['type']=='result'][0]
        self.assertEqual(result['status'], '待確認')
        self.assertEqual(result['password'], 'new-secret')

    def test_batch_creates_and_deposits_once_per_distinct_account(self):
        calls, events = self.run_worker(count=3)
        registrations = [call[1] for call in calls if call[0] == 'register']
        deposits = [call[1] for call in calls if call[0] == 'deposit']
        self.assertEqual(len(set(registrations)), 3)
        self.assertEqual(set(registrations), set(deposits))
        self.assertEqual(sorted(event['index'] for event in events if event['type'] == 'result'), [1, 2, 3])
        done = [event for event in events if event['type'] == 'done'][0]
        self.assertEqual((done['total'], done['success'], done['failed']), (3, 3, 0))

    def test_batch_stops_dispatch_after_failure_and_drains_ten(self):
        calls, events = self.run_worker(count=30, fail_registration=True, force_concurrency=True)
        self.assertEqual(len(calls), 10)
        self.assertTrue(all(call[0] == 'register' for call in calls))
        done = [event for event in events if event['type'] == 'done'][0]
        self.assertEqual((done['total'], done['success'], done['failed']), (30, 0, 10))

    def test_stop_preserves_ten_inflight_results(self):
        calls, events = self.run_worker(count=30, stop_after_first=True, force_concurrency=True)
        self.assertEqual(len(calls), 20)
        done = [event for event in events if event['type'] == 'done'][0]
        self.assertTrue(done['stopped'])
        self.assertEqual((done['total'], done['success']), (30, 10))

    def test_new_account_deposit_reaches_ten_concurrent_tasks(self):
        calls, events = self.run_worker(count=20, force_concurrency=True)
        self.assertEqual(len({call[1] for call in calls if call[0] == 'register'}), 20)
        done = [event for event in events if event['type'] == 'done'][0]
        self.assertEqual((done['success'], done['failed']), (20, 0))
