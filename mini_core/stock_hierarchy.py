"""Build a stock account chain using canonical parent usernames, never invite codes."""
import time

from worker import run_batch
from .hierarchy import levels_value
from .http import ApiSession, checked

UPDATE_PARENT = '/admin/api/v1/member/updateAgentIdByUsername'


class StockHierarchyAdmin:
    def __init__(self, registration, api, rows):
        self.registration, self.api = registration, api
        self.allowed = {str(row['member_id']): (row['backend_account'], str(row['internal_id'])) for row in rows}

    def member(self, row):
        identity = (row.get('backend_account'), str(row.get('internal_id', '')))
        if self.allowed.get(str(row.get('member_id'))) != identity:
            raise ValueError('只能設定本次新建股票帳號的上下級。')
        member = self.registration.find_member(row['backend_account'], api=self.api, attempts=1)
        if (str(member.get('serial')) != str(row['member_id']) or
                str(member.get('id')) != str(row['internal_id']) or
                member.get('username') != row['backend_account']):
            raise ValueError('股票會員帳號或編號與本次新建資料不符，停止設定。')
        return member

    def set_parent(self, child, parent, timeout=20):
        if str(child['member_id']) == str(parent['member_id']):
            raise ValueError('不能將自己設為上級。')
        current_child = self.member(child)
        self.member(parent)
        payload = dict(serial=current_child['serial'],
                       agentUsername=parent['backend_account'], username=current_child['username'])
        # This PATCH may have taken effect even when the response is lost: do not retry it.
        checked(self.api.patch(UPDATE_PARENT, json=payload, timeout=15), '股票設定直屬上級')
        deadline = time.monotonic() + timeout
        while True:
            current = self.member(child)
            # agentId is the direct parent's internal ID. Names/serial arrays include ancestors.
            if str(current.get('agentId')) == str(parent['internal_id']):
                return current
            if time.monotonic() >= deadline:
                raise ValueError('上級設定已送出，後台關係尚未確認；不重送修改。')
            time.sleep(0.4)


def build_chain(registration, levels, operation, stopped, save, checkpoint, notify,
                progress=lambda **_: None, error_text=str):
    total = levels_value(levels) + 1
    rows = {}

    def collect(row):
        item = dict(row, depth=row['index'] - 1)
        if item['status'] == '成功':
            item.update(status='待綁定', message='帳號已建立，待設定上級')
        rows[item['index']] = item
        checkpoint(item)

    def registration_event(kind, **data):
        if kind == 'progress':
            progress(stage='併發建立股票帳號中', **data)

    _, failed = run_batch(total, operation, collect, stopped, event_callback=registration_event)
    ordered = [rows[index] for index in sorted(rows)]
    complete = (not failed and not stopped.is_set() and len(ordered) == total and
                all(row.get('member_id') and row.get('internal_id') and row.get('backend_account') for row in ordered) and
                all(len({str(row[key]) for row in ordered}) == total for key in ('member_id', 'internal_id', 'backend_account')))
    if not complete:
        for row in ordered:
            if row['status'] == '待綁定':
                row.update(status='待確認', message='帳號已建立，本批次未完成建帳或已停止，未設定上下級')
            save(row)
        return 0, len(ordered), rows.get(1, {})

    success = failed = 0
    with ApiSession(registration.settings.base_url, 'zh_CN') as api:
        api.cookies.update(registration.cookies.copy())
        hierarchy = StockHierarchyAdmin(registration, api, ordered)
        for depth, row in enumerate(ordered):
            if stopped.is_set() or failed:
                row.update(status='待確認', message='帳號已建立，後續上級設定已停止')
                failed += 1
                save(row)
                continue
            progress(stage='設定股票上下級中', total=total, submitted=depth + 1,
                     completed=depth, active=1, success=success, failed=failed, stopping=False)
            try:
                if depth == 0:
                    hierarchy.member(row)
                    row.update(status='成功', message='最上級 · 建立成功')
                else:
                    parent = ordered[depth - 1]
                    row.update(parent_id=parent['member_id'], parent_account=parent['backend_account'])
                    notify(f'第 {depth} 層 · 設定上級帳號：{parent["backend_account"]}')
                    hierarchy.set_parent(row, parent)
                    row.update(status='成功', message=f'第 {depth} 層 · 上級設定成功')
                success += 1
            except Exception as exc:
                row.update(status='待確認', message=error_text(exc))
                failed += 1
                notify(row['message'])
            save(row)
            progress(stage='設定股票上下級中', total=total, submitted=depth + 1,
                     completed=depth + 1, active=0, success=success, failed=failed,
                     stopping=stopped.is_set() or bool(failed))
    return success, failed, rows[1]
