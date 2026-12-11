"""Configuration persistence and cooling presets for Linux Fan Controller."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "victus-fan-controller"
CONFIG_FILE = CONFIG_DIR / "config.json"
PROFILE_RE = re.compile(r"^[a-z0-9-]+$")

DEFAULT_CURVE_POINTS = [
    {"temp_c": 45, "speed_pct": 25},
    {"temp_c": 58, "speed_pct": 42},
    {"temp_c": 70, "speed_pct": 65},
    {"temp_c": 80, "speed_pct": 85},
    {"temp_c": 88, "speed_pct": 100},
]

CURVE_PRESETS: dict[str, dict[str, object]] = {
    "silent": {
        "label": "Silent",
        "idle_profile": "quiet",
        "warm_temp_c": 66,
        "perf_temp_c": 78,
        "boost_temp_c": 88,
        "hysteresis_c": 8,
        "min_hold_secs": 15,
    },
    "cool_desk": {
        "label": "Cool Desk",
        "idle_profile": "cool",
        "warm_temp_c": 54,
        "perf_temp_c": 68,
        "boost_temp_c": 78,
        "hysteresis_c": 8,
        "min_hold_secs": 20,
    },
    "balanced": {
        "label": "Balanced",
        "idle_profile": "quiet",
        "warm_temp_c": 60,
        "perf_temp_c": 72,
        "boost_temp_c": 82,
        "hysteresis_c": 8,
        "min_hold_secs": 20,
    },
    "gaming": {
        "label": "Gaming",
        "idle_profile": "cool",
        "warm_temp_c": 50,
        "perf_temp_c": 62,
        "boost_temp_c": 75,
        "hysteresis_c": 10,
        "min_hold_secs": 25,
    },
}


@dataclass
class FanConfig:
    """User preferences for fan control and smart curve."""

    mode: str = "auto"  # "auto" | "max" | "manual" | "smart"
    profile: str = "balanced"
    idle_profile: str = "quiet"  # "quiet" | "cool" | "low-power"
    sensor_source: str = "max"  # "max" | "cpu" | "gpu" | "nvme"
    preferred_hwmon: str = ""
    boost_temp_c: int = 82
    hysteresis_c: int = 8
    warm_temp_c: int = 60
    perf_temp_c: int = 72
    min_hold_secs: int = 20
    poll_interval_ms: int = 3000
    manual_cpu_pct: int = 60
    manual_gpu_pct: int = 60
    respect_gpu_sleep: bool = True
    battery_saver_auto: bool = True
    notifications_enabled: bool = True
    restore_auto_on_exit: bool = True
    curve_points: list[dict[str, int]] = field(
        default_factory=lambda: [dict(p) for p in DEFAULT_CURVE_POINTS]
    )

    def apply_preset(self, preset_key: str) -> None:
        """Apply one of the named cooling curve presets."""
        preset = CURVE_PRESETS.get(preset_key)
        if not preset:
            return
        self.mode = "smart"
        self.idle_profile = str(preset["idle_profile"])
        self.warm_temp_c = int(preset["warm_temp_c"])  # type: ignore[arg-type]
        self.perf_temp_c = int(preset["perf_temp_c"])  # type: ignore[arg-type]
        self.boost_temp_c = int(preset["boost_temp_c"])  # type: ignore[arg-type]
        self.hysteresis_c = int(preset["hysteresis_c"])  # type: ignore[arg-type]
        self.min_hold_secs = int(preset["min_hold_secs"])  # type: ignore[arg-type]
        self.clamp()

    @classmethod
    def load(cls, path: Path | None = None) -> "FanConfig":
        """Load config from disk, returning defaults on missing or invalid file."""
        target = CONFIG_FILE if path is None else path
        if not target.exists():
            return cls()
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        if not isinstance(raw, dict):
            return cls()

        defaults = asdict(cls())
        merged = {}
        for key, default_val in defaults.items():
            val = raw.get(key, default_val)
            if isinstance(default_val, int) and not isinstance(default_val, bool):
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    merged[key] = int(val)
                else:
                    merged[key] = default_val
            elif isinstance(default_val, bool):
                merged[key] = bool(val) if isinstance(val, bool) else default_val
            elif isinstance(default_val, str):
                merged[key] = val if isinstance(val, str) else default_val
            elif isinstance(default_val, list):
                merged[key] = _sanitize_curve_points(val)
            else:
                merged[key] = default_val

        cfg = cls(**merged)
        cfg.clamp()
        return cfg

    def clamp(self) -> None:
        """Ensure numeric parameters remain within safe operating ranges."""
        if self.mode not in {"auto", "max", "manual", "smart"}:
            self.mode = "auto"
        if not PROFILE_RE.match(self.profile):
            self.profile = "balanced"
        if self.idle_profile not in {"quiet", "cool", "low-power"}:
            self.idle_profile = "quiet"
        if self.sensor_source not in {"max", "cpu", "gpu", "nvme"}:
            self.sensor_source = "max"
        self.boost_temp_c = max(60, min(98, int(self.boost_temp_c)))
        self.hysteresis_c = max(2, min(20, int(self.hysteresis_c)))
        self.warm_temp_c = max(40, min(self.boost_temp_c - 6, int(self.warm_temp_c)))
        self.perf_temp_c = max(
            self.warm_temp_c + 3, min(self.boost_temp_c - 3, int(self.perf_temp_c))
        )
        self.min_hold_secs = max(5, min(120, int(self.min_hold_secs)))
        self.poll_interval_ms = max(1000, min(10000, int(self.poll_interval_ms)))
        self.manual_cpu_pct = max(0, min(100, int(self.manual_cpu_pct)))
        self.manual_gpu_pct = max(0, min(100, int(self.manual_gpu_pct)))
        self.curve_points = _sanitize_curve_points(self.curve_points)

    def save(self, path: Path | None = None) -> None:
        """Persist configuration atomically to disk."""
        target = CONFIG_FILE if path is None else path
        self.clamp()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(target)


def _sanitize_curve_points(raw_points: object) -> list[dict[str, int]]:
    if not isinstance(raw_points, list) or not raw_points:
        return [dict(p) for p in DEFAULT_CURVE_POINTS]
    cleaned: list[dict[str, int]] = []
    for item in raw_points:
        if not isinstance(item, dict):
            continue
        temp = item.get("temp_c")
        speed = item.get("speed_pct")
        if isinstance(temp, (int, float)) and isinstance(speed, (int, float)):
            cleaned.append(
                {
                    "temp_c": max(30, min(100, int(temp))),
                    "speed_pct": max(0, min(100, int(speed))),
                }
            )
    if not cleaned:
        return [dict(p) for p in DEFAULT_CURVE_POINTS]
    cleaned.sort(key=lambda p: p["temp_c"])
    return cleaned
