#!/usr/bin/env bash
# Install (or upgrade) Deskline on the laptop (CachyOS / Arch) as system services.
#
#   sudo bash deploy/install.sh            from the project folder, after filling in .env
#
# Read this before running it. What it does, in order:
#   1. Installs system packages: Python, uv, Xvfb, nftables, tmux (the agent's terminal),
#      ACL tools and the browser's libraries.
#   2. Creates two locked-down system users (no login, no sudo, no access to /home):
#        deskline        the brain: holds your keys and the task database
#        deskline-agent  the hands: runs the agent's browser, files and terminal, sees no secret
#   3. Copies the app to /opt/deskline (read-only, owned by root) and installs its Python
#      packages and Chromium there.
#   4. Copies your .env to /etc/deskline/deskline.env, readable only by root and the brain.
#      The hands get /etc/deskline-agent/hands.env with the browser settings only.
#   5. Shared folders: for each folder in SHARES (from .env) and for the phone transfer
#      folders (TRANSFER_DIR, default ~/Deskline/to-phone and ~/Deskline/from-phone), gives
#      deskline-agent access with ACLs and mounts it into the hands' private view of the
#      file system under /srv/deskline. The agent never gets access to the rest of /home.
#   6. Adds a firewall rule (nftables table "deskline_agent") that keeps the agent user off
#      localhost, your home network and your tailnet. Other users are not affected.
#   7. Installs and starts the services: deskline-firewall, deskline-xvfb, deskline-hands,
#      deskline, and deskline-tunnel if ~/.cloudflared/config.yml exists.
#   8. Checks the result: health, the hands' socket, and that the agent user can't read your
#      keys or reach Deskline's own port.
#
# Running it again upgrades the app and restarts the services; your data is kept.
# deploy/uninstall.sh removes the services (and, with --purge, the users and data).
set -euo pipefail

APP_DIR=/opt/deskline
BRAIN_HOME=/var/lib/deskline
HANDS_HOME=/var/lib/deskline-agent
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_DIR=/etc/systemd/system

say() { printf '\n==> %s\n' "$*"; }
fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || fail "run with sudo."
[[ -f "$SRC_DIR/.env" ]] || fail "no .env in $SRC_DIR. Copy .env.example to .env and fill it in."
if ss -Hltn 'sport = :8000' | grep -q . && ! systemctl is-active --quiet deskline; then
  fail "something already listens on port 8000. Stop your development server (uv run deskline) first."
fi

say "1. System packages"
pacman -S --needed --noconfirm python uv nftables xorg-server-xvfb curl acl tmux \
  nss at-spi2-core libcups libxkbcommon libxcomposite libxdamage libxrandr mesa pango alsa-lib

say "2. Users"
make_user() { # name, home
  if ! id "$1" &>/dev/null; then
    useradd --system --create-home --home-dir "$2" --shell /usr/bin/nologin --user-group "$1"
  fi
  chown "$1:$1" "$2"
  chmod 700 "$2"
}
make_user deskline "$BRAIN_HOME"
make_user deskline-agent "$HANDS_HOME"
# The agent must never be in the brain's group: that group can read the keys.
if id -nG deskline-agent | tr ' ' '\n' | grep -qx deskline; then
  fail "deskline-agent is in the deskline group; remove it (gpasswd -d deskline-agent deskline)."
fi

say "3. App, Python packages and Chromium in $APP_DIR"
install -d -m 755 -o root -g root "$APP_DIR"
cp -r "$SRC_DIR/src" "$SRC_DIR/pyproject.toml" "$SRC_DIR/uv.lock" "$SRC_DIR/README.md" \
  "$SRC_DIR/LICENSE" "$APP_DIR/"
# The system Python (not one uv downloads into root's home, which the services can't read).
UV_PROJECT_ENVIRONMENT="$APP_DIR/venv" UV_PYTHON=/usr/bin/python3 UV_PYTHON_DOWNLOADS=never \
  uv sync --project "$APP_DIR" --frozen --no-dev
PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/ms-playwright" "$APP_DIR/venv/bin/playwright" install chromium
chown -R root:root "$APP_DIR"
chmod -R u=rwX,go=rX "$APP_DIR"

say "4. Settings"
install -d -m 750 -o root -g deskline /etc/deskline
install -m 640 -o root -g deskline "$SRC_DIR/.env" /etc/deskline/deskline.env
# Read after deskline.env, so these win over anything in your .env.
cat > /etc/deskline/service.env <<EOF
HANDS_SOCKET=/run/deskline/hands.sock
DATA_DIR=$BRAIN_HOME/data
EOF
chmod 640 /etc/deskline/service.env
chgrp deskline /etc/deskline/service.env
install -d -m 755 -o root -g root /etc/deskline-agent
# Only these browser settings, never anything else from .env.
grep -E '^(WORKER_HEADLESS|WORKER_BROWSER_PATH|WORKER_ALLOW_PRIVATE_HOSTS|UPLOAD_MAX_MB)=' \
  "$SRC_DIR/.env" > /etc/deskline-agent/hands.env || true
chmod 644 /etc/deskline-agent/hands.env
# MCP servers (optional): mcp.json next to .env. It may hold tokens for those servers, so
# only root and the agent's user can read it.
if [[ -f "$SRC_DIR/mcp.json" ]]; then
  python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$SRC_DIR/mcp.json" \
    || fail "mcp.json isn't valid JSON"
  install -m 640 -o root -g deskline-agent "$SRC_DIR/mcp.json" /etc/deskline-agent/mcp.json
  echo "MCP_CONFIG=/etc/deskline-agent/mcp.json" >> /etc/deskline-agent/hands.env
else
  rm -f /etc/deskline-agent/mcp.json
fi
install -m 644 "$SRC_DIR/deploy/firewall.nft" /etc/deskline-agent/firewall.nft
install -m 644 "$SRC_DIR/deploy/tmpfiles.conf" /etc/tmpfiles.d/deskline.conf
systemd-tmpfiles --create /etc/tmpfiles.d/deskline.conf

say "5. Shared folders"
user_name="${SUDO_USER:-root}"
user_home="$(getent passwd "$user_name" | cut -d: -f6)"
env_value() { # the last NAME=value in .env, without quotes
  grep -E "^$1=" "$SRC_DIR/.env" | tail -n 1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' \
    -e "s/^'//" -e "s/'$//"
}
grant() { # folder, rwX or rX: the agent gets access; new files stay yours too
  setfacl -R -m "u:deskline-agent:$2" "$1"
  if [[ $2 == rwX ]]; then
    find "$1" -type d -exec setfacl -m "d:u:deskline-agent:rwX,d:u:$user_name:rwX" {} +
  fi
}
dropin=/etc/systemd/system/deskline-hands.service.d
install -d -m 755 "$dropin"
{
  echo "# Written by deploy/install.sh from SHARES and TRANSFER_DIR in .env."
  echo "[Service]"
  echo "ProtectHome=tmpfs"
} > "$dropin/shares.conf"
hands_shares=""
IFS=';' read -ra share_list <<< "$(env_value SHARES)"
for item in "${share_list[@]}"; do
  item="$(echo "$item" | xargs)"
  [[ -n "$item" ]] || continue
  name="${item%%=*}"; rest="${item#*=}"; mode="${rest##*:}"; path="${rest%:*}"
  [[ "$name" =~ ^[A-Za-z0-9_-]{1,40}$ ]] || fail "bad share name '$name' in SHARES."
  [[ "$mode" == rw || "$mode" == ro ]] || fail "share $name: end it with :rw or :ro."
  [[ "$path" == /* && "$path" != *[[:space:]]* ]] \
    || fail "share $name: the path must be absolute, without spaces."
  [[ -d "$path" ]] || fail "share $name: $path is not a folder."
  if [[ $mode == rw ]]; then grant "$path" rwX; bind=BindPaths; else grant "$path" rX; bind=BindReadOnlyPaths; fi
  install -d -m 755 "/srv/deskline/shared/$name"
  echo "$bind=$path:/srv/deskline/shared/$name" >> "$dropin/shares.conf"
  hands_shares+="$name=/srv/deskline/shared/$name:$mode;"
  echo "  $name: $path ($mode)"
done
transfer="$(env_value TRANSFER_DIR)"
transfer="${transfer:-$user_home/Deskline}"
[[ "$transfer" == /* && "$transfer" != *[[:space:]]* ]] || fail "TRANSFER_DIR must be absolute, without spaces."
for folder in to-phone from-phone; do
  install -d -m 700 -o "$user_name" -g "$(id -gn "$user_name")" "$transfer/$folder"
  grant "$transfer/$folder" rwX
  install -d -m 755 "/srv/deskline/transfer/$folder"
  echo "BindPaths=$transfer/$folder:/srv/deskline/transfer/$folder" >> "$dropin/shares.conf"
done
echo "  phone transfer: $transfer/to-phone and $transfer/from-phone"
{
  echo "Environment=\"SHARES=${hands_shares%;}\""
  echo "Environment=TRANSFER_DIR=/srv/deskline/transfer"
} >> "$dropin/shares.conf"

say "6. Services"
for unit in deskline-firewall deskline-xvfb deskline-hands deskline; do
  install -m 644 "$SRC_DIR/deploy/$unit.service" "$UNIT_DIR/"
done
units=(deskline-firewall deskline-xvfb deskline-hands deskline)

tunnel_config="$user_home/.cloudflared/config.yml"
if [[ -f "$tunnel_config" ]]; then
  tunnel_id="$(awk '/^tunnel:/ {print $2}' "$tunnel_config")"
  creds="$user_home/.cloudflared/$tunnel_id.json"
  [[ -n "$tunnel_id" && -f "$creds" ]] || fail "found $tunnel_config but not its credentials file."
  install -d -m 755 -o root -g root /etc/deskline-tunnel
  install -m 600 -o root -g root "$creds" /etc/deskline-tunnel/tunnel.json
  sed 's|^credentials-file:.*|credentials-file: /run/credentials/deskline-tunnel.service/tunnel.json|' \
    "$tunnel_config" > /etc/deskline-tunnel/config.yml
  chmod 644 /etc/deskline-tunnel/config.yml
  install -m 644 "$SRC_DIR/deploy/deskline-tunnel.service" "$UNIT_DIR/"
  units+=(deskline-tunnel)
else
  echo "No $tunnel_config: skipping the tunnel service."
fi

systemctl daemon-reload
systemctl enable "${units[@]}"
systemctl restart "${units[@]}"

say "7. Checks"
ok=1
for _ in $(seq 30); do
  curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1 && break
  sleep 1
done
if curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then
  echo "OK    Deskline answers on 127.0.0.1:8000"
else
  echo "FAIL  Deskline isn't answering: journalctl -u deskline -n 50"; ok=0
fi
if [[ -S /run/deskline/hands.sock ]]; then
  echo "OK    the hands are listening"
else
  echo "FAIL  no hands socket: journalctl -u deskline-hands -n 50"; ok=0
fi
if sudo -u deskline-agent cat /etc/deskline/deskline.env >/dev/null 2>&1; then
  echo "FAIL  the agent user can read your keys"; ok=0
else
  echo "OK    the agent user can't read your keys"
fi
if sudo -u deskline-agent curl -fsS -m 3 http://127.0.0.1:8000/health >/dev/null 2>&1; then
  echo "FAIL  the agent user can reach Deskline's port"; ok=0
else
  echo "OK    the agent user can't reach localhost"
fi
if [[ -n "$hands_shares" ]] && sudo -u deskline-agent test -r "$user_home"; then
  echo "FAIL  the agent user can read your home folder"; ok=0
fi
if sudo -u deskline-agent curl -fsS -m 5 -o /dev/null https://example.com; then
  echo "OK    the agent user can reach the web"
else
  echo "FAIL  the agent user can't reach the web (DNS or firewall)"; ok=0
fi

echo
if [[ $ok -eq 1 ]]; then
  echo "Done. Logs: journalctl -u deskline -u deskline-hands -f"
else
  echo "Installed, but some checks failed (above)."
  exit 1
fi
