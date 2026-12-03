"""Login, submit one test deposit, audit, and verify settlement."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import time
import re

from .admin_client import AdminClient
from .deposit_admin import DepositAdminClient
from .http import ApiSession, checked
from .registration import tenant_sections
from .settings import load_admin_settings

DEFAULT_AMOUNT = Decimal('100')
MAX_AMOUNT = Decimal('999999')
CURRENCY = 'USDT_TRC20'
TXID = '1'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_amount(value=''):
    text = str(value).strip() if value is not None else ''
    if not text:
        return DEFAULT_AMOUNT
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]{1,8})?', text):
        raise ValueError('請輸入大於 0 的充值金額，最多 8 位小數；留空預設 100。')
    amount = Decimal(text)
    if amount <= 0:
        raise ValueError('充值金額必須大於 0；留空預設 100。')
    if amount > MAX_AMOUNT:
        raise ValueError('充值金額上限為 999999 USDT。')
    return amount


def same_amount(actual, expected, places=8):
    unit = Decimal(1).scaleb(-places)
    return Decimal(str(actual)).quantize(unit, rounding=ROUND_HALF_UP) == Decimal(str(expected)).quantize(unit, rounding=ROUND_HALF_UP)


def paged(front, path):
    rows, page_no = [], 1
    while True:
        data = checked(front.get(path, params={'pageNo': page_no, 'pageSize': 100}), '查詢前台紀錄')['data']
        require(isinstance(data, dict) and isinstance(data.get('content'), list), '前台分頁紀錄格式錯誤')
        rows.extend(data['content'])
        if page_no >= int(data.get('totalPages', 1)):
            return rows
        page_no += 1


def settlement_totals(transactions, existing_ids, order_id, before, credited):
    """Validate this deposit and new first-deposit rebates as a continuous ledger."""
    own = [row for row in transactions if str(row.get('depositOrderId')) == str(order_id)]
    require(len(own) == 1, '本筆充值必須對應唯一的資金流水')
    selected = [row for row in transactions if str(row['id']) not in existing_ids
                and (row is own[0] or row.get('type') == 'FIRST_DEPOSIT_REBATE')]
    require(own[0] in selected, '充值流水已存在於提交前紀錄')
    selected.sort(key=lambda row: int(row['id']))
    cursor, bonus = before, Decimal(0)
    for row in selected:
        require(row.get('symbol') == 'USDT', '入帳流水幣別不符')
        require(same_amount(row['beforeBalance'], cursor), '入帳流水前後餘額不連續')
        amount = Decimal(str(row['amount']))
        require(same_amount(row.get('fee', 0), 0), '充值或首充返利流水手續費不符')
        if row is own[0]:
            require(row['type'] == 'RECHARGE_ONLINE' and same_amount(amount, credited), '充值流水類型或金額不符')
        else:
            require(amount > 0 and same_amount(row.get('coinPaid', amount), amount), '首充返利流水金額不符')
            bonus += amount
        require(same_amount(row['balance'], cursor + amount), '入帳流水金額與餘額變化不符')
        cursor = Decimal(str(row['balance']))
    return own[0], bonus, cursor


def login(front, account, password, mode, country_code):
    sections = tenant_sections(front)
    payload = {'password': password}
    if mode == 'phone':
        countries = checked(front.get('/uc/country-list'), '查詢登入國碼')['data']
        enabled = sections['register'].get('enNames', [])
        matches = [row for row in countries if str(row['areaCode']).lstrip('+') == country_code and row['enName'] in enabled]
        require(len(matches) == 1, '登入國碼無法唯一對應國家，請確認國碼及帳號類型')
        payload.update(phoneNumber=account, countryEnName=matches[0]['enName'])
    else:
        payload['email'] = account
    checked(front.post('/uc/login/' + mode, json=payload), '登入驗證')
    profile = checked(front.get('/uc/info'), '驗證登入會員')['data']
    require(isinstance(profile, dict) and profile.get('id') is not None, '登入後未取得會員 ID')
    require(profile.get('roleId') != 2, '試玩帳號不可執行充值驗證')
    actual = profile.get('email') if mode == 'email' else (profile.get('phoneNumber') or profile.get('phone'))
    require(str(actual).casefold() == account.casefold(), '登入後會員帳號與輸入帳號不符')
    return profile


def prepare_admin_session(config, cookies=None):
    """Authenticate once per batch, then give each task independent cookie copies."""
    settings = load_admin_settings()
    if cookies is not None:
        return {'username': settings.username, 'cookies': cookies.copy()}
    with ApiSession(config.admin_base_url, 'zh_CN') as api:
        admin = AdminClient(api, config.admin_base_url)
        admin.login(settings.username, settings.password, settings.google_code, captcha=settings.captcha)
        return {'username': settings.username, 'cookies': api.cookies.copy()}


class DepositService:
    def __init__(self, config, notify=lambda message: None, amount='', admin_session=None):
        self.config, self.notify = config, notify
        self.amount = parse_amount(amount)
        self.admin_session = admin_session
        self.details = {}

    def run(self, account, password, mode, country_code, stopped):
        self.details = {'amount': str(self.amount), 'currency': CURRENCY, 'txid': TXID}
        require(not stopped.is_set(), '已停止，未送出充值')
        with ApiSession(self.config.front_base_url) as front, ApiSession(self.config.admin_base_url, 'zh_CN') as api:
            self.notify('驗證帳號登入…')
            profile = login(front, account, password, mode, country_code)
            member_id = profile['id']
            self.details['member_id'] = str(member_id)
            self.notify(f'登入驗證成功 · 會員 ID : {member_id}')
            admin = AdminClient(api, self.config.admin_base_url)
            admin.member_role_id = int(profile.get('roleId') or 1)
            if self.admin_session is None:
                settings = load_admin_settings()
                admin.login(settings.username, settings.password, settings.google_code, captcha=settings.captcha)
            else:
                api.cookies.update(self.admin_session['cookies'].copy())
                admin.username = self.admin_session['username']
            channels = checked(front.get('/uc/staticIntro/page-query', params={'type': 'PAY_RECHARGE_CHANNEL'}), '查詢人工入款渠道')['data']['content']
            enabled = [row for row in channels if row.get('isRecharge') and any(d.get('title') == 'QUICK_DEPOSIT' for d in row.get('staticIntroDetails', []))]
            require(len(enabled) == 1, '需要一個已啟用的 QUICK_DEPOSIT 人工入款渠道')
            currencies = checked(front.get('/uc/payment/address-manage/getPaymentCurrencyAddressList', params={'addressType': 'DEPOSIT'}), '查詢充值地址')['data']
            if isinstance(currencies, dict):
                currencies = list(currencies.values())
            matches = [row for row in currencies if row.get('cryptoCurrency') == CURRENCY and row.get('address')]
            require(len(matches) == 1, '找不到唯一的 USDT (TRC20) 充值地址')
            address = matches[0]['address']
            self.details['address'] = address
            before = checked(front.get('/uc/memberWalletInfo'), '查詢充值前錢包')['data']
            require(str(before['memberId']) == str(member_id), '錢包會員不符')
            balance = Decimal(str(before['availableBalance']))
            ledger_balance = Decimal(str(before['walletInfo']['walletBalance']))
            self.details.update(balance_before=str(balance), wallet_balance_before=str(ledger_balance))
            start = datetime.now(timezone.utc) - timedelta(seconds=15)
            transaction_baseline = {str(row['id']) for row in paged(front, '/uc/transaction/page-query')}
            baseline = admin.query_orders(member_id, account, start, datetime.now(timezone.utc) + timedelta(seconds=15), address=address)
            existing_ids = {str(row['id']) for row in baseline}
            front_baseline = {str(row['id']) for row in paged(front, '/uc/deposit/page-query')}
            require(not stopped.is_set(), '已停止，未送出充值')
            self.notify(f'提交人工入款 · {self.amount} USDT (TRC20) · TxId : 1')
            # Send only once. Any network ambiguity is surfaced without resubmission.
            self.details['submission'] = '已送出，結果待確認'
            api_amount = int(self.amount) if self.amount == self.amount.to_integral_value() else float(self.amount)
            checked(front.post('/uc/udun-wallet/quick-deposit', json={'amount': api_amount, 'receiptPhoto': '', 'address': address, 'txId': TXID, 'currencyName': CURRENCY}), '提交充值')
            criteria = dict(member_id=member_id, account=account, amount=str(self.amount), txid=TXID, address=address, start=start, end=datetime.now(timezone.utc) + timedelta(seconds=15), existing_ids=existing_ids)
            order = admin.wait_for_new_order(**criteria)
            self.details.update(order_id=str(order['id']), order_status=order['status'], submission='已確認新建充值單')
            require(order['currencyName'] == CURRENCY and order['type'] == 'RECHARGE_MEMBER_QUICK', '新建訂單的幣別或類型不符')
            # The same new ID must also belong to this authenticated front session.
            deadline = time.monotonic() + 15
            while True:
                front_orders = [r for r in paged(front, '/uc/deposit/page-query') if str(r['id']) == str(order['id']) and str(r['id']) not in front_baseline]
                if front_orders:
                    break
                require(time.monotonic() < deadline, '前台未找到本次新建充值單，停止審核')
                time.sleep(0.5)
            require(len(front_orders) == 1 and Decimal(str(front_orders[0]['currencyAmount'])) == self.amount and front_orders[0]['currencyName'] == CURRENCY, '前台充值單金額或幣別不符，停止審核')
            pending = checked(front.get('/uc/memberWalletInfo'), '核對審核前餘額')['data']
            require(same_amount(pending['availableBalance'], balance, places=6)
                    and same_amount(pending['walletInfo']['walletBalance'], ledger_balance),
                    '審核前餘額已改變，停止審核')
            self.notify(f'新建充值單 ID : {order["id"]} · 執行充值審核')
            reviewed = DepositAdminClient(admin).approve(order, criteria)
            self.details.update(order_status=reviewed['status'])
            credited = Decimal(str(reviewed['realAmount']))
            require(same_amount(credited, self.amount * Decimal(str(reviewed['rate']))) and credited > 0, '充值實際入帳金額不符')
            expected = balance + credited
            expected_ledger = ledger_balance + credited
            self.details.update(credited_amount=str(credited), balance_expected=str(expected),
                                wallet_balance_expected=str(expected_ledger))
            deadline = time.monotonic() + 15
            while True:
                wallet = checked(front.get('/uc/memberWalletInfo'), '核對充值後餘額')['data']
                require(str(wallet['memberId']) == str(member_id), '充值後錢包會員不符')
                actual = Decimal(str(wallet['availableBalance']))
                actual_ledger = Decimal(str(wallet['walletInfo']['walletBalance']))
                self.details.update(balance_after=str(actual), wallet_balance_after=str(actual_ledger))
                transactions = paged(front, '/uc/transaction/page-query')
                try:
                    txn, bonus, expected_ledger = settlement_totals(
                        transactions, transaction_baseline, order['id'], ledger_balance, credited)
                    expected = balance + credited + bonus
                    self.details.update(bonus_amount=str(bonus), balance_expected=str(expected),
                                        wallet_balance_expected=str(expected_ledger))
                    ledger_error = ''
                except ValueError as exc:
                    ledger_error = str(exc)
                if not ledger_error and same_amount(actual, expected, places=6) and same_amount(actual_ledger, expected_ledger):
                    break
                require(time.monotonic() < deadline,
                        f'充值後餘額未符合預期：前台預期 {expected}／實際 {actual}；'
                        f'錢包預期 {expected_ledger}／實際 {actual_ledger}' + (f'；{ledger_error}' if ledger_error else ''))
                time.sleep(0.5)
            self.details.update(balance_after=str(actual), credited_amount=str(credited))
            records = [r for r in paged(front, '/uc/deposit/page-query') if str(r['id']) == str(order['id'])]
            require(len(records) == 1 and records[0]['status'] == 'SUCCESS', '前台充值紀錄未顯示本筆成功')
            require(same_amount(records[0]['realAmount'], credited), '前台充值紀錄入帳金額不符')
            require(txn['txId'] == TXID and txn['address'] == address, '充值流水地址或 TxId 不符')
            self.details['transaction_id'] = str(txn['id'])
            self.notify(f'充值成功 · 訂單 {order["id"]} · 餘額 {balance} → {actual}')
            return f'充值成功 · 訂單 {order["id"]} · 餘額 {balance} → {actual}'
