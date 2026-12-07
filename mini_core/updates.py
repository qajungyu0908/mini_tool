"""Read public GitHub Releases without authentication."""
from dataclasses import dataclass
import re

import requests

REPOSITORY = 'qajungyu0908/mini_tool'
RELEASES_URL = f'https://github.com/{REPOSITORY}/releases'
LATEST_API_URL = f'https://api.github.com/repos/{REPOSITORY}/releases/latest'


class UpdateError(Exception):
    pass


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    download_url: str
    sha256: str = ''
    size: int = 0


def version_parts(value):
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', str(value).strip())
    if not match:
        raise UpdateError('版本號格式不正確，需為 v1.0.4 這類正式版本。')
    return tuple(map(int, match.groups()))


def check_latest(current_version, get=requests.get):
    try:
        response = get(LATEST_API_URL, headers={
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
        }, timeout=(5, 10), allow_redirects=False)
    except requests.RequestException:
        raise UpdateError('無法連線 GitHub，請稍後再試。') from None
    if response.status_code == 404:
        raise UpdateError('找不到公開的正式版本，請稍後重試。')
    if response.status_code in (403, 429):
        raise UpdateError('GitHub 拒絕請求或已達查詢限制，請稍後重試。')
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
                digest = asset.get('digest', '')
                digest = digest[7:] if isinstance(digest, str) and digest.startswith('sha256:') else ''
                digest = digest.lower() if re.fullmatch(r'[a-fA-F0-9]{64}', digest) else ''
                size = asset.get('size', 0)
                size = size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else 0
                return ReleaseInfo(version, url, digest, size)
    except (ValueError, TypeError, AttributeError):
        raise UpdateError('GitHub 回傳的版本資料不完整，請稍後重試。') from None
    raise UpdateError(f'找到 v{version}，但尚未提供 macOS ZIP 下載檔。')
