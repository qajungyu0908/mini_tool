"""One stock admin login followed by bounded concurrent test-account creation."""
import argparse
import base64
from datetime import datetime
import json
import os
import queue
import secrets
import sys
import threading
import time
import uuid

from mini_core.app_paths import DATA_ROOT, results_directory
from mini_core.reports import ReportWriter
from mini_core.stock import load_settings, login, StockRegistration, StockStopped
from worker import count_value, emit, run_batch, safe_error


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--env', choices=['sit'], required=True)
    parser.add_argument('--count', type=count_value, required=True)
    args = parser.parse_args()
    stopped = threading.Event()
    responses = queue.Queue()

    def listen():
        for line in sys.stdin:
            if line.strip() == 'stop':
                stopped.set()
                continue
            try:
                value = json.loads(line)
                if value.get('type') == 'captcha_response':
                    responses.put(value)
            except (ValueError, AttributeError):
                pass
        stopped.set()

    threading.Thread(target=listen, daemon=True).start()

    def manual(image):
        request_id = uuid.uuid4().hex
        emit('captcha', request_id=request_id, image=base64.b64encode(image).decode('ascii'))
        deadline = time.monotonic() + 180
        while not stopped.is_set() and time.monotonic() < deadline:
            try:
                value = responses.get(timeout=0.2)
            except queue.Empty:
                continue
            if value.get('request_id') == request_id:
                if value.get('value') is None:
                    stopped.set()
                return value.get('value')
        stopped.set()
        return None

    settings = load_settings(DATA_ROOT, args.env)
    emit('log', message='開始執行，專案：股票，環境：SIT · 後台建立測試帳號')
    try:
        cookies = login(settings, stopped, lambda message: emit('log', message=message), manual=manual)
    except StockStopped:
        emit('done', total=args.count, success=0, failed=0, stopped=True)
        return
    service = StockRegistration(settings, cookies, stopped)
    accounts, used = [], set()
    while len(accounts) < args.count:
        account = str(secrets.randbelow(9_000_000_000) + 1_000_000_000)
        if account not in used:
            accounts.append(account)
            used.add(account)
    path = results_directory(DATA_ROOT) / f'stock_registration_sit_{datetime.now().strftime("%Y%m%d_%H%M%S_%f")}.csv'
    fields = ['index', 'project', 'environment', 'member_id', 'internal_id', 'country_code', 'account', 'backend_account', 'password', 'status', 'message']
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8-sig', newline='') as output:
        writer = ReportWriter(output, fields)
        writer.writeheader()
        output.flush()
        emit('file', path=str(path))

        def save(row):
            writer.writerow(row)
            output.flush()
            os.fsync(output.fileno())

        def operation(index):
            row = dict(index=index, project='股票', environment='SIT', account=accounts[index-1],
                       country_code='1', password=settings.register_password, status='待確認', message='')
            try:
                member = service.create(row['account'])
                row.update(member_id=str(member['serial']), internal_id=str(member['id']),
                           backend_account=member.get('username', ''), status='成功', message='註冊成功')
            except Exception as exc:
                row['message'] = safe_error(exc)
            return row

        success, failed = run_batch(args.count, operation, save, stopped)
        emit('done', total=args.count, success=success, failed=failed, stopped=stopped.is_set())


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        emit('error', message=safe_error(exc))
        sys.exit(1)
