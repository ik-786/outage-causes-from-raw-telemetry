#!/bin/bash
# Reference solution: installs the program at /app/find_causes.py.
set -euo pipefail
APP_DIR="${APP_DIR:-/app}"
cp "$(dirname "$0")/find_causes.py" "$APP_DIR/find_causes.py"
