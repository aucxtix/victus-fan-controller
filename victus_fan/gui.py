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


