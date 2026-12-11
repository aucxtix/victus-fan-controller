"""Smart fan curve and power-aware thermal hysteresis engine."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from .config import FanConfig
from .hardware import TelemetrySnapshot


@dataclass
class CurveDecision:
    target_mode: str  # "auto" | "max" | "manual"
    target_profile: str  # firmware profile name or "none"
    target_pwm_pct: Optional[int]
    active_temp_c: Optional[float]
    boost_active: bool
    reason: str


def interpolate_curve_pct(temp_c: float, points: list[dict[str, int]]) -> int:
    """Linearly interpolate target fan percentage from sorted curve points."""
    if not points:
        return 50
    ordered = sorted(points, key=lambda p: p["temp_c"])
    if temp_c <= ordered[0]["temp_c"]:
        return int(ordered[0]["speed_pct"])
    if temp_c >= ordered[-1]["temp_c"]:
        return int(ordered[-1]["speed_pct"])

    for left, right in zip(ordered, ordered[1:]):
        t0, s0 = left["temp_c"], left["speed_pct"]
        t1, s1 = right["temp_c"], right["speed_pct"]
        if t0 <= temp_c <= t1:
            if t1 == t0:
                return int(s1)
            ratio = (temp_c - t0) / (t1 - t0)
            return max(0, min(100, round(s0 + ratio * (s1 - s0))))
    return int(ordered[-1]["speed_pct"])


def resolve_profile_name(desired: str, available_profiles: Optional[list[str]]) -> str:
    """Map a logical tier ('quiet'/'cool'/'balanced'/'performance') to firmware choices."""
    if available_profiles is None:
        return desired
    if not available_profiles:
        return "none"
    if desired in available_profiles:
        return desired

    fallbacks = {
        "quiet": ("low-power", "cool", "balanced"),
        "cool": ("quiet", "low-power", "balanced"),
        "low-power": ("quiet", "cool", "balanced"),
        "balanced": ("balanced-performance", "quiet", "cool", "performance"),
        "performance": ("balanced-performance", "balanced"),
    }
    for cand in fallbacks.get(desired, ()):
        if cand in available_profiles:
            return cand
    return available_profiles[0]


class SmartCurveEngine:
    """Computes safe fan mode/profile transitions with hysteresis & AC awareness."""

    PROFILE_HYSTERESIS_C = 3.0

    def __init__(self) -> None:
        self.boost_active: bool = False
        self.boost_started_at: float = 0.0
        self.last_profile: str = "balanced"
        self.last_pwm_pct: Optional[int] = None

    def reset(self) -> None:
        self.boost_active = False
        self.boost_started_at = 0.0
        self.last_pwm_pct = None

    @staticmethod
    def select_sensor_temp(
        snapshot: TelemetrySnapshot, sensor_source: str
    ) -> Optional[float]:
        if sensor_source == "cpu":
            return snapshot.cpu_temp_c
        if sensor_source == "gpu":
            return (
                snapshot.gpu_temp_c
                if snapshot.gpu_temp_c is not None
                else snapshot.cpu_temp_c
            )
        if sensor_source == "nvme":
            return (
                snapshot.nvme_temp_c
                if snapshot.nvme_temp_c is not None
                else snapshot.cpu_temp_c
            )
        return snapshot.max_cpu_gpu_temp

    def evaluate(
        self,
        snapshot: TelemetrySnapshot,
        config: FanConfig,
        manual_pwm_supported: bool = False,
        now: Optional[float] = None,
        available_profiles: Optional[list[str]] = None,
    ) -> CurveDecision:
        """Evaluate current temperatures and return the desired hardware state."""
        ts = time.monotonic() if now is None else now
        temp = self.select_sensor_temp(snapshot, config.sensor_source)

        if temp is None:
            return CurveDecision(
                target_mode="auto",
                target_profile=resolve_profile_name("balanced", available_profiles),
                target_pwm_pct=None,
                active_temp_c=None,
                boost_active=False,
                reason="No sensor reading; holding Auto / Balanced",
            )

        on_battery = snapshot.ac_online is False and config.battery_saver_auto
        boost_thresh = (
            min(94, config.boost_temp_c + 6) if on_battery else config.boost_temp_c
        )

        logical_profile = self._choose_profile(temp, config, on_battery=on_battery)
        self.last_profile = logical_profile
        profile = resolve_profile_name(logical_profile, available_profiles)

        if manual_pwm_supported:
            pct = interpolate_curve_pct(temp, config.curve_points)
            if on_battery:
                pct = min(pct, 75) if temp < boost_thresh else 100
            if self.last_pwm_pct is not None and abs(pct - self.last_pwm_pct) < 3:
                pct = self.last_pwm_pct
            self.last_pwm_pct = pct
            boost = temp >= boost_thresh
            prof_txt = f" ({profile})" if profile != "none" else ""
            return CurveDecision(
                target_mode="max" if boost else "manual",
                target_profile=profile,
                target_pwm_pct=100 if boost else pct,
                active_temp_c=temp,
                boost_active=boost,
                reason=f"{temp:.1f}°C -> Manual {pct}%{prof_txt}",
            )

        release_temp = boost_thresh - config.hysteresis_c
        if not self.boost_active:
            if temp >= boost_thresh:
                self.boost_active = True
                self.boost_started_at = ts
                reason = f"{temp:.1f}°C >= {boost_thresh}°C: Max Boost engaged"
            else:
                pwr = " [Battery Saver]" if on_battery else ""
                prof_txt = f" ({profile})" if profile != "none" else ""
                reason = f"{temp:.1f}°C < {boost_thresh}°C: Auto{prof_txt}{pwr}"
        else:
            held_for = ts - self.boost_started_at
            if temp <= release_temp and held_for >= config.min_hold_secs:
                self.boost_active = False
                prof_txt = f" ({profile})" if profile != "none" else ""
                reason = (
                    f"{temp:.1f}°C <= {release_temp}°C after {int(held_for)}s: "
                    f"Auto{prof_txt}"
                )
            else:
                remaining = max(0, int(config.min_hold_secs - held_for))
                if temp > release_temp:
                    reason = (
                        f"Max Boost active ({temp:.1f}°C > {release_temp}°C release)"
                    )
                else:
                    reason = f"Max Boost holding ({remaining}s min hold left)"

        boost_profile = resolve_profile_name("performance", available_profiles)
        return CurveDecision(
            target_mode="max" if self.boost_active else "auto",
            target_profile=boost_profile if self.boost_active else profile,
            target_pwm_pct=None,
            active_temp_c=temp,
            boost_active=self.boost_active,
            reason=reason,
        )

    def _choose_profile(
        self, temp: float, config: FanConfig, on_battery: bool
    ) -> str:
        idle = "quiet" if on_battery else config.idle_profile
        warm = float(config.warm_temp_c + (5 if on_battery else 0))
        perf = float(config.perf_temp_c + (5 if on_battery else 0))
        hyst = self.PROFILE_HYSTERESIS_C

        if not on_battery:
            if temp >= perf:
                return "performance"
            if self.last_profile == "performance" and temp > (perf - hyst):
                return "performance"

        if temp >= warm:
            return "balanced"
        if self.last_profile == "balanced" and temp > (warm - hyst):
            return "balanced"

        return idle
