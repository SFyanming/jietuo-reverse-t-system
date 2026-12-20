#!/bin/bash
# 解套做T系统 · 分钟级监测守护进程保活
# 每 2 分钟由 crontab 调用：若监测进程不在则拉起；已运行则什么都不做。
# 这样即使监测进程因 SSH 会话拆除等原因退出，也能在 2 分钟内自愈。
PROJ=/home/ubuntu/jietuo/jietuo_dt_system
LOG=/home/ubuntu/jietuo/monitor.log
cd "$PROJ" || exit 1

# 精确匹配 python3 启动的监测进程（避免匹配到本脚本自身）
if pgrep -f "python3.*watch_monitor.py run" > /dev/null 2>&1; then
    exit 0
fi

# 不在 → 用 setsid 彻底脱离会话拉起，避免被 SSH 拆除连带终止
setsid nohup python3 -u watch_monitor.py run >> "$LOG" 2>&1 < /dev/null &
disown
echo "[$(date '+%Y-%m-%d %H:%M:%S')] keepalive：监测进程未运行，已拉起" >> "$LOG"
exit 0
