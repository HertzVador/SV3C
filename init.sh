#!/usr/bin/env bash
set -euo pipefail

VENV_DIR="venv"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
cd "$SCRIPT_DIR"

create_venv() {
    echo "Creating Python virtual environment in $VENV_DIR..."
    python3 -m venv "$VENV_DIR"
    "$VENV_DIR/bin/python" -m pip install --upgrade pip wheel setuptools
}

install_requirements() {
    echo "Ensuring required packages are installed in $VENV_DIR..."
    if ! "$VENV_DIR/bin/python" -c "import cv2" >/dev/null 2>&1; then
        "$VENV_DIR/bin/python" -m pip install opencv-python
    fi
}

if [ ! -d "$VENV_DIR" ]; then
    create_venv
fi
install_requirements

activate_venv() {
    # shellcheck disable=SC1090
    source "$VENV_DIR/bin/activate"
}

if [ "${BASH_SOURCE[0]}" != "$0" ]; then
    activate_venv
    echo "Activated virtual environment: $VENV_DIR"
else
    echo "Virtual environment ready in $VENV_DIR."
    echo "Starting a new shell with it activated. Use 'exit' to return."
    exec bash --rcfile <(printf 'source "%s"\n' "$SCRIPT_DIR/$VENV_DIR/bin/activate")
fi
