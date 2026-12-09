"""Create a FUTURES operation and follow approved panda orders using verified server rounds."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
import re
import time
import requests

from .admin_client import parse_utc, utc_string
from .http import checked, read_get

OPERATION_PATH = '/admin/custody/operation/page-query'
SIGNALS = 'panda'


def operation_settings(points='10', percentage='100'):
    points = str(points).strip()
    percentage = str(percentage).strip()
    if not re.fullmatch(r'[0-9]+', points) or not 0 <= int(points) <= 2147483647:
        raise ValueError('操盤積分請輸入 0～2147483647 的整數。')
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]{1,2})?', percentage):
        raise ValueError('跟買倉位比例請輸入 0.01～100，最多兩位小數。')
    value = Decimal(percentage)
    if not Decimal('0.01') <= value <= 100:
        raise ValueError('跟買倉位比例必須為 0.01～100。')
    return int(points), float(value)


def sell_settings(trend='GO_LONG', profit_rate='80'):
    if trend not in ('GO_LONG', 'GO_SHORT'):
        raise ValueError('賣出交易類型請選擇做多或做空。')
    rate = str(profit_rate).strip()
    if not re.fullmatch(r'[0-9]+', rate) or not 1 <= int(rate) <= 2147483647:
        raise ValueError('賣出盈利率請輸入 1～2147483647 的整數。')
    return trend, int(rate)


class CustodyOperation:
    def __init__(self, api, checkpoint, stage=lambda message: None):
        self.api, self.checkpoint, self.stage = api, checkpoint, stage
        self.server_time = None
        self.clock_at = None

    def get(self, path, params=None, deadline=None, timeout=15):
        response = read_get(self.api, path, params=params, deadline=deadline, timeout=timeout)
        body = checked(response, '讀取操盤資料')
        stamp = response.headers.get('Date')
        if stamp:
            try:
                clock = parsedate_to_datetime(stamp)
                if clock.tzinfo is not None:
                    self.server_time = clock.astimezone(timezone.utc)
                    self.clock_at = time.monotonic()
            except (ValueError, TypeError):
                pass
        return body.get('data')

    def now(self):
        if self.server_time is None:
            raise ValueError('未取得伺服器時間，無法選取操盤期號。')
        return self.server_time + timedelta(seconds=time.monotonic() - self.clock_at)

    def pages(self, path, params=None, deadline=None):
        deadline = deadline or time.monotonic() + 45
        rows = []
        for number in range(1, 1001):
            data = self.get(path, {**(params or {}), 'pageNo': number, 'pageSize': 200}, deadline)
            if not isinstance(data, dict) or not isinstance(data.get('content'), list):
                raise ValueError('操盤分頁回應格式錯誤。')
            content = data['content']
            rows.extend(content)
            if data.get('last') is True or (data.get('totalPages') is not None and number >= int(data['totalPages'])):
                return rows
            if data.get('totalElements') is not None and len(rows) >= int(data['totalElements']):
                return rows
            if not content:
                raise ValueError('操盤分頁紀錄不完整。')
        raise ValueError('操盤查詢超出分頁上限。')

    def resolve_signals(self):
        robots = self.pages('/admin/custody/robot/page-query', {'type': 'FUTURES'})
        found = {}
        for robot in robots:
            if robot.get('type') != 'FUTURES':
                continue
            for signal in self.pages('/admin/custody/robot/signals/page-query', {'robotId': robot['id']}):
                if signal.get('signals') == SIGNALS:
                    identifier = signal.get('id')
                    if type(identifier) is not int or identifier <= 0:
                        raise ValueError('panda 口令編號無效。')
                    found[identifier] = signal
        if len(found) != 1:
            raise ValueError('找不到唯一的 FUTURES panda 口令，未新增操盤。')
        return next(iter(found))

    def rounds(self):
        now = self.now()
        rows = self.pages('/admin/futures/rounds/page-query', {
            'tradingPair': 'BTCUSDT', 'periodType': '_5m', 'state': 'CLOSED',
            'startTime': utc_string(now - timedelta(hours=1)), 'endTime': utc_string(now),
        })
        candidates = []
        for row in rows:
            if (row.get('tradingPair') != 'BTCUSDT' or row.get('periodType') != '_5m'
                    or row.get('state') != 'CLOSED' or not row.get('roundCode')):
                continue
            start = parse_utc(row['startTime'])
            end = parse_utc(row['endTime'])
            if now - timedelta(hours=1) <= start < end <= now:
                candidates.append((start, row))
        if not candidates:
            raise ValueError('找不到最近一小時內已結束的五分鐘期號，未新增操盤。')
        latest = max(start for start, row in candidates)
        selected = [row for start, row in candidates if start == latest]
        if len(selected) != 1:
            raise ValueError('最近一期已結束期號有多筆匹配，未新增操盤。')
        return selected[0]

    def eligible(self, expected):
        rows = self.pages('/admin/custody/entrust/page-query', {'signals': SIGNALS, 'status': 'IN_CUSTODY'})
        eligible = {row['id']: row for row in rows
                    if row.get('signals') == SIGNALS and row.get('status') == 'IN_CUSTODY'
                    and row.get('custodyOperationId') in (None, '', 0, '0')}
        for row in expected:
            current = eligible.get(row['id'])
            if (current is None or str(current.get('memberId')) != str(row.get('memberId'))
                    or current.get('orderSerialId') != row.get('orderSerialId')):
                raise ValueError('本批訂單尚未全部通過、已參與其他操盤或訂單資料已變更，未送出跟買。')
        return eligible

    def follow_details(self, identifier, eligible, deadline):
        # The all-at-once position-detail endpoint can stall immediately after buy.
        # Verify the operation link on the ordinary, bounded order pages instead.
        result, seen, previous = [], set(), None
        floor = min(eligible)
        for number in range(1, 1001):
            data = self.get('/admin/custody/entrust/page-query',
                            {'pageNo': number, 'pageSize': 200, 'sort': 'id,desc'}, deadline)
            if not isinstance(data, dict) or not isinstance(data.get('content'), list):
                raise ValueError('跟買訂單分頁格式錯誤。')
            rows = data['content']
            ids = [row.get('id') for row in rows]
            if (any(type(i) is not int or i <= 0 for i in ids) or ids != sorted(ids, reverse=True)
                    or (previous is not None and ids and ids[0] > previous)):
                raise ValueError('跟買訂單分頁排序異常。')
            for row in rows:
                if row['id'] in seen:
                    raise ValueError('跟買訂單分頁有重複紀錄。')
                seen.add(row['id'])
                if str(row.get('custodyOperationId')) == str(identifier):
                    if row.get('signals') != SIGNALS:
                        raise ValueError('跟買訂單口令不符。')
                    result.append(row)
            if (set(eligible).issubset({row['id'] for row in result}) or not ids
                    or ids[-1] <= floor or data.get('last') is True):
                return result
            previous = ids[-1]
        raise ValueError('跟買訂單查核超出分頁上限。')

    def operation_page(self, page, deadline):
        data = self.get(OPERATION_PATH, {'pageNo': page, 'pageSize': 200, 'sort': 'id,desc'}, deadline)
        if not isinstance(data, dict) or not isinstance(data.get('content'), list):
            raise ValueError('操盤列表回應缺少 content。')
        ids = [row.get('id') for row in data['content']]
        if any(type(i) is not int or i <= 0 for i in ids) or ids != sorted(ids, reverse=True):
            raise ValueError('操盤列表排序異常，無法確認新操盤。')
        return data

    def operations_since(self, watermark, deadline):
        result, seen, previous = [], set(), None
        for page in range(1, 1001):
            data = self.operation_page(page, deadline)
            rows = data['content']
            if previous is not None and rows and rows[0]['id'] > previous:
                raise ValueError('操盤分頁排序已變更。')
            for row in rows:
                if row['id'] > watermark and row['id'] not in seen:
                    result.append(row);seen.add(row['id'])
            if not rows or any(row['id'] <= watermark for row in rows) or data.get('last') is True:
                return result
            previous = rows[-1]['id']
        raise ValueError('操盤查詢超出分頁上限。')

    @staticmethod
    def same_plan(row, plan):
        return all(str(row.get(key)) == str(value) for key, value in plan.items()) and row.get('signals') == SIGNALS

    def run(self, expected, stopped, points='10', percentage='100', trend='GO_LONG', profit_rate='80'):
        points, percentage = operation_settings(points, percentage)
        trend, profit_rate = sell_settings(trend, profit_rate)
        if stopped.is_set():
            raise ValueError('已停止，未新增操盤。')
        self.stage('查詢操盤設定與期號中')
        signals_id = self.resolve_signals()
        baseline = self.operation_page(1, time.monotonic() + 30)
        watermark = baseline['content'][0]['id'] if baseline['content'] else 0
        selected = self.rounds()
        self.eligible(expected)
        plan = dict(type='FUTURES', signalsId=signals_id, tradingPair='BTCUSDT', periodType='_5m',
                    roundCode=selected['roundCode'], activityPoint=points)
        metadata = dict(operation_round=selected['roundCode'], operation_start_time=selected['startTime'],
                        operation_points=points, operation_position_percentage=percentage)
        if stopped.is_set():
            raise ValueError('已停止，未新增操盤。')
        self.checkpoint({**metadata, 'follow_status': '新增操盤提交中'})
        self.stage('新增操盤中')
        raw_response = self.api.post('/admin/custody/operation', json=plan)
        try:
            response = checked(raw_response, '新增操盤')
        except ValueError:
            # An explicit business rejection differs from an unknown write outcome.
            # Keep timeouts and malformed/5xx replies pending; never retry a write.
            try:
                body = raw_response.json()
            except ValueError:
                body = None
            if (raw_response.status_code == 400 and isinstance(body, dict)
                    and body.get('code') in (400, '400')):
                self.checkpoint({'operation_status': '建立遭拒', 'follow_status': '未跟買'})
            raise
        data = response.get('data')
        supplied_id = data.get('id') if isinstance(data, dict) else (data if type(data) is int else None)
        deadline = time.monotonic() + 15
        while True:
            matches = [row for row in self.operations_since(watermark, deadline) if self.same_plan(row, plan)]
            if len(matches) > 1:
                raise ValueError('本次新增操盤有多筆匹配，不重送新增或跟買。')
            if matches:
                operation = matches[0]
                if supplied_id is not None and operation['id'] != supplied_id:
                    raise ValueError('操盤回傳 ID 與查詢不一致，未送出跟買。')
                break
            if time.monotonic() >= deadline:
                raise TimeoutError('新增操盤查核逾時，不重送新增。')
            time.sleep(0.3)
        identifier = operation['id']
        self.checkpoint({**metadata, 'operation_id': identifier, 'operation_status': operation.get('status'), 'follow_status': '操盤已建立'})
        # Re-read immediately before the one buy write; never reuse an old PENDING record.
        current = [row for row in self.operations_since(watermark, time.monotonic() + 30) if row['id'] == identifier]
        if len(current) != 1 or not self.same_plan(current[0], plan) or current[0].get('status') != 'PENDING':
            raise ValueError('操盤已非本次待操作狀態，未送出跟買。')
        eligible = self.eligible(expected)
        current = [row for row in self.operations_since(watermark, time.monotonic() + 30) if row['id'] == identifier]
        if len(current) != 1 or not self.same_plan(current[0], plan) or current[0].get('status') != 'PENDING':
            raise ValueError('跟買前操盤已變更，未送出跟買。')
        if stopped.is_set():
            raise ValueError('已停止，未送出跟買。')
        self.checkpoint({'follow_status': '跟買提交中'})
        self.stage('一鍵跟買中')
        checked(self.api.post('/admin/custody/operation/buy', json={'id': identifier, 'positionPercentage': percentage}), '一鍵跟買')
        self.stage('查核跟買結果中')
        deadline = time.monotonic() + 120
        matched_count = None
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError(f'跟買查核逾時：預期 {len(eligible)} 筆，已核對 {matched_count or 0} 筆；不重送跟買。')
            found = [row for row in self.operations_since(watermark, deadline) if row['id'] == identifier]
            if len(found) != 1 or not self.same_plan(found[0], plan):
                raise ValueError('跟買後操盤資料已變更，請人工確認。')
            operation = found[0]
            if operation.get('status') in ('HOLDING', 'SETTLED'):
                self.checkpoint({'operation_status': operation['status'],
                                 'operation_follow_count': operation.get('followCount'),
                                 'follow_status': '跟買已送出，查核中'})
                try:
                    details = self.follow_details(identifier, eligible, deadline)
                except (ConnectionError, requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('跟買已送出，明細查核逾時；不重送跟買。') from exc
                    time.sleep(0.5)
                    continue
                if not isinstance(details, list):
                    raise ValueError('跟買明細格式錯誤。')
                ids = [row.get('id') for row in details]
                matched_count = len(ids)
                if len(set(ids)) != len(ids) or not set(ids).issubset(eligible):
                    raise ValueError('跟買明細與已同意的 panda 訂單集合不符，請人工確認。')
                if any(str(row.get('memberId')) != str(eligible[row['id']].get('memberId')) for row in details):
                    raise ValueError('跟買明細會員與已同意訂單不符。')
                if any(row.get('orderSerialId') != eligible[row['id']].get('orderSerialId') for row in details):
                    raise ValueError('跟買訂單單號與已同意訂單不符。')
                position = operation.get('positionPercentage')
                if position is not None and Decimal(str(position)) != Decimal(str(percentage)):
                    raise ValueError('跟買倉位比例與請求不符。')
                if set(ids) == set(eligible) and operation.get('followCount') == len(ids) and position is not None:
                    self.checkpoint({'operation_status': operation['status'], 'operation_follow_count': len(ids), 'follow_status': '已跟買'})
                    self.sell(identifier, watermark, plan, eligible, stopped, trend, profit_rate, percentage)
                    return
            if operation.get('status') not in ('PENDING', 'HOLDING', 'SETTLED'):
                raise ValueError('跟買後操盤狀態異常，不重送跟買。')
            if time.monotonic() >= deadline:
                raise TimeoutError('跟買結果查核逾時，不重送跟買。')
            time.sleep(0.3)

    def sell(self, identifier, watermark, plan, eligible, stopped, trend, profit_rate, percentage):
        self.checkpoint({'sell_order_trend': trend, 'sell_profit_rate': profit_rate, 'sell_status': '未賣出'})
        current = [row for row in self.operations_since(watermark, time.monotonic() + 30)
                   if row['id'] == identifier]
        if len(current) != 1 or not self.same_plan(current[0], plan) or current[0].get('status') != 'HOLDING':
            raise ValueError('賣出前操盤已非本次托管中狀態，未送出賣出。')
        if (current[0].get('followCount') != len(eligible) or current[0].get('positionPercentage') is None
                or Decimal(str(current[0]['positionPercentage'])) != Decimal(str(percentage))):
            raise ValueError('賣出前跟買筆數或倉位已變更，未送出賣出。')
        if stopped.is_set():
            raise ValueError('已停止，已跟買但未賣出。')
        self.stage('賣出中')
        self.checkpoint({'sell_status': '賣出提交中'})
        checked(self.api.post('/admin/custody/operation/sell',
                              json={'id': identifier, 'orderTrend': trend, 'profitRate': profit_rate}), '賣出')
        self.checkpoint({'sell_status': '賣出已送出，查核中'})
        self.stage('查核賣出結算中')
        deadline = time.monotonic() + 120
        while True:
            current = [row for row in self.operations_since(watermark, deadline) if row['id'] == identifier]
            if len(current) != 1 or not self.same_plan(current[0], plan):
                raise ValueError('賣出後操盤資料不符，請人工確認。')
            operation = current[0]
            if operation.get('status') == 'SETTLED':
                if (operation.get('orderTrend') != trend or operation.get('profitRate') is None
                        or Decimal(str(operation['profitRate'])) != Decimal(str(profit_rate))):
                    raise ValueError('賣出交易類型或盈利率與請求不符。')
                details = self.follow_details(identifier, eligible, deadline)
                if ({row['id'] for row in details} == set(eligible)
                        and operation.get('followCount') == len(eligible)):
                    if any(str(row.get('memberId')) != str(eligible[row['id']].get('memberId'))
                           or row.get('orderSerialId') != eligible[row['id']].get('orderSerialId') for row in details):
                        raise ValueError('賣出結算訂單會員或單號不符。')
                    self.checkpoint({'operation_status': 'SETTLED', 'sell_status': '已賣出',
                                     'follow_status': '已跟買', 'operation_follow_count': len(eligible)})
                    return
            elif operation.get('status') != 'HOLDING':
                raise ValueError('賣出後操盤狀態異常，不重送賣出。')
            if time.monotonic() >= deadline:
                raise TimeoutError('賣出結算查核逾時，不重送賣出。')
            time.sleep(0.5)
