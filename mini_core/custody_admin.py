"""Reconcile and optionally review only this batch's new custody orders."""
from collections import Counter, defaultdict
import time

from .http import checked, read_get

PATH = '/admin/custody/entrust/page-query'
REVIEW_ACTIONS = {'none': '不審核', 'approve': '批量通過', 'reject': '批量拒絕'}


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

    def review(self, matches, action, stopped, checkpoint, timeout=15):
        if action not in ('approve', 'reject'):
            raise ValueError('請選擇批量通過或批量拒絕。')
        records = [dict(record) for record in matches.values()]
        ids = [row.get('id') for row in records]
        if (self.watermark is None or not 1 <= len(records) <= 1000
                or any(type(identifier) is not int or identifier <= self.watermark for identifier in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError('僅能審核本次新增且未重複的托管訂單。')
        if any(not row.get('memberId') or row.get('signals') != 'panda'
               or not isinstance(row.get('orderSerialId'), str) or not row['orderSerialId'].strip() for row in records):
            raise ValueError('本次托管會員、口令或單號缺漏，停止審核。')
        records.sort(key=lambda row: row['id'])
        target = 'IN_CUSTODY' if action == 'approve' else 'REJECTED'
        confirmed = '已通過' if action == 'approve' else '已拒絕'

        def current(chunk, deadline):
            wanted = {row['id']: row for row in chunk}
            found = {row['id']: row for row in self.recent(deadline) if row['id'] in wanted}
            if set(found) != set(wanted):
                raise ValueError('審核前後查不到本次托管單，請人工確認。')
            for identifier, expected in wanted.items():
                actual = found[identifier]
                if (str(actual.get('memberId')) != str(expected.get('memberId'))
                        or actual.get('signals') != 'panda' or expected.get('signals') != 'panda'
                        or actual.get('orderSerialId') != expected.get('orderSerialId')):
                    raise ValueError('托管會員、口令或單號已變更，停止審核。')
            return found

        # Match the admin list's page size; checkpoint each chunk before and after its single write.
        for offset in range(0, len(records), 200):
            if stopped.is_set():
                raise ValueError('已停止，未送出後續托管審核。')
            chunk = records[offset:offset + 200]
            identifiers = [row['id'] for row in chunk]
            before = current(chunk, time.monotonic() + timeout)
            if any(row.get('status') != 'APPLYING' for row in before.values()):
                raise ValueError('托管單已非待審狀態，不重複審核。')
            if stopped.is_set():
                raise ValueError('已停止，尚未送出托管審核。')
            checkpoint(identifiers, '提交中', 'APPLYING')
            checked(self.api.post('/admin/custody/entrust/batch-' + action,
                                  json={'entrustIds': identifiers}), REVIEW_ACTIONS[action])
            deadline = time.monotonic() + timeout
            while True:
                try:
                    after = current(chunk, deadline)
                except TimeoutError:
                    raise TimeoutError('托管審核結果查核逾時，不重送審核；請人工確認。') from None
                if all(row.get('status') == target for row in after.values()):
                    checkpoint(identifiers, confirmed, target)
                    break
                if any(row.get('status') not in ('APPLYING', target) for row in after.values()):
                    raise ValueError('托管審核後狀態與所選操作不符，不重送審核。')
                if time.monotonic() >= deadline:
                    raise TimeoutError('托管審核結果查核逾時，不重送審核；請人工確認。')
                time.sleep(min(0.3, max(0, deadline - time.monotonic())))
