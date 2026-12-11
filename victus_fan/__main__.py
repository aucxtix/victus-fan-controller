"""CLI entry point for Victus Fan Controller."""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .gui import main as gui_main
from .hardware import discover_system, read_telemetry
from .tray import main as tray_main, notify_existing_instance


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="victus-fan-controller",
        description="Lightweight fan controller and thermal monitor for HP Victus on Linux Mint Cinnamon",
    )
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Start minimized in the Cinnamon system tray",
    )
    parser.add_argument(
        "--tray-show",
        action="store_true",
        help="Start in the Cinnamon system tray with the control window open",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print current fan RPMs, temperatures, mode, and profile, then exit",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    args = parser.parse_args(argv)
    if args.status:
        info = discover_system()
        snap = read_telemetry()
        cpu_s = f"{snap.cpu_temp_c:.1f}°C" if snap.cpu_temp_c is not None else "N/A"
        if snap.gpu_sleeping:
            gpu_s = "Sleeping (D3cold)"
        elif snap.gpu_temp_c is not None:
            gpu_s = f"{snap.gpu_temp_c:.1f}°C"
        else:
            gpu_s = "Idle / Off"
        nvme_s = f"{snap.nvme_temp_c:.1f}°C" if snap.nvme_temp_c is not None else "N/A"
        acpi_s = f"{snap.acpi_temp_c:.1f}°C" if snap.acpi_temp_c is not None else "N/A"
        pwr_s = "AC" if snap.ac_online is True else ("Battery" if snap.ac_online is False else "Unknown")
        print(f"System:   {info.product_name} (Board {info.board_name}) [{pwr_s}]")
        print(f"HP hwmon: {info.hp_hwmon_path or 'Not found'}")
        print(f"Fan 1:    {snap.fan1_rpm} RPM")
        print(f"Fan 2:    {snap.fan2_rpm} RPM")
        print(f"Mode:     {snap.pwm_mode} | Profile: {snap.platform_profile}")
        print(f"Temps:    CPU {cpu_s} | GPU {gpu_s} | NVMe {nvme_s} | ACPI {acpi_s}")
        return 0
    if args.tray:
        return tray_main([])
    if args.tray_show:
        return tray_main(["--show"])
    if notify_existing_instance("SHOW"):
        return 0
    return gui_main()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
