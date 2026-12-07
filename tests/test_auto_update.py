from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import zipfile

from mini_core import auto_update as update
from mini_core.updates import ReleaseInfo, RELEASES_URL, UpdateError


def make_app(path, version, *, fail=False, started=False):
    contents = path / 'Contents'
    (contents/'MacOS').mkdir(parents=True)
    info = dict(CFBundleIdentifier=update.BUNDLE_ID, CFBundleShortVersionString=version,
                CFBundleVersion=version, CFBundleExecutable='Mini Tool', LSMinimumSystemVersion='13.0')
    (contents/'Info.plist').write_bytes(plistlib.dumps(info))
    script = '#!/bin/sh\n'
    if started:
        script += 'printf started > "$0.started"\n'
    if fail:
        script += 'exit 1\n'
    else:
        script += f'if [ "${{1:-}}" = "--update-ack" ]; then printf %s {version} > "$2"; fi\nexit 0\n'
    binary = contents/'MacOS'/'Mini Tool'
    binary.write_text(script)
    binary.chmod(0o755)


def fake_verifier(app, version):
    info = update.bundle_info(app)
    if info['CFBundleShortVersionString'] != version:
        raise UpdateError('wrong test version')
    return info


class Stream:
    status_code = 200
    url = 'https://release-assets.githubusercontent.com/test-file'

    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, chunk_size):
        midpoint = max(1, len(self.data)//2)
        yield self.data[:midpoint]
        yield self.data[midpoint:]


class AutoUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        parent = self.root / 'App folder with spaces and $symbols'
        parent.mkdir()
        self.target = parent/'Mini Tool.app'
        make_app(self.target, '1.0.9', started=True)
        self.source = self.root/'New Mini Tool.app'
        make_app(self.source, '1.0.10')
        self.cache = self.root/'data'/'.updates'

    def tearDown(self):
        self.tmp.cleanup()

    def release(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as z:
            for path in self.source.rglob('*'):
                if path.is_file():
                    z.write(path, 'package/Mini Tool.app/'+path.relative_to(self.source).as_posix())
        body = data.getvalue()
        return ReleaseInfo('1.0.10', RELEASES_URL+'/download/v1.0.10/MiniTool-macOS-1.0.10.zip',
                           hashlib.sha256(body).hexdigest(), len(body)), body

    def prepare(self):
        release, body = self.release()
        return update.prepare_update(release, self.target, cache=self.cache,
                                     get=lambda *a, **kw: Stream(body), verifier=fake_verifier)

    def retired_pid(self):
        process = subprocess.Popen(['/usr/bin/true'])
        process.wait()
        return process.pid

    def test_download_prepares_app_without_replacing_it_and_resumes_after_restart(self):
        release, body = self.release()
        progress = []
        plan = update.prepare_update(release, self.target, cache=self.cache,
                                     progress=progress.append, get=lambda *a, **k: Stream(body), verifier=fake_verifier)
        self.assertEqual(update.bundle_info(self.target)['CFBundleShortVersionString'], '1.0.9')
        self.assertEqual(update.bundle_info(plan.prepared)['CFBundleShortVersionString'], '1.0.10')
        self.assertEqual(progress[-1], 100)
        self.assertEqual(update.load_pending(self.target, self.cache), plan)
        self.assertFalse((plan.workspace/'download.zip').exists())
        update.discard(plan)
        self.assertFalse(plan.prepared.exists())
        self.assertTrue(self.target.exists())

    def test_wrong_digest_or_incomplete_download_preserves_old_app_and_removes_staging(self):
        release, body = self.release()
        for changed in (replace(release, sha256='0'*64), replace(release, size=len(body)+1)):
            with self.assertRaises(UpdateError):
                update.prepare_update(changed, self.target, cache=self.cache,
                                      get=lambda *a, **kw: Stream(body), verifier=fake_verifier)
            self.assertEqual(update.bundle_info(self.target)['CFBundleShortVersionString'], '1.0.9')
            self.assertEqual(list(self.target.parent.glob('.MiniTool-update-*.app')), [])

    def test_cancellation_preserves_app_and_cleans_partial_download(self):
        release, body = self.release()
        cancelled = [False]
        def progress(_):
            cancelled[0] = True
        with self.assertRaises(update.UpdateCancelled):
            update.prepare_update(release, self.target, cache=self.cache,
                                  progress=progress, cancelled=lambda: cancelled[0],
                                  get=lambda *a, **kw: Stream(body), verifier=fake_verifier)
        self.assertTrue(self.target.exists())
        self.assertEqual(list(self.cache.glob('update-*')), [])

    def test_invalid_download_urls_and_missing_checksums_never_start_download(self):
        release, _ = self.release()
        get = Mock()
        for bad in (replace(release, sha256=''), replace(release, download_url='https://other.invalid/file.zip')):
            with self.assertRaises(UpdateError):
                update.prepare_update(bad, self.target, cache=self.cache, get=get, verifier=fake_verifier)
        get.assert_not_called()

    def test_macos_resource_metadata_is_not_treated_as_another_app(self):
        release, body = self.release()
        archive = io.BytesIO(body)
        with zipfile.ZipFile(archive, 'a') as z:
            z.writestr('__MACOSX/package/Mini Tool.app/metadata.txt', b'resource metadata')
        body = archive.getvalue()
        release = replace(release, sha256=hashlib.sha256(body).hexdigest(), size=len(body))
        plan = update.prepare_update(release, self.target, cache=self.cache,
                                     get=lambda *a, **k: Stream(body), verifier=fake_verifier)
        self.assertEqual(update.bundle_info(plan.prepared)['CFBundleShortVersionString'], '1.0.10')

    def test_helper_waits_for_old_process_then_replaces_and_relaunches_preserving_data(self):
        plan = self.prepare()
        settings = self.root/'data'/'.env.sit'
        settings.write_text('unchanged settings')
        results = self.target.parent/'results'
        results.mkdir();(results/'old.csv').write_text('unchanged report')
        parent = subprocess.Popen(['/bin/sleep', '10'])
        helper = None
        try:
            helper = update.launch_installer(plan, parent_pid=parent.pid, verifier=fake_verifier)
            time.sleep(0.1)
            self.assertEqual(update.bundle_info(self.target)['CFBundleShortVersionString'], '1.0.9')
            parent.terminate();parent.wait()
            self.assertEqual(helper.wait(timeout=5), 0)
            self.assertEqual(update.bundle_info(self.target)['CFBundleShortVersionString'], '1.0.10')
            self.assertFalse(plan.backup.exists())
            self.assertEqual(settings.read_text(), 'unchanged settings')
            self.assertEqual((results/'old.csv').read_text(), 'unchanged report')
            result = update.consume_result(cache=self.cache, target=self.target)
            self.assertEqual(result['status'], 'installed')
            self.assertFalse(plan.workspace.exists())
        finally:
            if parent.poll() is None:parent.terminate();parent.wait()
            if helper is not None and helper.poll() is None:helper.terminate();helper.wait(timeout=5)

    def test_failed_new_app_startup_rolls_back_and_restarts_old_app(self):
        binary = self.source/'Contents/MacOS/Mini Tool'
        binary.write_text('#!/bin/sh\nexit 1\n')
        plan = self.prepare()
        helper = update.launch_installer(plan, parent_pid=self.retired_pid(), verifier=fake_verifier)
        self.assertNotEqual(helper.wait(timeout=5), 0)
        self.assertEqual(update.bundle_info(self.target)['CFBundleShortVersionString'], '1.0.9')
        deadline = time.monotonic()+2
        marker = self.target/'Contents/MacOS/Mini Tool.started'
        while not marker.exists() and time.monotonic()<deadline:time.sleep(0.01)
        self.assertTrue(marker.exists())
        self.assertFalse(plan.backup.exists())
        result = update.consume_result(cache=self.cache, target=self.target)
        self.assertEqual(result['status'], 'rolled_back')
        self.assertFalse(plan.prepared.exists())

    def test_launch_does_not_downgrade_app_changed_by_another_instance(self):
        plan = self.prepare()
        info = update.bundle_info(self.target)
        info['CFBundleShortVersionString'] = '1.0.11'
        (self.target/'Contents/Info.plist').write_bytes(plistlib.dumps(info))
        with self.assertRaisesRegex(UpdateError, '其他程序'):
            update.launch_installer(plan, parent_pid=self.retired_pid(), verifier=fake_verifier)
        self.assertEqual(update.bundle_info(self.target)['CFBundleShortVersionString'], '1.0.11')

    def test_acknowledgment_is_confined_to_the_update_workspace_and_expected_bundle(self):
        plan = self.prepare()
        ack = plan.workspace/'launched.version'
        self.assertFalse(update.acknowledge_launch(self.root/'outside', '1.0.10', cache=self.cache, target=self.target))
        self.assertFalse(update.acknowledge_launch(ack, '1.0.10', cache=self.cache, target=self.target))
        info = update.bundle_info(self.target)
        info['CFBundleShortVersionString'] = '1.0.10'
        (self.target/'Contents/Info.plist').write_bytes(plistlib.dumps(info))
        self.assertTrue(update.acknowledge_launch(ack, '1.0.10', cache=self.cache, target=self.target))
        self.assertEqual(ack.read_text(), '1.0.10')

    def test_bundle_verification_rejects_wrong_version_os_or_architecture(self):
        with self.assertRaisesRegex(UpdateError, '版本'):
            update.verify_bundle(self.source, '1.0.11')
        with patch.object(update.platform, 'mac_ver', return_value=('12.0', (), '')):
            with self.assertRaisesRegex(UpdateError, 'macOS 13'):
                update.verify_bundle(self.source, '1.0.10')
        with patch.object(update.platform, 'mac_ver', return_value=('13.0', (), '')), patch.object(update.platform, 'machine', return_value='x86_64'), patch.object(update, '_run', return_value=Mock(stdout='arm64')):
            with self.assertRaisesRegex(UpdateError, '晶片'):
                update.verify_bundle(self.source, '1.0.10')


class ArchiveTests(unittest.TestCase):
    def validate(self, entries):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'update.zip'
            with zipfile.ZipFile(path, 'w') as z:
                for name, value, link in entries:
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.external_attr = ((stat.S_IFLNK if link else stat.S_IFREG)|0o644)<<16
                    z.writestr(info, value)
            return update.validate_archive(path)

    def test_internal_framework_symlinks_are_supported(self):
        entries = [('app/Qt/Versions/A/Qt', 'binary', False),
                   ('app/Qt/Versions/Current', 'A', True), ('app/Qt/Qt', 'Versions/Current/Qt', True)]
        self.assertGreater(self.validate(entries), 0)

    def test_traversal_escaping_links_cycles_and_writes_through_links_are_rejected(self):
        for entries in ([('../outside', 'bad', False)],
                        [('app/link', '../../outside', True)],
                        [('app/a', 'b', True), ('app/b', 'a', True)],
                        [('app/a', 'safe', True), ('app/a/file', 'bad', False)]):
            with self.assertRaises(UpdateError):self.validate(entries)
