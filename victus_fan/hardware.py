"""Hardware discovery, lightweight telemetry reading, and safe fan/profile actuation."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

SYS_HWMON = Path("/sys/class/hwmon")
SYS_THERMAL = Path("/sys/class/thermal")
SYS_DMI = Path("/sys/class/dmi/id")
SYS_POWER_SUPPLY = Path("/sys/class/power_supply")
SYS_PCI = Path("/sys/bus/pci/devices")
ACPI_PLATFORM_PROFILE = Path("/sys/firmware/acpi/platform_profile")
ACPI_PLATFORM_CHOICES = Path("/sys/firmware/acpi/platform_profile_choices")
HP_WMI_PROFILE_DIR = Path("/sys/devices/platform/hp-wmi/platform-profile/platform-profile-0")

INSTALLED_HELPER = Path("/usr/local/libexec/victus-fan-ctl")
LOCAL_HELPER = Path(__file__).resolve().parent.parent / "bin" / "victus-fan-ctl"

PWM_MODE_TO_NAME = {0: "max", 1: "manual", 2: "auto"}
NAME_TO_PWM_MODE = {"max": 0, "manual": 1, "auto": 2}
VALID_PROFILES = ("quiet", "cool", "balanced", "performance")


@dataclass
class SystemInfo:
    vendor: str
    product_name: str
    board_name: str
    hp_hwmon_path: Optional[Path]
    manual_pwm_supported: bool
    profile_choices: list[str]
    helper_installed: bool


@dataclass
class TelemetrySnapshot:
    timestamp: float
    fan1_rpm: Optional[int]
    fan2_rpm: Optional[int]
    acpi_fan_rpm: Optional[int]
    pwm_mode: str  # "auto" | "max" | "manual" | "unknown"
    pwm1_pct: Optional[int]
    pwm2_pct: Optional[int]
    platform_profile: str
    cpu_temp_c: Optional[float]
    gpu_temp_c: Optional[float]
    nvme_temp_c: Optional[float]
    acpi_temp_c: Optional[float]
    ac_online: Optional[bool] = None
    gpu_sleeping: bool = False
    core_temps_c: dict[str, float] = field(default_factory=dict)

    @property
    def max_cpu_gpu_temp(self) -> Optional[float]:
        vals = [v for v in (self.cpu_temp_c, self.gpu_temp_c) if v is not None]
        return max(vals) if vals else None


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _read_int(path: Path) -> Optional[int]:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def find_hwmon_by_name(target_name: str, hwmon_root: Path = SYS_HWMON) -> Optional[Path]:
    """Locate the first hwmon directory whose `name` file matches target_name."""
    if not hwmon_root.exists():
        return None
    for entry in sorted(hwmon_root.iterdir()):
        if _read_text(entry / "name") == target_name:
            return entry
    return None


def find_all_hwmon_by_names(
    names: tuple[str, ...], hwmon_root: Path = SYS_HWMON
) -> list[Path]:
    """Return matching hwmon directories in priority order of names."""
    if not hwmon_root.exists():
        return []
    found: dict[str, Path] = {}
    for entry in sorted(hwmon_root.iterdir()):
        name = _read_text(entry / "name")
        if name in names and name not in found:
            found[name] = entry
    return [found[n] for n in names if n in found]


class _SensorPathCache:
    """Caches sysfs sensor paths per hwmon_root to minimize directory scans."""

    def __init__(self) -> None:
        self.root: Optional[Path] = None
        self.hp_hw: Optional[Path] = None
        self.acpi_fan_hw: Optional[Path] = None
        self.nvme_hw: Optional[Path] = None
        self.acpitz_hw: Optional[Path] = None
        self.cpu_pkg_file: Optional[Path] = None
        self.ac_online_file: Optional[Path] = None
        self.nvidia_pm_file: Optional[Path] = None
        self._pci_scanned = False

    def ensure_hwmon(self, hwmon_root: Path, thermal_root: Path) -> None:
        if self.root == hwmon_root and self._paths_still_valid():
            return
        self.root = hwmon_root
        self.hp_hw = find_hwmon_by_name("hp", hwmon_root)
        self.acpi_fan_hw = find_hwmon_by_name("acpi_fan", hwmon_root)
        self.nvme_hw = find_hwmon_by_name("nvme", hwmon_root)
        self.acpitz_hw = find_hwmon_by_name("acpitz", hwmon_root)
        self.cpu_pkg_file = self._locate_cpu_pkg_file(hwmon_root, thermal_root)

    def _paths_still_valid(self) -> bool:
        for p in (self.hp_hw, self.cpu_pkg_file):
            if p is not None and not p.exists():
                return False
        return True

    @staticmethod
    def _locate_cpu_pkg_file(hwmon_root: Path, thermal_root: Path) -> Optional[Path]:
        for hw in find_all_hwmon_by_names(("coretemp", "k10temp", "zenpower"), hwmon_root):
            first_temp: Optional[Path] = None
            for temp_file in sorted(hw.glob("temp*_input")):
                if first_temp is None:
                    first_temp = temp_file
                prefix = temp_file.name.replace("_input", "")
                label = _read_text(hw / f"{prefix}_label") or prefix
                if label in {"Package id 0", "Tctl", "Tdie"}:
                    return temp_file
            if first_temp is not None:
                return first_temp
        if thermal_root.exists():
            for zone in sorted(thermal_root.glob("thermal_zone*")):
                if _read_text(zone / "type") == "x86_pkg_temp":
                    return zone / "temp"
        return None

    def get_ac_online_file(self, ps_root: Path = SYS_POWER_SUPPLY) -> Optional[Path]:
        if self.ac_online_file is not None and self.ac_online_file.exists():
            return self.ac_online_file
        if ps_root.exists():
            for entry in sorted(ps_root.iterdir()):
                if _read_text(entry / "type") == "Mains" and (entry / "online").exists():
                    self.ac_online_file = entry / "online"
                    return self.ac_online_file
        return None

    def get_nvidia_pm_file(self, pci_root: Path = SYS_PCI) -> Optional[Path]:
        if self._pci_scanned:
            return self.nvidia_pm_file
        self._pci_scanned = True
        if not pci_root.exists():
            return None
        for dev in sorted(pci_root.iterdir()):
            if _read_text(dev / "vendor") != "0x10de":
                continue
            cls = _read_text(dev / "class") or ""
            if cls.startswith("0x03"):  # Display controller (VGA / 3D)
                pm_file = dev / "power" / "runtime_status"
                if pm_file.exists():
                    self.nvidia_pm_file = pm_file
                    return pm_file
        return None


_CACHE = _SensorPathCache()


def discover_system(
    hwmon_root: Path = SYS_HWMON,
    dmi_root: Path = SYS_DMI,
    profile_choices_path: Optional[Path] = None,
) -> SystemInfo:
    """Inspect hardware, hwmon nodes, and platform profile choices."""
    hp_hwmon = find_hwmon_by_name("hp", hwmon_root)
    manual_pwm = bool(hp_hwmon and (hp_hwmon / "pwm1").exists())

    choices_file = profile_choices_path
    if choices_file is None:
        wmi_choices = HP_WMI_PROFILE_DIR / "choices"
        choices_file = wmi_choices if wmi_choices.exists() else ACPI_PLATFORM_CHOICES
    raw_choices = _read_text(choices_file) or ""
    choices = [c for c in raw_choices.split() if c]

    return SystemInfo(
        vendor=_read_text(dmi_root / "sys_vendor") or "Unknown",
        product_name=_read_text(dmi_root / "product_name") or "Linux Laptop",
        board_name=_read_text(dmi_root / "board_name") or "Unknown",
        hp_hwmon_path=hp_hwmon,
        manual_pwm_supported=manual_pwm,
        profile_choices=choices,
        helper_installed=INSTALLED_HELPER.exists(),
    )


def read_cpu_temps(
    hwmon_root: Path = SYS_HWMON, thermal_root: Path = SYS_THERMAL
) -> tuple[Optional[float], dict[str, float]]:
    """Read CPU package and per-core temperatures in Celsius."""
    core_temps: dict[str, float] = {}
    pkg_temp: Optional[float] = None

    for hw in find_all_hwmon_by_names(("coretemp", "k10temp", "zenpower"), hwmon_root):
        for temp_file in sorted(hw.glob("temp*_input")):
            prefix = temp_file.name.replace("_input", "")
            val = _read_int(temp_file)
            if val is None:
                continue
            temp_c = round(val / 1000.0, 1)
            label = _read_text(hw / f"{prefix}_label") or prefix
            core_temps[label] = temp_c
            if label in {"Package id 0", "Tctl", "Tdie"} and pkg_temp is None:
                pkg_temp = temp_c
        if core_temps:
            if pkg_temp is None:
                pkg_temp = max(core_temps.values())
            return pkg_temp, core_temps

    if thermal_root.exists():
        for zone in sorted(thermal_root.glob("thermal_zone*")):
            if _read_text(zone / "type") == "x86_pkg_temp":
                val = _read_int(zone / "temp")
                if val is not None:
                    pkg_temp = round(val / 1000.0, 1)
                    core_temps["Package"] = pkg_temp
                    break

    return pkg_temp, core_temps


