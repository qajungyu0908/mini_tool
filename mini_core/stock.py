"""Stock SIT admin login and test-account creation, independent of exchange APIs."""
import base64
from io import BytesIO
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from dotenv import dotenv_values

from .app_paths import DATA_ROOT
from .http import ApiSession, checked

CAPTCHA = '/admin/system/employee/login/captcha'
LOGIN = '/admin/system/employee/login'
VERIFY = '/admin/system/employee/verify'
CREATE = '/admin/api/v1/member/test'
MEMBERS = '/admin/api/v1/member/page'
OCR_MAX_ATTEMPTS = 10


class StockStopped(Exception):
    pass


@dataclass(frozen=True)
class StockSettings:
    base_url: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    google_code: str = field(default='', repr=False)
    register_password: str = field(default='qa0000', repr=False)
    email_domain: str = 'qa.qa'


def load_settings(root=DATA_ROOT, env='sit'):
    if env != 'sit':
        raise ValueError('股票專案目前僅提供 SIT 環境。')
    path = Path(root) / '.env.stock.sit'
    if not path.is_file():
        raise ValueError('請依 .env.stock.example 建立 .env.stock.sit 設定。')
    values = dotenv_values(path, interpolate=False)
    base = (values.get('STOCK_ADMIN_BASE_URL') or 'https://stockadmin.ye81s.com').rstrip('/')
    parts = urlsplit(base)
    if parts.scheme not in ('http', 'https') or not parts.netloc or parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError('股票後台網址必須是主機網址，不含 /auth/login 或帳密。')
    username, password = values.get('STOCK_ADMIN_USERNAME'), values.get('STOCK_ADMIN_PASSWORD')
    if not username or not password:
        raise ValueError('請設定 STOCK_ADMIN_USERNAME 與 STOCK_ADMIN_PASSWORD。')
    register_password = values.get('STOCK_REGISTER_PASSWORD') or 'qa0000'
    email_domain = (values.get('STOCK_REGISTER_EMAIL_DOMAIN') or 'qa.qa').strip().lower()
    if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+', email_domain):
        raise ValueError('STOCK_REGISTER_EMAIL_DOMAIN 必須是有效網域，例如 qa.qa。')
    # Keep the common error redactor aware of this project's credentials.
    os.environ.update(STOCK_ADMIN_PASSWORD=password, STOCK_REGISTER_PASSWORD=register_password)
    return StockSettings(base, username, password, values.get('STOCK_ADMIN_GOOGLE_CODE') or '', register_password, email_domain)


def decode_image(value):
    if not isinstance(value, str):
        raise ValueError('股票驗證碼未回傳圖片。')
    try:
        image = base64.b64decode(value.split(',')[-1], validate=True)
    except (ValueError, TypeError):
        raise ValueError('股票驗證碼圖片格式不正確。') from None
    if not image or len(image) > 2 * 1024 * 1024:
        raise ValueError('股票驗證碼圖片大小不正確。')
    return image


class DigitOCR:
    def __init__(self):
        # Imported only by the stock worker. No model loading in the GUI.
        import ddddocr
        self.model = ddddocr.DdddOcr(beta=True, show_ad=False, use_gpu=False)
        self.model.set_ranges(0)

    def __call__(self, image):
        from PIL import Image, ImageOps
        # Leave room around edge digits so the recognizer does not drop them.
        with Image.open(BytesIO(image)) as source:
            padded = ImageOps.expand(source.convert('RGB'), border=(8, 2, 8, 2), fill='white')
            buffer = BytesIO()
            padded.save(buffer, format='PNG')
        # In ddddocr 1.5.6, character ranges apply to probability output only.
        result = self.model.classification(buffer.getvalue(), probability=True)
        output, previous = [], None
        for row in result['probability']:
            value = result['charsets'][max(range(len(row)), key=row.__getitem__)]
            if value and value != previous:
                output.append(value)
            previous = value
        return ''.join(output)


def _challenge(api):
    data = checked(api.get(CAPTCHA), '取得股票登入驗證碼').get('data') or {}
    if not isinstance(data, dict) or not isinstance(data.get('captchaId'), str) or not data['captchaId']:
        raise ValueError('股票驗證碼回應缺少 captchaId。')
    return data['captchaId'], decode_image(data.get('image'))


def _captcha_rejected(response):
    try:
        data = response.json()
        return not (response.status_code == 200 and data.get('code') == 200) and (data.get('errorDetail') or {}).get('errorCode') == 10004
    except (ValueError, AttributeError):
        return False


def login(settings, stopped, notify=lambda _: None, manual=None, ocr_factory=DigitOCR, session_factory=ApiSession):
    def submit(api, challenge_id, digits):
        if stopped.is_set():
            raise StockStopped('已停止後台登入。')
        fields = dict(username=settings.username, password=settings.password, googleCode=settings.google_code,
                      captcha=digits, captchaId=challenge_id, remember='true')
        return api.post(LOGIN, files={key: (None, value) for key, value in fields.items()})

    def authenticated(api, response):
        try:
            result = response.json()
        except ValueError:
            result = {}
        if isinstance(result, dict):
            if result.get('code') in (90074, 90080):
                raise ValueError('股票後台要求額外的動態驗證或登入審核，請先在後台完成。')
            data = result.get('data') or {}
            if result.get('code') == 200 and isinstance(data, dict) and data.get('googleState') == 0:
                raise ValueError('股票後台要求先綁定谷歌驗證，請先在後台完成。')
        checked(response, '股票後台登入')
        # Login can require OTP enrollment/approval; verify actual authorization.
        checked(api.post(VERIFY), '確認股票後台登入狀態')
        notify('股票後台登入成功')
        return api.cookies.copy()

    with session_factory(settings.base_url, 'zh_CN') as api:
        model = None
        try:
            model = ocr_factory()
        except Exception:
            notify('OCR 無法載入，改用人工輸入驗證碼。')
        if model is not None:
            for attempt in range(1, OCR_MAX_ATTEMPTS + 1):
                if stopped.is_set():
                    raise StockStopped('已停止後台登入。')
                challenge_id, image = _challenge(api)
                try:
                    digits = model(image)
                except Exception:
                    notify('OCR 辨識失敗，改用人工輸入。')
                    break
                if not isinstance(digits, str) or not re.fullmatch(r'[0-9]{4}', digits):
                    notify(f'OCR 格式不符，重新取圖（{attempt}/{OCR_MAX_ATTEMPTS}）')
                    continue
                response = submit(api, challenge_id, digits)
                if _captcha_rejected(response):
                    notify(f'圖形驗證碼錯誤，重新取圖（{attempt}/{OCR_MAX_ATTEMPTS}）')
                    continue
                return authenticated(api, response)
        if stopped.is_set():
            raise StockStopped('已停止後台登入。')
        if manual is None:
            raise ValueError('OCR 未能完成登入，請由工具畫面人工輸入驗證碼。')
        challenge_id, image = _challenge(api)
        digits = manual(image)
        if stopped.is_set() or digits is None:
            raise StockStopped('已取消股票登入驗證碼輸入。')
        if not re.fullmatch(r'[0-9]{4}', digits):
            raise ValueError('驗證碼必須為 4 位數字。')
        response = submit(api, challenge_id, digits)
        if _captcha_rejected(response):
            raise ValueError('圖形驗證碼錯誤或已過期，請重新執行。')
        return authenticated(api, response)


class StockRegistration:
    def __init__(self, settings, cookies, stopped, mode='phone'):
        if mode not in ('email', 'phone'):
            raise ValueError('股票帳號類型必須為郵箱或手機。')
        self.settings, self.cookies, self.stopped = settings, cookies, stopped
        self.mode = mode

    def create(self, account):
        if self.stopped.is_set():
            raise StockStopped('已停止，尚未建立帳號。')
        with ApiSession(self.settings.base_url, 'zh_CN') as api:
            api.cookies.update(self.cookies.copy())
            payload = dict(memberType=1, registerType=2 if self.mode == 'email' else 1, username=account,
                           password=self.settings.register_password,
                           confirmPassword=self.settings.register_password, invitationCode='')
            if self.mode == 'phone':
                payload['gecCode'] = 'CA'
            data = checked(api.post(CREATE, json=payload), '股票後台建立帳號').get('data')
            if isinstance(data, dict) and data.get('id') and data.get('serial') and data.get('username'):
                return data
            # Query the account just created; never repeat the create POST.
            return self.find_member(account, api=api)

    def find_member(self, account, *, api=None, attempts=3):
        if api is None:
            with ApiSession(self.settings.base_url, 'zh_CN') as api:
                api.cookies.update(self.cookies.copy())
                return self.find_member(account, api=api, attempts=attempts)
        for attempt in range(attempts):
            result = checked(api.get(MEMBERS, params={'usernames': account, 'pageNo': 1, 'pageSize': 20}), '查詢股票新建會員').get('data') or {}
            rows = result.get('content', []) if isinstance(result, dict) else []
            # Phone accounts are canonicalized as "1-<mobile>" by this API.
            matches = [row for row in rows if str(row.get('username')) == account or
                       (self.mode == 'phone' and str(row.get('mobile')) == account and str(row.get('areaCode', '')).lstrip('+') == '1') or
                       (self.mode == 'email' and str(row.get('mail', '')).lower() == account.lower())]
            if len(matches) == 1 and matches[0].get('id') and matches[0].get('serial'):
                return matches[0]
            if attempt + 1 < attempts:
                time.sleep(0.4)
        raise ValueError('帳號已建立，但會員編號尚未確認；請查詢後台，不要重複建帳。')
