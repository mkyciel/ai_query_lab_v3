#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if ! command -v python3 >/dev/null 2>&1 || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    printf '%s\n' '请安装 Python 3.9 或更高版本，再运行 ./start_lab.sh。' >&2
    exit 1
fi

if ! python3 -c 'import sqlite3, sqlglot, openpyxl' >/dev/null 2>&1; then
    printf '%s\n' '请先运行 python3 -m pip install -r requirements.txt，并确认 Python 支持 SQLite。' >&2
    exit 1
fi

if [[ ! -r data/business/lending_v2.db ]]; then
    printf '%s\n' '找不到可读的模拟数据库 data/business/lending_v2.db，请检查项目文件。' >&2
    exit 1
fi

exec env PYTHONPATH=src python3 src/app.py "$@"
