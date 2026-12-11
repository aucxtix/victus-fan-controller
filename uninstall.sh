#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Please run with sudo: sudo $0" >&2
    exit 1
fi

echo "Removing Victus Fan Controller..."
rm -f /usr/local/libexec/victus-fan-ctl
rm -f /usr/share/polkit-1/actions/com.victus.fancontrol.policy
rm -f /usr/local/bin/victus-fan-controller
rm -f /usr/local/bin/victus-fan-tray
rm -f /usr/share/applications/victus-fan-controller.desktop
rm -rf /opt/victus-fan-controller

if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    USER_HOME="$(getent passwd "$SUDO_USER" | cut -d: -f6)"
    rm -f "$USER_HOME/.config/autostart/victus-fan-tray.desktop"
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications || true
fi

echo "Uninstalled cleanly."
