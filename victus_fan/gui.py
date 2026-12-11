"""Compact, accessible GTK3 Control Center GUI for Linux Fan Controller."""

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
window.fanctrl-window {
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


def pick_theme_icon(
    candidates: tuple[str, ...] = (
        "weather-windy-symbolic",
        "speedometer-symbolic",
        "preferences-system-symbolic",
    )
) -> str:
    """Return the first available icon name in the active GTK theme."""
    theme = Gtk.IconTheme.get_default()
    if theme is not None:
        for name in candidates:
            if theme.has_icon(name):
                return name
    return "preferences-system-symbolic"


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
            "Displays recent CPU/GPU temperature and Fan RPM history.",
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
    """Interactive Temperature-vs-Cooling Curve editor.

    Supports both:
    - 5-point PWM % curve dragging when hwmon exposes pwm1/pwm2
    - Tiered thermal-profile + Max Boost threshold dragging on firmware-managed laptops
    """

    TEMP_MIN = 35
    TEMP_MAX = 100

    def __init__(
        self,
        config: FanConfig,
        manual_pwm_supported: bool,
        on_thresholds_dragged: Callable[[str, int], None],
        on_pwm_point_dragged: Callable[[int, int, int], None],
    ) -> None:
        super().__init__()
        self.set_size_request(-1, 155)
        self.config = config
        self.manual_pwm_supported = manual_pwm_supported
        self.on_thresholds_dragged = on_thresholds_dragged
        self.on_pwm_point_dragged = on_pwm_point_dragged
        self.current_temp_c: Optional[float] = None
        self._dragging_tier: Optional[str] = None
        self._dragging_pt_idx: Optional[int] = None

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
            "Drag control points directly on the curve to tune fan speed vs temperature.",
        )

    def _plot_rect(self) -> tuple[float, float, float, float]:
        alloc = self.get_allocation()
        pad_l = 44.0 if self.manual_pwm_supported else 72.0
        pad_r, pad_t, pad_b = 18.0, 14.0, 24.0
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

    def _y_for_pct(self, pct: float) -> float:
        _pl, pt, _pw, ph = self._plot_rect()
        return pt + ph * (1.0 - max(0.0, min(100.0, pct)) / 100.0)

    def _pct_for_y(self, y: float) -> int:
        _pl, pt, _pw, ph = self._plot_rect()
        frac = 1.0 - max(0.0, min(1.0, (y - pt) / ph))
        return round(frac * 100)

    def _handle_coords(self) -> list[tuple[str, float, float, str, tuple[float, float, float]]]:
        _pl, pt, _pw, ph = self._plot_rect()
        return [
            ("warm", self._x_for_temp(self.config.warm_temp_c), pt + ph * 0.60, "Bal", (0.22, 0.74, 0.97)),
            ("perf", self._x_for_temp(self.config.perf_temp_c), pt + ph * 0.35, "Perf", (0.98, 0.65, 0.24)),
            ("boost", self._x_for_temp(self.config.boost_temp_c), pt + ph * 0.10, "Max", (0.96, 0.34, 0.42)),
        ]

    def _on_press(self, _w: Gtk.Widget, ev: Gdk.EventButton) -> bool:
        if ev.button != 1:
            return False
        if self.manual_pwm_supported:
            best_idx = None
            best_dist = 18.0
            for idx, pt in enumerate(self.config.curve_points):
                hx = self._x_for_temp(pt["temp_c"])
                hy = self._y_for_pct(pt["speed_pct"])
                d = math.hypot(ev.x - hx, ev.y - hy)
                if d < best_dist:
                    best_dist = d
                    best_idx = idx
            self._dragging_pt_idx = best_idx
            return best_idx is not None

        best_key = None
        best_dist = 18.0
        for key, hx, hy, _lbl, _rgb in self._handle_coords():
            d = math.hypot(ev.x - hx, ev.y - hy)
            if d < best_dist:
                best_dist = d
                best_key = key
        self._dragging_tier = best_key
        return best_key is not None

    def _on_release(self, _w: Gtk.Widget, _ev: Gdk.EventButton) -> bool:
        self._dragging_tier = None
        self._dragging_pt_idx = None
        return False

    def _on_motion(self, _w: Gtk.Widget, ev: Gdk.EventMotion) -> bool:
        if self._dragging_pt_idx is not None:
            temp = self._temp_for_x(ev.x)
            pct = self._pct_for_y(ev.y)
            self.on_pwm_point_dragged(self._dragging_pt_idx, temp, pct)
            return True
        if self._dragging_tier is not None:
            temp = self._temp_for_x(ev.x)
            self.on_thresholds_dragged(self._dragging_tier, temp)
            return True
        return False

    def _on_draw(self, _widget: Gtk.Widget, ctx: cairo.Context) -> bool:
        alloc = self.get_allocation()
        w, h = alloc.width, alloc.height
        if w < 60 or h < 60:
            return False

        ctx.set_source_rgb(0.09, 0.11, 0.14)
        ctx.rectangle(0, 0, w, h)
        ctx.fill()

        pl, pt, pw, ph = self._plot_rect()
        ctx.set_font_size(9.5)

        for temp in range(40, 101, 10):
            x = self._x_for_temp(temp)
            ctx.set_source_rgba(1, 1, 1, 0.06)
            ctx.move_to(x, pt)
            ctx.line_to(x, pt + ph)
            ctx.stroke()
            ctx.set_source_rgb(0.58, 0.64, 0.74)
            ctx.move_to(x - 10, h - 6)
            ctx.show_text(f"{temp}°C")

        if self.manual_pwm_supported:
            for pct in (0, 25, 50, 75, 100):
                y = self._y_for_pct(pct)
                ctx.set_source_rgba(1, 1, 1, 0.08)
                ctx.move_to(pl, y)
                ctx.line_to(pl + pw, y)
                ctx.stroke()
                ctx.set_source_rgb(0.66, 0.72, 0.82)
                ctx.move_to(6, y + 3)
                ctx.show_text(f"{pct}%")

            pts = sorted(self.config.curve_points, key=lambda p: p["temp_c"])
            if pts:
                ctx.set_source_rgb(0.35, 0.72, 0.98)
                ctx.set_line_width(2.4)
                ctx.move_to(pl, self._y_for_pct(pts[0]["speed_pct"]))
                for p in pts:
                    ctx.line_to(self._x_for_temp(p["temp_c"]), self._y_for_pct(p["speed_pct"]))
                ctx.line_to(pl + pw, self._y_for_pct(pts[-1]["speed_pct"]))
                ctx.stroke()

                for p in pts:
                    hx = self._x_for_temp(p["temp_c"])
                    hy = self._y_for_pct(p["speed_pct"])
                    ctx.set_source_rgb(0.22, 0.74, 0.97)
                    ctx.arc(hx, hy, 6.0, 0, math.tau)
                    ctx.fill()
                    ctx.set_source_rgb(1, 1, 1)
                    ctx.set_line_width(1.4)
                    ctx.arc(hx, hy, 6.0, 0, math.tau)
                    ctx.stroke()
                    ctx.move_to(hx + 7, hy - 5)
                    ctx.show_text(f"{p['temp_c']}°:{p['speed_pct']}%")
        else:
            tiers = [
                (0.85, f"Idle ({self.config.idle_profile.title()})"),
                (0.60, "Balanced"),
                (0.35, "Performance"),
                (0.10, "Max 100%"),
            ]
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

            xw = self._x_for_temp(self.config.warm_temp_c)
            xp = self._x_for_temp(self.config.perf_temp_c)
            xb = self._x_for_temp(self.config.boost_temp_c)
            xr = self._x_for_temp(self.config.boost_temp_c - self.config.hysteresis_c)

            y_idle, y_bal, y_perf, y_max = (
                pt + ph * 0.85,
                pt + ph * 0.60,
                pt + ph * 0.35,
                pt + ph * 0.10,
            )

            ctx.set_source_rgba(0.96, 0.34, 0.42, 0.14)
            ctx.rectangle(xr, y_max, max(2.0, xb - xr), y_perf - y_max)
            ctx.fill()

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

            for key, hx, hy, lbl, rgb in self._handle_coords():
                val = getattr(self.config, f"{key}_temp_c")
                ctx.set_source_rgb(*rgb)
                ctx.arc(hx, hy, 6.5, 0, math.tau)
                ctx.fill()
                ctx.set_source_rgb(1, 1, 1)
                ctx.set_line_width(1.4)
                ctx.arc(hx, hy, 6.5, 0, math.tau)
                ctx.stroke()
                ctx.move_to(hx + 8, hy - 4)
                ctx.show_text(f"{lbl} {val}°")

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

        return False


class FanControlWindow(Gtk.Window):
    """Compact, accessible GTK3 Control Center window."""

    def __init__(
        self,
        config: Optional[FanConfig] = None,
        controller: Optional[HardwareController] = None,
        curve_engine: Optional[SmartCurveEngine] = None,
        on_config_changed: Optional[Callable[[FanConfig], None]] = None,
        embedded_in_tray: bool = False,
        on_quit_requested: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(title=APP_NAME)
        self.set_default_size(550, 520)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_icon_name(pick_theme_icon())
        self.get_style_context().add_class("fanctrl-window")

        self._apply_css()

        self.config: FanConfig = config or FanConfig.load()
        self.sys_info: SystemInfo = discover_system(
            preferred_driver=self.config.preferred_hwmon or None
        )
        self.controller: HardwareController = controller or HardwareController()
        self.curve_engine: SmartCurveEngine = curve_engine or SmartCurveEngine()
        self.on_config_changed = on_config_changed
        self.embedded_in_tray = embedded_in_tray
        self.on_quit_requested = on_quit_requested

        self._poll_source_id: Optional[int] = None
        self._busy_poll = False
        self._busy_apply = False
        self._suppress_signals = False
        self._last_snap: Optional[TelemetrySnapshot] = None

        self._build_ui()
        self._install_shortcuts()
        self._sync_controls_from_config()

        if embedded_in_tray:
            self.connect("delete-event", self._on_hide_instead_of_quit)
        else:
            self.connect("delete-event", self._on_quit_cleanup)
            self._restart_polling()

    def _apply_css(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_data(APP_CSS)
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _install_shortcuts(self) -> None:
        accel = Gtk.AccelGroup()
        self.add_accel_group(accel)

        def bind(key_name: str, mod: Gdk.ModifierType, cb: Callable[[], None]) -> None:
            keyval, _ = Gtk.accelerator_parse(key_name)
            accel.connect(keyval, mod, Gtk.AccelFlags.VISIBLE, lambda *_a: cb() or True)

        ctrl = Gdk.ModifierType.CONTROL_MASK
        bind("1", ctrl, lambda: self.stack.set_visible_child_name("control"))
        bind("2", ctrl, lambda: self.stack.set_visible_child_name("curve"))
        bind("3", ctrl, lambda: self.stack.set_visible_child_name("system"))
        bind("a", ctrl, lambda: self._on_mode_clicked(None, "auto"))
        bind("s", ctrl, lambda: self._on_mode_clicked(None, "smart"))
        bind("b", ctrl, lambda: self._on_mode_clicked(None, "max"))
        bind("q", ctrl, self._trigger_quit)
        if self.embedded_in_tray:
            bind("Escape", Gdk.ModifierType(0), self.hide)
            bind("w", ctrl, self.hide)

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_margin_top(10)
        root.set_margin_bottom(10)
        root.set_margin_start(12)
        root.set_margin_end(12)
        self.add(root)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        title_lbl = Gtk.Label(label=f"{APP_NAME} v{__version__}", xalign=0)
        title_lbl.get_style_context().add_class("header-title")
        sub_lbl = Gtk.Label(
            label=f"{self.sys_info.product_name} · Driver: {self.sys_info.fan_driver_name}",
            xalign=0,
        )
        sub_lbl.get_style_context().add_class("header-subtitle")
        title_box.pack_start(title_lbl, False, False, 0)
        title_box.pack_start(sub_lbl, False, False, 0)
        header.pack_start(title_box, True, True, 0)

        self.power_badge = Gtk.Label(label="")
        self.power_badge.get_style_context().add_class("header-subtitle")
        header.pack_end(self.power_badge, False, False, 4)

        self.mode_pill = Gtk.Label(label="AUTO")
        self.mode_pill.get_style_context().add_class("status-pill-auto")
        header.pack_end(self.mode_pill, False, False, 0)
        root.pack_start(header, False, False, 0)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.stack.set_transition_duration(140)

        switcher = Gtk.StackSwitcher()
        switcher.set_stack(self.stack)
        switcher.set_halign(Gtk.Align.CENTER)
        _set_a11y(switcher, "Navigation Tabs", "Switch between Control, Fan Curve, and System tabs (Ctrl+1/2/3).")
        root.pack_start(switcher, False, False, 0)

        self.stack.add_titled(self._build_control_tab(), "control", "Control")
        self.stack.add_titled(self._build_curve_tab(), "curve", "Fan Curve")
        self.stack.add_titled(self._build_system_tab(), "system", "System")
        root.pack_start(self.stack, True, True, 0)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.feedback_lbl = Gtk.Label(label="Ready (Ctrl+1/2/3 tabs · Ctrl+A/S/B modes)", xalign=0)
        self.feedback_lbl.get_style_context().add_class("metric-sub")
        self.feedback_lbl.set_ellipsize(3)
        footer.pack_start(self.feedback_lbl, True, True, 0)

        if self.embedded_in_tray:
            hide_btn = Gtk.Button(label="Hide to Tray")
            _set_a11y(hide_btn, "Hide to Tray", "Minimize window to panel tray (Esc)")
            hide_btn.connect("clicked", lambda *_: self.hide())
            footer.pack_end(hide_btn, False, False, 0)
        else:
            tray_btn = Gtk.Button(label="Move to Tray")
            _set_a11y(tray_btn, "Move to Tray", "Start system tray applet and close this standalone window")
            tray_btn.connect("clicked", self._on_launch_tray)
            footer.pack_end(tray_btn, False, False, 0)

        root.pack_end(footer, False, False, 0)

    def _build_control_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        if not self.sys_info.helper_installed:
            warn_box = Gtk.Box()
            warn_box.get_style_context().add_class("banner-warn")
            warn_lbl = Gtk.Label(
                label="Polkit helper not installed yet (writes prompt via pkexec). Run 'sudo ./install.sh' for seamless switching.",
                xalign=0,
            )
            warn_lbl.set_line_wrap(True)
            warn_box.pack_start(warn_lbl, True, True, 0)
            box.pack_start(warn_box, False, False, 0)

        grid = Gtk.Grid(column_spacing=8, row_spacing=8, column_homogeneous=True)
        self.lbl_fan1_val, self.lbl_fan1_sub = self._make_card(grid, 0, 0, "FAN 1")
        self.lbl_fan2_val, self.lbl_fan2_sub = self._make_card(grid, 1, 0, "FAN 2 / AUX")
        self.lbl_cpu_val, self.lbl_cpu_sub = self._make_card(grid, 0, 1, "CPU PACKAGE")
        self.lbl_gpu_val, self.lbl_gpu_sub = self._make_card(grid, 1, 1, "GPU")
        box.pack_start(grid, False, False, 0)

        chart_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        chart_card.get_style_context().add_class("section-card")
        self.chart = TelemetryChart()
        chart_card.pack_start(self.chart, True, True, 0)
        box.pack_start(chart_card, True, True, 0)

        ctrl_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        ctrl_card.get_style_context().add_class("section-card")

        mode_lbl = Gtk.Label(label="Fan Mode", xalign=0)
        mode_lbl.get_style_context().add_class("metric-label")
        ctrl_card.pack_start(mode_lbl, False, False, 0)

        mode_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, homogeneous=True)
        self.mode_buttons: dict[str, Gtk.Button] = {}
        modes = [("auto", "Auto (BIOS)"), ("smart", "Smart Curve"), ("max", "Max Boost")]
        if self.sys_info.manual_pwm_supported:
            modes.append(("manual", "Manual PWM"))
        for key, label in modes:
            btn = Gtk.Button(label=label)
            btn.get_style_context().add_class("mode-btn")
            _set_a11y(btn, f"Fan Mode {label}", f"Switch fan mode to {label}")
            btn.connect("clicked", self._on_mode_clicked, key)
            self.mode_buttons[key] = btn
            mode_row.pack_start(btn, True, True, 0)
        ctrl_card.pack_start(mode_row, False, False, 0)

        self.profile_buttons: dict[str, Gtk.Button] = {}
        if self.sys_info.profile_choices:
            prof_lbl = Gtk.Label(label="System Thermal Profile", xalign=0)
            prof_lbl.get_style_context().add_class("metric-label")
            ctrl_card.pack_start(prof_lbl, False, False, 0)

            prof_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, homogeneous=True)
            for prof in self.sys_info.profile_choices:
                btn = Gtk.Button(label=prof.replace("-", " ").title())
                btn.get_style_context().add_class("mode-btn")
                _set_a11y(btn, f"Thermal Profile {prof}", f"Set firmware thermal profile to {prof}")
                btn.connect("clicked", self._on_profile_clicked, prof)
                self.profile_buttons[prof] = btn
                prof_row.pack_start(btn, True, True, 0)
            ctrl_card.pack_start(prof_row, False, False, 0)

        if self.sys_info.manual_pwm_supported:
            self.scale_cpu = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 5)
            self.scale_gpu = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 5)
            apply_btn = Gtk.Button(label="Apply Manual PWM %")
            apply_btn.connect("clicked", self._on_apply_manual_pwm)
            ctrl_card.pack_start(self.scale_cpu, False, False, 0)
            ctrl_card.pack_start(self.scale_gpu, False, False, 0)
            ctrl_card.pack_start(apply_btn, False, False, 0)

        box.pack_start(ctrl_card, False, False, 0)
        return box

    def _build_curve_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        preset_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        preset_card.get_style_context().add_class("section-card")
        p_lbl = Gtk.Label(label="Quick Cooling Presets (activates Smart Curve)", xalign=0)
        p_lbl.get_style_context().add_class("section-title")
        preset_card.pack_start(p_lbl, False, False, 0)

        p_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, homogeneous=True)
        for key, data in CURVE_PRESETS.items():
            btn = Gtk.Button(label=str(data["label"]))
            _set_a11y(btn, f"Preset {data['label']}", f"Apply {data['label']} temperature-vs-fan curve")
            btn.connect("clicked", self._on_preset_clicked, key)
            p_row.pack_start(btn, True, True, 0)
        preset_card.pack_start(p_row, False, False, 0)
        box.pack_start(preset_card, False, False, 0)

        graph_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        graph_card.get_style_context().add_class("section-card")
        g_lbl = Gtk.Label(label="Temperature vs Cooling Curve (drag handles or edit values below)", xalign=0)
        g_lbl.get_style_context().add_class("section-title")
        graph_card.pack_start(g_lbl, False, False, 0)
        self.curve_canvas = InteractiveCurveCanvas(
            self.config,
            self.sys_info.manual_pwm_supported,
            self._on_curve_dragged,
            self._on_pwm_point_dragged,
        )
        graph_card.pack_start(self.curve_canvas, True, True, 0)

        self.smart_status_lbl = Gtk.Label(label="Smart Curve standby", xalign=0)
        self.smart_status_lbl.get_style_context().add_class("metric-sub")
        graph_card.pack_start(self.smart_status_lbl, False, False, 0)
        box.pack_start(graph_card, True, True, 0)

        tune_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        tune_card.get_style_context().add_class("section-card")
        sgrid = Gtk.Grid(column_spacing=10, row_spacing=6)

        self.combo_sensor = Gtk.ComboBoxText()
        for sid, sname in (
            ("max", "Max (CPU / GPU)"),
            ("cpu", "CPU Package"),
            ("gpu", "GPU"),
            ("nvme", "NVMe SSD"),
        ):
            self.combo_sensor.append(sid, sname)
        _set_a11y(self.combo_sensor, "Trigger Sensor", "Select which temperature sensor drives Smart Curve")
        self.combo_sensor.connect("changed", self._on_smart_setting_changed)

        self.combo_idle_prof = Gtk.ComboBoxText()
        self.combo_idle_prof.append("quiet", "Quiet / Low-Power")
        self.combo_idle_prof.append("cool", "Cool (Active Airflow)")
        _set_a11y(self.combo_idle_prof, "Idle Profile", "Thermal profile used when temperature is below Balanced threshold")
        self.combo_idle_prof.connect("changed", self._on_smart_setting_changed)

        self.spin_warm = Gtk.SpinButton.new_with_range(40, 85, 1)
        self.spin_perf = Gtk.SpinButton.new_with_range(45, 92, 1)
        self.spin_boost = Gtk.SpinButton.new_with_range(60, 98, 1)
        self.spin_hyst = Gtk.SpinButton.new_with_range(2, 20, 1)
        self.spin_hold = Gtk.SpinButton.new_with_range(5, 120, 5)
        for sp, name in (
            (self.spin_warm, "Balanced Tier Temperature"),
            (self.spin_perf, "Performance Tier Temperature"),
            (self.spin_boost, "Max Boost Trigger Temperature"),
            (self.spin_hyst, "Cool-down Hysteresis"),
            (self.spin_hold, "Minimum Boost Hold Seconds"),
        ):
            _set_a11y(sp, name)
            sp.connect("value-changed", self._on_smart_setting_changed)

        sgrid.attach(Gtk.Label(label="Sensor:", xalign=0), 0, 0, 1, 1)
        sgrid.attach(self.combo_sensor, 1, 0, 1, 1)
        sgrid.attach(Gtk.Label(label="Idle Tier:", xalign=0), 2, 0, 1, 1)
        sgrid.attach(self.combo_idle_prof, 3, 0, 1, 1)

        sgrid.attach(Gtk.Label(label="Balanced (°C):", xalign=0), 0, 1, 1, 1)
        sgrid.attach(self.spin_warm, 1, 1, 1, 1)
        sgrid.attach(Gtk.Label(label="Perf (°C):", xalign=0), 2, 1, 1, 1)
        sgrid.attach(self.spin_perf, 3, 1, 1, 1)

        sgrid.attach(Gtk.Label(label="Max Boost (°C):", xalign=0), 0, 2, 1, 1)
        sgrid.attach(self.spin_boost, 1, 2, 1, 1)
        sgrid.attach(Gtk.Label(label="Hysteresis (°C):", xalign=0), 2, 2, 1, 1)
        sgrid.attach(self.spin_hyst, 3, 2, 1, 1)

        sgrid.attach(Gtk.Label(label="Min Hold (s):", xalign=0), 0, 3, 1, 1)
        sgrid.attach(self.spin_hold, 1, 3, 1, 1)

        tune_card.pack_start(sgrid, False, False, 0)
        box.pack_start(tune_card, False, False, 0)
        return box

    def _build_system_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        asset_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        asset_card.get_style_context().add_class("section-card")
        hdr = Gtk.Label(label="System Asset & Low-Overhead Options", xalign=0)
        hdr.get_style_context().add_class("section-title")
        asset_card.pack_start(hdr, False, False, 0)

        self.chk_gpu_sleep = Gtk.CheckButton(
            label="Protect battery: never wake sleeping NVIDIA GPU (D3cold)"
        )
        _set_a11y(self.chk_gpu_sleep, "Protect Sleeping GPU")
        self.chk_gpu_sleep.connect("toggled", self._on_system_setting_changed)
        asset_card.pack_start(self.chk_gpu_sleep, False, False, 0)

        self.chk_battery_aware = Gtk.CheckButton(
            label="Power-aware cooling: soften fan aggressiveness on Battery"
        )
        _set_a11y(self.chk_battery_aware, "Power-Aware Cooling")
        self.chk_battery_aware.connect("toggled", self._on_system_setting_changed)
        asset_card.pack_start(self.chk_battery_aware, False, False, 0)

        self.chk_notify = Gtk.CheckButton(
            label="Show desktop notifications when Max Boost engages/releases"
        )
        self.chk_notify.connect("toggled", self._on_system_setting_changed)
        asset_card.pack_start(self.chk_notify, False, False, 0)

        self.chk_restore_exit = Gtk.CheckButton(
            label="Restore BIOS Auto fan control safely on app exit"
        )
        self.chk_restore_exit.connect("toggled", self._on_system_setting_changed)
        asset_card.pack_start(self.chk_restore_exit, False, False, 0)

        poll_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        poll_row.pack_start(Gtk.Label(label="Sensor poll interval (seconds):", xalign=0), False, False, 0)
        self.spin_poll = Gtk.SpinButton.new_with_range(1, 10, 1)
        _set_a11y(self.spin_poll, "Poll Interval Seconds", "Higher intervals reduce background CPU overhead")
        self.spin_poll.connect("value-changed", self._on_system_setting_changed)
        poll_row.pack_start(self.spin_poll, False, False, 0)
        asset_card.pack_start(poll_row, False, False, 0)

        box.pack_start(asset_card, False, False, 0)

        info_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        info_card.get_style_context().add_class("section-card")
        ihdr = Gtk.Label(label="Detected Hardware & Integration", xalign=0)
        ihdr.get_style_context().add_class("section-title")
        info_card.pack_start(ihdr, False, False, 0)

        hw_text = (
            f"System: {self.sys_info.vendor} {self.sys_info.product_name} ({self.sys_info.board_name})\n"
            f"Fan hwmon: {self.sys_info.fan_hwmon_path or 'Not found'} (driver: {self.sys_info.fan_driver_name}, fans: {self.sys_info.fan_count})\n"
            f"Profiles: {', '.join(self.sys_info.profile_choices) or 'None exposed'}\n"
            f"Manual PWM registers: {'Available (0-100%)' if self.sys_info.manual_pwm_supported else 'Firmware Auto/Max + Profiles'}\n"
            f"Polkit Helper: {'Installed (/usr/local/libexec/victus-fan-ctl)' if self.sys_info.helper_installed else 'Local (pkexec prompts)'}"
        )
        hw_lbl = Gtk.Label(label=hw_text, xalign=0)
        hw_lbl.set_line_wrap(True)
        hw_lbl.get_style_context().add_class("metric-sub")
        info_card.pack_start(hw_lbl, False, False, 0)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        reset_btn = Gtk.Button(label="Reset Defaults")
        _set_a11y(reset_btn, "Reset Defaults")
        reset_btn.connect("clicked", self._on_reset_defaults)
        btn_row.pack_start(reset_btn, False, False, 0)
        info_card.pack_start(btn_row, False, False, 0)

        box.pack_start(info_card, False, False, 0)
        return box

    def _make_card(
        self, grid: Gtk.Grid, col: int, row: int, title: str
    ) -> tuple[Gtk.Label, Gtk.Label]:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        box.get_style_context().add_class("metric-card")
        lbl_t = Gtk.Label(label=title, xalign=0)
        lbl_t.get_style_context().add_class("metric-label")
        lbl_v = Gtk.Label(label="--", xalign=0)
        lbl_v.get_style_context().add_class("metric-value")
        lbl_s = Gtk.Label(label="--", xalign=0)
        lbl_s.get_style_context().add_class("metric-sub")
        box.pack_start(lbl_t, False, False, 0)
        box.pack_start(lbl_v, False, False, 0)
        box.pack_start(lbl_s, False, False, 0)
        grid.attach(box, col, row, 1, 1)
        return lbl_v, lbl_s

    def _sync_controls_from_config(self) -> None:
        self._suppress_signals = True
        try:
            self.combo_sensor.set_active_id(self.config.sensor_source)
            self.combo_idle_prof.set_active_id(self.config.idle_profile)
            self.spin_warm.set_value(self.config.warm_temp_c)
            self.spin_perf.set_value(self.config.perf_temp_c)
            self.spin_boost.set_value(self.config.boost_temp_c)
            self.spin_hyst.set_value(self.config.hysteresis_c)
            self.spin_hold.set_value(self.config.min_hold_secs)
            self.chk_gpu_sleep.set_active(self.config.respect_gpu_sleep)
            self.chk_battery_aware.set_active(self.config.battery_saver_auto)
            self.chk_notify.set_active(self.config.notifications_enabled)
            self.chk_restore_exit.set_active(self.config.restore_auto_on_exit)
            self.spin_poll.set_value(max(1, round(self.config.poll_interval_ms / 1000)))
            if self.sys_info.manual_pwm_supported:
                self.scale_cpu.set_value(self.config.manual_cpu_pct)
                self.scale_gpu.set_value(self.config.manual_gpu_pct)
        finally:
            self._suppress_signals = False
        self._refresh_button_highlights()
        self.curve_canvas.queue_draw()

    def _refresh_button_highlights(self) -> None:
        for key, btn in self.mode_buttons.items():
            ctx = btn.get_style_context()
            if key == self.config.mode:
                ctx.add_class("mode-btn-active")
            else:
                ctx.remove_class("mode-btn-active")

        for prof, btn in self.profile_buttons.items():
            ctx = btn.get_style_context()
            if prof == self.config.profile:
                ctx.add_class("mode-btn-active")
            else:
                ctx.remove_class("mode-btn-active")

    def update_from_snapshot(
        self, snap: TelemetrySnapshot, decision: Optional[CurveDecision] = None
    ) -> None:
        """Update all UI labels and charts from a telemetry snapshot."""
        self._last_snap = snap
        f1 = f"{snap.fan1_rpm} RPM" if snap.fan1_rpm is not None else "N/A"
        if snap.fan2_rpm is not None:
            f2 = f"{snap.fan2_rpm} RPM"
        elif snap.acpi_fan_rpm is not None:
            f2 = f"{snap.acpi_fan_rpm} RPM"
        else:
            f2 = "Single Fan"
        self.lbl_fan1_val.set_text(f1)
        self.lbl_fan1_sub.set_text(
            f"HW: {snap.pwm_mode.upper()}"
            + (f" ({snap.pwm1_pct}%)" if snap.pwm1_pct is not None else "")
        )
        self.lbl_fan2_val.set_text(f2)
        prof_disp = (
            snap.platform_profile.capitalize()
            if snap.platform_profile != "none"
            else self.sys_info.fan_driver_name
        )
        self.lbl_fan2_sub.set_text(f"Profile: {prof_disp}")

        cpu_str = f"{snap.cpu_temp_c:.1f} °C" if snap.cpu_temp_c is not None else "N/A"
        self.lbl_cpu_val.set_text(cpu_str)
        nvme_str = f"NVMe: {snap.nvme_temp_c:.1f}°C" if snap.nvme_temp_c is not None else "NVMe: --"
        acpi_str = f"ACPI: {snap.acpi_temp_c:.1f}°C" if snap.acpi_temp_c is not None else ""
        self.lbl_cpu_sub.set_text(f"{nvme_str}  {acpi_str}".strip())

        if snap.gpu_sleeping:
            self.lbl_gpu_val.set_text("Sleeping")
            self.lbl_gpu_sub.set_text("D3cold power-save")
        elif snap.gpu_temp_c is not None:
            self.lbl_gpu_val.set_text(f"{snap.gpu_temp_c:.1f} °C")
            max_t = snap.max_cpu_gpu_temp
            self.lbl_gpu_sub.set_text(
                f"Peak CPU/GPU: {max_t:.1f}°C" if max_t is not None else "Active"
            )
        else:
            self.lbl_gpu_val.set_text("Idle / iGPU")
            self.lbl_gpu_sub.set_text("No discrete GPU temp")

        if snap.ac_online is True:
            self.power_badge.set_text("AC Power")
        elif snap.ac_online is False:
            self.power_badge.set_text("Battery")
        else:
            self.power_badge.set_text("")

        pill_ctx = self.mode_pill.get_style_context()
        for cls in ("status-pill-auto", "status-pill-max", "status-pill-smart"):
            pill_ctx.remove_class(cls)
        if self.config.mode == "smart":
            pill_ctx.add_class("status-pill-smart")
            suffix = "BOOST" if (decision and decision.boost_active) else snap.pwm_mode.upper()
            self.mode_pill.set_text(f"SMART · {suffix}")
        elif snap.pwm_mode == "max":
            pill_ctx.add_class("status-pill-max")
            self.mode_pill.set_text("MAX BOOST")
        else:
            pill_ctx.add_class("status-pill-auto")
            prof_tag = f" · {snap.platform_profile.upper()}" if snap.platform_profile != "none" else ""
            self.mode_pill.set_text(f"{snap.pwm_mode.upper()}{prof_tag}")

        if decision is not None:
            self.smart_status_lbl.set_text(f"Status: {decision.reason}")
        else:
            self.smart_status_lbl.set_text(
                f"Standby: boosts at {self.config.boost_temp_c}°C, "
                f"releases at {self.config.boost_temp_c - self.config.hysteresis_c}°C"
            )

        self.curve_canvas.current_temp_c = self.curve_engine.select_sensor_temp(
            snap, self.config.sensor_source
        )
        if self.curve_canvas.get_mapped():
            self.curve_canvas.queue_draw()

        boost_line = self.config.boost_temp_c if self.config.mode == "smart" else None
        self.chart.push(snap, boost_line, redraw=self.is_visible())

        if self.config.mode != "smart" and snap.platform_profile in self.profile_buttons:
            if self.config.profile != snap.platform_profile:
                self.config.profile = snap.platform_profile
                self._refresh_button_highlights()

    def _on_mode_clicked(self, _btn: Optional[Gtk.Button], mode: str) -> None:
        if mode == "manual" and not self.sys_info.manual_pwm_supported:
            return
        prev_mode = self.config.mode
        self.config.mode = mode
        self.config.save()
        self._refresh_button_highlights()

        if mode == "smart":
            self.curve_engine.reset()
            self.feedback_lbl.set_text("Smart Curve activated.")
            if self.on_config_changed:
                self.on_config_changed(self.config)
            return

        if self.on_config_changed:
            self.on_config_changed(self.config)

        self._apply_async(
            lambda: self.controller.set_fan_mode(mode),
            f"Fan mode set to {mode.upper()}",
            revert_mode=prev_mode,
        )

    def _on_profile_clicked(self, _btn: Gtk.Button, profile: str) -> None:
        prev_mode = self.config.mode
        prev_profile = self.config.profile
        self.config.profile = profile
        if self.config.mode == "smart":
            self.config.mode = "auto"
        self.config.save()
        self._refresh_button_highlights()
        if self.on_config_changed:
            self.on_config_changed(self.config)
        self._apply_async(
            lambda: self.controller.set_platform_profile(profile),
            f"Thermal profile set to {profile.capitalize()}",
            revert_mode=prev_mode,
            revert_profile=prev_profile,
        )

    def _on_apply_manual_pwm(self, _btn: Gtk.Button) -> None:
        cpu_pct = int(self.scale_cpu.get_value())
        gpu_pct = int(self.scale_gpu.get_value())
        self.config.mode = "manual"
        self.config.manual_cpu_pct = cpu_pct
        self.config.manual_gpu_pct = gpu_pct
        self.config.save()
        self._refresh_button_highlights()
        prof = self.config.profile if self.sys_info.profile_choices else None
        self._apply_async(
            lambda: self.controller.apply_state("manual", prof, cpu_pct, gpu_pct),
            f"Manual PWM set: Fan 1 {cpu_pct}%, Fan 2 {gpu_pct}%",
        )

    def _on_preset_clicked(self, _btn: Optional[Gtk.Button], preset_key: str) -> None:
        self.config.apply_preset(preset_key)
        self.config.save()
        self.curve_engine.reset()
        self._sync_controls_from_config()
        if self.on_config_changed:
            self.on_config_changed(self.config)
        label = CURVE_PRESETS[preset_key]["label"]
        self.feedback_lbl.set_text(f"Applied '{label}' Smart Curve preset.")

    def _on_curve_dragged(self, handle_key: str, temp: int) -> None:
        if handle_key == "warm":
            self.config.warm_temp_c = min(temp, self.config.perf_temp_c - 3)
        elif handle_key == "perf":
            self.config.perf_temp_c = max(
                self.config.warm_temp_c + 3, min(temp, self.config.boost_temp_c - 3)
            )
        elif handle_key == "boost":
            self.config.boost_temp_c = max(self.config.perf_temp_c + 3, temp)
        self.config.save()
        self._sync_controls_from_config()
        if self.on_config_changed:
            self.on_config_changed(self.config)
        self.feedback_lbl.set_text(
            f"Curve updated: Bal {self.config.warm_temp_c}°C · Perf {self.config.perf_temp_c}°C · Max {self.config.boost_temp_c}°C"
        )

    def _on_pwm_point_dragged(self, pt_idx: int, temp: int, pct: int) -> None:
        pts = self.config.curve_points
        if not (0 <= pt_idx < len(pts)):
            return
        min_t = pts[pt_idx - 1]["temp_c"] + 2 if pt_idx > 0 else 35
        max_t = pts[pt_idx + 1]["temp_c"] - 2 if pt_idx + 1 < len(pts) else 98
        pts[pt_idx]["temp_c"] = max(min_t, min(max_t, temp))
        pts[pt_idx]["speed_pct"] = max(0, min(100, pct))
        self.config.save()
        self.curve_canvas.queue_draw()
        if self.on_config_changed:
            self.on_config_changed(self.config)
        self.feedback_lbl.set_text(
            f"Curve point {pt_idx + 1}: {pts[pt_idx]['temp_c']}°C -> {pts[pt_idx]['speed_pct']}%"
        )

    def _on_smart_setting_changed(self, *_args: object) -> None:
        if self._suppress_signals:
            return
        self.config.sensor_source = self.combo_sensor.get_active_id() or "max"
        self.config.idle_profile = self.combo_idle_prof.get_active_id() or "quiet"

        warm = int(self.spin_warm.get_value())
        perf = int(self.spin_perf.get_value())
        boost = int(self.spin_boost.get_value())
        if perf < warm + 3:
            perf = warm + 3
        if boost < perf + 3:
            boost = perf + 3

        self.config.warm_temp_c = warm
        self.config.perf_temp_c = perf
        self.config.boost_temp_c = boost
        self.config.hysteresis_c = int(self.spin_hyst.get_value())
        self.config.min_hold_secs = int(self.spin_hold.get_value())
        self.config.save()
        self._sync_controls_from_config()
        if self.on_config_changed:
            self.on_config_changed(self.config)
        self.feedback_lbl.set_text("Fan curve settings saved.")

    def _on_system_setting_changed(self, *_args: object) -> None:
        if self._suppress_signals:
            return
        self.config.respect_gpu_sleep = self.chk_gpu_sleep.get_active()
        self.config.battery_saver_auto = self.chk_battery_aware.get_active()
        self.config.notifications_enabled = self.chk_notify.get_active()
        self.config.restore_auto_on_exit = self.chk_restore_exit.get_active()
        new_ms = int(self.spin_poll.get_value()) * 1000
        poll_changed = new_ms != self.config.poll_interval_ms
        self.config.poll_interval_ms = new_ms
        self.config.save()

        if poll_changed and not self.embedded_in_tray:
            self._restart_polling()
        if self.on_config_changed:
            self.on_config_changed(self.config)
        self.feedback_lbl.set_text("System settings saved.")

    def _on_reset_defaults(self, _btn: Gtk.Button) -> None:
        self.config = FanConfig()
        self.config.save()
        self.curve_engine.reset()
        self._sync_controls_from_config()
        if not self.embedded_in_tray:
            self._restart_polling()
        if self.on_config_changed:
            self.on_config_changed(self.config)
        self.feedback_lbl.set_text("Restored default settings.")

    def _apply_async(
        self,
        fn: Callable[[], tuple[bool, str]],
        success_msg: str,
        revert_mode: Optional[str] = None,
        revert_profile: Optional[str] = None,
    ) -> None:
        if self._busy_apply:
            return
        self._busy_apply = True
        self.feedback_lbl.set_text("Applying hardware setting...")

        def worker() -> None:
            ok, msg = fn()
            GLib.idle_add(
                self._on_apply_done,
                ok,
                success_msg if ok else msg,
                revert_mode,
                revert_profile,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _on_apply_done(
        self,
        ok: bool,
        message: str,
        revert_mode: Optional[str],
        revert_profile: Optional[str],
    ) -> bool:
        self._busy_apply = False
        if not ok:
            if revert_mode is not None:
                self.config.mode = revert_mode
            if revert_profile is not None:
                self.config.profile = revert_profile
            self.config.save()
            self._refresh_button_highlights()
            if self.on_config_changed:
                self.on_config_changed(self.config)
        self.feedback_lbl.set_text(message if ok else f"Cancelled/Error: {message}")
        return False

    def _restart_polling(self) -> None:
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None
        self._trigger_poll()
        self._poll_source_id = GLib.timeout_add(
            self.config.poll_interval_ms, self._trigger_poll
        )

    def _trigger_poll(self) -> bool:
        if self._busy_poll:
            return True
        self._busy_poll = True

        def worker() -> None:
            snap = read_telemetry(
                respect_gpu_sleep=self.config.respect_gpu_sleep,
                preferred_driver=self.config.preferred_hwmon or None,
            )
            decision: Optional[CurveDecision] = None
            if self.config.mode == "smart":
                decision = self.curve_engine.evaluate(
                    snap,
                    self.config,
                    manual_pwm_supported=self.sys_info.manual_pwm_supported,
                    available_profiles=self.sys_info.profile_choices,
                )
                self._apply_curve_if_needed(snap, decision)
            GLib.idle_add(self._finish_poll, snap, decision)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _apply_curve_if_needed(
        self, snap: TelemetrySnapshot, decision: CurveDecision
    ) -> None:
        need_mode = snap.pwm_mode != decision.target_mode
        has_prof = decision.target_profile != "none"
        need_prof = has_prof and (snap.platform_profile != decision.target_profile)
        if decision.target_mode == "manual" and decision.target_pwm_pct is not None:
            self.controller.apply_state(
                "manual",
                decision.target_profile if has_prof else None,
                decision.target_pwm_pct,
                decision.target_pwm_pct,
            )
        elif need_mode and need_prof:
            self.controller.apply_state(decision.target_mode, decision.target_profile)
        elif need_mode:
            self.controller.set_fan_mode(decision.target_mode)
        elif need_prof:
            self.controller.set_platform_profile(decision.target_profile)

    def _finish_poll(
        self, snap: TelemetrySnapshot, decision: Optional[CurveDecision]
    ) -> bool:
        self._busy_poll = False
        self.update_from_snapshot(snap, decision)
        return False

    def _on_launch_tray(self, _btn: Gtk.Button) -> None:
        env = os.environ.copy()
        pkg_root = str(Path(__file__).resolve().parent.parent)
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{pkg_root}:{prev_pp}" if prev_pp else pkg_root
        subprocess.Popen([sys.executable, "-m", "victus_fan.tray"], env=env)
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None
        if Gtk.main_level() > 0:
            Gtk.main_quit()
        self.destroy()

    def _on_hide_instead_of_quit(self, *_args: object) -> bool:
        self.hide()
        return True

    def _trigger_quit(self) -> None:
        if self.on_quit_requested:
            self.on_quit_requested()
        else:
            self._on_quit_cleanup()
            self.destroy()

    def _on_quit_cleanup(self, *_args: object) -> bool:
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None
        if self.config.mode == "smart" and self.config.restore_auto_on_exit:
            self.controller.set_fan_mode("auto")
        if Gtk.main_level() > 0:
            Gtk.main_quit()
        return False


def main() -> int:
    win = FanControlWindow()
    win.show_all()
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
