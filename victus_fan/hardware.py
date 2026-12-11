"""Universal hardware discovery, lightweight telemetry, and safe fan actuation."""

from __future__ import annotations

import os
import re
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
SYS_PLATFORM_DIR = Path("/sys/devices/platform")

INSTALLED_HELPER = Path("/usr/local/libexec/victus-fan-ctl")
LOCAL_HELPER = Path(__file__).resolve().parent.parent / "bin" / "victus-fan-ctl"

PWM_MODE_TO_NAME = {0: "max", 1: "manual", 2: "auto", 5: "auto"}
NAME_TO_PWM_MODE = {"max": 0, "manual": 1, "auto": 2}
PROFILE_RE = re.compile(r"^[a-z0-9-]+$")

# Prefer laptop EC and motherboard SuperIO chips over discrete GPU hwmon nodes
PREFERRED_FAN_DRIVERS = (
    "hp",
    "thinkpad",
    "dell_smm",
    "asus",
    "asus_ec_sensors",
    "asus-ec-sensors",
    "acer",
    "legion",
    "ideapad",
    "msi_ec",
    "corsaircpro",
    "aquacomputer_d5next",
)
GPU_HWMON_DRIVERS = {"amdgpu", "nouveau", "radeon", "xe", "i915"}


@dataclass
class SystemInfo:
    vendor: str
    product_name: str
    board_name: str
    fan_hwmon_path: Optional[Path]
    fan_driver_name: str
    fan_count: int
    manual_pwm_supported: bool
    pwm_enable_supported: bool
    profile_choices: list[str]
    helper_installed: bool

    @property
    def hp_hwmon_path(self) -> Optional[Path]:
        """Backward-compatible alias for fan_hwmon_path."""
        return self.fan_hwmon_path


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
    extra_fans_rpm: list[tuple[str, int]] = field(default_factory=list)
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


def find_best_fan_hwmon(
    hwmon_root: Path = SYS_HWMON, preferred_driver: Optional[str] = None
) -> tuple[Optional[Path], str]:
    """Discover the primary controllable fan hwmon device across laptops & desktops."""
    if not hwmon_root.exists():
        return None, "none"

    candidates: list[tuple[int, Path, str]] = []
    for entry in sorted(hwmon_root.iterdir()):
        name = _read_text(entry / "name") or entry.name
        has_fan = any(entry.glob("fan*_input"))
        has_pwm = (entry / "pwm1").exists()
        has_enable = (entry / "pwm1_enable").exists()
        if not (has_fan or has_pwm or has_enable):
            continue

        score = 0
        if preferred_driver and name == preferred_driver:
            score += 1000
        if name in PREFERRED_FAN_DRIVERS:
            score += 200
        if name in GPU_HWMON_DRIVERS:
            score -= 100
        if name == "acpi_fan":
            score -= 50
        if has_pwm:
            score += 80
        if has_enable:
            score += 50
        if has_fan:
            score += 30 + len(list(entry.glob("fan*_input")))
        candidates.append((score, entry, name))

    if not candidates:
        return None, "none"
    candidates.sort(key=lambda item: item[0], reverse=True)
    _score, best_path, best_name = candidates[0]
    return best_path, best_name


def find_platform_profile_paths(
    acpi_profile: Path = ACPI_PLATFORM_PROFILE,
    acpi_choices: Path = ACPI_PLATFORM_CHOICES,
    platform_root: Path = SYS_PLATFORM_DIR,
) -> tuple[Optional[Path], Optional[Path]]:
    """Find standard ACPI platform_profile or vendor platform-profile sysfs nodes."""
    if acpi_profile.exists() and acpi_choices.exists():
        return acpi_profile, acpi_choices
    if platform_root.exists():
        for prof_file in sorted(platform_root.glob("*/platform-profile/*/profile")):
            choices_file = prof_file.parent / "choices"
            if choices_file.exists():
                return prof_file, choices_file
    return None, None


class _SensorPathCache:
    """Caches sysfs sensor paths per hwmon_root to minimize directory scans."""

    def __init__(self) -> None:
        self.root: Optional[Path] = None
        self.preferred_driver: Optional[str] = None
        self.fan_hw: Optional[Path] = None
        self.fan_driver: str = "none"
        self.acpi_fan_hw: Optional[Path] = None
        self.nvme_hw: Optional[Path] = None
        self.acpitz_hw: Optional[Path] = None
        self.cpu_pkg_file: Optional[Path] = None
        self.ac_online_file: Optional[Path] = None
        self.nvidia_pm_file: Optional[Path] = None
        self._pci_scanned = False

    def ensure_hwmon(
        self,
        hwmon_root: Path,
        thermal_root: Path,
        preferred_driver: Optional[str] = None,
    ) -> None:
        if (
            self.root == hwmon_root
            and self.preferred_driver == preferred_driver
            and self._paths_still_valid()
        ):
            return
        self.root = hwmon_root
        self.preferred_driver = preferred_driver
        self.fan_hw, self.fan_driver = find_best_fan_hwmon(hwmon_root, preferred_driver)
        self.acpi_fan_hw = find_hwmon_by_name("acpi_fan", hwmon_root)
        self.nvme_hw = find_hwmon_by_name("nvme", hwmon_root)
        self.acpitz_hw = find_hwmon_by_name("acpitz", hwmon_root)
        self.cpu_pkg_file = self._locate_cpu_pkg_file(hwmon_root, thermal_root)

    def _paths_still_valid(self) -> bool:
        for p in (self.fan_hw, self.cpu_pkg_file):
            if p is not None and not p.exists():
                return False
        return True

    @staticmethod
    def _locate_cpu_pkg_file(hwmon_root: Path, thermal_root: Path) -> Optional[Path]:
        for hw in find_all_hwmon_by_names(
            ("coretemp", "k10temp", "zenpower", "thinkpad", "dell_smm", "acpitz"),
            hwmon_root,
        ):
            first_temp: Optional[Path] = None
            for temp_file in sorted(hw.glob("temp*_input")):
                if first_temp is None:
                    first_temp = temp_file
                prefix = temp_file.name.replace("_input", "")
                label = _read_text(hw / f"{prefix}_label") or prefix
                if label in {"Package id 0", "Tctl", "Tdie", "CPU"}:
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
            if cls.startswith("0x03"):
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
    preferred_driver: Optional[str] = None,
) -> SystemInfo:
    """Inspect hardware, hwmon nodes, and platform profile choices."""
    fan_hw, fan_driver = find_best_fan_hwmon(hwmon_root, preferred_driver)
    fan_count = len(list(fan_hw.glob("fan*_input"))) if fan_hw else 0
    manual_pwm = bool(fan_hw and (fan_hw / "pwm1").exists())
    pwm_enable = bool(fan_hw and (fan_hw / "pwm1_enable").exists())

    choices_file = profile_choices_path
    if choices_file is None:
        _prof, choices_file = find_platform_profile_paths()
    raw_choices = (_read_text(choices_file) if choices_file else "") or ""
    choices = [c for c in raw_choices.split() if c]

    return SystemInfo(
        vendor=_read_text(dmi_root / "sys_vendor") or "Linux",
        product_name=_read_text(dmi_root / "product_name") or "PC / Laptop",
        board_name=_read_text(dmi_root / "board_name") or "Generic",
        fan_hwmon_path=fan_hw,
        fan_driver_name=fan_driver,
        fan_count=fan_count,
        manual_pwm_supported=manual_pwm,
        pwm_enable_supported=pwm_enable,
        profile_choices=choices,
        helper_installed=INSTALLED_HELPER.exists(),
    )


def read_cpu_temps(
    hwmon_root: Path = SYS_HWMON, thermal_root: Path = SYS_THERMAL
) -> tuple[Optional[float], dict[str, float]]:
    """Read CPU package and per-core temperatures in Celsius."""
    core_temps: dict[str, float] = {}
    pkg_temp: Optional[float] = None

    for hw in find_all_hwmon_by_names(
        ("coretemp", "k10temp", "zenpower", "thinkpad", "dell_smm"), hwmon_root
    ):
        for temp_file in sorted(hw.glob("temp*_input")):
            prefix = temp_file.name.replace("_input", "")
            val = _read_int(temp_file)
            if val is None or val <= 0:
                continue
            temp_c = round(val / 1000.0, 1)
            label = _read_text(hw / f"{prefix}_label") or prefix
            core_temps[label] = temp_c
            if label in {"Package id 0", "Tctl", "Tdie", "CPU"} and pkg_temp is None:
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


def is_nvidia_gpu_sleeping(pci_root: Path = SYS_PCI) -> bool:
    """Return True when an NVIDIA PCI display device is suspended in D3cold."""
    pm_file = (
        _CACHE.get_nvidia_pm_file(pci_root)
        if pci_root == SYS_PCI
        else _SensorPathCache().get_nvidia_pm_file(pci_root)
    )
    if pm_file is None:
        return False
    return _read_text(pm_file) == "suspended"


def read_gpu_temp(
    respect_gpu_sleep: bool = True, hwmon_root: Path = SYS_HWMON
) -> tuple[Optional[float], bool]:
    """Read GPU temperature across NVIDIA, AMD, and Intel/Nouveau GPUs.

    Skips calling nvidia-smi when the NVIDIA PCI device is in D3cold sleep.
    Returns (temp_c, is_sleeping).
    """
    if respect_gpu_sleep and is_nvidia_gpu_sleeping():
        return None, True

    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        try:
            res = subprocess.run(
                [
                    nvidia_smi,
                    "--query-gpu=temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                first_line = res.stdout.strip().splitlines()[0].strip()
                if first_line not in {"[N/A]", "N/A"}:
                    return float(first_line), False
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass

    for name in ("amdgpu", "nouveau", "radeon", "xe"):
        hw = find_hwmon_by_name(name, hwmon_root)
        if hw:
            val = _read_int(hw / "temp1_input")
            if val is not None and val > 0:
                return round(val / 1000.0, 1), False
    return None, False


def read_ac_online(ps_root: Path = SYS_POWER_SUPPLY) -> Optional[bool]:
    """Return True if AC mains is plugged in, False if on battery, None if unknown."""
    online_file = (
        _CACHE.get_ac_online_file(ps_root)
        if ps_root == SYS_POWER_SUPPLY
        else _SensorPathCache().get_ac_online_file(ps_root)
    )
    if online_file is None:
        return None
    val = _read_int(online_file)
    return bool(val) if val is not None else None


def read_telemetry(
    hwmon_root: Path = SYS_HWMON,
    thermal_root: Path = SYS_THERMAL,
    profile_path: Optional[Path] = None,
    include_gpu: bool = True,
    respect_gpu_sleep: bool = True,
    ps_root: Path = SYS_POWER_SUPPLY,
    preferred_driver: Optional[str] = None,
) -> TelemetrySnapshot:
    """Collect a lightweight hardware telemetry snapshot using cached sysfs paths."""
    if hwmon_root == SYS_HWMON and thermal_root == SYS_THERMAL:
        _CACHE.ensure_hwmon(hwmon_root, thermal_root, preferred_driver)
        fan_hw = _CACHE.fan_hw
        acpi_fan_hw = _CACHE.acpi_fan_hw
        nvme_hw = _CACHE.nvme_hw
        acpitz_hw = _CACHE.acpitz_hw
        cpu_pkg_file = _CACHE.cpu_pkg_file
    else:
        fan_hw, _ = find_best_fan_hwmon(hwmon_root, preferred_driver)
        acpi_fan_hw = find_hwmon_by_name("acpi_fan", hwmon_root)
        nvme_hw = find_hwmon_by_name("nvme", hwmon_root)
        acpitz_hw = find_hwmon_by_name("acpitz", hwmon_root)
        cpu_pkg_file = _SensorPathCache._locate_cpu_pkg_file(hwmon_root, thermal_root)

    fan1_rpm = _read_int(fan_hw / "fan1_input") if fan_hw else None
    fan2_rpm = _read_int(fan_hw / "fan2_input") if fan_hw else None
    acpi_fan_rpm = _read_int(acpi_fan_hw / "fan1_input") if acpi_fan_hw else None

    extra_fans: list[tuple[str, int]] = []
    if fan_hw:
        for fpath in sorted(fan_hw.glob("fan*_input")):
            val = _read_int(fpath)
            if val is not None:
                lbl = _read_text(fan_hw / fpath.name.replace("_input", "_label"))
                extra_fans.append((lbl or fpath.stem.replace("_input", ""), val))

    pwm_mode_num = _read_int(fan_hw / "pwm1_enable") if fan_hw else None
    pwm_mode = (
        PWM_MODE_TO_NAME.get(pwm_mode_num, "unknown")
        if pwm_mode_num is not None
        else "unknown"
    )

    pwm1_raw = _read_int(fan_hw / "pwm1") if fan_hw else None
    pwm2_raw = _read_int(fan_hw / "pwm2") if fan_hw else None
    pwm1_pct = round(pwm1_raw * 100 / 255) if pwm1_raw is not None else None
    pwm2_pct = round(pwm2_raw * 100 / 255) if pwm2_raw is not None else None

    if pwm_mode == "manual" and pwm1_raw == 255:
        pwm_mode = "max"

    if profile_path is None:
        profile_path, _choices = find_platform_profile_paths()
    platform_profile = (_read_text(profile_path) if profile_path else None) or "none"

    cpu_raw = _read_int(cpu_pkg_file) if cpu_pkg_file else None
    cpu_temp_c = round(cpu_raw / 1000.0, 1) if cpu_raw is not None else None

    if include_gpu:
        gpu_temp_c, gpu_sleeping = read_gpu_temp(
            respect_gpu_sleep=respect_gpu_sleep, hwmon_root=hwmon_root
        )
    else:
        gpu_temp_c, gpu_sleeping = None, False

    nvme_raw = _read_int(nvme_hw / "temp1_input") if nvme_hw else None
    nvme_temp_c = round(nvme_raw / 1000.0, 1) if nvme_raw is not None else None

    acpitz_raw = _read_int(acpitz_hw / "temp1_input") if acpitz_hw else None
    acpi_temp_c = round(acpitz_raw / 1000.0, 1) if acpitz_raw is not None else None

    return TelemetrySnapshot(
        timestamp=time.time(),
        fan1_rpm=fan1_rpm,
        fan2_rpm=fan2_rpm,
        acpi_fan_rpm=acpi_fan_rpm,
        pwm_mode=pwm_mode,
        pwm1_pct=pwm1_pct,
        pwm2_pct=pwm2_pct,
        platform_profile=platform_profile,
        cpu_temp_c=cpu_temp_c,
        gpu_temp_c=gpu_temp_c,
        nvme_temp_c=nvme_temp_c,
        acpi_temp_c=acpi_temp_c,
        ac_online=read_ac_online(ps_root),
        gpu_sleeping=gpu_sleeping,
        extra_fans_rpm=extra_fans,
    )


class HardwareController:
    """Executes fan mode and thermal profile changes safely."""

    def __init__(self) -> None:
        self.helper_path = INSTALLED_HELPER if INSTALLED_HELPER.exists() else LOCAL_HELPER

    def _run_helper(self, args: list[str]) -> tuple[bool, str]:
        if not self.helper_path.exists():
            return False, f"Helper script not found at {self.helper_path}"

        if os.geteuid() == 0:
            cmd = [str(self.helper_path), *args]
        else:
            pkexec = shutil.which("pkexec")
            if not pkexec:
                return False, "pkexec is not available for privileged sysfs writes"
            cmd = [pkexec, str(self.helper_path), *args]

        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)

        if res.returncode == 0:
            return True, res.stdout.strip() or "OK"
        err = res.stderr.strip() or res.stdout.strip() or f"Exited with code {res.returncode}"
        return False, err

    def set_fan_mode(self, mode: str) -> tuple[bool, str]:
        if mode not in NAME_TO_PWM_MODE:
            return False, f"Invalid fan mode: {mode}"
        return self._run_helper(["set-mode", mode])

    def set_manual_pwm(self, cpu_pct: int, gpu_pct: int) -> tuple[bool, str]:
        cpu_pwm = max(0, min(255, round(cpu_pct * 255 / 100)))
        gpu_pwm = max(0, min(255, round(gpu_pct * 255 / 100)))
        return self._run_helper(["set-pwm", str(cpu_pwm), str(gpu_pwm)])

    def set_platform_profile(self, profile: str) -> tuple[bool, str]:
        if not PROFILE_RE.match(profile):
            return False, f"Invalid profile: {profile}"

        ppctl = shutil.which("powerprofilesctl")
        pp_map = {
            "low-power": "power-saver",
            "quiet": "power-saver",
            "balanced": "balanced",
            "performance": "performance",
        }
        if ppctl and profile in pp_map:
            try:
                res = subprocess.run(
                    [ppctl, "set", pp_map[profile]],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if res.returncode == 0:
                    return True, f"Profile set to {profile}"
            except (OSError, subprocess.TimeoutExpired):
                pass

        return self._run_helper(["set-profile", profile])

    def apply_state(
        self,
        mode: str,
        profile: Optional[str],
        cpu_pct: Optional[int] = None,
        gpu_pct: Optional[int] = None,
    ) -> tuple[bool, str]:
        if mode not in NAME_TO_PWM_MODE:
            return False, f"Invalid fan mode: {mode}"
        if profile is None or profile == "none":
            if mode == "manual" and cpu_pct is not None and gpu_pct is not None:
                return self.set_manual_pwm(cpu_pct, gpu_pct)
            return self.set_fan_mode(mode)

        if not PROFILE_RE.match(profile):
            return False, f"Invalid profile: {profile}"
        args = ["apply", mode, profile]
        if mode == "manual" and cpu_pct is not None and gpu_pct is not None:
            cpu_pwm = max(0, min(255, round(cpu_pct * 255 / 100)))
            gpu_pwm = max(0, min(255, round(gpu_pct * 255 / 100)))
            args.extend([str(cpu_pwm), str(gpu_pwm)])
        return self._run_helper(args)
