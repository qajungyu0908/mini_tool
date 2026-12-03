"""Concurrent deposit verification; credentials arrive through stdin, never argv."""
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import threading

from worker import emit, safe_error, count_value, run_batch
from mini_core.settings import configure_environment
from mini_core.registration import RegistrationService
from mini_core.deposit import DepositService, prepare_admin_session
from mini_core.app_paths import DATA_ROOT, results_directory
from mini_core.reports import ReportWriter

ROOT = DATA_ROOT


def main():
    payload = json.loads(sys.stdin.readline())
    task, mode, env = payload['task'], payload['mode'], payload['env']
    if task not in ('deposit_existing', 'deposit_new') or mode not in ('email', 'phone'):
        raise ValueError('不支援的充值模式')
    total = count_value(payload.get("count", 1)) if task == "deposit_new" else 1
    config = configure_environment(env)
    account = payload.get('account', '').strip()
    password = payload.get('password', '')
    code = str(payload.get('country_code') or os.environ.get('REGISTER_COUNTRY_CODE') or '1').lstrip('+') if mode == 'phone' else ''
    os.environ['RUNTIME_LOGIN_PASSWORD'] = password
    stopped = threading.Event()

    def listen():
        for line in sys.stdin:
            if line.strip() == 'stop':
                stopped.set()
                break
    threading.Thread(target=listen, daemon=True).start()
    emit('log', message=f'開始執行，環境 : {env.upper()}')
    folder = results_directory(ROOT)
    path = folder / f'deposit_{env}_{datetime.now().strftime("%Y%m%d_%H%M%S_%f")}.csv'
    fields = ['index', 'environment', 'task', 'mode', 'country_code', 'account', 'password', 'status', 'message', 'member_id', 'amount', 'currency', 'address', 'txid', 'submission', 'order_id', 'order_status', 'balance_before', 'balance_after', 'balance_expected', 'wallet_balance_before', 'wallet_balance_after', 'wallet_balance_expected', 'credited_amount', 'bonus_amount', 'transaction_id', 'elapsed_seconds']
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8-sig', newline='') as output:
        writer = ReportWriter(output, fields)
        writer.writeheader()
        output.flush()
        emit('file', path=str(path))
        registration = None
        admin_session = None
        if task == 'deposit_new' and not stopped.is_set():
            registration = RegistrationService(config, mode, ROOT / '.runtime' / env)
            admin_session = prepare_admin_session(config, cookies=registration.admin_cookies)
            # All new accounts in this batch use the same configured password.
            os.environ['RUNTIME_LOGIN_PASSWORD'] = registration.password

        def save(result):
            writer.writerow(result)
            output.flush()
            os.fsync(output.fileno())

        def operation(index):
            result = dict(index=index, environment=env, task=task, mode=mode, country_code=code,
                          account=account if task == 'deposit_existing' else '',
                          password=password if task == 'deposit_existing' else '', status='待確認', message='')
            notify = lambda message: emit('log', message=f'[{index}/{total}] {message}')
            service = None
            try:
                service = DepositService(config, notify, amount=payload.get('amount', ''), admin_session=admin_session)
                if task == 'deposit_new':
                    if stopped.is_set():
                        raise ValueError('已停止，尚未註冊帳號')
                    new_account = registration.new_account()
                    new_password = registration.password
                    new_code = registration.country_code if mode == 'phone' else ''
                    result.update(account=new_account, password=new_password, country_code=new_code)
                    notify('建立測試帳號…')
                    registration.register(new_account)
                    notify('測試帳號註冊成功，開始登入與充值驗證。')
                elif not account or not password:
                    raise ValueError('請輸入欲充值帳號與密碼')
                message = service.run(result['account'], result['password'], mode, result['country_code'], stopped)
                result.update(status='成功', message=message)
            except Exception as exc:
                result['message'] = safe_error(exc)
                notify(result['message'])
            if service is not None:
                result.update(service.details)
            return result

        success, failed = run_batch(total, operation, save, stopped, event_callback=emit)
        emit('done', total=total, success=success, failed=failed, stopped=stopped.is_set())


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        emit('error', message=safe_error(exc))
        sys.exit(1)
