"""Standalone custody worker: registration/login, durable tokens, bounded custody count."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import csv
from datetime import datetime
import json
import os
import queue
from pathlib import Path
import sys
import tempfile
import threading

from worker import emit, count_value
from mini_core.app_paths import DATA_ROOT, results_directory
from mini_core.custody import AccountCsv, authenticate, entrust, safe_message
from mini_core.custody_admin import CustodyAudit
from mini_core.deposit import prepare_admin_session
from mini_core.http import ApiSession
from mini_core.registration import RegistrationService
from mini_core.reports import ReportWriter
from mini_core.settings import configure_environment

ROOT = DATA_ROOT


def run_jobs(accounts, operation, save, stopped, notify, stage, tick=None):
    """At most ten outstanding account jobs. Stop scheduling on first error; drain in flight."""
    next_index = 0
    failed = False
    save_error = None
    with ThreadPoolExecutor(max_workers=10) as executor:
        pending = {}
        while pending or (next_index < len(accounts) and not failed and not stopped.is_set()):
            while len(pending) < 10 and next_index < len(accounts) and not failed and not stopped.is_set():
                index = next_index
                next_index += 1
                pending[executor.submit(operation, index, accounts[index])] = index
            if not pending:
                break
            if tick:
                tick()
            notify(stage, len(pending), failed or stopped.is_set())
            finished, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            for future in finished:
                index = pending.pop(future)
                error = None
                try:
                    future.result()
                except Exception as exc:
                    error = safe_message(exc, accounts)
                try:
                    if save(index, error) is False:
                        failed = True
                except Exception as exc:
                    # Drain and collect all running jobs even if a checkpoint fails.
                    failed = True
                    save_error = save_error or exc
                failed = failed or error is not None
            if tick:
                tick()
            notify(stage, len(pending), failed or stopped.is_set())
    if save_error is not None:
        raise save_error
    return not failed and not stopped.is_set()


def write_report(path, rows):
    fields = ['index', 'environment', 'task', 'mode', 'country_code', 'member_id', 'account',
              'password', 'token', 'signals', 'custody_order_id', 'status', 'message']
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8-sig', newline='') as file:
            writer = ReportWriter(file, fields)
            writer.writeheader()
            writer.writerows(rows)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def execute(payload, stopped, send=emit):
    env = payload['env']
    if payload.get('source', 'new') != 'new' or 'csv_path' in payload:
        raise ValueError('一鍵托管僅支援新建帳號，不支援匯入既有 CSV。')
    count = count_value(payload['count'])
    config = configure_environment(env)
    folder = results_directory(ROOT)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    registration = RegistrationService(config, payload['mode'], ROOT / '.runtime' / env)
    path = folder / f'custody_accounts_{env}_{stamp}.csv'
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8-sig', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=['環境', '帳號類型', '國碼', '帳號', '密碼', '登入權杖'])
        writer.writeheader()
        for _ in range(count):
            writer.writerow({'環境': env, '帳號類型': payload['mode'], '國碼': registration.country_code if payload['mode'] == 'phone' else '',
                             '帳號': registration.new_account(), '密碼': registration.password, '登入權杖': ''})
        file.flush()
        os.fsync(file.fileno())
    _run_accounts(payload, stopped, send, config, folder, stamp, registration, path)


def _run_accounts(payload, stopped, send, config, folder, stamp, registration, path):
    """Persist and process this batch's account records; not an import entry point."""
    env = payload['env']
    requested = count_value(payload['count']) if 'count' in payload else None
    store = AccountCsv(path, env)
    try:
        store.backup_original()
        total = requested if requested is not None else len(store.accounts)
        accounts = store.accounts[:min(total, len(store.accounts))]
        report = folder / f'custody_{env}_{stamp}.csv'
        rows = [dict(index=i+1, environment=env, task='一鍵托管', mode=a.mode, country_code=a.country_code,
                     member_id='', account=a.account, password=a.password, token=a.token,
                     signals='panda', custody_order_id='', status='未執行', message='尚未執行') for i, a in enumerate(accounts)]
        write_report(report, rows)
        send('file', path=str(report), quiet=True)
        completed = success = failed = 0
        persist_error = None
        preparing, prepared = True, 0
        milestones = queue.SimpleQueue()
        steps_per_account = 4 if registration else 3
        steps = [0] * len(accounts)
        last_progress = None

        def consume_milestones():
            while True:
                try:
                    index, step = milestones.get_nowait()
                except queue.Empty:
                    break
                steps[index] = max(steps[index], step)

        def progress(stage, active, stopping):
            nonlocal last_progress
            event = dict(total=total, submitted=total, completed=completed, active=active,
                 success=success, failed=failed, stopping=stopping, stage=stage,
                 phase='prepare' if preparing else 'entrust', phase_completed=prepared,
                 phase_total=len(accounts), phase_steps_done=sum(steps),
                 phase_steps_total=len(accounts) * steps_per_account)
            if event != last_progress:
                send('progress', **event)
                last_progress = event

        def prepare(index, account):
            if registration:
                if stopped.is_set():
                    raise ValueError('已停止，尚未註冊。')
                milestones.put((index, 0))
                profile = registration.register(account.account, include_profile=True)
                account.registered = True
                account.member_id = str(profile['id'])
                milestones.put((index, 1))
            offset = 1 if registration else 0
            authenticate(config, account, stopped,
                         progress=lambda step, _message: milestones.put((index, step + offset)))

        def save_auth(index, error):
            nonlocal persist_error, completed, failed, prepared
            a, row = accounts[index], rows[index]
            row.update(token=a.token, member_id=a.member_id, status='待確認' if error else '未執行',
                       message=error or ('登入成功，Token 已更新；尚未托管' if a.password else 'Token 驗證成功；尚未托管'))
            # Recovery report is saved first, so new tokens survive a source CSV write failure.
            write_report(report, rows)
            if persist_error is None:
                try:
                    store.save()
                    if not error:
                        milestones.put((index, steps_per_account))
                except Exception as exc:
                    persist_error = safe_message(exc, accounts)
            if error:
                completed += 1
                failed += 1
                send('result', **{k: v for k, v in row.items() if k != 'token'})
            prepared += 1
            return persist_error is None

        ready = run_jobs(accounts, prepare, save_auth, stopped, progress,
                         '註冊與更新登入資訊中' if registration else '更新登入資訊中', tick=consume_milestones)
        preparing = False
        if persist_error:
            send('log', message='Token 寫回原 CSV 失敗，新 Token 已保存在結果報表；未提交任何托管。')
            raise ValueError(persist_error)
        if ready:
            jobs = [accounts[i % len(accounts)] for i in range(total)]
            rows = [dict(rows[i % len(accounts)], index=i+1, status='未執行', message='尚未托管') for i in range(total)]
            write_report(report, rows)

            def submit(index, account):
                order_id = entrust(config, account, stopped)
                rows[index]['custody_internal_id'] = order_id

            def save_entrust(index, error):
                nonlocal completed, success, failed
                row = rows[index]
                row.update(status='待確認' if error else '待查核', message=error or '托管已提交，待查核單號')
                write_report(report, rows)
                completed += 1
                success += error is None
                failed += error is not None
                # Final result events wait for admin reconciliation, so CSV and table agree.

            admin_session = prepare_admin_session(config, cookies=getattr(registration, 'admin_cookies', None))
            with ApiSession(config.admin_base_url, 'zh_CN') as api:
                api.cookies.update(admin_session['cookies'])
                audit = CustodyAudit(api)
                audit.snapshot()  # Must succeed before any custody write.
                run_jobs(jobs, submit, save_entrust, stopped, progress, '托管中')
                accepted = [row for row in rows if row['status'] == '待查核']
                if accepted:
                    progress('後台查核托管單號中', 0, False)
                    try:
                        matches = audit.reconcile(accepted)
                        for row in accepted:
                            record = matches[row['index']]
                            row.update(custody_order_id=record['orderSerialId'], custody_internal_id=str(record['id']), status='成功', message='托管成功')
                    except Exception as exc:
                        message = safe_message(exc, accounts)
                        for row in accepted:
                            row.update(status='待確認', message=message)
                        success -= len(accepted)
                        failed += len(accepted)
                write_report(report, rows)
                for row in rows:
                    if row['status'] in ('成功', '待確認'):
                        send('result', **{k: v for k, v in row.items() if k != 'token'})
        else:
            send('log', message='準備階段已停止；已取得的 Token 已保存，未提交托管。')
        send('log', message=f'已創建 {success} 筆托管')
        send('done', total=total, success=success, failed=failed, stopped=stopped.is_set())
    finally:
        store.close()


def main():
    payload = json.loads(sys.stdin.readline())
    stopped = threading.Event()
    def listen():
        for line in sys.stdin:
            if line.strip() == 'stop':
                stopped.set()
                break
    threading.Thread(target=listen, daemon=True).start()
    execute(payload, stopped)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # API exceptions are sanitized before leaving execute; never dump response bodies.
        from worker import safe_error
        emit('error', message=safe_error(exc))
        sys.exit(1)
