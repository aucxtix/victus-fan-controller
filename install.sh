#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Please run with sudo: sudo $0" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="/opt/victus-fan-controller"

echo "Installing Victus Fan Controller..."

# 1. Install privileged sysfs helper and PolicyKit policy
install -d -m 0755 /usr/local/libexec
install -m 0755 -o root -g root "$SCRIPT_DIR/bin/victus-fan-ctl" /usr/local/libexec/victus-fan-ctl

install -d -m 0755 /usr/share/polkit-1/actions
install -m 0644 -o root -g root "$SCRIPT_DIR/polkit/com.victus.fancontrol.policy" /usr/share/polkit-1/actions/com.victus.fancontrol.policy

# 2. Install Python package to /opt/victus-fan-controller (excluding __pycache__)
rm -rf "$APP_DIR"
install -d -m 0755 "$APP_DIR/victus_fan"
install -m 0644 "$SCRIPT_DIR"/victus_fan/*.py "$APP_DIR/victus_fan/"
python3 -m compileall -q "$APP_DIR/victus_fan"
chmod -R a+rX "$APP_DIR"

# 3. Create CLI/GUI/Tray wrappers in /usr/local/bin
cat > /usr/local/bin/victus-fan-controller <<'EOF'
#!/usr/bin/env bash
PYTHONPATH=/opt/victus-fan-controller exec /usr/bin/python3 -m victus_fan "$@"
EOF
chmod 0755 /usr/local/bin/victus-fan-controller

cat > /usr/local/bin/victus-fan-tray <<'EOF'
#!/usr/bin/env bash
PYTHONPATH=/opt/victus-fan-controller exec /usr/bin/python3 -m victus_fan --tray "$@"
EOF
chmod 0755 /usr/local/bin/victus-fan-tray

# 4. Install Cinnamon application launcher
install -m 0644 "$SCRIPT_DIR/desktop/victus-fan-controller.desktop" /usr/share/applications/victus-fan-controller.desktop
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications || true
fi

# 5. Enable Cinnamon tray autostart for invoking desktop user
if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
    USER_HOME="$(getent passwd "$SUDO_USER" | cut -d: -f6)"
    if [[ -n "$USER_HOME" && -d "$USER_HOME" ]]; then
        AUTOSTART_DIR="$USER_HOME/.config/autostart"
        install -d -m 0755 -o "$SUDO_USER" -g "$SUDO_USER" "$AUTOSTART_DIR"
        install -m 0644 -o "$SUDO_USER" -g "$SUDO_USER" "$SCRIPT_DIR/desktop/victus-fan-tray.desktop" "$AUTOSTART_DIR/victus-fan-tray.desktop"
        echo "Autostart enabled at: $AUTOSTART_DIR/victus-fan-tray.desktop"
    fi
fi

echo "Done! Launch 'Victus Fan Controller' from the Cinnamon Menu or run 'victus-fan-controller'."
