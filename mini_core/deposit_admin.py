"""Approve only the uniquely matched deposit created by this operation."""
import time

from . import api_endpoints as API


class DepositAdminClient:
    def __init__(self, admin):
        self.admin = admin

    def approve(self, order, criteria, timeout=30):
        current = self.admin.wait_for_new_order(**criteria)
        assert current['id'] == order['id'], '審核前訂單 ID 已變更'
        assert current['status'] == 'PROCESSING', '本次充值單必須為待處理，不重複審核'
        assert current['type'] == 'RECHARGE_MEMBER_QUICK', '只審核本次前台快捷充值'
        response = self.admin.api.post(
            API.DEPOSIT_REVIEW, json={'id': current['id'], 'status': 'SUCCESS'},
            headers=self.admin._headers(), timeout=15,
        )
        self.admin._success(response, f'充值審核通過 ID : {current["id"]}')
        deadline = time.monotonic() + timeout
        while True:
            reviewed = self.admin.wait_for_new_order(**criteria)
            assert reviewed['id'] == order['id'], '審核後訂單 ID 不符'
            for key in ('memberId', 'emailOrPhone', 'currencyName', 'currencyAmount',
                        'rate', 'txId', 'address', 'type', 'updateCurrencyAmount', 'updateRate'):
                assert reviewed.get(key) == current.get(key), f'僅審核狀態不應變更 {key}'
            if reviewed['status'] == 'SUCCESS':
                return reviewed
            assert reviewed['status'] == 'PROCESSING', f'充值審核後狀態異常：{reviewed["status"]}'
            if time.monotonic() >= deadline:
                raise TimeoutError(f'充值單 ID : {order["id"]} 審核後未於 {timeout} 秒內成功；不重送審核，請確認後台入帳處理')
            time.sleep(0.5)
