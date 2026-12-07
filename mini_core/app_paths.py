"""Keep user configuration outside the packaged and signed application."""
import os
from pathlib import Path
import sys

from dotenv import dotenv_values, set_key
from filelock import FileLock

SOURCE_ROOT = Path(__file__).resolve().parent.parent
BUNDLED = bool(getattr(sys, 'frozen', False))
RESOURCE_ROOT = Path(getattr(sys, '_MEIPASS', SOURCE_ROOT))
DATA_ROOT = (Path(os.environ['MINITOOL_DATA_DIR']).expanduser().resolve()
             if os.environ.get('MINITOOL_DATA_DIR') else
             (Path.home() / 'Library' / 'Application Support' / 'MiniTool' if BUNDLED else SOURCE_ROOT))


def ensure_user_settings():
    DATA_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not BUNDLED:
        return
    with FileLock(str(DATA_ROOT / '.settings-init.lock')):
        names = ['.env.sit', '.env.qat']
        if (RESOURCE_ROOT / '.env.stock.sit').is_file() or (RESOURCE_ROOT / '.env.stock.example').is_file():
            names.append('.env.stock.sit')
        for name in names:
            bundled = RESOURCE_ROOT / name
            template = '.env.stock.example' if name == '.env.stock.sit' else '.env.example'
            defaults = bundled if bundled.is_file() else RESOURCE_ROOT / template
            destination = DATA_ROOT / name
            try:
                descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                # Upgrade old blank templates while preserving configured values.
                current = dotenv_values(destination, interpolate=False)
                seeded = dotenv_values(defaults, interpolate=False)
                # Upgrade the previously shipped exchange account password.
                if name in ('.env.sit', '.env.qat') and current.get('REGISTER_PASSWORD') == 'abc123' and seeded.get('REGISTER_PASSWORD') == 'qa0000':
                    set_key(str(destination), 'REGISTER_PASSWORD', 'qa0000', quote_mode='always')
                for key, value in dotenv_values(defaults, interpolate=False).items():
                    if value and not current.get(key):
                        set_key(str(destination), key, value, quote_mode='always')
                destination.chmod(0o600)
            else:
                with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
                    file.write(defaults.read_text(encoding='utf-8'))


def worker_arguments(arguments):
    if BUNDLED:
        return ['--worker', Path(arguments[1]).stem, *arguments[2:]]
    return arguments


def results_directory(source_root=None):
    if os.environ.get('MINITOOL_DATA_DIR'):
        root = Path(os.environ['MINITOOL_DATA_DIR']).expanduser().resolve()
    elif BUNDLED:
        # Keep reports beside the .app, outside its signed contents.
        executable = Path(sys.executable).resolve()
        bundle = next(parent for parent in executable.parents if parent.suffix == '.app')
        root = bundle.parent
    else:
        root = Path(source_root) if source_root is not None else SOURCE_ROOT
    folder = root / 'results'
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder
