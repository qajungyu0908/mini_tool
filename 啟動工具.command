#!/bin/zsh
set -e
cd -- "${0:A:h}"
if [[ ! -x .venv/bin/python ]]; then
    python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import PySide6, requests, dotenv, filelock, dns.resolver, ddddocr, onnxruntime, PIL, numpy, cv2' >/dev/null 2>&1; then
    .venv/bin/python -m pip install -r requirements.txt
fi
umask 077
mkdir -p .runtime
launch_log="$PWD/.runtime/launch.log"
# Detach from this terminal and redirect every standard stream before it exits.
nohup "$PWD/.venv/bin/python" "$PWD/main.py" </dev/null >>"$launch_log" 2>&1 &!
tool_pid=$!
sleep 1
if ! kill -0 "$tool_pid" 2>/dev/null; then
    print -u2 -- "小工具啟動失敗，請查看：$launch_log"
    exit 1
fi
exit 0
