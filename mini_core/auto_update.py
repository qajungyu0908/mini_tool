"""Download verified app bundles and replace them only after the GUI exits."""
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid
import zipfile

import requests

from .app_paths import BUNDLED, DATA_ROOT
from .updates import UpdateError, RELEASES_URL, version_parts

BUNDLE_ID = 'local.minitool.desktop'


class UpdateCancelled(UpdateError):
    pass


def cache_directory():
    return DATA_ROOT / '.updates'


def application_bundle():
    if not BUNDLED:
        return None
    return next((path for path in Path(sys.executable).resolve().parents if path.suffix == '.app'), None)


@dataclass(frozen=True)
class InstallPlan:
    token: str
    version: str
    old_version: str
    target: str
    new_executable: str
    old_executable: str
    cache: str

    @property
    def workspace(self):
        return Path(self.cache) / ('update-' + self.token)

    @property
    def prepared(self):
        return Path(self.target).parent / ('.MiniTool-update-' + self.token + '.app')

    @property
    def backup(self):
        return Path(self.target).parent / ('.MiniTool-backup-' + self.token + '.app')

    @property
    def lock(self):
        return Path(self.target).parent / '.MiniTool-install.lock'


def _run(args, timeout=90):
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise UpdateError('更新檔案處理失敗，舊版仍保留，請稍後重試。') from None


def bundle_info(app):
    try:
        with (Path(app) / 'Contents' / 'Info.plist').open('rb') as file:
            info = plistlib.load(file)
        executable = info['CFBundleExecutable']
        if (info.get('CFBundleIdentifier') != BUNDLE_ID or not isinstance(executable, str)
                or executable in ('', '.', '..') or Path(executable).name != executable):
            raise ValueError
        version_parts(info['CFBundleShortVersionString'])
        return info
    except (OSError, KeyError, ValueError, TypeError, AttributeError, plistlib.InvalidFileException):
        raise UpdateError('App 格式或識別碼不正確，無法自動替換。') from None


def verify_bundle(app, version):
    app = Path(app).resolve()
    if any(path.is_symlink() and not path.resolve().is_relative_to(app) for path in app.rglob('*')):
        raise UpdateError('更新 App 包含外部檔案連結，已保留舊版。')
    info = bundle_info(app)
    if info['CFBundleShortVersionString'] != version or info.get('CFBundleVersion') != version:
        raise UpdateError('下載的 App 版本與 Release 不一致，已停止更新。')
    minimum = info.get('LSMinimumSystemVersion', '0.0')
    system = platform.mac_ver()[0]
    try:
        def parts(value):
            if not re.fullmatch(r'\d+(?:\.\d+){0,2}', value):
                raise ValueError
            values = tuple(int(x) for x in value.split('.'))
            return values + (0,) * (3-len(values))
        if system and parts(system) < parts(minimum):
            raise UpdateError(f'新版需要 macOS {minimum} 或以上，目前系統不適用。')
    except (ValueError, AttributeError):
        raise UpdateError('新版的系統需求格式不正確。') from None
    binary = Path(app) / 'Contents' / 'MacOS' / info['CFBundleExecutable']
    archs = _run(['/usr/bin/lipo', '-archs', str(binary)]).stdout.split()
    if platform.machine() not in archs:
        raise UpdateError('新版 App 不支援這台電腦的晶片，已保留舊版。')
    _run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(app)])
    return info


def validate_archive(archive):
    """Allow internal bundle symlinks, never traversal, devices or writes through links."""
    try:
        with zipfile.ZipFile(archive) as z:
            infos = z.infolist()
            if len(infos) > 30000 or sum(info.file_size for info in infos) > 3 * 1024**3:
                raise UpdateError('更新壓縮檔超過允許的大小。')
            names, links = set(), {}
            for info in infos:
                name = info.filename.rstrip('/')
                path = PurePosixPath(name)
                if (not name or path.is_absolute() or '..' in path.parts or '\\' in name
                        or '\x00' in info.orig_filename or name in names):
                    raise UpdateError('更新壓縮檔包含不安全的路徑。')
                names.add(name)
                mode = info.external_attr >> 16
                if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK) or mode & (stat.S_ISUID | stat.S_ISGID):
                    raise UpdateError('更新壓縮檔包含不支援的檔案類型。')
                if stat.S_ISLNK(mode):
                    if info.file_size > 4096:
                        raise UpdateError('更新壓縮檔的連結格式錯誤。')
                    link = z.read(info).decode('utf-8')
                    if not link or link.startswith('/') or '\\' in link or '\x00' in link:
                        raise UpdateError('更新壓縮檔包含外部連結。')
                    links[name] = link

            def resolve(parts, depth=0):
                if depth > 40:
                    raise UpdateError('更新壓縮檔包含循環連結。')
                stack = []
                for index, part in enumerate(parts):
                    if part in ('', '.'):
                        continue
                    if part == '..':
                        if not stack:
                            raise UpdateError('更新壓縮檔包含外部連結。')
                        stack.pop()
                        continue
                    stack.append(part)
                    key = '/'.join(stack)
                    if key in links:
                        return resolve(stack[:-1] + links[key].split('/') + list(parts[index+1:]), depth+1)
                return stack

            for name in names:
                path = PurePosixPath(name)
                if any(str(parent) in links for parent in path.parents):
                    raise UpdateError('更新壓縮檔嘗試透過連結寫入檔案。')
                resolve(list(path.parts))
            return sum(info.file_size for info in infos)
    except (zipfile.BadZipFile, UnicodeError, OSError):
        raise UpdateError('更新壓縮檔不完整或格式錯誤。') from None


def _pending_file(plan):
    return Path(plan.cache) / 'pending.json'


def discard(plan):
    # Only generated staging paths; never delete the installed app or its backup.
    if plan.prepared.is_symlink():
        plan.prepared.unlink()
    elif plan.prepared.exists():
        shutil.rmtree(plan.prepared)
    if plan.workspace.exists() and not plan.backup.exists():
        shutil.rmtree(plan.workspace)
    pointer = _pending_file(plan)
    try:
        if json.loads(pointer.read_text()) == plan.token:
            pointer.unlink()
    except (OSError, ValueError):
        pass


def load_pending(target, cache=None):
    if target is None:
        return None
    cache = Path(cache or cache_directory()).resolve()
    try:
        token = json.loads((cache / 'pending.json').read_text())
        if not isinstance(token, str) or not re.fullmatch('[a-f0-9]{32}', token):
            return None
        plan = InstallPlan(**json.loads((cache / ('update-'+token) / 'plan.json').read_text()))
        if (plan.token != token or Path(plan.cache).resolve() != cache
                or Path(plan.target).resolve() != Path(target).resolve() or plan.lock.exists()):
            return None
        if version_parts(plan.version) <= version_parts(bundle_info(target)['CFBundleShortVersionString']):
            discard(plan)
            return None
        if plan.prepared.is_dir() and not plan.backup.exists():
            return plan
    except (OSError, ValueError, TypeError, UpdateError):
        pass
    return None


def prepare_update(release, target, *, cache=None, progress=lambda _: None,
                   cancelled=lambda: False, get=requests.get, verifier=verify_bundle):
    version_parts(release.version)
    tag = release.download_url.split('/download/')[-1].split('/')[0]
    expected = f'{RELEASES_URL}/download/{tag}/MiniTool-macOS-{release.version}.zip'
    if release.download_url != expected or version_parts(tag) != version_parts(release.version):
        raise UpdateError('更新下載網址不正確。')
    if not re.fullmatch('[a-f0-9]{64}', release.sha256) or not 0 < release.size <= 1024**3:
        raise UpdateError('此版本缺少完整的校驗資訊，請改用網頁下載。')
    target = Path(target).resolve()
    old = bundle_info(target)
    if version_parts(release.version) <= version_parts(old['CFBundleShortVersionString']):
        raise UpdateError('目前 App 已是相同或更新的版本。')
    cache = Path(cache or cache_directory()).resolve()
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = uuid.uuid4().hex
    plan = InstallPlan(token, release.version, old['CFBundleShortVersionString'], str(target), '', old['CFBundleExecutable'], str(cache))
    try:
        plan.prepared.mkdir(mode=0o700)  # Verify write access before downloading.
    except OSError:
        raise UpdateError('App 所在資料夾無法寫入，請先移到「應用程式」或可寫入的資料夾後再更新。') from None

    def check_cancel():
        if cancelled():
            raise UpdateCancelled('已取消下載更新。')

    try:
        plan.workspace.mkdir(mode=0o700)
        archive = plan.workspace / 'download.zip'
        digest, received, started = hashlib.sha256(), 0, time.monotonic()
        check_cancel()
        with get(release.download_url, stream=True, timeout=(10, 30), allow_redirects=True,
                 headers={'Accept': 'application/octet-stream', 'Accept-Encoding': 'identity'}) as response:
            if response.status_code != 200:
                raise UpdateError(f'下載更新失敗（HTTP {response.status_code}），請稍後再試。')
            final = urlsplit(response.url)
            if final.scheme != 'https' or not (final.hostname == 'github.com' or (final.hostname or '').endswith('.githubusercontent.com')):
                raise UpdateError('更新下載重新導向不受信任的位置。')
            with archive.open('wb') as file:
                archive.chmod(0o600)
                for chunk in response.iter_content(chunk_size=256*1024):
                    check_cancel()
                    if time.monotonic()-started > 600:
                        raise UpdateError('下載更新逾時，請稍後再試。')
                    if not chunk:
                        continue
                    received += len(chunk)
                    if received > release.size:
                        raise UpdateError('下載檔案大小與 Release 不符。')
                    file.write(chunk)
                    digest.update(chunk)
                    progress(min(100, received*100//release.size))
        check_cancel()
        if received != release.size or digest.hexdigest() != release.sha256:
            raise UpdateError('更新檔案校驗失敗，已保留舊版，請重新下載。')
        unpacked_size = validate_archive(archive)
        same_volume = os.stat(cache).st_dev == os.stat(target.parent).st_dev
        required = unpacked_size * (2 if same_volume else 1) + 64*1024**2
        if any(shutil.disk_usage(folder).free < required for folder in (cache, target.parent)):
            raise UpdateError('剩餘磁碟空間不足，無法準備更新。')
        extracted = plan.workspace / 'extracted'
        _run(['/usr/bin/ditto', '-x', '-k', str(archive), str(extracted)])
        check_cancel()
        apps = [app for app in extracted.rglob('*.app') if app.is_dir() and '__MACOSX' not in app.parts
                and not any(p.suffix == '.app' for p in app.relative_to(extracted).parents)]
        if len(apps) != 1:
            raise UpdateError('更新壓縮檔必須包含一個 App。')
        info = verifier(apps[0], release.version)
        _run(['/usr/bin/ditto', str(apps[0]), str(plan.prepared)])
        verifier(plan.prepared, release.version)
        check_cancel()
        plan = InstallPlan(token, release.version, plan.old_version, str(target), info['CFBundleExecutable'], plan.old_executable, str(cache))
        (plan.workspace / 'plan.json').write_text(json.dumps(asdict(plan)), encoding='utf-8')
        pointer = cache / ('pending-'+token+'.tmp')
        pointer.write_text(json.dumps(token))
        pointer.replace(_pending_file(plan))
        archive.unlink()
        shutil.rmtree(extracted)
        return plan
    except Exception as exc:
        discard(plan)
        if isinstance(exc, UpdateError):
            raise
        if isinstance(exc, requests.RequestException):
            raise UpdateError('下載更新時連線中斷，舊版仍保留，請重試。') from None
        raise UpdateError('無法準備更新，舊版仍保留，請確認磁碟空間與資料夾權限。') from None


INSTALL_SCRIPT = r'''#!/bin/sh
set -eu
umask 077
parent_pid=$1
target=$2
prepared=$3
backup=$4
ack=$5
version=$6
old_version=$7
new_exe=$8
old_exe=$9
shift 9
result=$1
pending=$2
token=$3
pidfile=$4
lock=$5
log=$6
write_result() { printf '{"status":"%s","version":"%s","token":"%s"}\n' "$1" "$version" "$token" > "$result.tmp"; /bin/mv "$result.tmp" "$result"; }
if ! /bin/mkdir "$lock" 2>/dev/null; then
    if [ -f "$lock/pid" ]; then
        owner=$(/bin/cat "$lock/pid")
        case "$owner" in ''|*[!0-9]*) exit 1;; esac
        if kill -0 "$owner" 2>/dev/null; then exit 1; fi
        /bin/rm -f "$lock/pid"
        /bin/rmdir "$lock" || exit 1
        /bin/mkdir "$lock" || exit 1
    else exit 1; fi
fi
printf '%s\n' "$$" > "$lock/pid"
committed=0
rollback() {
    trap - EXIT INT TERM
    if [ "$committed" -eq 0 ] && [ -d "$backup" ]; then
        if [ -d "$target" ]; then /bin/mv "$target" "$prepared" || exit 1; fi
        /bin/mv "$backup" "$target" || exit 1
        write_result rolled_back
        "$target/Contents/MacOS/$old_exe" >> "$log" 2>&1 &
        printf '%s\n' "$!" > "$pidfile"
    elif [ "$committed" -eq 0 ]; then
        write_result failed
        if ! kill -0 "$parent_pid" 2>/dev/null && [ -x "$target/Contents/MacOS/$old_exe" ]; then
            "$target/Contents/MacOS/$old_exe" >> "$log" 2>&1 &
            printf '%s\n' "$!" > "$pidfile"
        fi
    fi
    /bin/rm -f "$lock/pid"
    /bin/rmdir "$lock" 2>/dev/null || true
}
trap rollback EXIT
trap 'exit 1' INT TERM
count=0
while kill -0 "$parent_pid" 2>/dev/null; do
    count=$((count+1))
    [ "$count" -lt 600 ] || exit 1
    /bin/sleep 0.2
done
current=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$target/Contents/Info.plist")
[ "$current" = "$old_version" ] || exit 1
/bin/mv "$target" "$backup"
/bin/mv "$prepared" "$target"
"$target/Contents/MacOS/$new_exe" --update-ack "$ack" >> "$log" 2>&1 &
child=$!
printf '%s\n' "$child" > "$pidfile"
count=0
while [ ! -f "$ack" ] && kill -0 "$child" 2>/dev/null; do
    count=$((count+1))
    [ "$count" -lt 300 ] || break
    /bin/sleep 0.2
done
if [ -f "$ack" ] && [ "$(/bin/cat "$ack")" = "$version" ]; then
    committed=1
    /bin/rm -rf "$backup" || true
    if [ -f "$pending" ] && /usr/bin/grep -F "$token" "$pending" >/dev/null; then /bin/rm -f "$pending"; fi
    write_result installed
else
    kill "$child" 2>/dev/null || true
    wait "$child" 2>/dev/null || true
    exit 1
fi
'''


def launch_installer(plan, *, parent_pid=None, verifier=verify_bundle):
    if plan.lock.exists():
        try:
            pidfile = plan.lock / 'pid'
            pid = int(pidfile.read_text())
            if pid <= 1:
                raise ValueError
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pidfile.unlink()
                plan.lock.rmdir()
            else:
                raise UpdateError('另一個工具視窗正在更新，請稍後再試。')
        except (OSError, ValueError):
            raise UpdateError('更新鎖定尚未釋放，請稍後再試。') from None
    current = bundle_info(plan.target)
    if current['CFBundleShortVersionString'] != plan.old_version:
        raise UpdateError('App 已被其他程序更新，請重新開啟工具。')
    info = verifier(plan.prepared, plan.version)
    if info['CFBundleExecutable'] != plan.new_executable or current['CFBundleExecutable'] != plan.old_executable:
        raise UpdateError('更新啟動資訊不一致，已保留舊版。')
    script = plan.workspace / 'install.sh'
    script.write_text(INSTALL_SCRIPT, encoding='utf-8')
    script.chmod(0o700)
    ack = plan.workspace / 'launched.version'
    ack.unlink(missing_ok=True)
    log = plan.workspace / 'install.log'
    args = ['/bin/sh', str(script), str(parent_pid or os.getpid()), plan.target, str(plan.prepared),
            str(plan.backup), str(ack), plan.version, plan.old_version, plan.new_executable,
            plan.old_executable, str(Path(plan.cache)/'last-result.json'), str(_pending_file(plan)),
            plan.token, str(plan.workspace/'new.pid'), str(plan.lock), str(log)]
    try:
        with log.open('ab') as file:
            process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=file, stderr=file,
                                       start_new_session=True, close_fds=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if process.poll() is not None:
                if process.returncode:
                    raise UpdateError('更新程序未能啟動，舊版仍保留。')
                return process
            try:
                if int((plan.lock/'pid').read_text()) == process.pid:
                    return process
            except (OSError, ValueError):
                pass
            time.sleep(0.01)
        process.terminate()
        raise UpdateError('更新程序啟動逾時，舊版仍保留。')
    except OSError:
        raise UpdateError('無法啟動更新程序，舊版仍保留。') from None


def acknowledge_launch(path, version, *, cache=None, target=None):
    cache = Path(cache or cache_directory()).resolve()
    path = Path(path).resolve()
    target = target or application_bundle()
    if (target is None or path.name != 'launched.version' or path.parent.parent != cache
            or not re.fullmatch('update-[a-f0-9]{32}', path.parent.name)):
        return False
    try:
        plan = InstallPlan(**json.loads((path.parent/'plan.json').read_text()))
        if (plan.version != version or Path(plan.target).resolve() != Path(target).resolve()
                or bundle_info(target)['CFBundleShortVersionString'] != version):
            return False
        temporary = path.with_suffix('.tmp')
        temporary.write_text(version, encoding='ascii')
        temporary.replace(path)
        return True
    except (OSError, ValueError, TypeError):
        return False


def consume_result(*, cache=None, target=None):
    cache = Path(cache or cache_directory())
    path = cache / 'last-result.json'
    try:
        value = json.loads(path.read_text())
        if value.get('status') not in ('installed', 'rolled_back', 'failed'):
            return None
        version_parts(value['version'])
        path.unlink()
        token = value.get('token', '')
        target = target or application_bundle()
        if target and isinstance(token, str) and re.fullmatch('[a-f0-9]{32}', token):
            try:
                plan = InstallPlan(**json.loads((cache/('update-'+token)/'plan.json').read_text()))
                if (plan.token == token and Path(plan.cache).resolve() == cache.resolve()
                        and Path(plan.target).resolve() == Path(target).resolve()
                        and not plan.backup.exists() and not plan.lock.exists()):
                    discard(plan)
            except (OSError, ValueError, TypeError):
                pass
        return value
    except (OSError, ValueError, KeyError, TypeError, AttributeError, UpdateError):
        return None
