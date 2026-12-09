"""Direct front-end registration API implementation."""
import os
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .admin_client import AdminClient
from .http import ApiSession, checked
from .rate_limit import verification_send_lock
from .settings import load_admin_settings


def tenant_sections(api):
    result = checked(api.get('/uc/tenant-config'), '讀取前台設定')
    sections = {row['itemKey']: row['content'] for row in result['data']}
    if 'register' not in sections or 'verifyCode' not in sections:
        raise ValueError('前台缺少註冊或驗證碼設定')
    return sections


class RegistrationService:
    def __init__(self, config, mode, runtime):
        if mode not in ('email', 'phone'):
            raise ValueError('註冊模式必須為 email 或 phone')
        self.config, self.mode, self.runtime = config, mode, Path(runtime)
        self.password = os.environ.get('REGISTER_PASSWORD', '').strip()
        if not self.password:
            raise ValueError(f'請於 {config.env_file.name} 設定 REGISTER_PASSWORD')
        self.domain = os.environ.get('REGISTER_EMAIL_DOMAIN') or 'qa.qa'
        self.invitation = os.environ.get('REGISTER_INVITATION_CODE', '').strip()
        self.trade_password = os.environ.get('REGISTER_TRADE_PASSWORD', '').strip()
        self.country_code = (os.environ.get('REGISTER_COUNTRY_CODE') or '1242').strip().lstrip('+')
        if not self.country_code.isascii() or not self.country_code.isdigit():
            raise ValueError('REGISTER_COUNTRY_CODE 必須為數字')
        self.country = None
        self.admin_cookies = None
        self.account_lock = threading.Lock()
        self.accounts = set()
        with ApiSession(config.front_base_url) as front:
            sections = tenant_sections(front)
            registration = sections['register']
            if not registration.get(mode + 'Register'):
                raise ValueError('目前環境未開放此帳號類型註冊')
            if registration.get('needPromotionCode') and not self.invitation:
                raise ValueError('此環境要求邀請碼，請設定 REGISTER_INVITATION_CODE')
            self.verification = 'register' in sections['verifyCode']['usedList']
            if mode == 'phone':
                countries = checked(front.get('/uc/country-list'), '讀取國碼')['data']
                matches = [row for row in countries if str(row['areaCode']).lstrip('+') == self.country_code
                           and row['enName'] in registration['enNames']]
                if len(matches) != 1:
                    raise ValueError('國碼無法唯一對應此環境開放的國家')
                self.country = matches[0]
        # Admin is only needed when the environment currently requires a code.
        if self.verification:
            settings = load_admin_settings()
            with ApiSession(settings.base_url, 'zh_CN') as api:
                admin = AdminClient(api, settings.base_url)
                admin.login(settings.username, settings.password, settings.google_code, captcha=settings.captcha)
                if 'register' not in admin.verification_config()['usedList']:
                    raise ValueError('前後台註冊驗證碼開關不一致')
                self.admin_cookies = api.cookies.copy()

    def new_account(self):
        with self.account_lock:
            while True:
                account = (f'qa{uuid.uuid4().hex[:8]}@{self.domain}' if self.mode == 'email'
                           else str(secrets.randbelow(8_000_000_000) + 2_000_000_000))
                if account not in self.accounts:
                    self.accounts.add(account)
                    return account

    def register(self, account, invitation_code=None, include_profile=False):
        # Each task owns its sessions and cookies; only authenticated admin cookies
        # are copied, never a mutable Session shared across executor threads.
        with ApiSession(self.config.front_base_url) as front:
            sections = tenant_sections(front)  # Also obtains a fresh XSRF cookie.
            enabled = 'register' in sections['verifyCode']['usedList']
            if enabled != self.verification:
                raise ValueError('執行期間驗證碼設定已變更，請重新啟動批次')
            code = ''
            if enabled:
                with ApiSession(self.config.admin_base_url, 'zh_CN') as api:
                    api.cookies.update(self.admin_cookies)
                    admin = AdminClient(api, self.config.admin_base_url)
                    baseline = {str(row['id']) for row in admin.registration_codes(account)}
                    with verification_send_lock(self.runtime):
                        started_at = datetime.now(timezone.utc) - timedelta(seconds=15)
                        payload = {'scene': 'REGISTER'}
                        if self.mode == 'email':
                            payload['email'] = account
                        else:
                            payload.update(phoneNumber=account, countryEnName=self.country['enName'], areaCode=self.country['areaCode'])
                        checked(front.post('/uc/verify-code/' + self.mode, json=payload), '發送註冊驗證碼')
                    code, _ = admin.wait_for_registration_code(account, self.mode, self.country_code, started_at, baseline)
            # Same JSON fields as the deployed front-end register form.
            payload = {'password': self.password, 'verifyCode': code,
                       'promotion': self.invitation if invitation_code is None else invitation_code,
                       'tradePassword': self.trade_password}
            if self.mode == 'email':
                payload['email'] = account
            else:
                payload.update(phoneNumber=account, countryEnName=self.country['enName'])
            checked(front.post('/uc/register/' + self.mode, json=payload), '註冊帳號')
            if include_profile:
                profile = checked(front.get('/uc/info'), '取得註冊會員 ID')['data']
                if not isinstance(profile, dict) or profile.get('id') is None:
                    raise ValueError('帳號已註冊，但未取得會員 ID')
                return profile
