import argparse
import csv
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from PySide6.QtWidgets import QApplication
import requests

import custody_worker
from mini_core.custody import AccountCsv, CustodyAccount, authenticate, entrust, safe_message


class Server(ThreadingHTTPServer):
    request_queue_size = 128


class Handler(BaseHTTPRequestHandler):
    def date_time_string(self, timestamp=None):
        clock = getattr(self.server, 'clock', None)
        return format_datetime(clock, usegmt=True) if clock else super().date_time_string(timestamp)
    def log_message(self, *_):
        pass

    def reply(self, code=200, data=None, token=None):
        body = json.dumps(dict(code=code, data=data, message='ok' if code == 200 else '拒絕')).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Set-Cookie', 'XSRF-TOKEN=local-xsrf; Path=/')
        if token:
            self.send_header('Set-Cookie', f'access_token={token}; Path=/; HttpOnly')
        self.end_headers()
        self.wfile.write(body)

    def identity(self):
        cookies = SimpleCookie(self.headers.get('Cookie', ''))
        token = cookies.get('access_token')
        return self.server.tokens.get(token.value) if token else None

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/admin/custody/robot/page-query':
            self.reply(data=dict(content=[dict(id=9, type='FUTURES')], last=True))
        elif path == '/admin/custody/robot/signals/page-query':
            self.reply(data=dict(content=[dict(id=13, signals='panda')], last=True))
        elif path == '/admin/futures/rounds/page-query':
            clock = self.server.clock or datetime.now(timezone.utc)
            start = clock.replace(second=0, microsecond=0, minute=clock.minute//5*5) - timedelta(minutes=5)
            self.reply(data=dict(content=[dict(tradingPair='BTCUSDT', periodType='_5m', state='CLOSED',
                                              roundCode='CLOSED-ROUND', startTime=start.isoformat(),
                                              endTime=(start + timedelta(minutes=5)).isoformat())], last=True))
        elif path == '/admin/custody/operation/page-query':
            self.reply(data=dict(content=sorted(self.server.operations, key=lambda row: row['id'], reverse=True), last=True))
        elif path.startswith('/admin/custody/operation/entrust-detail/'):
            self.reply(data=self.server.operation_details)
        elif path == '/admin/custody/entrust/page-query':
            query = parse_qs(urlsplit(self.path).query)
            page, size = int(query['pageNo'][0]), int(query['pageSize'][0])
            with self.server.lock:
                records = sorted(self.server.records, key=lambda r: r['id'], reverse=True)
            self.reply(data=dict(content=records[(page-1)*size:page*size], totalElements=len(records), last=page*size >= len(records)))
        elif path == '/admin/system/employee/login':
            self.reply(data={})
        elif path == '/admin/system/employee/login/captcha':
            self.reply(data={'captchaId': 'local-challenge'})
        elif self.path == '/uc/tenant-config':
            self.reply(data=[dict(itemKey='register', content=dict(enNames=['CA'], emailRegister=True, phoneRegister=True)),
                             dict(itemKey='verifyCode', content=dict(usedList=[]))])
        elif self.path == '/uc/country-list':
            self.reply(data=[dict(areaCode=1, enName='CA')])
        elif self.path == '/uc/info':
            gate = getattr(self.server, 'info_gate', None)
            if gate:
                gate.wait(4)
            name = self.identity()
            if not name:
                self.reply(401)
            else:
                self.reply(data=dict(id=str(sum(name.encode())), email=name, phoneNumber=name, roleId=1))
        else:
            self.reply(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.headers.get('X-XSRF-TOKEN') != 'local-xsrf':
            return self.reply(403)
        if self.path == '/admin/system/employee/login':
            self.reply(data={})
        elif self.path == '/admin/custody/operation':
            identifier = len(self.server.operations) + 1
            self.server.operation_posts.append((self.path, body))
            self.server.operations.append(dict(id=identifier, signals='panda', status='PENDING', followCount=0, **body))
            self.reply(data=dict(id=identifier))
        elif self.path == '/admin/custody/operation/buy':
            self.server.operation_posts.append((self.path, body))
            self.server.operation_details = [dict(id=row['id'], memberId=row['memberId']) for row in self.server.records
                                             if row.get('status') == 'IN_CUSTODY' and row.get('signals') == 'panda' and row.get('custodyOperationId') in (None,'',0,'0')]
            for row in self.server.records:
                if row.get('status') == 'IN_CUSTODY' and row.get('signals') == 'panda' and row.get('custodyOperationId') in (None,'',0,'0'):
                    row['custodyOperationId'] = self.server.operations[-1]['id']
            self.server.operations[-1].update(status='HOLDING', followCount=len(self.server.operation_details), positionPercentage=body['positionPercentage'])
            self.reply(data={})
        elif self.path == '/admin/custody/operation/sell':
            self.server.operation_posts.append((self.path, body))
            self.server.operations[-1].update(status='SETTLED',orderTrend=body['orderTrend'],profitRate=body['profitRate'])
            self.reply(data={})
        elif self.path in ('/admin/custody/entrust/batch-approve', '/admin/custody/entrust/batch-reject'):
            with self.server.lock:
                self.server.reviews.append((self.path, body))
                if not self.server.review_failure:
                    target = 'IN_CUSTODY' if self.path.endswith('approve') else 'REJECTED'
                    for row in self.server.records:
                        if row['id'] in body['entrustIds']:
                            row['status'] = target
            self.reply(400 if self.server.review_failure else 200, data={})
        elif self.path.startswith('/uc/register/'):
            name = body.get('email', body.get('phoneNumber'))
            token = 'registered-' + name
            self.server.tokens[token] = name
            self.reply(data={}, token=token)
        elif self.path.startswith('/uc/login/'):
            name = body.get('email', body.get('phoneNumber'))
            with self.server.lock:
                self.server.logins.append(name)
                token = f'new-token-{len(self.server.logins)}'
                if body['password'] == 'correct-password':
                    self.server.tokens[token] = name
            if body['password'] != 'correct-password':
                return self.reply(401)
            self.reply(data={}, token=token)
        elif self.path == '/uc/custody/entrust':
            name = self.identity()
            if not name:
                return self.reply(401)
            with self.server.lock:
                self.server.orders.append((name, body))
                identifier = 100 + len(self.server.orders)
                if self.server.order_code == 200:
                    self.server.records.append(dict(id=identifier, orderSerialId=f'CUSTODY-{identifier}',
                                                    memberId=str(sum(name.encode())), signals='panda', status='APPLYING'))
            # Source tokens must be durable before the first custody write.
            if self.server.source:
                stored = self.server.source.read_text(encoding='utf-8-sig')
                token = SimpleCookie(self.headers.get('Cookie', ''))['access_token'].value
                if token not in stored:
                    self.server.unsaved = True
            self.reply(self.server.order_code, data=dict(id=identifier) if self.server.return_id else None)
        else:
            self.reply(404)


class CustodyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / 'accounts.csv'
        self.server = Server(('127.0.0.1', 0), Handler)
        self.server.tokens, self.server.logins, self.server.orders = {}, [], []
        self.server.lock = threading.Lock()
        self.server.source = self.source
        self.server.unsaved = False
        self.server.order_code = 200
        self.server.records = []
        self.server.return_id = True
        self.server.reviews = []
        self.server.review_failure = False
        self.server.operations, self.server.operation_posts, self.server.operation_details = [], [], []
        self.server.clock = None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.config = SimpleNamespace(front_base_url=f'http://127.0.0.1:{self.server.server_port}',
                                      admin_base_url=f'http://127.0.0.1:{self.server.server_port}', name='sit')

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join()
        self.tmp.cleanup()

    def fixture(self, count=3, chinese=False, password='correct-password'):
        self.source.write_text(('帳號,密碼,登入權杖,環境,其他\n' if chinese else 'Email,Password,Token,環境,其他\n') + ''.join(
            f'qa{i}@qa.qa,{password},old-{i},sit,保留-{i}\n' for i in range(count)), encoding='utf-8-sig')
        return self.source.read_bytes()

    def execute(self, **overrides):
        self.events = []
        payload = dict(env='sit', mode='email', **overrides)
        with patch.object(custody_worker, 'ROOT', self.root), patch.object(custody_worker, 'configure_environment', return_value=self.config), patch.object(custody_worker, 'prepare_admin_session', return_value={'cookies': requests.cookies.RequestsCookieJar()}):
            folder = self.root / 'results'; folder.mkdir(exist_ok=True)
            custody_worker._run_accounts(payload, threading.Event(), lambda kind, **data: self.events.append(dict(type=kind, **data)), self.config, folder, str(time.time_ns()), None, self.source)

    def test_account_records_refresh_backup_and_orders_are_durable(self):
        original = self.fixture()
        backups = []
        make_backup = AccountCsv.backup_original
        def capture_backup(store):
            path = make_backup(store)
            backups.append(path.read_bytes())
            return path
        with patch.object(AccountCsv, 'backup_original', capture_backup):
            self.execute()
        self.assertEqual(backups, [original])
        self.assertEqual(list(self.root.glob('accounts.csv.bak_*')), [])
        self.assertEqual(list(self.root.glob('*.lock')), [])
        with self.source.open(encoding='utf-8-sig', newline='') as file:
            reader = csv.DictReader(file)
            self.assertEqual(reader.fieldnames, ['Email', 'Password', 'Token', '環境', '其他'])
            for i, row in enumerate(reader):
                self.assertEqual(row['其他'], f'保留-{i}')
                self.assertEqual(self.server.tokens[row['Token']], row['Email'])
        self.assertEqual(len(self.server.orders), 3)
        self.assertFalse(self.server.unsaved)
        self.assertTrue(all(body == {'signals': 'panda'} for _, body in self.server.orders))
        self.assertEqual(self.events[-1]['success'], 3)
        prep = [event for event in self.events if event['type'] == 'progress' and event.get('phase') == 'prepare']
        self.assertTrue(any(event['phase_completed'] > 0 for event in prep))
        self.assertEqual(prep[-1]['phase_completed'], 3)
        self.assertTrue(all('token' not in event for event in self.events if event['type'] == 'result'))
        report = next(e['path'] for e in self.events if e['type'] == 'file')
        text = Path(report).read_text(encoding='utf-8-sig')
        self.assertNotIn('登入權杖', text)
        self.assertIn('托管單編號', text)
        self.assertNotIn('托管系統編號', text)
        self.assertIn('CUSTODY-101', text)
        self.assertEqual(self.server.reviews, [])
        self.assertNotIn('elapsed_seconds', text)

    def test_chinese_csv_and_missing_token_column(self):
        self.fixture(chinese=True)
        self.source.write_text(self.source.read_text(encoding='utf-8-sig').replace('登入權杖,', '').replace('old-0,','').replace('old-1,','').replace('old-2,',''), encoding='utf-8-sig')
        self.execute()
        self.assertIn('登入權杖', self.source.read_text(encoding='utf-8-sig'))
        self.assertEqual(len(self.server.orders), 3)

    def test_login_failure_never_submits_orders_and_stops_scheduling(self):
        self.fixture(count=30, password='wrong')
        self.execute()
        self.assertEqual(self.server.orders, [])
        self.assertLessEqual(len(self.server.logins), 10)
        self.assertGreater(self.events[-1]['failed'], 0)

    def test_source_write_failure_preserves_recovery_tokens_and_blocks_all_orders(self):
        original = self.fixture(count=20)
        with patch.object(AccountCsv, 'save', side_effect=OSError('source write refused')):
            with self.assertRaisesRegex(ValueError, 'source write refused'):
                self.execute()
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.server.orders, [])
        self.assertLessEqual(len(self.server.logins), 10)
        self.assertEqual(list(self.root.glob('*.bak_*')), [])
        self.assertEqual(list(self.root.glob('*.lock')), [])
        recovery, = (self.root / 'results').glob('custody_accounts_recovery_*.csv')
        self.assertIn('new-token-', recovery.read_text(encoding='utf-8-sig'))

    def test_custody_failure_is_not_retried(self):
        self.fixture(count=1)
        self.server.order_code = 400
        self.execute()
        self.assertEqual(len(self.server.orders), 1)
        self.assertEqual(self.events[-1]['failed'], 1)
        self.assertEqual(self.events[-1]['success'], 0)

    def test_failed_creation_never_runs_requested_review(self):
        self.fixture(count=1)
        self.server.order_code = 400
        self.execute(review='approve')
        self.assertEqual(self.server.reviews, [])

    def test_ambiguous_order_match_never_runs_requested_review(self):
        self.fixture(count=1)
        with patch('custody_worker.CustodyAudit.reconcile', side_effect=ValueError('無法唯一配對')):
            self.execute(review='reject')
        self.assertEqual(self.server.reviews, [])
        self.assertEqual(self.events[-1]['failed'], 1)

    def test_requested_orders_rotate_accounts_and_do_not_exceed_count(self):
        self.fixture(count=2)
        self.execute(count=5)
        self.assertEqual(len(self.server.logins), 2)
        self.assertEqual(len(self.server.orders), 5)
        from collections import Counter
        self.assertEqual(Counter(name for name, _ in self.server.orders), {'qa0@qa.qa': 3, 'qa1@qa.qa': 2})
        self.assertEqual(self.events[-1]['total'], 5)
        self.assertEqual(self.events[-1]['success'], 5)
        self.assertEqual(len([e for e in self.events if e['type'] == 'result']), 5)

    def test_approve_reviews_only_created_internal_ids_and_records_verified_status(self):
        self.fixture(count=3)
        self.server.records.append(dict(id=90, orderSerialId='OLD', memberId='42', signals='panda', status='APPLYING'))
        self.execute(review='approve')
        self.assertEqual(self.server.reviews, [('/admin/custody/entrust/batch-approve', {'entrustIds': [101, 102, 103]})])
        self.assertEqual(self.server.records[0]['status'], 'APPLYING')
        results = [e for e in self.events if e['type'] == 'result']
        self.assertTrue(all(e['custody_review_status'] == '已通過' and e['custody_status'] == 'IN_CUSTODY' for e in results))
        self.assertEqual(self.events[-1]['success'], 3)

    def test_reject_reviews_only_created_ids(self):
        self.fixture(count=2)
        self.execute(review='reject')
        self.assertEqual(self.server.reviews, [('/admin/custody/entrust/batch-reject', {'entrustIds': [101, 102]})])
        results = [e for e in self.events if e['type'] == 'result']
        self.assertTrue(all(e['custody_review_status'] == '已拒絕' and e['custody_status'] == 'REJECTED' for e in results))

    def test_review_failure_is_not_replayed_and_created_count_remains_correct(self):
        self.fixture(count=2)
        self.server.review_failure = True
        self.execute(review='approve')
        self.assertEqual(len(self.server.reviews), 1)
        self.assertEqual(self.events[-1]['failed'], 2)
        self.assertEqual([e['message'] for e in self.events if e['type'] == 'log'], ['已創建 2 筆托管'])
        self.assertTrue(all(e['custody_review_status'] == '待確認' for e in self.events if e['type'] == 'result'))

    def test_full_operation_pipeline_includes_existing_approved_panda_orders(self):
        self.fixture(count=2)
        self.server.clock = datetime(2026,12,9,9,27,tzinfo=timezone.utc)
        self.server.records.append(dict(id=90, memberId=7, signals='panda', status='IN_CUSTODY', orderSerialId='OLD'))
        self.server.records.append(dict(id=80, memberId=8, signals='panda', status='IN_CUSTODY',
                                        orderSerialId='OTHER-OPERATION', custodyOperationId=999))
        self.execute(review='approve', operation=True)
        self.assertEqual(self.events[-1]['success'], 2)
        self.assertEqual([path for path, _ in self.server.operation_posts], ['/admin/custody/operation', '/admin/custody/operation/buy', '/admin/custody/operation/sell'])
        self.assertEqual({row['id'] for row in self.server.operation_details}, {90,101,102})
        results = [event for event in self.events if event['type']=='result']
        self.assertTrue(all(row['follow_status']=='已跟買' and row['sell_status']=='已賣出' for row in results))
        report = Path(next(event['path'] for event in self.events if event['type']=='file'))
        text = report.read_text(encoding='utf-8-sig')
        self.assertNotIn('登入權杖', text)
        self.assertIn('操盤期號', text)
        self.assertIn('操盤總跟買筆數', text)

    def test_rejected_review_blocks_operation_creation_and_follow(self):
        self.fixture(count=1)
        self.server.review_failure=True
        self.execute(review='approve', operation=True)
        self.assertEqual(self.server.operation_posts, [])

    def test_fewer_orders_only_refresh_needed_accounts(self):
        self.fixture(count=5)
        self.execute(count=1)
        self.assertEqual(len(self.server.logins), 1)
        self.assertEqual(len(self.server.orders), 1)
        rows = list(csv.DictReader(io.StringIO(self.source.read_text(encoding='utf-8-sig'))))
        self.assertTrue(rows[0]['Token'].startswith('new-token-'))
        self.assertEqual(rows[1]['Token'], 'old-1')

    def test_missing_front_id_is_recovered_without_matching_historical_orders(self):
        self.fixture(count=2)
        self.server.return_id = False
        self.server.records.append(dict(id=90, orderSerialId='HISTORICAL', memberId=str(sum(b'qa0@qa.qa')), signals='panda'))
        self.execute(count=5)
        results = [event for event in self.events if event['type'] == 'result']
        self.assertEqual(len(results), 5)
        self.assertEqual(len({row['custody_order_id'] for row in results}), 5)
        self.assertNotIn('HISTORICAL', {row['custody_order_id'] for row in results})
        self.assertTrue(all(row['custody_order_id'].startswith('CUSTODY-') for row in results))

    def test_login_milestone_reaches_gui_before_account_preparation_finishes(self):
        self.fixture(count=1)
        gate = self.server.info_gate = threading.Event()
        errors = []
        def execute():
            try:
                self.execute(count=1)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=execute)
        thread.start()
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                milestones = [e for e in getattr(self, 'events', []) if e['type'] == 'progress'
                              and e.get('phase_steps_done') == 1 and e.get('phase_completed') == 0]
                if milestones:
                    break
                time.sleep(0.02)
            self.assertTrue(milestones)
            self.assertEqual(milestones[-1]['stage'], '更新登入資訊中')
            self.assertNotIn('waiting', milestones[-1])
        finally:
            gate.set()
            thread.join(8)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.events[-1]['success'], 1)

    def test_invalid_order_counts_are_rejected_before_api_or_backup(self):
        self.fixture()
        for count in (0, 1001):
            with self.assertRaises(argparse.ArgumentTypeError):
                self.execute(count=count)
        self.assertEqual(self.server.logins, [])
        self.assertEqual(list(self.root.glob('*.bak_*')), [])

    def test_new_mode_is_self_contained_and_saves_accounts_before_orders(self):
        config = self.config
        class Registration:
            password = 'correct-password'
            country_code = '1'
            def __init__(self, *args): self.i = 0
            def new_account(self):
                self.i += 1
                return f'new{self.i}@qa.qa'
            def register(self, account, include_profile=False): return {'id': 1}
        self.server.source = None
        self.events = []
        with patch.object(custody_worker, 'ROOT', self.root), patch.object(custody_worker, 'configure_environment', return_value=config), patch.object(custody_worker, 'RegistrationService', Registration), patch.object(custody_worker, 'prepare_admin_session', return_value={'cookies': requests.cookies.RequestsCookieJar()}):
            custody_worker.execute(dict(source='new', env='sit', mode='email', count=3), threading.Event(), lambda kind, **data: self.events.append(dict(type=kind, **data)))
        accounts, = (self.root / 'results').glob('custody_accounts_*.csv')
        self.assertIn('new-token-', accounts.read_text(encoding='utf-8-sig'))
        self.assertEqual(len(self.server.orders), 3)
        self.assertEqual(self.events[-1]['success'], 3)

    def test_token_only_and_phone_authentication(self):
        self.server.source = None
        stop = threading.Event()
        account = CustodyAccount('2233445', 'correct-password', 'phone', '1')
        authenticate(self.config, account, stop)
        self.assertTrue(account.token)
        account.password = ''
        authenticate(self.config, account, stop)
        entrust(self.config, account, stop)
        self.assertEqual(len(self.server.logins), 1)
        stop.set()
        with self.assertRaisesRegex(ValueError, '已停止'):
            entrust(self.config, account, stop)
        self.assertEqual(len(self.server.orders), 1)

    def test_post_timeout_is_never_replayed(self):
        stop = threading.Event()
        account = CustodyAccount('qa@qa.qa', 'correct-password')
        authenticate(self.config, account, stop)
        with patch('mini_core.custody.ApiSession.post', side_effect=requests.Timeout('unknown outcome')) as post:
            with self.assertRaises(requests.Timeout):
                entrust(self.config, account, stop)
            self.assertEqual(post.call_count, 1)

    def test_malformed_duplicates_and_environment_mismatch_are_rejected(self):
        for text in ('Email,Token\nqa@qa.qa,old\nqa@qa.qa,old\n', 'Email,Password,環境\nqa@qa.qa,pw,qat\n', 'Email,Password\nqa@qa.qa,pw,extra\n'):
            self.source.write_text(text)
            with self.assertRaises(ValueError): AccountCsv(self.source, 'sit')
        self.assertEqual(self.server.orders, [])

    def test_backup_is_required_and_external_edits_are_not_overwritten(self):
        original = self.fixture()
        store = AccountCsv(self.source, 'sit')
        try:
            with self.assertRaisesRegex(ValueError, '尚未備份'): store.save()
            backup = store.backup_original()
            self.source.write_text('external edit')
            with self.assertRaisesRegex(ValueError, '其他程式修改'): store.save()
            self.assertEqual(self.source.read_text(), 'external edit')
            self.assertEqual(backup.read_bytes(), original)
        finally: store.close()

    def test_lock_exclusion_cleanup_and_legacy_marker_removal(self):
        from filelock import Timeout
        self.fixture()
        legacy = Path(str(self.source) + '.minitool.lock')
        legacy.touch()
        store = AccountCsv(self.source, 'sit')
        try:
            with self.assertRaises(Timeout):
                AccountCsv(self.source, 'sit')
            self.assertTrue(Path(store.lock.lock_file).exists())
        finally:
            store.close()
        self.assertFalse(legacy.exists())
        self.assertFalse(Path(store.lock.lock_file).exists())
        again = AccountCsv(self.source, 'sit')
        again.close()

    def test_stopped_batch_cleans_its_files_and_preserves_historical_backups(self):
        self.fixture()
        historical = self.root / 'accounts.csv.bak_old'
        historical.write_text('previous backup')
        stop = threading.Event(); stop.set()
        with patch.object(custody_worker, 'ROOT', self.root), patch.object(custody_worker, 'configure_environment', return_value=self.config):
            folder = self.root / 'results'; folder.mkdir(exist_ok=True)
            custody_worker._run_accounts(dict(env='sit', count=1), stop, lambda *a, **k: None, self.config, folder, str(time.time_ns()), None, self.source)
        self.assertEqual(list(self.root.glob('*.bak_*')), [historical])
        self.assertEqual(list(self.root.glob('*.lock')), [])
        self.assertEqual(self.server.orders, [])

    def test_messages_redact_csv_secrets(self):
        account = CustodyAccount('qa@qa.qa', 'csv-password', token='sensitive-token')
        message = safe_message(ValueError('csv-password sensitive-token'), [account])
        self.assertNotIn(account.password, message)
        self.assertNotIn(account.token, message)

    def test_real_worker_subprocess_creates_new_accounts_without_external_scripts(self):
        self.fixture(count=2)
        (self.root / '.env.sit').write_text(f'FRONT_BASE_URL={self.config.front_base_url}\nADMIN_BASE_URL={self.config.admin_base_url}\nADMIN_USERNAME=test\nADMIN_PASSWORD=admin-password\nREGISTER_PASSWORD=correct-password\nREGISTER_COUNTRY_CODE=1\n')
        for source in ('new',):
            self.server.source = self.source if source == 'csv' else None
            payload = dict(source=source, env='sit', mode='email', count=2)
            result = subprocess.run([sys.executable, str(Path(custody_worker.__file__))],
                                    input=json.dumps(payload)+'\n', text=True, capture_output=True, timeout=20,
                                    env={**os.environ, 'MINITOOL_DATA_DIR': str(self.root)})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            events = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertEqual(events[-1]['success'], 2, events)
            self.assertNotIn('new-token-', result.stdout)
        self.assertEqual(len(self.server.orders), 2)


class CustodyGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app = QApplication.instance() or QApplication([])

    def test_registration_preparation_progress_is_visible_and_resets_on_completion(self):
        import main
        window = main.Window()
        try:
            event = dict(type='progress', total=100, completed=0, active=10, success=0, failed=0,
                         stopping=False, stage='註冊與更新登入資訊中', phase='prepare', phase_completed=0, phase_total=100)
            window.handle_event(event)
            self.assertEqual(window.progress.maximum(), 0)
            window.handle_event(dict(event, phase_completed=25))
            self.assertEqual(window.progress.maximum(), 100)
            from PySide6.QtTest import QTest
            # Wait for Qt's animation frames rather than assuming scheduler timing.
            deadline = time.monotonic() + 2
            while window.progress.value() != 25 and time.monotonic() < deadline:
                QTest.qWait(20)
            self.assertEqual(window.progress.value(), 25)
            self.assertEqual(window.status.text(), '註冊與更新登入資訊中')
            window.handle_event(dict(event, phase='operation', stage='查核跟買結果中', completed=100, success=100))
            self.assertEqual(window.status.text(), '查核跟買結果中')
            window.handle_event(dict(type='done', total=100, success=0, failed=0, stopped=True))
            self.assertIn('成功 0 · 待確認 0', window.status.text())
            self.assertEqual(window.progress.maximum(), 100)
            self.assertEqual(window.progress.value(), 0)
            self.assertEqual(window.progress.format(), '%p%')
        finally:
            window.close()

    def test_new_account_mode_is_exchange_only_and_validates_count(self):
        import main
        window = main.Window()
        try:
            window.task.setCurrentIndex(window.task.findData('custody'))
            self.assertFalse(window.count.isHidden())
            self.assertFalse(window.mode.isHidden())
            self.assertFalse(window.custody_review.isHidden())
            self.assertEqual(window.custody_review.currentData(), 'none')
            self.assertEqual([window.custody_review.itemData(i) for i in range(3)], ['none', 'approve', 'reject'])
            self.assertEqual(window.form.labelForField(window.count).text(), '托管筆數')
            self.assertFalse(hasattr(window, 'custody_source'))
            self.assertFalse(hasattr(window, 'custody_csv'))
            for value in ('', '0', '1001'):
                window.count.setText(value)
                window.start.click()
                self.assertIsNone(window.process)
                self.assertTrue(window.count.property('invalid'))
            window.count.setText('1000')
            self.assertTrue(window.count.hasAcceptableInput())
            self.assertEqual(window.start.text(), '開始托管')
            window.project.setCurrentIndex(window.project.findData('stock'))
            self.assertEqual(window.task.findData('custody'), -1)
            self.assertTrue(window.custody_hint.isHidden())
            self.assertTrue(window.custody_review.isHidden())
            window.project.setCurrentIndex(window.project.findData('shared'))
            self.assertTrue(window.custody_hint.isHidden())
        finally: window.close()

    def test_worker_rejects_removed_csv_mode_before_network_or_file_changes(self):
        with patch.object(custody_worker, 'configure_environment') as configure:
            for payload in (dict(source='csv', env='sit', count=1), dict(source='new', env='sit', count=1, csv_path='any.csv')):
                with self.assertRaisesRegex(ValueError, '不支援匯入'):
                    custody_worker.execute(payload, threading.Event())
            configure.assert_not_called()
