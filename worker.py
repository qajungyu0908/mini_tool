"""Isolated registration process. stdout contains JSON events only."""
import argparse
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from mini_core.app_paths import DATA_ROOT, results_directory
from mini_core.reports import ReportWriter

ROOT = DATA_ROOT
MAX_WORKERS = 10
EMIT_LOCK = threading.Lock()
PROCESS_STARTED = time.perf_counter()


def emit(kind, **data):
    if kind in ('done', 'error'):
        data.setdefault('elapsed_seconds', round(time.perf_counter() - PROCESS_STARTED, 2))
    with EMIT_LOCK:
        print(json.dumps({"type": kind, **data}, ensure_ascii=False), flush=True)


def count_value(value):
    number = int(value)
    if not 1 <= number <= 1000:
        raise argparse.ArgumentTypeError("數量必須為 1～1000")
    return number


def safe_error(exc):
    # Redact secrets from all API and network error summaries.
    message = str(exc).split("Call log:")[0].strip()
    for key, value in os.environ.items():
        if value and len(value) >= 4 and any(x in key for x in ("PASSWORD", "TOKEN", "SECRET", "GOOGLE_CODE")):
            message = message.replace(value, "••••••")
    return message[:800] or type(exc).__name__


def run_batch(count, operation, save, stopped, event_callback=None):
    """Bound outstanding work to ten and drain running tasks before returning."""
    send = event_callback or emit
    success = failed = submitted = completed = 0
    halt = False
    def timed_operation(index):
        started = time.perf_counter()
        try:
            result = operation(index)
        except Exception as exc:
            result = dict(index=index, account="", password="", status="待確認", message=safe_error(exc))
        result.setdefault('elapsed_seconds', round(time.perf_counter() - started, 2))
        return result
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        pending = {}

        def progress():
            send("progress", total=count, submitted=submitted, completed=completed,
                 active=len(pending), success=success, failed=failed,
                 stopping=halt or stopped.is_set())

        def fill():
            nonlocal submitted
            while len(pending) < MAX_WORKERS and submitted < count and not halt and not stopped.is_set():
                submitted += 1
                pending[executor.submit(timed_operation, submitted)] = submitted

        fill()
        progress()
        while pending:
            finished, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            for future in finished:
                index = pending.pop(future)
                try:
                    result = future.result()
                except Exception as exc:
                    result = dict(index=index, account="", password="", status="待確認", message=safe_error(exc))
                # Only this coordinating thread writes CSV and stdout.
                save(result)
                send("result", **result)
                completed += 1
                if result["status"] == "成功":
                    success += 1
                else:
                    failed += 1
                    halt = True
            if finished:
                fill()
                progress()
    return success, failed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env", choices=["sit", "qat"], required=True)
    parser.add_argument("--mode", choices=["email", "phone"], required=True)
    parser.add_argument("--count", type=count_value, required=True)
    args = parser.parse_args()
    stopped = threading.Event()

    def listen():
        for line in sys.stdin:
            if line.strip() == "stop":
                stopped.set()
                break

    threading.Thread(target=listen, daemon=True).start()
    from mini_core.settings import configure_environment
    from mini_core.registration import RegistrationService

    config = configure_environment(args.env)
    runtime = ROOT / ".runtime" / args.env
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    emit("log", message=f"開始執行，環境 : {args.env.upper()}")
    service = RegistrationService(config, args.mode, runtime)
    results = results_directory(ROOT)
    path = results / f"registration_{args.env}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.csv"
    fields = ["index", "environment", "mode", "country_code", "member_id", "account", "password", "status", "message", "elapsed_seconds"]
    # Exclusive creation and owner-only permissions: CSV contains account passwords.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8-sig", newline="") as output:
        writer = ReportWriter(output, fields)
        writer.writeheader()
        output.flush()
        emit("file", path=str(path))

        def save(row):
            writer.writerow({**row, "environment": args.env, "mode": args.mode})
            output.flush()
            os.fsync(output.fileno())

        def operation(index):
            account = service.new_account()
            country_code = service.country_code if args.mode == "phone" else ""
            try:
                profile = service.register(account, include_profile=True)
                return dict(index=index, country_code=country_code, member_id=str(profile['id']), account=account, password=service.password, status="成功", message="註冊成功")
            except Exception as exc:
                return dict(index=index, country_code=country_code, account=account, password=service.password, status="待確認", message=safe_error(exc))

        success, failed = run_batch(args.count, operation, save, stopped)
        emit("done", success=success, failed=failed, stopped=stopped.is_set(), total=args.count)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        emit("error", message=safe_error(exc))
        sys.exit(1)
