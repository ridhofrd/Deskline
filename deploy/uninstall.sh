#!/usr/bin/env bash
# Remove Deskline's services, firewall rule and settings.
#
#   sudo bash deploy/uninstall.sh            keeps the users, the app and the task history
#   sudo bash deploy/uninstall.sh --purge    also deletes them (task history, browser profile)
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }

# Take back the access the installer gave the agent to your folders.
shares=/etc/systemd/system/deskline-hands.service.d/shares.conf
if [[ -f $shares ]]; then
  sed -n 's/^Bind\(ReadOnly\)\{0,1\}Paths=\([^:]*\):.*/\2/p' "$shares" | while read -r folder; do
    setfacl -R -x u:deskline-agent "$folder" 2>/dev/null || true
    find "$folder" -type d -exec setfacl -x d:u:deskline-agent {} + 2>/dev/null || true
  done
fi
rm -rf /etc/systemd/system/deskline-hands.service.d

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
