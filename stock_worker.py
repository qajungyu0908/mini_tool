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
from mini_core.stock_hierarchy import build_chain
from mini_core.hierarchy import levels_value
from worker import count_value, emit, run_batch, safe_error


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--env', choices=['sit'], required=True)
    parser.add_argument('--mode', choices=['email', 'phone'], default='phone')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--count', type=count_value)
    mode.add_argument('--levels', type=levels_value)
    args = parser.parse_args()
    hierarchy = args.levels is not None
    total = args.levels + 1 if hierarchy else args.count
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
    mode_name = '郵箱' if args.mode == 'email' else '手機'
    emit('log', message=f'開始執行，專案：股票，環境：SIT · {mode_name}帳號')
    if hierarchy:
        emit('log', message=f'建立 1 個最上級及 {args.levels} 層下級，共 {total} 個帳號；以上級帳號逐層設定關係')
    try:
        cookies = login(settings, stopped, lambda message: emit('log', message=message), manual=manual)
    except StockStopped:
        emit('done', total=total, success=0, failed=0, stopped=True)
        return
    service = StockRegistration(settings, cookies, stopped, mode=args.mode)
    accounts, used = [], set()
    while len(accounts) < total:
        account = ('qa' + secrets.token_hex(4) + '@' + settings.email_domain if args.mode == 'email'
                   else str(secrets.randbelow(9_000_000_000) + 1_000_000_000))
        if account not in used:
            accounts.append(account)
            used.add(account)
    prefix = 'stock_hierarchy' if hierarchy else 'stock_registration'
    path = results_directory(DATA_ROOT) / f'{prefix}_sit_{datetime.now().strftime("%Y%m%d_%H%M%S_%f")}.csv'
    fields = ['index', 'project', 'environment', 'mode', 'member_id', 'internal_id', 'country_code', 'account', 'backend_account', 'password', 'status', 'message']
    if hierarchy:
        fields += ['depth', 'parent_id', 'parent_account']
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8-sig', newline='') as output:
        writer = ReportWriter(output, fields)
        writer.writeheader()
        output.flush()
        emit('file', path=str(path))

        rows = {}

        def checkpoint(row):
            rows[row['index']] = dict(row)
            output.seek(0)
            output.truncate()
            writer.writeheader()
            for index in sorted(rows):
                writer.writerow(rows[index])
            output.flush()
            os.fsync(output.fileno())

        def save(row):
            if hierarchy:
                checkpoint(row)
                emit('result', **row)
                return
            writer.writerow(row)
            output.flush()
            os.fsync(output.fileno())

        def operation(index):
            row = dict(index=index, project='股票', environment='SIT', mode=mode_name, account=accounts[index-1],
                       country_code='1' if args.mode == 'phone' else '', password=settings.register_password, status='待確認', message='')
            try:
                member = service.create(row['account'])
                row.update(member_id=str(member['serial']), internal_id=str(member['id']),
                           backend_account=member.get('username', ''), status='成功', message='註冊成功')
            except Exception as exc:
                row['message'] = safe_error(exc)
            return row

        if hierarchy:
            success, failed, root = build_chain(service, args.levels, operation, stopped, save, checkpoint,
                                               lambda message: emit('log', message=message),
                                               progress=lambda **data: emit('progress', **data), error_text=safe_error)
            emit('done', total=total, success=success, failed=failed, stopped=stopped.is_set(),
                 root_account=root.get('backend_account', ''), root_member_id=root.get('member_id', ''))
        else:
            success, failed = run_batch(total, operation, save, stopped)
            emit('done', total=total, success=success, failed=failed, stopped=stopped.is_set())


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        emit('error', message=safe_error(exc))
        sys.exit(1)
