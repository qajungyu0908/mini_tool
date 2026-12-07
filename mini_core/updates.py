"""Read GitHub Releases without sharing a publisher's credentials."""
from dataclasses import dataclass
import re
import os
from pathlib import Path
import shutil
import subprocess
from dotenv import dotenv_values, set_key

import requests

REPOSITORY = 'qajungyu0908/mini_tool'
RELEASES_URL = f'https://github.com/{REPOSITORY}/releases'
LATEST_API_URL = f'https://api.github.com/repos/{REPOSITORY}/releases/latest'


class UpdateError(Exception):
    pass


class UpdateAuthRequired(UpdateError):
    pass


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    download_url: str


def version_parts(value):
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', str(value).strip())
    if not match:
        raise UpdateError('版本號格式不正確，需為 v1.0.4 這類正式版本。')
    return tuple(map(int, match.groups()))


def load_token(data_root):
    token = os.environ.get('MINITOOL_GITHUB_TOKEN', '').strip()
    if not token:
        token = (dotenv_values(Path(data_root) / '.env.update', interpolate=False).get('GITHUB_TOKEN') or '').strip()
    if token:
        return token
    executable = shutil.which('gh')
    if not executable:
        executable = next((str(path) for path in (Path('/opt/homebrew/bin/gh'), Path('/usr/local/bin/gh')) if path.is_file()), None)
    if executable:
        try:
            result = subprocess.run([executable, 'auth', 'token', '--hostname', 'github.com'],
                                    capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                return result.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return ''


def save_token(data_root, token):
    token = token.strip()
    if not token or any(char.isspace() for char in token):
        raise UpdateError('請輸入有效的 GitHub token，不能包含空白。')
    root = Path(data_root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / '.env.update'
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(descriptor)
    path.chmod(0o600)
    set_key(str(path), 'GITHUB_TOKEN', token, quote_mode='always')
    path.chmod(0o600)


def check_latest(current_version, token, get=requests.get):
    if not token:
        raise UpdateAuthRequired('私人倉庫需要 GitHub 授權。請按「檢查更新」設定。')
    try:
        response = get(LATEST_API_URL, headers={
            'Accept': 'application/vnd.github+json',
            'Authorization': f'Bearer {token}',
            'X-GitHub-Api-Version': '2022-11-28',
        }, timeout=(5, 10), allow_redirects=False)
    except requests.RequestException:
        raise UpdateError('無法連線 GitHub，請稍後再試。') from None
    if response.status_code == 401:
        raise UpdateAuthRequired('GitHub 授權已失效，請重新設定。')
    if response.status_code == 404:
        raise UpdateError('找不到正式版本，或目前 GitHub 帳號沒有此私人倉庫的讀取權限。')
    if response.status_code in (403, 429):
        raise UpdateError('GitHub 拒絕請求或已達查詢限制，請確認權限或稍後重試。')
    if response.status_code != 200:
        raise UpdateError(f'GitHub 更新查詢失敗（{response.status_code}）。')
    try:
        release = response.json()
        if not isinstance(release, dict):
            raise ValueError
        if release.get('draft') or release.get('prerelease'):
            return None
        tag = release.get('tag_name', '')
        latest = version_parts(tag)
        if latest <= version_parts(current_version):
            return None
        version = '.'.join(map(str, latest))
        expected_name = f'MiniTool-macOS-{version}.zip'
        for asset in release.get('assets', []):
            url = asset.get('browser_download_url', '')
            if (asset.get('name') == expected_name and asset.get('state') == 'uploaded'
                    and url == f'{RELEASES_URL}/download/{tag}/{expected_name}'):
                return ReleaseInfo(version, url)
    except (ValueError, TypeError, AttributeError):
        raise UpdateError('GitHub 回傳的版本資料不完整，請稍後重試。') from None
    raise UpdateError(f'找到 v{version}，但尚未提供 macOS ZIP 下載檔。')
