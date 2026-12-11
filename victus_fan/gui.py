"""Compact, accessible GTK3 Control Center GUI for Victus Fan Controller."""

from __future__ import annotations

import math
import os
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Callable, Optional

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk

from . import APP_NAME, __version__
from .config import CURVE_PRESETS, FanConfig
from .hardware import (
    HardwareController,
    SystemInfo,
    TelemetrySnapshot,
    discover_system,
    read_telemetry,
)
from .smart_curve import CurveDecision, SmartCurveEngine

APP_CSS = b"""
window.victus-window {
    background-color: #161920;
    color: #e6ebf5;
}
.header-title {
    font-size: 15px;
    font-weight: 700;
    color: #f4f7ff;
}
.header-subtitle {
    font-size: 11px;
    color: #93a1ba;
}
.metric-card {
    background-color: #1e232d;
    border: 1px solid #2b3242;
    border-radius: 8px;
    padding: 8px 11px;
}
.metric-label {
    font-size: 10px;
    font-weight: 700;
    color: #8f9bb3;
}
.metric-value {
    font-size: 18px;
    font-weight: 700;
    color: #f4f7ff;
}
.metric-sub {
    font-size: 10px;
    color: #8a98b3;
}
.section-card {
    background-color: #1c202a;
    border: 1px solid #2a3140;
    border-radius: 8px;
    padding: 10px 12px;
}
.section-title {
    font-size: 12px;
    font-weight: 700;
    color: #dbe4f3;
}
.status-pill-auto {
    background-color: #1e3a2f;
    color: #6ee7b7;
    border: 1px solid #2d6a4f;
    border-radius: 12px;
    padding: 2px 9px;
    font-weight: 700;
    font-size: 11px;
}
.status-pill-max {
    background-color: #451a22;
    color: #fda4af;
    border: 1px solid #9f1239;
    border-radius: 12px;
    padding: 2px 9px;
    font-weight: 700;
    font-size: 11px;
}
.status-pill-smart {
    background-color: #172e47;
    color: #7dd3fc;
    border: 1px solid #0369a1;
    border-radius: 12px;
    padding: 2px 9px;
    font-weight: 700;
    font-size: 11px;
}
button.mode-btn {
    border-radius: 7px;
    padding: 6px 10px;
    font-weight: 600;
}
button.mode-btn-active {
    background-image: none;
    background-color: #2563eb;
    color: #ffffff;
    border-color: #60a5fa;
}
.banner-warn {
    background-color: #332414;
    border: 1px solid #6b451c;
    border-radius: 7px;
    padding: 6px 10px;
    color: #fcd34d;
    font-size: 11px;
}
"""


def _set_a11y(widget: Gtk.Widget, name: str, desc: str = "") -> None:
    """Attach Atk accessible name and description for screen readers."""
    atk = widget.get_accessible()
    if atk is not None:
        atk.set_name(name)
        if desc:
            atk.set_description(desc)
    if desc:
        widget.set_tooltip_text(desc)


class TelemetryChart(Gtk.DrawingArea):
    """Compact Cairo chart rendering CPU/GPU temperatures and Fan 1/2 RPM history."""

    def __init__(self, max_points: int = 50) -> None:
        super().__init__()
        self.set_size_request(-1, 130)
        self.history: deque[TelemetrySnapshot] = deque(maxlen=max_points)
        self.boost_line_c: Optional[int] = 82
        self.connect("draw", self._on_draw)
        _set_a11y(
            self,
            "Live Thermal and Fan Chart",
            "Displays recent CPU/GPU temperature and Fan 1/2 RPM history.",
        )

    def push(
        self,
        snap: TelemetrySnapshot,
        boost_line_c: Optional[int],
        redraw: bool = True,
    ) -> None:
        self.history.append(snap)
        self.boost_line_c = boost_line_c
        if redraw and self.get_mapped():
            self.queue_draw()

    def _on_draw(self, _widget: Gtk.Widget, ctx: cairo.Context) -> bool:
        alloc = self.get_allocation()
        w, h = alloc.width, alloc.height
        if w < 40 or h < 40:
            return False

        ctx.set_source_rgb(0.09, 0.11, 0.14)
        ctx.rectangle(0, 0, w, h)
        ctx.fill()

        pad_l, pad_r, pad_t, pad_b = 34, 42, 10, 20
        plot_w = max(10, w - pad_l - pad_r)
        plot_h = max(10, h - pad_t - pad_b)

        ctx.set_font_size(9.5)
        for temp in (30, 50, 70, 90, 100):
            y = pad_t + plot_h * (1.0 - (temp - 30) / 70.0)
            ctx.set_source_rgba(1, 1, 1, 0.08)
            ctx.set_line_width(1.0)
            ctx.move_to(pad_l, y)
            ctx.line_to(pad_l + plot_w, y)
            ctx.stroke()

            ctx.set_source_rgb(0.58, 0.64, 0.74)
            ctx.move_to(5, y + 3)
            ctx.show_text(f"{temp}°")

        max_rpm = 6000.0
        for snap in self.history:
            for r in (snap.fan1_rpm, snap.fan2_rpm):
                if r and r > max_rpm:
                    max_rpm = math.ceil(r / 1000.0) * 1000.0

        for frac in (0.0, 0.5, 1.0):
            rpm_val = int(max_rpm * frac)
            y = pad_t + plot_h * (1.0 - frac)
            ctx.set_source_rgb(0.58, 0.64, 0.74)
            ctx.move_to(pad_l + plot_w + 5, y + 3)
            ctx.show_text(f"{rpm_val // 1000}k" if rpm_val >= 1000 else str(rpm_val))

        if self.boost_line_c is not None:
            clamped = max(30, min(100, self.boost_line_c))
            by = pad_t + plot_h * (1.0 - (clamped - 30) / 70.0)
            ctx.save()
            ctx.set_dash([4.0, 4.0])
            ctx.set_source_rgba(0.98, 0.45, 0.45, 0.70)
            ctx.set_line_width(1.2)
            ctx.move_to(pad_l, by)
            ctx.line_to(pad_l + plot_w, by)
            ctx.stroke()
            ctx.restore()

        if len(self.history) >= 2:
            def x_at(idx: int) -> float:
                return pad_l + plot_w * (idx / max(1, self.history.maxlen - 1))

            def draw_series(
                values: list[Optional[float]],
                ymin: float,
                ymax: float,
                rgb: tuple[float, float, float],
            ) -> None:
                ctx.set_source_rgb(*rgb)
                ctx.set_line_width(1.8)
                started = False
                for idx, val in enumerate(values):
                    if val is None:
                        started = False
                        continue
                    norm = max(0.0, min(1.0, (val - ymin) / (ymax - ymin)))
                    px = x_at(idx)
                    py = pad_t + plot_h * (1.0 - norm)
                    if not started:
                        ctx.move_to(px, py)
                        started = True
                    else:
                        ctx.line_to(px, py)
                ctx.stroke()

            draw_series([s.fan1_rpm for s in self.history], 0.0, max_rpm, (0.20, 0.83, 0.60))
            draw_series([s.fan2_rpm for s in self.history], 0.0, max_rpm, (0.65, 0.55, 0.98))
            draw_series([s.gpu_temp_c for s in self.history], 30.0, 100.0, (0.98, 0.65, 0.24))
            draw_series([s.cpu_temp_c for s in self.history], 30.0, 100.0, (0.22, 0.74, 0.97))

        legend = [
            ("CPU °C", (0.22, 0.74, 0.97)),
            ("GPU °C", (0.98, 0.65, 0.24)),
            ("Fan 1", (0.20, 0.83, 0.60)),
            ("Fan 2", (0.65, 0.55, 0.98)),
        ]
        lx = pad_l
        ly = h - 6
        for label, rgb in legend:
            ctx.set_source_rgb(*rgb)
            ctx.rectangle(lx, ly - 6, 8, 3)
            ctx.fill()
            ctx.set_source_rgb(0.76, 0.81, 0.89)
            ctx.move_to(lx + 11, ly - 1)
            ctx.show_text(label)
            lx += 68
        return False


class InteractiveCurveCanvas(Gtk.DrawingArea):
    """Interactive Temperature-vs-Cooling Curve editor (drag thresholds on canvas)."""

    TEMP_MIN = 35
    TEMP_MAX = 100

    def __init__(
        self,
        config: FanConfig,
        on_thresholds_dragged: Callable[[str, int], None],
    ) -> None:
        super().__init__()
        self.set_size_request(-1, 155)
        self.config = config
        self.on_thresholds_dragged = on_thresholds_dragged
        self.current_temp_c: Optional[float] = None
        self._dragging: Optional[str] = None  # "warm" | "perf" | "boost"

        self.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_press)
        self.connect("button-release-event", self._on_release)
        self.connect("motion-notify-event", self._on_motion)
        _set_a11y(
            self,
            "Interactive Fan Curve Graph",
            "Drag the Balanced, Performance, or Max Boost temperature handles horizontally to tune cooling response.",
        )

    def _plot_rect(self) -> tuple[float, float, float, float]:
        alloc = self.get_allocation()
        pad_l, pad_r, pad_t, pad_b = 72.0, 18.0, 14.0, 24.0
        return (
            pad_l,
            pad_t,
            max(20.0, alloc.width - pad_l - pad_r),
            max(20.0, alloc.height - pad_t - pad_b),
        )

    def _x_for_temp(self, temp: float) -> float:
        pl, _pt, pw, _ph = self._plot_rect()
        frac = (temp - self.TEMP_MIN) / (self.TEMP_MAX - self.TEMP_MIN)
        return pl + max(0.0, min(1.0, frac)) * pw

    def _temp_for_x(self, x: float) -> int:
        pl, _pt, pw, _ph = self._plot_rect()
        frac = max(0.0, min(1.0, (x - pl) / pw))
        return round(self.TEMP_MIN + frac * (self.TEMP_MAX - self.TEMP_MIN))

    def _handle_coords(self) -> list[tuple[str, float, float, str, tuple[float, float, float]]]:
        _pl, pt, _pw, ph = self._plot_rect()
        # Y levels for Quiet/Cool (0.85), Balanced (0.60), Performance (0.35), Max Boost (0.10)
        return [
            ("warm", self._x_for_temp(self.config.warm_temp_c), pt + ph * 0.60, "Bal", (0.22, 0.74, 0.97)),
            ("perf", self._x_for_temp(self.config.perf_temp_c), pt + ph * 0.35, "Perf", (0.98, 0.65, 0.24)),
            ("boost", self._x_for_temp(self.config.boost_temp_c), pt + ph * 0.10, "Max", (0.96, 0.34, 0.42)),
        ]

    def _on_press(self, _w: Gtk.Widget, ev: Gdk.EventButton) -> bool:
        if ev.button != 1:
            return False
        best_key = None
        best_dist = 18.0
        for key, hx, hy, _lbl, _rgb in self._handle_coords():
            d = math.hypot(ev.x - hx, ev.y - hy)
            if d < best_dist:
                best_dist = d
                best_key = key
        self._dragging = best_key
        return best_key is not None

    def _on_release(self, _w: Gtk.Widget, _ev: Gdk.EventButton) -> bool:
        self._dragging = None
        return False

    def _on_motion(self, _w: Gtk.Widget, ev: Gdk.EventMotion) -> bool:
        if self._dragging is None:
            return False
        temp = self._temp_for_x(ev.x)
        self.on_thresholds_dragged(self._dragging, temp)
        return True

    def _on_draw(self, _widget: Gtk.Widget, ctx: cairo.Context) -> bool:
        alloc = self.get_allocation()
        w, h = alloc.width, alloc.height
        if w < 60 or h < 60:
            return False

        ctx.set_source_rgb(0.09, 0.11, 0.14)
        ctx.rectangle(0, 0, w, h)
        ctx.fill()

        pl, pt, pw, ph = self._plot_rect()
        tiers = [
            (0.85, f"Idle ({self.config.idle_profile.title()})"),
            (0.60, "Balanced"),
            (0.35, "Performance"),
            (0.10, "Max 100%"),
        ]
        ctx.set_font_size(9.5)
        for frac, label in tiers:
            y = pt + ph * frac
            ctx.set_source_rgba(1, 1, 1, 0.08)
            ctx.set_line_width(1.0)
            ctx.move_to(pl, y)
            ctx.line_to(pl + pw, y)
            ctx.stroke()

            ctx.set_source_rgb(0.66, 0.72, 0.82)
            ctx.move_to(6, y + 3)
            ctx.show_text(label)

        for temp in range(40, 101, 10):
            x = self._x_for_temp(temp)
            ctx.set_source_rgba(1, 1, 1, 0.06)
            ctx.move_to(x, pt)
            ctx.line_to(x, pt + ph)
            ctx.stroke()
            ctx.set_source_rgb(0.58, 0.64, 0.74)
            ctx.move_to(x - 10, h - 6)
            ctx.show_text(f"{temp}°C")

        # Stepped response curve
        xw = self._x_for_temp(self.config.warm_temp_c)
        xp = self._x_for_temp(self.config.perf_temp_c)
        xb = self._x_for_temp(self.config.boost_temp_c)
        xr = self._x_for_temp(self.config.boost_temp_c - self.config.hysteresis_c)

        y_idle = pt + ph * 0.85
        y_bal = pt + ph * 0.60
        y_perf = pt + ph * 0.35
        y_max = pt + ph * 0.10

        # Hysteresis release band
        ctx.set_source_rgba(0.96, 0.34, 0.42, 0.14)
        ctx.rectangle(xr, y_max, max(2.0, xb - xr), y_perf - y_max)
        ctx.fill()

        # Curve path
        ctx.set_source_rgb(0.35, 0.72, 0.98)
        ctx.set_line_width(2.4)
        ctx.move_to(pl, y_idle)
        ctx.line_to(xw, y_idle)
        ctx.line_to(xw, y_bal)
        ctx.line_to(xp, y_bal)
        ctx.line_to(xp, y_perf)
        ctx.line_to(xb, y_perf)
        ctx.line_to(xb, y_max)
        ctx.line_to(pl + pw, y_max)
        ctx.stroke()

        # Live temperature vertical marker
        if self.current_temp_c is not None:
            tx = self._x_for_temp(self.current_temp_c)
            ctx.save()
            ctx.set_dash([3.0, 3.0])
            ctx.set_source_rgba(0.45, 0.95, 0.65, 0.85)
            ctx.set_line_width(1.4)
            ctx.move_to(tx, pt)
            ctx.line_to(tx, pt + ph)
            ctx.stroke()
            ctx.restore()

        # Draggable handles
        for key, hx, hy, lbl, rgb in self._handle_coords():
            val = getattr(self.config, f"{key}_temp_c" if key != "warm" else "warm_temp_c")
            ctx.set_source_rgb(*rgb)
            ctx.arc(hx, hy, 6.5, 0, math.tau)
            ctx.fill()
            ctx.set_source_rgb(1, 1, 1)
            ctx.set_line_width(1.4)
            ctx.arc(hx, hy, 6.5, 0, math.tau)
            ctx.stroke()
            ctx.move_to(hx + 8, hy - 4)
            ctx.show_text(f"{lbl} {val}°")

        return False


