#!/usr/bin/env bash
# 微信桥 hook 监督脚本（参照 QQ 桥模式）：确保 poll 进程存活，输出 pending 数。
# hook 每 5 秒调用一次；pending>0 时由 hook 唤醒 agent 处理 data/inbox.jsonl。
set -u
ROOT="$(cd "$(dirname "$0")" && pwd)"
DATA="$ROOT/data"
mkdir -p "$DATA"
PID_FILE="$DATA/gateway.pid"

alive() {
  [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE" 2>/dev/null)" 2>/dev/null
}

if [ -f "$DATA/session.json" ] && ! alive; then
  # pid 过期时先找真实进程，避免重复启动
  real_pid="$(pgrep -f 'ilink_own\.py poll' | head -1 || true)"
  if [ -n "$real_pid" ]; then
    echo "$real_pid" > "$PID_FILE"
  else
    setsid "$ROOT/venv/bin/python" "$ROOT/ilink_own.py" poll \
      >> "$DATA/gateway.log" 2>&1 < /dev/null &
    echo $! > "$PID_FILE"
  fi
fi

pending=0
if [ -f "$DATA/inbox.jsonl" ]; then
  pending="$(grep -c '"status": "pending"' "$DATA/inbox.jsonl" || true)"
fi
echo "pending=$pending"
