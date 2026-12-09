"""Self-contained custody API and durable account CSV token updates."""
import base64
import csv
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import io
import json
import math
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit

from filelock import FileLock, SoftFileLock

from .http import ApiSession, checked


@dataclass
class CustodyAccount:
    account: str
    password: str = field(default='', repr=False)
    mode: str = 'email'
    country_code: str = ''
    token: str = field(default='', repr=False)
    member_id: str = ''
    registered: bool = False


def token_expired(token):
    try:
        part = token.split('.')[1]
        payload = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
        expiry = payload.get('exp')
        return type(expiry) in (int, float) and math.isfinite(expiry) and expiry <= time.time() + 30
    except (ValueError, IndexError, TypeError, AttributeError):
        return False  # Opaque tokens are verified by the server, never trusted locally.


def safe_message(error, accounts):
    message = str(error).split('Call log:')[0].strip()
    secrets = {value for account in accounts for value in (account.password, account.token) if value}
    for value in sorted(secrets, key=len, reverse=True):
        message = message.replace(value, '••••••')
    return message[:500] or type(error).__name__


ALIASES = {
    'account': ('帳號', 'Email', 'email', 'Account', 'account', 'Phone', 'phone', 'phoneNumber'),
    'password': ('密碼', 'Password', 'password'),
    'token': ('登入權杖', 'Token', 'token'),
    'mode': ('帳號類型', 'Mode', 'mode'),
    'country_code': ('國碼', 'CountryCode', 'country_code', 'areaCode'),
    'environment': ('環境', 'Environment', 'environment'),
}


class AccountCsv:
    """Own the lock for the whole batch. Preserve other columns and original bytes in backup."""
    def __init__(self, path, environment):
        self.path = Path(path).expanduser().resolve(strict=True)
        if not self.path.is_file() or self.path.suffix.lower() != '.csv':
            raise ValueError('請選擇 CSV 檔案。')
        if self.path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError('CSV 檔案不可超過 20 MB。')
        # Exclusive creation locks unlink their own marker on release; deleting a
        # released flock file could otherwise split concurrent users across inodes.
        self.lock = SoftFileLock(str(self.path) + '.minitool.active.lock', timeout=0)
        self.legacy_lock = None
        self.backup = None
        self.lock.acquire()
        try:
            legacy = Path(str(self.path) + '.minitool.lock')
            if legacy.exists():
                self.legacy_lock = FileLock(legacy, timeout=0)
                self.legacy_lock.acquire()
            self.original = self.path.read_bytes()
            self.digest = hashlib.sha256(self.original).digest()
            self.encoding = 'utf-8-sig' if self.original.startswith(b'\xef\xbb\xbf') else 'utf-8'
            reader = csv.DictReader(io.StringIO(self.original.decode(self.encoding), newline=''), strict=True)
            self.fields = reader.fieldnames or []
            names = [name.strip() for name in self.fields]
            if not names or len(set(names)) != len(names) or any(not n for n in names):
                raise ValueError('CSV 表頭不可空白或重複。')
            self.columns = {}
            for key, aliases in ALIASES.items():
                matches = [name for name in self.fields if name.strip() in aliases]
                if len(matches) > 1:
                    raise ValueError(f'CSV 的 {key} 有重複欄位，請只保留一個。')
                self.columns[key] = matches[0] if matches else None
            if not self.columns['account']:
                raise ValueError('CSV 必須包含「帳號」或 Email 欄位。')
            self.rows = list(reader)
            if not 1 <= len(self.rows) <= 1000:
                raise ValueError('CSV 必須包含 1～1000 筆帳號。')
            self.accounts = []
            identities = set()
            for i, row in enumerate(self.rows, 2):
                if None in row or any(value is None for value in row.values()):
                    raise ValueError(f'CSV 第 {i} 行欄位數量不符。')
                def value(key):
                    return row.get(self.columns[key], '') or ''
                account = value('account').strip()
                mode = value('mode').strip().lower()
                mode = {'郵箱': 'email', '郵箱註冊': 'email', '手機': 'phone', '手機註冊': 'phone'}.get(mode, mode)
                mode = mode or ('email' if '@' in account else 'phone')
                code = value('country_code').strip().lstrip('+')
                if mode not in ('email', 'phone') or not account or ('@' not in account if mode == 'email' else not account.isascii() or not account.isdigit() or not code.isascii() or not code.isdigit()):
                    raise ValueError(f'CSV 第 {i} 行帳號類型、帳號或國碼不正確；手機需有國碼欄位。')
                if value('environment').strip().lower() not in ('', environment):
                    raise ValueError(f'CSV 第 {i} 行環境與所選環境不一致。')
                identity = (mode, code if mode == 'phone' else '', account.casefold())
                if identity in identities:
                    raise ValueError(f'CSV 第 {i} 行帳號重複，請先移除重複資料。')
                identities.add(identity)
                password, token = value('password'), value('token').strip()
                if not password and not token:
                    raise ValueError(f'CSV 第 {i} 行需要密碼或 Token。')
                if not password and token_expired(token):
                    raise ValueError(f'CSV 第 {i} 行 Token 已過期，請補上密碼才能更新。')
                self.accounts.append(CustodyAccount(account, password, mode, code if mode == 'phone' else '', token))
            if not self.columns['token']:
                self.columns['token'] = '登入權杖'
                self.fields.append('登入權杖')
        except Exception:
            self.close()
            raise

    def close(self):
        errors = []
        try:
            if self.backup is not None:
                try:
                    self.backup.unlink(missing_ok=True)
                except OSError as exc:
                    errors.append(exc)
            if self.legacy_lock is not None and self.legacy_lock.is_locked:
                try:
                    Path(self.legacy_lock.lock_file).unlink(missing_ok=True)
                except OSError as exc:
                    errors.append(exc)
                finally:
                    self.legacy_lock.release()
        finally:
            self.lock.release()
        if errors:
            raise OSError('CSV 已結束處理，但備份或鎖檔無法刪除，請確認資料夾權限。') from errors[0]

    def backup_original(self):
        # Exclusive creation; do not replace an existing backup, even on repeated runs.
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        backup = self.path.with_name(self.path.name + '.bak_' + stamp)
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.backup = backup
        with os.fdopen(fd, 'wb') as file:
            file.write(self.original)
            file.flush()
            os.fsync(file.fileno())
        # Test directory write access before any login can invalidate an old token.
        fd, name = tempfile.mkstemp(prefix='.minitool-write-check-', dir=self.path.parent)
        os.close(fd)
        os.unlink(name)
        return self.backup

    def save(self):
        if self.backup is None:
            raise ValueError('尚未備份 CSV，拒絕更新。')
        if hashlib.sha256(self.path.read_bytes()).digest() != self.digest:
            raise ValueError('CSV 已被其他程式修改，已停止覆寫；請先關閉編輯中的 CSV。')
        for row, account in zip(self.rows, self.accounts):
            row[self.columns['token']] = account.token
        output = io.StringIO(newline='')
        writer = csv.DictWriter(output, fieldnames=self.fields)
        writer.writeheader()
        writer.writerows(self.rows)
        data = output.getvalue().encode(self.encoding)
        fd, name = tempfile.mkstemp(prefix='.' + self.path.name + '.', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            # Recheck after serializing to avoid overwriting edits detected during the save.
            if hashlib.sha256(self.path.read_bytes()).digest() != self.digest:
                raise ValueError('CSV 已被其他程式修改，已停止覆寫。')
            os.replace(name, self.path)
            self.digest = hashlib.sha256(data).digest()
        finally:
            if os.path.exists(name):
                os.unlink(name)


def bootstrap(front):
    body = checked(front.get('/uc/tenant-config'), '初始化托管登入')
    if not any(c.name == 'XSRF-TOKEN' and c.value for c in front.cookies):
        raise ValueError('前台未提供 XSRF cookie，尚未提交托管。')
    return {row['itemKey']: row['content'] for row in body.get('data', [])}


def verify_profile(front, account):
    profile = checked(front.get('/uc/info'), '核對托管會員')['data']
    if not isinstance(profile, dict) or profile.get('id') is None:
        raise ValueError('登入後未取得會員 ID。')
    actual = profile.get('email') if account.mode == 'email' else profile.get('phoneNumber') or profile.get('phone')
    if str(actual).casefold() != account.account.casefold():
        raise ValueError('登入會員與 CSV 帳號不一致，尚未提交托管。')
    if account.mode == 'phone' and profile.get('areaCode') is not None:
        if str(profile['areaCode']).lstrip('+') != account.country_code:
            raise ValueError('登入會員國碼與 CSV 不一致，尚未提交托管。')
    if profile.get('roleId') == 2:
        raise ValueError('試玩帳號不可執行托管。')
    account.member_id = str(profile['id'])
    return profile


def set_token(front, token):
    front.cookies.set('access_token', token, domain=urlsplit(front.base_url).hostname, path='/',
                      secure=front.base_url.startswith('https:'))


def authenticate(config, account, stopped, progress=lambda step, message: None):
    if stopped.is_set():
        raise ValueError('已停止，尚未登入。')
    with ApiSession(config.front_base_url) as front:
        progress(0, '等待前台設定回應')
        sections = bootstrap(front)
        if account.password:
            payload = {'password': account.password}
            if account.mode == 'email':
                payload['email'] = account.account
            else:
                countries = checked(front.get('/uc/country-list'), '查詢托管登入國碼')['data']
                enabled = sections.get('register', {}).get('enNames', [])
                matches = [row for row in countries if str(row['areaCode']).lstrip('+') == account.country_code and row['enName'] in enabled]
                if len(matches) != 1:
                    raise ValueError('手機國碼無法唯一對應國家。')
                payload.update(phoneNumber=account.account, countryEnName=matches[0]['enName'])
            if stopped.is_set():
                raise ValueError('已停止，尚未登入。')
            progress(0, '等待登入回應')
            result = checked(front.post('/uc/login/' + account.mode, json=payload), '更新登入 Token')
            token = next((c.value for c in front.cookies if c.name == 'access_token' and c.value), '')
            if not token and isinstance(result.get('data'), dict):
                token = result['data'].get('token')
            if not isinstance(token, str) or not token.strip():
                raise ValueError('登入成功但未取得 Token，尚未提交托管。')
            account.token = token.strip()
        elif not account.token or token_expired(account.token):
            raise ValueError('Token 已過期或空白，請補上密碼。')
        progress(1, '已取得登入資訊，等待會員資料回應')
        set_token(front, account.token)
        verify_profile(front, account)
        progress(2, '會員資料驗證完成，等待保存')


def entrust(config, account, stopped):
    if stopped.is_set():
        raise ValueError('已停止，尚未提交托管。')
    with ApiSession(config.front_base_url) as front:
        bootstrap(front)
        set_token(front, account.token)
        previous_id = account.member_id
        verify_profile(front, account)
        if previous_id and account.member_id != previous_id:
            raise ValueError('托管前會員 ID 已變更，尚未提交。')
        if stopped.is_set():
            raise ValueError('已停止，尚未提交托管。')
        # A single write attempt. Timeout/unknown response must not create a duplicate.
        result = checked(front.post('/uc/custody/entrust', json={'signals': 'panda'},
                                    headers={'Referer': config.front_base_url + '/tc/custody'}), '提交托管')
        data = result.get('data')
        order_id = data.get('id', '') if isinstance(data, dict) else ''
        return str(order_id) if order_id is not None else ''
