# Victus Fan Controller for Linux Mint Cinnamon

A lightweight, low-overhead GTK3 Control Center and Cinnamon `XApp.StatusIcon` tray applet built for **Victus by HP Gaming Laptop 15-fa2xxx (Board `8DCD`)** on Linux Mint Cinnamon.

## Key Capabilities & System Asset Design

- **Ultra-Low Overhead**: Caches sysfs sensor paths after discovery, pauses chart redraws when hidden in the tray, defaults to a 3s poll interval (configurable 1–10s), and uses single-instance Unix socket IPC so launching the app twice focuses the existing window instead of duplicating processes.
- **D3cold NVIDIA GPU Sleep Protection**: Checks PCI `power/runtime_status` before calling `nvidia-smi`, so a sleeping RTX 3050 is never woken up just to read a temperature.
- **Power-Aware Cooling**: Detects AC vs Battery (`ADP1`) and softens fan aggressiveness automatically on battery when enabled.
- **Adjustable Temperature-vs-Cooling Curve**:
  - Interactive drag-and-drop curve graph (**Balanced**, **Performance**, and **Max Boost** thresholds + hysteresis band + live temperature marker)
  - Adjustable spinbuttons, **Idle Tier** (`Quiet` vs `Cool` palm-rest airflow), **Trigger Sensor** (`Max CPU/GPU`, `CPU`, `GPU`, `NVMe`), **Hysteresis**, and **Min Hold**
  - One-click presets: **Silent**, **Cool Desk**, **Balanced**, **Gaming**
- **Accessible Interface**: Keyboard shortcuts (`Ctrl+1/2/3` tabs, `Ctrl+A` Auto, `Ctrl+S` Smart Curve, `Ctrl+B` Max Boost, `Esc` Hide to Tray, `Ctrl+Q` Quit) and `Atk` accessible labels/descriptions.

## Run Immediately

```bash
cd /home/furatixx/Desktop/ANtigra/victus-fan-controller

# Print live hardware status
python3 -m victus_fan --status

# Open the Control Center GUI
python3 -m victus_fan

# Run minimized in the Cinnamon panel tray
python3 -m victus_fan --tray
```

## Full Cinnamon System Integration

Installs the `pkexec` PolicyKit rule, `/opt/victus-fan-controller`, Cinnamon Menu entry, and tray autostart:

```bash
cd /home/furatixx/Desktop/ANtigra/victus-fan-controller
sudo ./install.sh
```

Uninstall anytime:

```bash
sudo ./uninstall.sh
```
