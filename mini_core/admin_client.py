"""Registration-only admin API client, adapted from JYS_e2e."""
import re
import time
from datetime import datetime, timezone
from decimal import Decimal
from . import api_endpoints as API
from .http import read_get, checked

def parse_utc(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (
        parsed.replace(tzinfo=timezone.utc)
        if parsed.tzinfo is None
        else parsed.astimezone(timezone.utc)
    )


def utc_string(value):
    if value.tzinfo is None:
        raise ValueError("查詢時間必須包含時區。")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

class AdminClient:
    def __init__(self, api, base_url):
        self.api = api
        self.base_url = base_url.rstrip("/")
        self.member_role_id = 1
        self.masked_fields = set()

    def _headers(self):
        return {
            "accept": "application/json",
            "lang": "zh_CN",
            "origin": self.base_url,
            "referer": self.base_url + "/auth/login",
        }

    @staticmethod
    def _success(response, operation):
        return checked(response, operation)

    def login(self, username, password, google_code="", *, captcha="1111"):
        if not re.fullmatch(r"[0-9]{4}", captcha):
            raise ValueError("後台登入captcha必須為4位數字字串。")
        # 從 API 初始化 CSRF；不使用從瀏覽器複製的舊 token。
        self.api.get(API.ADMIN_LOGIN, timeout=15)
        challenge = self.api.get(
            API.ADMIN_LOGIN_CAPTCHA, headers=self._headers(), timeout=15
        )
        data = self._success(challenge, "取得後台登入驗證碼")["data"]
        captcha_id = data.get("captchaId")
        assert isinstance(captcha_id, str) and captcha_id, "後台驗證碼回應缺少captchaId"
        response = self.api.post(
            API.ADMIN_LOGIN,
            headers=self._headers(),
            json={
                "username": username,
                "password": password,
                "googleCode": google_code,
                "captcha": captcha,
                "captchaId": captcha_id,
                "remember": True,
            },
            timeout=15,
        )
        self._success(response, "後台登入")
        self.username = username

    def _query_content(self, path, params, *, deadline=None):
        """讀取會員與上下級列表的所有分頁。"""
        params = {**params, "pageNo": 1, "pageSize": 100}
        records = []
        while True:
            response = read_get(self.api, path, params=params, headers=self._headers(), deadline=deadline)
            result = self._success(response, "後台列表查詢")
            data = result.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("content"), list):
                raise AssertionError("後台列表回應缺少 data.content。")
            records.extend(data["content"])
            if params["pageNo"] >= data["totalPages"]:
                return records
            params["pageNo"] += 1

    def registration_codes(self, account, *, deadline=None):
        """註冊前沒有會員ID，僅查本次隨機帳號的REGISTER場景。"""
        assert re.fullmatch(r"qa(?:[0-9a-f]{6}|[0-9a-f]{8}|[0-9a-f]{16})@[^@\s]+|\d{7}(?:\d{3})?", account), (
            "註冊驗證碼僅查詢案例產生的隨機帳號"
        )
        return self._query_content(
            API.VERIFICATION_CODES, {"verifySend": account, "scene": "REGISTER"}, deadline=deadline
        )

    def wait_for_registration_code(
        self, account, mode, country_code, started_at, existing_ids, timeout=30
    ):
        deadline = time.monotonic() + timeout
        while True:
            matches = []
            for row in self.registration_codes(account, deadline=deadline):
                recipient = str(row.get("verifySend", ""))
                if mode == "email":
                    same_account = recipient.casefold() == account.casefold()
                    same_type = row.get("verifyType") == "EMAIL"
                else:
                    digits = re.sub(r"\D", "", recipient)
                    same_account = digits in (account, country_code.lstrip("+") + account)
                    same_type = row.get("verifyType") == "PHONE"
                if (
                    same_account
                    and same_type
                    and row.get("scene") == "REGISTER"
                    and str(row["id"]) not in existing_ids
                    and row.get("createTime")
                    and parse_utc(row["createTime"]) >= started_at
                ):
                    matches.append(row)
            assert len(matches) <= 1, "本次註冊驗證碼不唯一"
            if matches:
                code = str(matches[0].get("verifyCode", ""))
                assert re.fullmatch(r"\d{6}", code), "註冊驗證碼應為6位數字"
                return code, matches[0]["id"]
            assert time.monotonic() < deadline, "30秒內未找到本次帳號的註冊驗證碼"
            time.sleep(1)

    def verification_config(self):
        response = self.api.get(
            API.TENANT_CONFIG_ONE,
            params={"itemKey": "verifyCode"},
            headers=self._headers(),
            timeout=15,
        )
        return self._success(response, "讀取當前驗證碼配置")["data"]["content"]


    def _matches_sensitive_field(self, actual, expected, field, *, ignore_case=False):
        """僅在已用原始值篩選並核對會員ID後使用；遮罩不代表完成原文比對。"""
        if actual == "******":
            self.masked_fields.add(field)
            return True
        if not isinstance(actual, str) or not isinstance(expected, str):
            return False
        return actual.casefold() == expected.casefold() if ignore_case else actual == expected




    def query_orders(self, member_id, account, start, end, *, address=None):
        """依會員與 UTC 申請時間篩選，讀取所有分頁。"""
        params = {
            "roleId": self.member_role_id,
            "memberId": str(member_id),
            "emailOrPhone": account,
            "fromApplyTime": utc_string(start),
            "toApplyTime": utc_string(end),
            "pageNo": 1,
            "pageSize": 100,
        }
        records = []
        if address is not None:
            params["address"] = address
        while True:
            response = self.api.get(
                API.DEPOSIT_ORDERS, params=params, headers=self._headers(), timeout=15
            )
            result = self._success(response, "入款訂單查詢")
            data = result.get("data")
            page = data.get("page") if isinstance(data, dict) else None
            if not isinstance(page, dict) or not isinstance(page.get("content"), list):
                raise AssertionError("入款查詢回應缺少 data.page.content。")
            records.extend(page["content"])
            if params["pageNo"] >= page["totalPages"]:
                return records
            params["pageNo"] += 1


    def matches_order(self, row, *, member_id, account, amount, txid, address, start, end, existing_ids):
        if str(row.get("id")) in existing_ids:
            return False
        if str(row.get("memberId")) != str(member_id):
            return False
        if not self._matches_sensitive_field(row.get("emailOrPhone"), account, "充值帳號", ignore_case=True):
            return False
        if str(row.get("txId")) != txid or not self._matches_sensitive_field(row.get("address"), address, "充值地址"):
            return False
        if Decimal(str(row.get("currencyAmount"))) != Decimal(str(amount)):
            return False
        created = parse_utc(row["createTime"])
        # 與傳給後台的秒精度邊界保持一致。
        return parse_utc(utc_string(start)) <= created <= parse_utc(utc_string(end))


    def wait_for_new_order(self, *, timeout=30, **criteria):
        deadline = time.monotonic() + timeout
        while True:
            records = self.query_orders(
                criteria["member_id"], criteria["account"], criteria["start"], criteria["end"],
                address=criteria["address"],
            )
            matches = [row for row in records if self.matches_order(row, **criteria)]
            if len(matches) > 1:
                raise AssertionError("找到多筆新增且相符的入款訂單，無法唯一辨識本次提交。")
            if matches:
                return matches[0]
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"後台未找到本次新增訂單：會員ID : {criteria['member_id']}，"
                    f"UTC {utc_string(criteria['start'])} ～ {utc_string(criteria['end'])}，"
                    f"金額 {criteria['amount']}，交易ID : {criteria['txid']}。"
                )
            time.sleep(min(1, max(0, deadline - time.monotonic())))

