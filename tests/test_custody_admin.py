import time
import unittest
from unittest.mock import Mock

from mini_core.custody_admin import CustodyAudit


def record(identifier, member='42', signals='panda'):
    return dict(id=identifier, orderSerialId=f'ORDER-{identifier}', memberId=member, signals=signals)


class Api:
    def __init__(self, records):
        self.records = records
        self.pages = []

    def get(self, path, params, **kwargs):
        self.pages.append(params['pageNo'])
        page, size = params['pageNo'], params['pageSize']
        response = Mock(status_code=200)
        response.json.return_value = dict(code=200, data=dict(content=self.records[(page-1)*size:page*size],
                                        totalElements=len(self.records), last=page*size >= len(self.records)))
        return response


class AuditTests(unittest.TestCase):
    def test_pagination_matches_all_new_records_once_and_ignores_old_other_members_and_signals(self):
        api = Api([record(20), record(19)])
        audit = CustodyAudit(api); audit.snapshot()
        api.records = [record(i) for i in range(420, 20, -1)] + [record(20), record(19)]
        api.records[0]['memberId'] = 'other'
        api.records[1]['signals'] = 'other'
        submitted = [dict(index=i+1, member_id='42', custody_internal_id='') for i in range(398)]
        matched = audit.reconcile(submitted)
        self.assertEqual(len(matched), 398)
        self.assertEqual(len({r['id'] for r in matched.values()}), 398)
        self.assertNotIn(20, {r['id'] for r in matched.values()})
        self.assertIn(3, api.pages)

    def test_known_ids_keep_exact_request_mapping(self):
        api = Api([]);audit = CustodyAudit(api);audit.snapshot()
        api.records = [record(102), record(101)]
        result = audit.reconcile([dict(index=1, member_id='42', custody_internal_id='102'), dict(index=2, member_id='42', custody_internal_id='101')])
        self.assertEqual(result[1]['orderSerialId'], 'ORDER-102')
        self.assertEqual(result[2]['orderSerialId'], 'ORDER-101')

    def test_extra_same_member_order_is_ambiguous(self):
        api = Api([]);audit = CustodyAudit(api);audit.snapshot()
        api.records = [record(2), record(1)]
        with self.assertRaisesRegex(ValueError, '無法唯一配對'):
            audit.reconcile([dict(index=1, member_id='42')])

    def test_unsorted_or_incomplete_response_cannot_create_a_baseline(self):
        with self.assertRaisesRegex(ValueError, '排序'):
            CustodyAudit(Api([record(1), record(2)])).snapshot()

    def test_missing_serial_and_unknown_front_id_are_not_reported_as_success(self):
        api = Api([]);audit = CustodyAudit(api);audit.snapshot()
        api.records = [dict(record(1), orderSerialId='')]
        with self.assertRaisesRegex(ValueError, '編號空白'):
            audit.reconcile([dict(index=1, member_id='42')])
        api.records = [record(1)]
        with self.assertRaisesRegex(ValueError, 'ID 不一致'):
            audit.reconcile([dict(index=1, member_id='42', custody_internal_id='999')])

    def test_missing_records_timeout_without_reposting(self):
        api = Api([]);audit = CustodyAudit(api);audit.snapshot()
        with self.assertRaises(TimeoutError):
            audit.reconcile([dict(index=1, member_id='42')], timeout=0)
        self.assertEqual(api.records, [])
