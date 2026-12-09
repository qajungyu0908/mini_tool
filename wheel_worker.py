"""Isolated activity worker; credentials arrive on stdin and never enter CSV."""
import csv
from datetime import datetime
import json
import os
import sys
import tempfile
import threading

from mini_core.app_paths import DATA_ROOT, results_directory
from mini_core.deposit import prepare_admin_session
from mini_core.http import ApiSession
from mini_core.settings import configure_environment
from mini_core.wheel import WheelService, draw_count, statistics
from worker import emit, safe_error

FIELDS = {'record_type': '紀錄類型', 'index': '序號', 'member_id': '會員編號', 'account': '帳號',
          'environment': '環境', 'activity_id': '活動編號', 'granted_draws': '增加抽獎次數',
          'prize_id': '獎品編號', 'prize_name': '獎品名稱', 'prize_type': '獎品類型',
          'prize_amount': '獎品金額', 'status': '狀態', 'message': '說明'}


def save_csv(path, rows, fields):
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8-sig', newline='') as output:
            writer = csv.DictWriter(output, fieldnames=list(fields), extrasaction='ignore')
            writer.writerow(fields)
            writer.writerows(rows)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def execute(payload, stopped, send=emit):
    count = draw_count(payload['count'])
    account, password = payload.get('account', '').strip(), payload.get('password', '')
    mode = payload.get('mode', 'email')
    country = str(payload.get('country_code', '')).lstrip('+')
    if not account or not password or mode not in ('email', 'phone') or (mode == 'phone' and not country.isdigit()):
        raise ValueError('請輸入正確的登入帳號、密碼與手機國碼。')
    os.environ['RUNTIME_LOGIN_PASSWORD'] = password
    config = configure_environment(payload['env'])
    folder = results_directory(DATA_ROOT)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    path = folder / f'wheel_{config.name}_{stamp}.csv'
    rows = {}
    save_csv(path, [], FIELDS)
    send('file', path=str(path), quiet=True)

    def record(row):
        row = {**row, 'message': safe_error(ValueError(row.get('message', '')))}
        rows[(row['record_type'], row['index'])] = {**row, 'account': account, 'environment': config.name}
        save_csv(path, list(rows.values()), FIELDS)
        if row['record_type'] == '抽獎' and row['message'] != '抽獎提交中' and row['status'] != '未執行':
            send('wheel_result', **row)

    service = None
    failure = ''
    try:
        send('progress', total=count, completed=0, active=1, success=0, failed=0, stopping=False, stage='登入驗證中')
        admin_session = prepare_admin_session(config)
        with ApiSession(config.front_base_url) as front, ApiSession(config.admin_base_url, 'zh_CN') as admin:
            admin.cookies.update(admin_session['cookies'])
            def progress(n):
                send('progress', total=count, completed=n, active=1, success=n, failed=0,
                     stopping=stopped.is_set(), stage='轉盤抽獎中')
            def stage(message):
                send('progress', total=count, completed=0, active=1, success=0, failed=0,
                     stopping=stopped.is_set(), stage=message)
            service = WheelService(front, admin, record, stage)
            service.run(account, password, mode, country, count, stopped, progress)
    except Exception as exc:
        failure = safe_error(exc)
    finally:
        draws = [r for r in rows.values() if r['record_type'] == '抽獎' and r['status'] != '未執行']
        success = sum(r['status'] == '成功' for r in draws)
        failed = len(draws) - success
        summary = statistics(service.catalog if service else [], draws)
        summary_path = folder / f'wheel_statistics_{config.name}_{stamp}.csv'
        save_csv(summary_path, summary, {'prize_id': '獎品編號', 'prize_name': '獎品名稱', 'count': '抽中次數', 'percentage': '本次抽中比例(%)'})
        send('wheel_statistics', items=summary if success else [], samples=success)
        send('log', message=f'已抽獎 {success} 次；統計僅計入已確認結果。')
        if failure:
            if not draws:
                send('error', message=failure + '\n已增加的次數會保留在帳號中。')
            else:
                send('log', message=failure)
        if draws or stopped.is_set():
            send('done', total=count, success=success, failed=failed, stopped=stopped.is_set())


def main():
    payload = json.loads(sys.stdin.readline())
    stopped = threading.Event()
    def listen():
        for line in sys.stdin:
            if line.strip() == 'stop':
                stopped.set()
                return
    threading.Thread(target=listen, daemon=True).start()
    execute(payload, stopped)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        emit('error', message=safe_error(exc))
        sys.exit(1)
