"""Read-only reconciliation of this batch's new custody orders."""
from collections import Counter, defaultdict
import time

from .http import checked, read_get

PATH = '/admin/custody/entrust/page-query'


class CustodyAudit:
    def __init__(self, api):
        self.api = api
        self.watermark = None

    def page(self, number, deadline):
        result = checked(read_get(self.api, PATH, params={'pageNo': number, 'pageSize': 200, 'sort': 'id,desc'},
                                  deadline=deadline), '查詢托管單')['data']
        if not isinstance(result, dict) or not isinstance(result.get('content'), list):
            raise ValueError('托管列表缺少 data.content。')
        rows = result['content']
        ids = [row.get('id') for row in rows]
        if any(type(value) is not int or value <= 0 for value in ids) or ids != sorted(ids, reverse=True):
            raise ValueError('托管列表未按系統 ID 由新到舊排序，無法安全配對。')
        if not rows and result.get('totalElements') not in (None, 0):
            raise ValueError('托管列表分頁資料不完整。')
        return result

    def snapshot(self):
        # Server-side sort plus explicit monotonicity checks: never assume page 1 is oldest.
        data = self.page(1, time.monotonic() + 30)
        self.watermark = data['content'][0]['id'] if data['content'] else 0

    def recent(self, deadline):
        if self.watermark is None:
            raise ValueError('尚未取得提交前托管單基準。')
        result, seen = [], set()
        previous = None
        page_no = 1
        while True:
            data = self.page(page_no, deadline)
            rows = data['content']
            ids = [row['id'] for row in rows]
            if previous is not None and ids and ids[0] > previous:
                raise ValueError('托管列表分頁排序已變更，無法安全配對。')
            for row in rows:
                if row['id'] > self.watermark and row['id'] not in seen:
                    seen.add(row['id'])
                    result.append(row)
            if not rows or any(value <= self.watermark for value in ids) or data.get('last') is True:
                return result
            previous = ids[-1]
            page_no += 1
            if page_no > 1000:
                raise ValueError('托管查詢超出分頁上限，請人工核對單號。')

    def reconcile(self, submitted, timeout=10):
        """Match a whole batch, refusing ambiguous extra orders for the same member.

        Repeated identical submissions for one member have no client request key.
        Their complete new-order set is assigned once in ascending ID order.
        """
        if not submitted:
            return {}
        expected = Counter(str(row['member_id']) for row in submitted)
        if '' in expected:
            raise ValueError('本次托管缺少會員 ID，無法查核單號。')
        deadline = time.monotonic() + timeout
        while True:
            grouped = defaultdict(list)
            for record in self.recent(deadline):
                member = str(record.get('memberId', ''))
                if member in expected and record.get('signals') == 'panda':
                    grouped[member].append(record)
            if any(len(grouped[member]) > count for member, count in expected.items()):
                raise ValueError('同會員新增托管單多於本次成功筆數，無法唯一配對；不重送托管。')
            if all(len(grouped[member]) == count for member, count in expected.items()):
                matched = {}
                serials = set()
                for member in expected:
                    entries = sorted(grouped[member], key=lambda record: record['id'])
                    own = sorted((row for row in submitted if str(row['member_id']) == member), key=lambda row: row['index'])
                    known = {str(row.get('custody_internal_id')) for row in own if row.get('custody_internal_id')}
                    if len(known) != sum(bool(row.get('custody_internal_id')) for row in own):
                        raise ValueError('前台重複回傳托管系統 ID，無法唯一配對。')
                    if not known.issubset({str(record['id']) for record in entries}):
                        raise ValueError('前後台托管系統 ID 不一致。')
                    available = {str(record['id']): record for record in entries}
                    for row in own:
                        identifier = str(row.get('custody_internal_id') or '')
                        if identifier:
                            record = available.pop(identifier)
                            matched[row['index']] = record
                    leftovers = iter(sorted(available.values(), key=lambda record: record['id']))
                    for row in own:
                        if row['index'] not in matched:
                            matched[row['index']] = next(leftovers)
                for record in matched.values():
                    serial = record.get('orderSerialId')
                    if not isinstance(serial, str) or not serial.strip() or serial in serials:
                        raise ValueError('後台托管單編號空白或重複，請人工確認。')
                    serials.add(serial)
                return matched
            if time.monotonic() >= deadline:
                raise TimeoutError('托管已提交，但後台單號查核逾時；不重送托管。')
            time.sleep(min(0.3, max(0, deadline - time.monotonic())))
