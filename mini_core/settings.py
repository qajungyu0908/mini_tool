"""Environment configuration stored exclusively inside this tool folder."""
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values
from .app_paths import DATA_ROOT

PROJECT_ROOT = DATA_ROOT
ENVIRONMENTS = {
    "sit": ("https://black-gold.ye81s.com", "https://exadmin.ye81s.com"),
    "qat": ("https://black-gold.amigosqat.com", "https://exadmin.amigosqat.com"),
}
_environment = None
_loaded_keys = set()


@dataclass(frozen=True)
class EnvironmentSettings:
    name: str
    env_file: Path
    front_base_url: str
    admin_base_url: str


def configure_environment(name="sit"):
    global _environment, _loaded_keys
    if name not in ENVIRONMENTS:
        raise ValueError("環境必須為 sit 或 qat。")
    env_file = PROJECT_ROOT / f".env.{name}"
    if not env_file.is_file():
        raise ValueError(f"找不到工具設定檔：{env_file.name}，請參照 .env.example 建立。")
    # Clear all managed values so QAT never inherits SIT or shell credentials.
    values = dotenv_values(env_file, interpolate=False)
    keys = {
        "FRONT_BASE_URL", "ADMIN_BASE_URL", "REGISTER_PASSWORD", "REGISTER_EMAIL_DOMAIN",
        "REGISTER_COUNTRY_CODE", "REGISTER_INVITATION_CODE", "REGISTER_TRADE_PASSWORD", "ADMIN_USERNAME",
        "ADMIN_PASSWORD", "ADMIN_GOOGLE_CODE", "ADMIN_CAPTCHA",
    }
    for key in keys | _loaded_keys:
        os.environ.pop(key, None)
    os.environ.update({key: value for key, value in values.items() if key in keys and value is not None})
    _loaded_keys = keys

    def origin(key, default):
        value = (os.environ.get(key) or default).rstrip("/")
        parts = urlparse(value)
        if (parts.scheme not in {"http", "https"} or not parts.netloc
                or parts.path or parts.query or parts.fragment or parts.username or parts.password):
            raise ValueError(f"{env_file.name} 的 {key} 必須是主機網址，不包含路徑或帳密。")
        return value

    front, admin = ENVIRONMENTS[name]
    _environment = EnvironmentSettings(name, env_file, origin("FRONT_BASE_URL", front), origin("ADMIN_BASE_URL", admin))
    return _environment


def environment():
    return _environment or configure_environment()


def front_url(path=""):
    return environment().front_base_url + ("/" + path.lstrip("/") if path else "")


@dataclass(frozen=True)
class AdminSettings:
    base_url: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    google_code: str = field(repr=False)
    captcha: str = "1111"


def load_admin_settings():
    config = environment()
    username, password = os.environ.get("ADMIN_USERNAME"), os.environ.get("ADMIN_PASSWORD")
    if not username or not password:
        raise ValueError(f"請在工具的 {config.env_file.name} 設定 ADMIN_USERNAME 與 ADMIN_PASSWORD。")
    captcha = os.environ.get("ADMIN_CAPTCHA") or "1111"
    if len(captcha) != 4 or any(char not in "0123456789" for char in captcha):
        raise ValueError(f"{config.env_file.name} 的 ADMIN_CAPTCHA 必須為4位數字。")
    return AdminSettings(config.admin_base_url, username, password, os.environ.get("ADMIN_GOOGLE_CODE", ""), captcha)
