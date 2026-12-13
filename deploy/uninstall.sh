#!/usr/bin/env bash
# Remove Deskline's services, firewall rule and settings.
#
#   sudo bash deploy/uninstall.sh            keeps the users, the app and the task history
#   sudo bash deploy/uninstall.sh --purge    also deletes them (task history, browser profile)
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }

units=(deskline-tunnel deskline deskline-hands deskline-xvfb deskline-firewall)
for unit in "${units[@]}"; do
  systemctl disable --now "$unit.service" 2>/dev/null || true
  rm -f "/etc/systemd/system/$unit.service"
done
systemctl daemon-reload
nft delete table inet deskline_agent 2>/dev/null || true
rm -f /etc/tmpfiles.d/deskline.conf
rm -rf /run/deskline /etc/deskline /etc/deskline-agent /etc/deskline-tunnel

if [[ "${1:-}" == "--purge" ]]; then
  userdel deskline-agent 2>/dev/null || true
  userdel deskline 2>/dev/null || true
  rm -rf /var/lib/deskline /var/lib/deskline-agent /opt/deskline
  echo "Removed Deskline, its users and all its data."
else
  echo "Removed the services. Kept /opt/deskline, /var/lib/deskline* and the users."
fi
