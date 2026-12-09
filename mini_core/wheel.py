"""Grant chances and draw serially; never replay an ambiguous write outcome."""
from collections import Counter
import time

from .deposit import login
from .http import checked

TYPE = 'SPIN_WHEEL'
GRANT_INTERVAL = 2
SPIN_INTERVAL = 0.5


def is_throttled(response):
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    detail = body.get('errorDetail') or {}
    message = detail.get('errorMessage') or body.get('message', '')
    return (response.status_code == 400 and body.get('code') in (400, '400')
            and message in ('请勿频繁提交', '請勿頻繁提交'))


def draw_count(value):
    text = str(value).strip()
    if not text.isascii() or not text.isdigit() or not 1 <= int(text) <= 1000:
        raise ValueError('抽獎次數請輸入 1～1000 的整數。')
    return int(text)


def statistics(catalog, results):
    confirmed = [r for r in results if r.get('status') == '成功']
    counts = Counter(str(r['prize_id']) for r in confirmed)
    prizes = {str(p['id']): p for p in catalog}
    for row in confirmed:
        prizes[str(row['prize_id'])] = dict(id=row['prize_id'], name=row['prize_name'])
    return [dict(prize_id=key, prize_name=p['name'], count=counts[key],
                 percentage=round(counts[key] * 100 / len(confirmed), 2) if confirmed else 0)
            for key, p in prizes.items()]


class WheelService:
    def __init__(self, front, admin, record, notify=lambda stage: None):
        self.front, self.admin, self.record, self.notify = front, admin, record, notify
        self.catalog, self.results = [], []
        self.profile = None
        self.last_grant_at = None

    def add_chances(self, member_id, amount, before, stopped):
        payload = {'memberId': str(member_id), 'changedDraws': amount, 'remark': 'Mini Tool', 'activityType': TYPE}
        for attempt in range(4):
            interval = GRANT_INTERVAL if attempt == 0 else GRANT_INTERVAL * 2 ** (attempt - 1)
            delay = max(0, interval - (time.monotonic() - self.last_grant_at)) if self.last_grant_at is not None else 0
            if stopped.is_set() or (delay and stopped.wait(delay)):
                return False
            self.last_grant_at = time.monotonic()
            response = self.admin.post('/admin/activityManagement/drawChangeHistory/spin-wheel-add', json=payload)
            try:
                checked(response, '增加抽獎次數')
                return True
            except ValueError:
                if not is_throttled(response) or attempt == 3:
                    raise
                current = checked(self.front.get('/uc/info'), '核對被拒絕的增加次數')['data']['activityDrawCount']
                if int(current) != int(before):
                    raise ValueError('頻率限制後帳號次數已變動，停止重試，請人工確認。')
                self.notify('增加抽獎次數中，等待後台頻率限制')
        return False

    def spin(self, activity, stopped):
        before = checked(self.front.get('/uc/info'), '查詢抽獎次數')['data']['activityDrawCount']
        for attempt in range(4):
            if stopped.is_set():
                return None
            response = self.front.post('/uc/activity/spin', params={'activityId': activity})
            try:
                return checked(response, '轉盤抽獎')['data']
            except ValueError:
                if not is_throttled(response) or attempt == 3:
                    raise
                current = checked(self.front.get('/uc/info'), '核對被拒絕的抽獎次數')['data']['activityDrawCount']
                if int(current) != int(before):
                    raise ValueError('頻率限制後抽獎次數已變動，停止重試，請查詢中獎紀錄。')
                self.notify('轉盤抽獎中，等待頻率限制')
                if stopped.wait(2 * 2 ** attempt):
                    return None
                self.notify('轉盤抽獎中')
        return None

    def run(self, account, password, mode, country_code, count, stopped, progress=lambda n: None):
        count = draw_count(count)
        self.notify('登入驗證中')
        self.profile = login(self.front, account, password, mode, country_code)
        if stopped.is_set():
            return
        data = checked(self.front.get('/uc/activity/activity-list', params={'pageNo': 1, 'pageSize': 999}), '查詢活動')['data']
        activities = data.get('content', []) if isinstance(data, dict) else []
        candidates = [a for a in activities if a.get('activityType') == TYPE and a.get('enabled') == 1]
        if len(candidates) != 1:
            raise ValueError('找不到唯一啟用中的轉盤活動，未增加次數或抽獎。')
        activity = candidates[0]['id']
        opened = checked(self.front.get('/uc/activity/checkActivityOpen', params={'activityId': activity}), '查詢活動狀態')['data']
        if opened is not True:
            raise ValueError('轉盤活動目前未開放，未增加次數或抽獎。')
        self.catalog = checked(self.front.get('/uc/activity/prize-list', params={'activityType': TYPE}), '查詢獎品')['data']
        if not isinstance(self.catalog, list) or not self.catalog:
            raise ValueError('轉盤獎品清單為空或格式錯誤。')
        member_id = self.profile['id']
        self.notify('增加抽獎次數中')
        remaining = count
        grant_index = 0
        while remaining and not stopped.is_set():
            grant_index += 1
            amount = min(10, remaining)
            row = dict(record_type='增加次數', index=grant_index, member_id=member_id,
                       activity_id=activity, granted_draws=amount, status='待確認', message='增加次數提交中')
            self.record(row)
            try:
                before = checked(self.front.get('/uc/info'), '查詢抽獎次數')['data']['activityDrawCount']
                if not self.add_chances(member_id, amount, before, stopped):
                    row.update(status='未執行', message='已停止，未增加本批次數')
                    self.record(row)
                    return
                deadline = time.monotonic() + 10
                while True:
                    after = checked(self.front.get('/uc/info'), '核對抽獎次數')['data']['activityDrawCount']
                    if int(after) == int(before) + amount:
                        break
                    if time.monotonic() >= deadline:
                        raise ValueError('增加次數後核對不符；請確認帳號是否同時被他人操作，不重送增加次數。')
                    time.sleep(0.3)
            except Exception as exc:
                row['message'] = str(exc) or type(exc).__name__
                self.record(row)
                raise
            row.update(status='成功', message='已增加並核對')
            self.record(row)
            remaining -= amount
        self.notify('轉盤抽獎中')
        for index in range(1, count + 1):
            if stopped.is_set():
                break
            row = dict(record_type='抽獎', index=index, member_id=member_id, activity_id=activity,
                       status='待確認', message='抽獎提交中')
            self.record(row)
            try:
                prize = self.spin(activity, stopped)
                if prize is None and stopped.is_set():
                    row.update(status='未執行', message='已停止，未提交抽獎')
                    self.record(row)
                    return
                if not isinstance(prize, dict) or prize.get('id') is None or not prize.get('name'):
                    raise ValueError('抽獎回應缺少獎品編號或名稱，不重送抽獎。')
                if str(prize['id']) not in {str(p['id']) for p in self.catalog}:
                    raise ValueError('抽到的獎品不在本次獎品清單，請人工確認。')
                row.update(prize_id=prize['id'], prize_name=prize['name'], prize_type=prize.get('prizeType', ''),
                           prize_amount=prize.get('prizeAmount', ''), status='成功', message='抽獎成功')
            except Exception:
                row['message'] = '本筆抽獎未確認，不重送，請查詢中獎紀錄'
                self.record(row)
                self.results.append(row)
                raise
            self.record(row)
            self.results.append(row)
            progress(index)
            # Serial draws avoid consuming chances twice due to overlapping requests.
            if index < count and stopped.wait(SPIN_INTERVAL):
                break
