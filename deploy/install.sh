#!/usr/bin/env bash
# Install Handover on the laptop (CachyOS / Arch) as a sandboxed system service.
#
#   sudo bash deploy/install.sh         from the project folder, after filling in .env
#
# What it does:
#   - creates a locked-down system user "handover" (no login, no sudo, own home)
#   - copies the app to /opt/handover and your .env to /etc/handover/handover.env
#   - installs Python packages and the browser for that user only
#   - starts a virtual screen (Xvfb :99) and the Handover service on it
#
# Not tested on CachyOS yet: read it before running, and report any errors.
set -euo pipefail

APP_DIR=/opt/handover
DATA_DIR=/var/lib/handover
ENV_FILE=/etc/handover/handover.env
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo." >&2
  exit 1
fi
if [[ ! -f "$SRC_DIR/.env" ]]; then
  echo "No .env in $SRC_DIR. Copy .env.example to .env and fill it in first." >&2
  exit 1
fi

echo "==> System packages"
pacman -S --needed --noconfirm python uv xorg-server-xvfb nss at-spi2-core libcups \
  libxkbcommon libxcomposite libxdamage libxrandr mesa pango alsa-lib

echo "==> Service user"
if ! id handover &>/dev/null; then
  useradd --system --create-home --home-dir "$DATA_DIR" --shell /usr/bin/nologin handover
fi
chmod 700 "$DATA_DIR"

echo "==> App files"
install -d -m 755 "$APP_DIR"
cp -r "$SRC_DIR/src" "$SRC_DIR/pyproject.toml" "$SRC_DIR/uv.lock" "$SRC_DIR/README.md" \
  "$SRC_DIR/LICENSE" "$SRC_DIR/.python-version" "$APP_DIR/"
chown -R root:root "$APP_DIR"
# The virtual environment lives in the service user's home, so the app code stays read-only.
install -d -m 750 -o root -g handover /etc/handover
install -m 640 -o root -g handover "$SRC_DIR/.env" "$ENV_FILE"

echo "==> Python packages and browser (as the handover user)"
sudo -u handover -H env UV_PROJECT_ENVIRONMENT="$DATA_DIR/venv" \
  uv sync --project "$APP_DIR" --frozen --no-dev
sudo -u handover -H env UV_PROJECT_ENVIRONMENT="$DATA_DIR/venv" \
  uv run --project "$APP_DIR" --frozen --no-dev playwright install chromium

echo "==> Services"
install -m 644 "$SRC_DIR/deploy/handover-xvfb.service" /etc/systemd/system/
install -m 644 "$SRC_DIR/deploy/handover.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now handover-xvfb.service handover.service

echo
echo "Done. Check it with:  systemctl status handover   and   journalctl -u handover -f"
echo "Health check:         curl http://127.0.0.1:8000/health"
