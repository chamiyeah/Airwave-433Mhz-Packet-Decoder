#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ] && [ -z "${AIRWAVE_INSTALL_DIR:-}" ]; then
    printf 'Run the installer with sudo: sudo ./install.sh\n' >&2
    exit 1
fi

SOURCE_DIR=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
INSTALL_DIR=${AIRWAVE_INSTALL_DIR:-/opt/airwave}

if [ -n "${PYTHON_BIN:-}" ]; then
    PYTHON=${PYTHON_BIN}
elif [ -n "${SUDO_USER:-}" ]; then
    PYTHON=$(sudo -u "$SUDO_USER" -H sh -c 'command -v python3' 2>/dev/null || true)
    PYTHON=${PYTHON:-python3}
else
    PYTHON=python3
fi

if ! command -v "$PYTHON" >/dev/null 2>&1; then
    printf 'Python 3.10+ was not found. Set PYTHON_BIN to a supported interpreter.\n' >&2
    exit 1
fi

if ! "$PYTHON" -c 'import sys; raise SystemExit(sys.version_info < (3, 10))'; then
    printf 'Airwave requires Python 3.10 or newer.\n' >&2
    exit 1
fi

for file in app.py index.html requirements.txt start.sh; do
    if [ ! -f "$SOURCE_DIR/$file" ]; then
        printf 'Release is incomplete: missing %s\n' "$file" >&2
        exit 1
    fi
done

install -d -m 755 "$INSTALL_DIR" "$INSTALL_DIR/src/screenshots"
install -m 644 "$SOURCE_DIR/app.py" "$SOURCE_DIR/index.html" "$SOURCE_DIR/requirements.txt" "$SOURCE_DIR/README.md" "$INSTALL_DIR/"
install -m 755 "$SOURCE_DIR/start.sh" "$INSTALL_DIR/start.sh"
if [ -f "$SOURCE_DIR/VERSION" ]; then
    install -m 644 "$SOURCE_DIR/VERSION" "$INSTALL_DIR/VERSION"
fi

if [ -f "$SOURCE_DIR/src/screenshots/Screenshot 1.jpg" ]; then
    install -m 644 "$SOURCE_DIR/src/screenshots/Screenshot 1.jpg" "$INSTALL_DIR/src/screenshots/Screenshot 1.jpg"
fi

"$PYTHON" -m venv "$INSTALL_DIR/.venv"
"$INSTALL_DIR/.venv/bin/python" -m pip install --disable-pip-version-check -r "$INSTALL_DIR/requirements.txt"

printf '\nAirwave installed in %s\n' "$INSTALL_DIR"
if ! command -v rtl_433 >/dev/null 2>&1; then
    printf 'Warning: rtl_433 is not on this installer PATH. Install it and ensure it is available when starting Airwave.\n'
fi
printf 'Run it as your regular user: cd %s && ./start.sh\n' "$INSTALL_DIR"