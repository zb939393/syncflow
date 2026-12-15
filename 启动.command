#!/bin/bash
# SyncFlow macOS / Linux 启动脚本
# 首次使用请在终端执行：chmod +x 启动.command
cd "$(dirname "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "未找到 python3，请先安装 Python 3.10 或更高版本：https://www.python.org/downloads/macos/"
  exit 1
fi

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Python 版本过低，需要 3.10 或更高版本。"
  exit 1
fi

python3 main.py
