#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

TARGET_BIN_DIR="${HOME}/.local/bin"
TARGET_LIB_DIR="${HOME}/.local/lib/iosrun"
TARGET_BIN="${TARGET_BIN_DIR}/iosrun"

mkdir -p "$TARGET_BIN_DIR"
mkdir -p "$TARGET_LIB_DIR"

if [ ! -f "$SCRIPT_DIR/iosrun.py" ]; then
    echo "❌ Missing iosrun.py next to deploy.sh" >&2
    exit 1
fi

cp "$SCRIPT_DIR/iosrun.py" "$TARGET_LIB_DIR/iosrun.py"

rm -f "$TARGET_BIN"
cat >"$TARGET_BIN" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${IOSRUN_PYTHON:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
	echo "❌ python3 not found. Install Python 3 or set IOSRUN_PYTHON." >&2
	exit 127
fi

LIB_DIR="${HOME}/.local/lib/iosrun"
exec "$PYTHON_BIN" "$LIB_DIR/iosrun.py" "$@"
EOF
chmod +x "$TARGET_BIN"

echo "$TARGET_BIN"
