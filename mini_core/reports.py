"""Consistent Chinese CSV headings for all exported reports."""
import csv

HEADINGS = {
    'project': '專案', 'internal_id': '系統編號', 'backend_account': '後台帳號',
    'index': '序號', 'environment': '環境', 'task': '執行功能', 'mode': '帳號類型',
    'country_code': '國碼', 'member_id': '會員編號', 'account': '帳號',
    'password': '密碼', 'status': '狀態', 'message': '說明', 'depth': '下級層數',
    'parent_id': '上級會員編號', 'parent_account': '上級帳號',
    'promotion_code': '邀請碼', 'role_id': '角色編號', 'deposit_status': '充值狀態',
    'amount': '充值金額', 'currency': '幣別', 'address': '充值地址',
    'txid': '交易識別碼', 'submission': '提交狀態', 'order_id': '充值單編號',
    'order_status': '訂單狀態', 'balance_before': '充值前餘額',
    'balance_after': '充值後餘額', 'balance_expected': '預期餘額',
    'wallet_balance_before': '充值前錢包餘額', 'wallet_balance_after': '充值後錢包餘額',
    'wallet_balance_expected': '預期錢包餘額', 'credited_amount': '入帳金額',
    'bonus_amount': '返利金額', 'transaction_id': '流水編號',
    'token': '登入權杖', 'signals': '托管訊號', 'custody_order_id': '托管單編號',
    'custody_review_action': '托管審核操作', 'custody_review_status': '托管審核狀態',
    'custody_status': '托管訂單狀態',
    'operation_id': '操盤編號', 'operation_round': '操盤期號', 'operation_start_time': '操盤時間',
    'operation_points': '操盤積分', 'operation_position_percentage': '跟買倉位比例',
    'sell_order_trend': '賣出交易類型', 'sell_profit_rate': '賣出盈利率', 'sell_status': '賣出狀態',
    'operation_status': '操盤狀態', 'operation_follow_count': '操盤總跟買筆數', 'follow_status': '跟買狀態',
}
TIMING_FIELDS = {'elapsed_seconds', 'registration_seconds', 'binding_seconds', 'deposit_seconds'}


class ReportWriter(csv.DictWriter):
    def __init__(self, output, fields):
        fields = [field for field in fields if field not in TIMING_FIELDS]
        # Fail on an untranslated new field rather than export an English heading.
        self.headings = {field: HEADINGS[field] for field in fields}
        super().__init__(output, fieldnames=fields, extrasaction='ignore')

    def writeheader(self):
        return self.writerow(self.headings)
