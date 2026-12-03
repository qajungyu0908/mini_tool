import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mini_core.hierarchy import build_chain, levels_value, HierarchyAdminClient


class HierarchyTests(unittest.TestCase):
    def run_chain(self, depth, fail_link=False, fail_registration=False, stop_after=None, concurrent=False, amount=None):
        calls, rows, checkpoints, writes = [], [], [], []
        records, lock = {}, threading.Lock()
        deposits = []
        stopped = threading.Event()
        barrier = threading.Barrier(10, timeout=3) if concurrent else None
        active = peak = created = 0
        class Registration:
            mode, country_code, password, admin_cookies = 'email', '1', 'test-password', None
            def new_account(self):
                nonlocal created
                with lock:
                    created += 1
                    return f'qa{created}@qa.qa'
            def register(self, account, invitation_code=None):
                nonlocal active, peak
                number = int(account.split('@')[0][2:])
                with lock:
                    calls.append((account, invitation_code))
                    active += 1
                    peak = max(peak, active)
                    records[number] = dict(id=number, promotionCode=f'CODE{number}', roleId=1, inviterId=0)
                if barrier and number <= 10:
                    barrier.wait()
                with lock:
                    active -= 1
                if fail_registration:
                    raise ValueError('註冊失敗')
        class Session:
            def __init__(self, *_):
                self.cookies = {}
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def post(self, path, json, **kwargs):
                self_test.assertEqual(path, '/admin/member/update/agentInfo')
                self_test.assertEqual(len(records), depth+1)
                writes.append(dict(json))
                if fail_link:
                    return SimpleNamespace(status_code=400, json=lambda: dict(code=400, message='綁定失敗'))
                records[int(json['id'])]['inviterId'] = int(json['inviterId'])
                return SimpleNamespace(status_code=200, json=lambda: dict(code=200))
        class Admin:
            def __init__(self, api, *_):
                self.api = api
            def _headers(self):
                return {}
            def _query_content(self, path, params):
                self_test.assertEqual(path, '/admin/member/page-query')
                row = records.get(int(params['id']))
                return [dict(row)] if row else []
        class Deposit:
            def __init__(self, config, notify, amount, admin_session):
                self.amount = amount
                self.details = {'amount': amount, 'order_id': 'test-order'}
            def run(self, account, password, mode, country_code, stopped):
                self_test.assertEqual(len(writes), depth)
                deposits.append((account, self.amount))
                return '充值成功'
        def login(front, account, *_):
            number = int(account.split('@')[0][2:])
            return dict(records[number])
        def checkpoint(row):
            checkpoints.append(dict(row))
            if stop_after and len(checkpoints) == stop_after:
                stopped.set()
        self_test = self
        with patch('mini_core.hierarchy.ApiSession', Session), patch('mini_core.hierarchy.AdminClient', Admin), patch('mini_core.hierarchy.prepare_admin_session', return_value=dict(cookies={}, username='qa')) as auth, patch('mini_core.hierarchy.login', side_effect=login), patch('mini_core.hierarchy.DepositService', Deposit):
            result = build_chain(SimpleNamespace(front_base_url='http://local', admin_base_url='http://admin'), Registration(), depth, stopped, lambda row: rows.append(dict(row)), lambda _: None, checkpoint=checkpoint, amount=amount)
            auth.assert_called_once()
        self.last_deposits = deposits
        return calls, rows, result, writes, checkpoints, peak

    def test_twenty_descendants_register_concurrently_then_bind_twenty_links(self):
        calls, rows, result, writes, checkpoints, peak = self.run_chain(20, concurrent=True)
        self.assertEqual(result, (21, 0))
        self.assertEqual(peak, 10)
        self.assertEqual(len(calls), 21)
        self.assertTrue(all(code is None for _, code in calls))
        self.assertEqual(len(writes), 20)
        self.assertEqual([row['depth'] for row in rows], list(range(21)))
        self.assertEqual([row['parent_id'] for row in rows[1:]], [row['member_id'] for row in rows[:-1]])
        self.assertEqual(len(checkpoints), 21)
        self.assertTrue(all(row['status'] == '待綁定' for row in checkpoints))
        self.assertTrue(all('elapsed_seconds' in row for row in rows))

    def test_one_descendant_creates_two_accounts_preserving_agent_info(self):
        calls, rows, result, writes, _, _ = self.run_chain(1)
        self.assertEqual((len(calls), result), (2, (2, 0)))
        self.assertEqual(writes[0], dict(id=int(rows[1]['member_id']), inviterId=rows[0]['member_id'], roleId=1, promotionCode=rows[1]['promotion_code'], resource='USER'))

    def test_binding_error_preserves_every_registered_account_and_stops_writes(self):
        calls, rows, result, writes, checkpoints, _ = self.run_chain(5, fail_link=True)
        self.assertEqual(len(calls), 6)
        self.assertEqual(len(rows), 6)
        self.assertEqual(len(checkpoints), 6)
        self.assertEqual(result, (1, 5))
        self.assertEqual(len(writes), 1)
        self.assertTrue(all(row['status'] == '待確認' for row in rows[1:]))

    def test_registration_failure_does_not_change_any_relationship(self):
        calls, rows, result, writes, _, _ = self.run_chain(20, fail_registration=True)
        self.assertGreater(len(calls), 0)
        self.assertEqual(writes, [])
        self.assertEqual(result, (0, len(rows)))

    def test_stop_after_registration_checkpoints_preserves_all_inflight_accounts(self):
        calls, rows, result, writes, checkpoints, _ = self.run_chain(20, stop_after=3, concurrent=True)
        self.assertEqual(len(rows), len(calls))
        self.assertEqual(len(checkpoints), len(calls))
        self.assertEqual(writes, [])
        self.assertEqual(result, (0, len(rows)))

    def test_depth_limits(self):
        self.assertEqual(levels_value('1'), 1)
        self.assertEqual(levels_value('20'), 20)
        for value in ('0', '21', '-1', '1.5', 'abc', None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                levels_value(value)

    def test_admin_client_rejects_ids_outside_this_batch(self):
        with self.assertRaisesRegex(ValueError, '本次新建帳號'):
            HierarchyAdminClient(None, ['1', '2']).member('999')

    def test_blank_amount_never_recharges(self):
        self.run_chain(3, amount='  ')
        self.assertEqual(self.last_deposits, [])

    def test_amount_recharges_every_account_including_root_after_binding(self):
        calls, rows, result, writes, checkpoints, peak = self.run_chain(20, amount='123.45')
        self.assertEqual(result, (21, 0))
        self.assertEqual(len(self.last_deposits), 21)
        self.assertEqual({account for account, amount in self.last_deposits}, {row['account'] for row in rows})
        self.assertTrue(all(amount == '123.45' for account, amount in self.last_deposits))
        self.assertTrue(all(row['deposit_status'] == '成功' for row in rows))
        self.assertEqual(len(rows), 21)

    def test_binding_failure_prevents_all_recharges(self):
        calls, rows, result, writes, checkpoints, peak = self.run_chain(3, amount='100', fail_link=True)
        self.assertEqual(result, (0, 4))
        self.assertEqual(self.last_deposits, [])
