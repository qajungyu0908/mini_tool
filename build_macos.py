"""Build the authorized shareable app with the local environment settings."""
from pathlib import Path
import plistlib
import subprocess
import sys
import platform
import importlib.util
import shutil
import tempfile
from mini_core.version import APP_VERSION

ROOT = Path(__file__).resolve().parent
ocr_model = Path(importlib.util.find_spec('ddddocr').origin).parent / 'common.onnx'
iconset = ROOT / 'build' / 'tool_icon.iconset'
iconset.mkdir(parents=True, exist_ok=True)
for size in (16, 32, 128, 256, 512):
    for scale in (1, 2):
        pixels = str(size * scale)
        suffix = '@2x' if scale == 2 else ''
        subprocess.run(['sips', '-s', 'format', 'png', '-z', pixels, pixels,
                        str(ROOT / 'tool_icon.jpeg'), '--out',
                        str(iconset / f'icon_{size}x{size}{suffix}.png')],
                       check=True, stdout=subprocess.DEVNULL)
icon = ROOT / 'build' / 'tool_icon.icns'
subprocess.run(['iconutil', '-c', 'icns', str(iconset), '-o', str(icon)], check=True)
command = [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--windowed', '--onedir',
           '--name', 'Mini Tool', '--target-arch', platform.machine(),
           '--icon', str(icon),
           '--osx-bundle-identifier', 'local.minitool.desktop',
           '--add-data', str(ROOT / 'tool_icon.jpeg') + ':.',
           '--add-data', str(ROOT / '.env.example') + ':.',
           '--add-data', str(ROOT / '.env.sit') + ':.',
           '--add-data', str(ROOT / '.env.qat') + ':.',
           '--add-data', str(ROOT / '.env.stock.example') + ':.',
           '--add-data', str(ROOT / '.env.stock.sit') + ':.',
           '--add-data', str(ocr_model) + ':ddddocr',
           '--hidden-import', 'worker', '--hidden-import', 'deposit_worker',
           '--hidden-import', 'hierarchy_worker', '--hidden-import', 'stock_worker',
           '--hidden-import', 'custody_worker', '--hidden-import', 'wheel_worker',
           '--collect-submodules', 'dns', '--copy-metadata', 'ddddocr',
           '--collect-binaries', 'onnxruntime',
           '--distpath', str(ROOT / 'release' / 'app'),
           '--workpath', str(ROOT / 'build' / 'pyinstaller'), '--specpath', str(ROOT / 'build'),
           str(ROOT / 'main.py')]
subprocess.run(command, cwd=ROOT, check=True)

app = ROOT / 'release' / 'app' / 'Mini Tool.app'
info = app / 'Contents' / 'Info.plist'
with info.open('rb') as file:
    values = plistlib.load(file)
values.update(CFBundleShortVersionString=APP_VERSION, CFBundleVersion=APP_VERSION, LSMinimumSystemVersion='13.0')
with info.open('wb') as file:
    plistlib.dump(values, file)
subprocess.run(['codesign', '--force', '--deep', '--sign', '-', str(app)], check=True)
subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], check=True)

# Keep the extracted directory stable across releases; only the ZIP is versioned.
# Stage a fresh folder so previous results/settings cannot enter the release ZIP.
archive = ROOT / 'release' / f'MiniTool-macOS-{APP_VERSION}.zip'
with tempfile.TemporaryDirectory(prefix='minitool-package-', dir=ROOT / 'build') as temporary:
    package = Path(temporary) / 'MiniTool-macOS'
    package.mkdir()
    subprocess.run(['ditto', str(app), str(package / app.name)], check=True)
    instructions = (ROOT / 'packaging' / 'START-HERE.txt').read_text(encoding='utf-8')
    (package / 'START-HERE.txt').write_text(instructions.replace('{VERSION}', APP_VERSION), encoding='utf-8')
    staged_zip = Path(temporary) / archive.name
    subprocess.run(['ditto', '-c', '-k', '--sequesterRsrc', '--keepParent',
                    str(package), str(staged_zip)], check=True)
    shutil.move(str(staged_zip), str(archive))
print(f'分享封裝：{archive}')
