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
from mini_core.custody_admin import CustodyAudit, REVIEW_ACTIONS
from mini_core.custody_operation import CustodyOperation, operation_settings, sell_settings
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


def write_report(path, rows, *, account_records=False):
    fields = ['index', 'environment', 'task', 'mode', 'country_code', 'member_id', 'account',
              'password', 'signals', 'custody_order_id', 'custody_review_action',
              'custody_review_status', 'custody_status', 'status', 'message']
    if any(row.get('task') == '一鍵操盤' for row in rows):
        fields += ['operation_id', 'operation_round', 'operation_start_time', 'operation_points',
                   'operation_position_percentage', 'operation_status', 'operation_follow_count', 'follow_status',
                   'sell_order_trend', 'sell_profit_rate', 'sell_status']
    if account_records:
        fields.insert(fields.index('password') + 1, 'token')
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
    if payload.get('review', 'none') not in REVIEW_ACTIONS:
        raise ValueError('不支援的托管審核操作。')
    if payload.get('operation'):
        operation_settings(payload.get('activity_point', '10'), payload.get('position_percentage', '100'))
        sell_settings(payload.get('sell_order_trend', 'GO_LONG'), payload.get('sell_profit_rate', '80'))
        if payload.get('review', 'approve') != 'approve':
            raise ValueError('一鍵操盤必須先批量通過訂單。')
        payload = {**payload, 'review': 'approve'}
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
    operation_mode = bool(payload.get('operation'))
    review_action = payload.get('review', 'approve' if operation_mode else 'none')
    if review_action not in REVIEW_ACTIONS:
        raise ValueError('不支援的托管審核操作。')
    if operation_mode:
        operation_settings(payload.get('activity_point', '10'), payload.get('position_percentage', '100'))
        sell_settings(payload.get('sell_order_trend', 'GO_LONG'), payload.get('sell_profit_rate', '80'))
        if review_action != 'approve':
            raise ValueError('一鍵操盤必須先批量通過訂單。')
    requested = count_value(payload['count']) if 'count' in payload else None
    store = AccountCsv(path, env)
    try:
        store.backup_original()
        total = requested if requested is not None else len(store.accounts)
        accounts = store.accounts[:min(total, len(store.accounts))]
        report = folder / f'{"custody_operation" if operation_mode else "custody"}_{env}_{stamp}.csv'
        rows = [dict(index=i+1, environment=env, task='一鍵操盤' if operation_mode else '一鍵托管', mode=a.mode, country_code=a.country_code,
                     member_id='', account=a.account, password=a.password, token=a.token,
                     signals='panda', custody_order_id='', custody_review_action=REVIEW_ACTIONS[review_action],
                     custody_review_status='未審核' if review_action == 'none' else '未執行', custody_status='',
                     status='未執行', message='尚未執行') for i, a in enumerate(accounts)]
        write_report(report, rows)
        send('file', path=str(report), quiet=True)
        completed = success = failed = 0
        created = 0
        persist_error = None
        preparing, prepared = True, 0
        operating = False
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
                 phase='operation' if operating else ('prepare' if preparing else 'entrust'), phase_completed=prepared,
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
            if persist_error is not None:
                write_report(folder / f'custody_accounts_recovery_{env}_{stamp}.csv', rows, account_records=True)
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
            send('log', message='登入資訊保存失敗，新 Token 已保存在帳號恢復檔；未提交任何托管。')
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
                            row.update(custody_order_id=record['orderSerialId'], custody_internal_id=str(record['id']),
                                       custody_status=record.get('status', ''), status='成功', message='托管成功')
                        created = len(accepted)
                    except Exception as exc:
                        message = safe_message(exc, accounts)
                        for row in accepted:
                            row.update(status='待確認', message=message)
                        success -= len(accepted)
                        failed += len(accepted)
                write_report(report, rows)
                if review_action != 'none' and created:
                    created_rows = [row for row in rows if row.get('custody_order_id') and row['status'] == '成功']
                    review_error = '整批建單或單號查核未完成，未送出托管審核。'
                    if stopped.is_set():
                        review_error = '已停止，未送出托管審核。'
                    elif not failed and created == total:
                        progress(REVIEW_ACTIONS[review_action] + '中', 0, False)
                        by_id = {int(row['custody_internal_id']): row for row in created_rows}

                        def checkpoint(identifiers, state, order_status):
                            for identifier in identifiers:
                                row = by_id[identifier]
                                row.update(custody_review_status=state, custody_status=order_status,
                                           message='托管成功・' + state if state in ('已通過', '已拒絕') else '托管已建立，審核處理中')
                            write_report(report, rows)

                        try:
                            audit.review(matches, review_action, stopped, checkpoint)
                        except Exception as exc:
                            review_error = safe_message(exc, accounts)
                    for row in created_rows:
                        if row['custody_review_status'] not in ('已通過', '已拒絕'):
                            if row['custody_review_status'] == '提交中':
                                row['custody_review_status'] = '待確認'
                            row.update(status='待確認', message=review_error)
                            success -= 1
                            failed += 1
                    write_report(report, rows)
                if operation_mode and created == total and not failed and not stopped.is_set():
                    operating = True
                    def operation_checkpoint(metadata):
                        for row in rows:
                            row.update(metadata)
                        write_report(report, rows)
                    service = CustodyOperation(api, operation_checkpoint, lambda stage: progress(stage, 0, False))
                    try:
                        service.run(list(matches.values()), stopped, payload.get('activity_point', '10'), payload.get('position_percentage', '100'),
                                    payload.get('sell_order_trend', 'GO_LONG'), payload.get('sell_profit_rate', '80'))
                        for row in rows:
                            row['message'] = '跟買及賣出成功'
                    except Exception as exc:
                        message = safe_message(exc, accounts)
                        for row in rows:
                            row.update(status='待確認', message=message,
                                       follow_status=('已送出待確認' if '已送出' in row.get('follow_status', '')
                                                      else '待確認' if '提交中' in row.get('follow_status', '')
                                                      else '已跟買' if row.get('follow_status') == '已跟買' else '未跟買'))
                        success = 0
                        failed = total
                    write_report(report, rows)
                for row in rows:
                    if row['status'] in ('成功', '待確認'):
                        send('result', **{k: v for k, v in row.items() if k != 'token'})
        else:
            send('log', message='準備階段已停止；已取得的 Token 已保存，未提交托管。')
        send('log', message=f'已創建 {created} 筆托管')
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
