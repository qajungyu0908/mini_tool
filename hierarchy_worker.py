"""Register accounts concurrently and bind their parents with the admin API."""
import argparse
from datetime import datetime
import os
from pathlib import Path
import sys
import threading

from worker import emit, safe_error
from mini_core.settings import configure_environment
from mini_core.registration import RegistrationService
from mini_core.hierarchy import build_chain, levels_value
from mini_core.deposit import parse_amount
from mini_core.app_paths import DATA_ROOT, results_directory
from mini_core.reports import ReportWriter

ROOT = DATA_ROOT


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--env', choices=['sit', 'qat'], required=True)
    parser.add_argument('--mode', choices=['email', 'phone'], required=True)
    parser.add_argument('--levels', type=levels_value, required=True)
    parser.add_argument('--amount', default='')
    args = parser.parse_args()
    if args.amount.strip():
        parse_amount(args.amount)
    config = configure_environment(args.env)
    stopped = threading.Event()
    def listen():
        for line in sys.stdin:
            if line.strip() == 'stop':
                stopped.set()
                break
    threading.Thread(target=listen, daemon=True).start()
    total = args.levels + 1
    emit('log', message=f'開始執行，環境 : {args.env.upper()}')
    emit('log', message=f'建立 1 個最上級及 {args.levels} 層下級，共 {total} 個帳號')
    registration = RegistrationService(config, args.mode, ROOT / '.runtime' / args.env)
    directory = results_directory(ROOT)
    path = directory / f'hierarchy_{args.env}_{datetime.now().strftime("%Y%m%d_%H%M%S_%f")}.csv'
    fields = ['index', 'environment', 'mode', 'depth', 'country_code', 'account', 'password', 'member_id', 'parent_id', 'parent_account', 'promotion_code', 'role_id', 'status', 'message', 'elapsed_seconds', 'registration_seconds', 'binding_seconds', 'deposit_seconds', 'deposit_status', 'amount', 'currency', 'address', 'txid', 'submission', 'order_id', 'order_status', 'balance_before', 'balance_after', 'balance_expected', 'wallet_balance_before', 'wallet_balance_after', 'wallet_balance_expected', 'credited_amount', 'bonus_amount', 'transaction_id']
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8-sig', newline='') as file:
        writer = ReportWriter(file, fields)
        writer.writeheader()
        file.flush()
        emit('file', path=str(path))
        rows = {}
        def checkpoint(row):
            rows[row['index']] = dict(row)
            file.seek(0)
            file.truncate()
            writer.writeheader()
            for index in sorted(rows):
                writer.writerow({**rows[index], 'environment': args.env, 'mode': args.mode})
            file.flush()
            os.fsync(file.fileno())
        def save(row):
            checkpoint(row)
            emit('result', **row)
        success, failed = build_chain(config, registration, args.levels, stopped, save,
                                      lambda message: emit('log', message=message), error_text=safe_error,
                                      checkpoint=checkpoint, progress=lambda **data: emit('progress', **data), amount=args.amount)
        root = rows.get(1, {})
        emit('done', total=total, success=success, failed=failed, stopped=stopped.is_set(),
             root_account=root.get('account', ''), root_member_id=root.get('member_id', ''),
             root_country_code=root.get('country_code', ''))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        emit('error', message=safe_error(exc))
        sys.exit(1)
