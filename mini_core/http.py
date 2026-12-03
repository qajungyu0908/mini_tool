"""HTTP sessions for JSON APIs; no automatic retries for writes."""
import socket
import time
from urllib.parse import unquote, urlsplit

import requests
from urllib3.exceptions import NameResolutionError
from .dns_transport import DNSFallbackAdapter


def is_dns_error(error):
    pending, visited = [error], set()
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, (socket.gaierror, NameResolutionError)):
            return True
        pending.extend(item for item in getattr(current, 'args', ()) if isinstance(item, BaseException))
        pending.extend(item for item in (getattr(current, '__cause__', None),
                                        getattr(current, '__context__', None),
                                        getattr(current, 'reason', None)) if isinstance(item, BaseException))
    return False


class ApiSession(requests.Session):
    def __init__(self, base_url, language="zh_HK"):
        super().__init__()
        self.mount('https://', DNSFallbackAdapter(max_retries=0))
        self.base_url = base_url.rstrip("/")
        self.headers.update({"Accept": "application/json", "Lang": language,
                             "Origin": self.base_url, "Referer": self.base_url + "/"})

    def request(self, method, url, **kwargs):
        headers = dict(kwargs.pop("headers", {}) or {})
        if method.upper() != "GET":
            token = next((unquote(c.value) for c in self.cookies if c.name == "XSRF-TOKEN"), "")
            if token:
                headers["X-XSRF-TOKEN"] = token
        kwargs.setdefault("timeout", (10, 30))
        kwargs.setdefault("allow_redirects", False)
        attempts = 3 if method.upper() == 'GET' else 1
        for attempt in range(attempts):
            try:
                return super().request(method, self.base_url + "/" + url.lstrip("/"), headers=headers, **kwargs)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                host = urlsplit(self.base_url).hostname
                if is_dns_error(exc):
                    raise ConnectionError(f'無法解析主機 {host}（DNS 錯誤）。請確認目前環境網址、網路或 VPN 設定；此次請求未送達伺服器。') from None
                if attempt + 1 < attempts:
                    time.sleep(0.3 * (attempt + 1))
                    continue
                if method.upper() == 'GET':
                    kind = '查詢逾時' if isinstance(exc, requests.exceptions.Timeout) or 'timed out' in str(exc).lower() else '查詢連線失敗'
                    raise ConnectionError(f'{host}{urlsplit(url).path} {kind}（已嘗試 {attempts} 次）') from None
                raise


def checked(response, operation):
    try:
        result = response.json()
    except ValueError:
        raise ValueError(f"{operation}：HTTP {response.status_code}，回應不是 JSON") from None
    if not isinstance(result, dict):
        raise ValueError(f"{operation}：回應格式錯誤")
    code = result.get("code")
    if not 200 <= response.status_code < 300 or code not in (200, "200"):
        detail = result.get("errorDetail") or {}
        message = detail.get("errorMessage") or result.get("message") or "未知錯誤"
        raise ValueError(f"{operation}：HTTP {response.status_code}，業務碼 {code}，{message}")
    return result


def read_get(api, url, *, deadline=None, **kwargs):
    # Reads and writes both have bounded network timeouts. No implicit write retries.
    if deadline is not None:
        import time
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("讀取驗證碼已逾時")
        kwargs["timeout"] = min(kwargs.get("timeout", 15), remaining)
    return api.get(url, **kwargs)
