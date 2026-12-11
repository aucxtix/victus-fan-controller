# Linux Fan Controller (`victus-fan-controller`)

A lightweight, low-overhead **GTK3 Control Center** and **System Tray Applet** for controlling fan speeds, thermal profiles, and live temperature-vs-cooling curves on Linux laptops and desktops.

Designed to be an asset to your system rather than a background burden: zero pip dependencies, cached `sysfs` reads, single-instance IPC, battery-aware cooling, and D3cold GPU sleep protection.

---

## Features

- **Universal `hwmon` & Firmware Auto-Detection**:
  - Automatically discovers controllable `hwmon` fan drivers across laptops and desktops (`hp-wmi` for HP Victus/Omen, `thinkpad`, `dell_smm`, `asus`, `asus_ec_sensors`, `nct6775`, `it87`, `corsaircpro`, and more).
  - Supports **Manual PWM (`0–100%`)** whenever your kernel driver exposes `pwm1` / `pwm2`, and automatically adapts to **Firmware `Auto` / `Max Boost` + ACPI `platform_profile`** (`low-power`, `quiet`, `cool`, `balanced`, `balanced-performance`, `performance`) on laptops that manage curves in firmware.
- **Adjustable Temperature-vs-Fan Curve**:
  - Interactive drag-and-drop curve graph (drag either 5-point PWM % handles or thermal tier & boost handles).
  - Fine-grained spinbutton controls, selectable trigger sensor (`Max(CPU, GPU)`, `CPU`, `GPU`, `NVMe`), configurable hysteresis (`°C`), and minimum boost hold time (`s`) to stop rapid fan revving.
  - Built-in presets: **Silent**, **Cool Desk**, **Balanced**, **Gaming**.
- **Low-Overhead System Asset**:
  - **D3cold GPU Sleep Guard**: Checks PCI `power/runtime_status` before querying `nvidia-smi`, so a sleeping discrete GPU on hybrid laptops is never woken up just to read a temperature. Also reads AMD (`amdgpu`) and Intel/Nouveau (`xe`, `nouveau`, `radeon`) GPU `hwmon` sensors directly.
  - **Power-Aware Cooling**: Detects AC vs Battery (`Mains` power supply) and softens fan aggressiveness on battery.
  - **Cached `sysfs` Paths & Smart Redraws**: Caches sensor paths after discovery, skips chart redraws when hidden in the tray, and supports `1–10s` poll intervals (`3s` default).
  - **Single-Instance IPC**: Launching the app while the tray is running focuses the existing window instead of spawning duplicate processes.
- **Cross-Desktop Tray & Accessibility**:
  - Native `XApp.StatusIcon` support on Cinnamon/MATE and automatic `AyatanaAppIndicator3` fallback on GNOME, XFCE, and KDE.
  - Keyboard shortcuts (`Ctrl+1/2/3` tabs, `Ctrl+A` Auto, `Ctrl+S` Smart Curve, `Ctrl+B` Max Boost, `Esc` Hide to Tray, `Ctrl+Q` Quit) and `Atk` screen-reader metadata.

---

## Prerequisites

Uses your distribution's built-in Python 3 and GTK3 packages—no `pip` environment required.

**Linux Mint / Ubuntu / Debian**
```bash
sudo apt update
sudo apt install python3-gi gir1.2-gtk-3.0 python3-cairo gir1.2-notify-0.7
# Optional tray backends (Mint Cinnamon/MATE uses XApp; GNOME/XFCE/KDE uses Ayatana):
sudo apt install gir1.2-xapp-1.0 gir1.2-ayatanaappindicator3-0.1
```

**Fedora**
```bash
sudo dnf install python3-gobject gtk3 python3-cairo libnotify libayatana-appindicator-gtk3
```

**Arch Linux**
```bash
sudo pacman -S python-gobject gtk3 python-cairo libnotify libayatana-appindicator
```

*(Note: On desktop motherboards using SuperIO chips like `nct6775` or `it87`, make sure the appropriate kernel sensor driver is loaded via `sudo sensors-detect` from `lm-sensors`.)*

---

## Quick Start

### Run without installing
```bash
git clone https://github.com/aucxtix/victus-fan-controller.git
cd victus-fan-controller

# Print detected hardware, fan RPMs, and temperatures
python3 -m victus_fan --status

# Launch the Control Center GUI
python3 -m victus_fan

# Start minimized in the system tray
python3 -m victus_fan --tray
```

*(Running uninstalled will prompt via `pkexec` when changing hardware fan modes or firmware profiles.)*

### System-wide installation (recommended)
Installs `/opt/victus-fan-controller`, `/usr/local/libexec/victus-fan-ctl`, a PolicyKit rule (`com.victus.fancontrol.policy`) for passwordless active-desktop switching, an application menu entry, and tray autostart:

```bash
chmod +x install.sh uninstall.sh bin/victus-fan-ctl
sudo ./install.sh
```

To uninstall everything cleanly:
```bash
sudo ./uninstall.sh
```

---

## CLI & Keyboard Reference

| Command | Action |
|---|---|
| `victus-fan-controller` | Open the Control Center GUI (or focus existing instance) |
| `victus-fan-controller --tray` | Start minimized in the system tray |
| `victus-fan-controller --tray-show` | Start in the system tray with the window open |
| `victus-fan-controller --status` | Print detected hardware, RPMs, mode, profile, and temps |

**Shortcuts inside the window:** `Ctrl+1` Control · `Ctrl+2` Fan Curve · `Ctrl+3` System · `Ctrl+A` Auto · `Ctrl+S` Smart Curve · `Ctrl+B` Max Boost · `Esc` Hide to Tray · `Ctrl+Q` Quit.

---

## Testing

```bash
python3 -m unittest discover -s tests -v
```
