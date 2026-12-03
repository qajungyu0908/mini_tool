"""Register accounts concurrently, then set direct parents through the admin API."""
import time

from worker import run_batch
from .admin_client import AdminClient
from .deposit import DepositService, login, parse_amount, prepare_admin_session
from .http import ApiSession, checked


def levels_value(value):
    try:
        levels = int(str(value))
    except (ValueError, TypeError):
        raise ValueError('下級層數必須為 1～20 的整數') from None
    if not 1 <= levels <= 20:
        raise ValueError('下級層數必須為 1～20 的整數')
    return levels


class HierarchyAdminClient:
    def __init__(self, admin, allowed_ids):
        self.admin = admin
        self.allowed_ids = {str(value) for value in allowed_ids}

    def member(self, member_id):
        if str(member_id) not in self.allowed_ids:
            raise ValueError('只能處理本次新建帳號')
        rows = self.admin._query_content('/admin/member/page-query', {'id': str(member_id)})
        matches = [row for row in rows if str(row.get('id')) == str(member_id)]
        if len(matches) != 1:
            raise ValueError(f'無法唯一查到新建會員 ID : {member_id}')
        return matches[0]

    def set_parent(self, child, parent, timeout=30):
        if str(child['member_id']) == str(parent['member_id']):
            raise ValueError('不能將自己設為上級')
        before = self.member(child['member_id'])
        self.member(parent['member_id'])
        code = child['promotion_code']
        if before.get('roleId') != child['role_id'] or (before.get('promotionCode') not in (None, '******', code)):
            raise ValueError('新帳號角色或邀請碼與註冊資料不符，停止綁定')
        payload = {'id': before['id'], 'inviterId': str(parent['member_id']),
                   'roleId': before['roleId'], 'promotionCode': code, 'resource': 'USER'}
        # Exactly the admin agent-info form payload; do not retry this write.
        checked(self.admin.api.post('/admin/member/update/agentInfo', json=payload,
                                    headers=self.admin._headers(), timeout=15), '設定直屬上級')
        deadline = time.monotonic() + timeout
        while True:
            current = self.member(child['member_id'])
            if str(current.get('inviterId')) == str(parent['member_id']):
                if current.get('roleId') != before['roleId'] or current.get('promotionCode') not in (None, '******', code):
                    raise ValueError('綁定後角色或邀請碼非預期變更')
                return current
            if time.monotonic() >= deadline:
                raise ValueError(f'會員 {child["member_id"]} 的直屬上級未更新為 {parent["member_id"]}；不重送修改')
            time.sleep(0.5)


def build_chain(config, registration, levels, stopped, save, notify, error_text=str,
                checkpoint=None, progress=None, amount=None):
    """Checkpoint every created account before any sequential relationship writes."""
    total = levels_value(levels) + 1
    charge = parse_amount(amount) if amount is not None and str(amount).strip() else None
    auth = prepare_admin_session(config, cookies=registration.admin_cookies)
    rows = {}
    checkpoint = checkpoint or (lambda row: None)
    progress = progress or (lambda **data: None)

    def register(index):
        row = dict(index=index, depth=index - 1, account='', password=registration.password,
                   country_code=registration.country_code if registration.mode == 'phone' else '',
                   member_id='', parent_id='', parent_account='', promotion_code='', role_id='',
                   status='待確認', message='')
        try:
            row['account'] = registration.new_account()
            notify(f'[{index}/{total}] 併發註冊並取得會員 ID')
            registration.register(row['account'])
            with ApiSession(config.front_base_url) as front:
                profile = login(front, row['account'], registration.password, registration.mode, registration.country_code)
            row.update(member_id=str(profile['id']), promotion_code=str(profile.get('promotionCode') or ''), role_id=profile.get('roleId'))
            if not row['promotion_code'] or '*' in row['promotion_code'] or not row['role_id']:
                raise ValueError('新帳號未取得有效邀請碼或角色')
            row.update(status='成功', message='註冊完成，待後台綁定')
        except Exception as exc:
            row['message'] = error_text(exc)
        return row

    def collect(row):
        item = dict(row)
        item['registration_seconds'] = item['elapsed_seconds']
        if item['status'] == '成功':
            item['status'] = '待綁定'
        rows[item['index']] = item
        checkpoint(item)

    def registration_event(kind, **data):
        if kind == 'progress':
            progress(stage='併發註冊中', **data)

    _, registration_failed = run_batch(total, register, collect, stopped, event_callback=registration_event)
    ordered = [rows[index] for index in sorted(rows)]
    ids = [row['member_id'] for row in ordered]
    if registration_failed or stopped.is_set() or len(ordered) != total or len(set(ids)) != total:
        for row in ordered:
            row['status'] = '待確認'
            if row['message'] == '註冊完成，待後台綁定':
                row['message'] = '帳號已建立，本批次未全部註冊成功或已停止，未設定上下級'
            save(row)
        return 0, len(ordered)

    success = failed = 0
    with ApiSession(config.admin_base_url, 'zh_CN') as api:
        api.cookies.update(auth['cookies'].copy())
        admin = AdminClient(api, config.admin_base_url)
        admin.username = auth['username']
        hierarchy = HierarchyAdminClient(admin, ids)
        for offset, row in enumerate(ordered):
            started = time.perf_counter()
            if stopped.is_set() or failed:
                row.update(status='待確認', message='帳號已建立，後續綁定已停止')
                failed += 1
                (save if charge is None else checkpoint)(row)
                continue
            progress(stage='後台綁定中', total=total, submitted=offset + 1, completed=offset,
                     active=1, success=success, failed=failed, stopping=False)
            try:
                if offset == 0:
                    hierarchy.member(row['member_id'])
                    row.update(status='成功', message=f'最上級註冊成功 · ID : {row["member_id"]}')
                else:
                    parent = ordered[offset - 1]
                    row.update(parent_id=parent['member_id'], parent_account=parent['account'])
                    notify(f'設定第 {offset} 層：{row["member_id"]} 的直屬上級 → {parent["member_id"]}')
                    hierarchy.set_parent(row, parent)
                    row.update(status='成功', message=f'第 {offset} 層下級 · 上級 ID : {parent["member_id"]}')
                success += 1
            except Exception as exc:
                row.update(status='待確認', message=error_text(exc))
                failed += 1
                notify(row['message'])
            row['binding_seconds'] = round(time.perf_counter() - started, 2)
            row['elapsed_seconds'] = round(row['registration_seconds'] + row['binding_seconds'], 2)
            (save if charge is None else checkpoint)(row)
            progress(stage='後台綁定中', total=total, submitted=offset + 1, completed=offset + 1,
                     active=0, success=success, failed=failed, stopping=stopped.is_set() or bool(failed))
    if charge is None:
        return success, failed
    if failed or stopped.is_set():
        for row in ordered:
            if row['status'] == '成功':
                row.update(status='待確認', message=row['message'] + ' · 本批次關係未全部完成或已停止，未充值')
            save(row)
        return 0, len(ordered)

    notify(f'上下級建立完成，開始對全部 {total} 個帳號各充值 {charge} USDT（含最上級）')
    finished = set()
    def recharge(index):
        row = dict(ordered[index - 1])
        started = time.perf_counter()
        service = DepositService(config, lambda message: notify(f'[{index}/{total}] {message}'),
                                 amount=str(charge), admin_session=auth)
        relation_message = row['message']
        try:
            message = service.run(row['account'], row['password'], registration.mode,
                                  registration.country_code, stopped)
            row.update(status='成功', message=relation_message + ' · ' + message, deposit_status='成功')
        except Exception as exc:
            row.update(status='待確認', message=relation_message + ' · ' + error_text(exc), deposit_status='待確認')
        row.update(service.details)
        row['deposit_seconds'] = round(time.perf_counter() - started, 2)
        row['elapsed_seconds'] = round(row['registration_seconds'] + row.get('binding_seconds', 0) + row['deposit_seconds'], 2)
        return row

    def collect_deposit(row):
        finished.add(row['index'])
        save(row)

    def deposit_event(kind, **data):
        if kind == 'progress':
            progress(stage='上下級帳號充值中', **data)

    success, failed = run_batch(total, recharge, collect_deposit, stopped, event_callback=deposit_event)
    for row in ordered:
        if row['index'] not in finished:
            row.update(status='待確認', message=row['message'] + ' · 尚未充值（已停止或先前工作失敗）', deposit_status='未執行')
            save(row)
            failed += 1
    return success, failed
