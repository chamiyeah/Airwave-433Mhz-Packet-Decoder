#!/bin/sh
set -eu

APP_DIR=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
PYTHON="$APP_DIR/.venv/bin/python"

if [ "$(id -u)" -eq 0 ]; then
    printf 'Run Airwave as your regular user, without sudo.\n' >&2
    exit 1
fi

if [ ! -x "$PYTHON" ]; then
    printf 'Airwave is not installed here. Run sudo ./install.sh first.\n' >&2
    exit 1
fi

if ! command -v rtl_433 >/dev/null 2>&1; then
    printf 'rtl_433 was not found on PATH. Install rtl_433 and try again.\n' >&2
    exit 1
fi

HOST=${AIRWAVE_HOST:-127.0.0.1}
PORT=${AIRWAVE_PORT:-8000}

printf 'Airwave is starting at http://%s:%s\n' "$HOST" "$PORT"
exec "$PYTHON" -m uvicorn app:app --app-dir "$APP_DIR" --host "$HOST" --port "$PORT" "$@"