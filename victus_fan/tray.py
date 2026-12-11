"""System tray applet (XApp.StatusIcon / AyatanaAppIndicator3) with IPC & Smart Curve."""

from __future__ import annotations

import os
import signal
import socket
import sys
import threading
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

try:
    gi.require_version("XApp", "1.0")
    from gi.repository import XApp

    HAS_XAPP = True
except (ImportError, ValueError):
    HAS_XAPP = False

try:
    gi.require_version("Notify", "0.7")
    from gi.repository import Notify

    HAS_NOTIFY = True
except (ImportError, ValueError):
    HAS_NOTIFY = False

from . import APP_NAME
from .config import CURVE_PRESETS, FanConfig
from .gui import FanControlWindow, pick_theme_icon
from .hardware import (
    HardwareController,
    SystemInfo,
    TelemetrySnapshot,
    discover_system,
    read_telemetry,
)
from .smart_curve import CurveDecision, SmartCurveEngine


def get_ipc_socket_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and Path(runtime_dir).is_dir():
        return Path(runtime_dir) / "victus-fan-controller.sock"
    return Path(f"/tmp/victus-fan-controller-{os.getuid()}.sock")


def notify_existing_instance(command: str = "SHOW") -> bool:
    """Ping a running tray instance over Unix socket. Returns True if handled."""
    sock_path = get_ipc_socket_path()
    if not sock_path.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1.0)
            client.connect(str(sock_path))
            client.sendall((command + "\n").encode("utf-8"))
        return True
    except OSError:
        try:
            sock_path.unlink()
        except OSError:
            pass
        return False


class VictusTrayApplet:
    """Cross-desktop Linux system tray applet (XApp on Cinnamon/MATE, Ayatana fallback)."""

    def __init__(self, start_hidden: bool = True, enable_ipc: bool = True) -> None:
        self.config: FanConfig = FanConfig.load()
        self.sys_info: SystemInfo = discover_system(
            preferred_driver=self.config.preferred_hwmon or None
        )
        self.controller = HardwareController()
        self.curve_engine = SmartCurveEngine()

        self._window: Optional[FanControlWindow] = None
        self._busy_poll = False
        self._poll_source_id: Optional[int] = None
        self._poll_interval_ms: int = self.config.poll_interval_ms
        self._last_boost_state: Optional[bool] = None
        self._last_snap: Optional[TelemetrySnapshot] = None
        self._last_decision: Optional[CurveDecision] = None
        self._ipc_socket: Optional[socket.socket] = None
        self._ipc_running = False
        self._icon_idle = pick_theme_icon(
            ("speedometer-symbolic", "weather-windy-symbolic", "preferences-system-symbolic")
        )
        self._icon_boost = pick_theme_icon(
            ("weather-windy-symbolic", "speedometer-symbolic", "preferences-system-symbolic")
        )

        if HAS_NOTIFY:
            Notify.init(APP_NAME)

        self.menu = Gtk.Menu()
        self._build_menu()

        if HAS_XAPP:
            self.status_icon = XApp.StatusIcon()
            self.status_icon.set_name("victus-fan-controller")
            self.status_icon.set_icon_name(self._icon_idle)
            self.status_icon.set_label("Fan Ctrl")
            self.status_icon.set_tooltip_text(APP_NAME)
            self.status_icon.set_secondary_menu(self.menu)
            self.status_icon.connect("activate", self._on_icon_activate)
            self.status_icon.set_visible(True)
        else:
            gi.require_version("AyatanaAppIndicator3", "0.1")
            from gi.repository import AyatanaAppIndicator3

            self.indicator = AyatanaAppIndicator3.Indicator.new(
                "victus-fan-controller",
                self._icon_idle,
                AyatanaAppIndicator3.IndicatorCategory.HARDWARE,
            )
            self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
            self.indicator.set_menu(self.menu)

        if enable_ipc:
            self._start_ipc_server()

        if not start_hidden:
            self._ensure_window().show_all()

        self._restart_poll_timer()

    def _start_ipc_server(self) -> None:
        sock_path = get_ipc_socket_path()
        try:
            if sock_path.exists():
                sock_path.unlink()
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(4)
            srv.settimeout(1.0)
            self._ipc_socket = srv
            self._ipc_running = True
            threading.Thread(target=self._ipc_loop, daemon=True).start()
        except OSError:
            self._ipc_socket = None

    def _ipc_loop(self) -> None:
        assert self._ipc_socket is not None
        while self._ipc_running:
            try:
                conn, _ = self._ipc_socket.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    data = conn.recv(64).decode("utf-8", errors="ignore").strip()
                except OSError:
                    continue
                if data == "SHOW":
                    GLib.idle_add(self._toggle_window, True)
                elif data == "QUIT":
                    GLib.idle_add(self.quit)

    def _build_menu(self) -> None:
        self.item_status = Gtk.MenuItem(label="Reading sensors...")
        self.item_status.set_sensitive(False)
        self.menu.append(self.item_status)

        self.item_temps = Gtk.MenuItem(label="CPU: --  |  GPU: --")
        self.item_temps.set_sensitive(False)
        self.menu.append(self.item_temps)

        self.menu.append(Gtk.SeparatorMenuItem())

        self.mode_items: dict[str, Gtk.CheckMenuItem] = {}
        self._suppress_menu = True
        for key, label in (
            ("auto", "Mode: Auto (BIOS)"),
            ("smart", "Mode: Smart Curve"),
            ("max", "Mode: Max Boost (100%)"),
        ):
            item = Gtk.CheckMenuItem(label=label)
            item.set_draw_as_radio(True)
            item.connect("toggled", self._on_menu_mode_toggled, key)
            self.mode_items[key] = item
            self.menu.append(item)

        self.menu.append(Gtk.SeparatorMenuItem())

        preset_root = Gtk.MenuItem(label="Smart Curve Preset")
        preset_sub = Gtk.Menu()
        for key, pdata in CURVE_PRESETS.items():
            p_item = Gtk.MenuItem(label=f"{pdata['label']} (Boost {pdata['boost_temp_c']}°C)")
            p_item.connect("activate", self._on_menu_preset_activated, key)
            preset_sub.append(p_item)
        preset_root.set_submenu(preset_sub)
        self.menu.append(preset_root)

        self.profile_items: dict[str, Gtk.CheckMenuItem] = {}
        if self.sys_info.profile_choices:
            prof_root = Gtk.MenuItem(label="Thermal Profile")
            prof_sub = Gtk.Menu()
            for prof in self.sys_info.profile_choices:
                item = Gtk.CheckMenuItem(label=prof.replace("-", " ").title())
                item.set_draw_as_radio(True)
                item.connect("toggled", self._on_menu_profile_toggled, prof)
                self.profile_items[prof] = item
                prof_sub.append(item)
            prof_root.set_submenu(prof_sub)
            self.menu.append(prof_root)

        self.menu.append(Gtk.SeparatorMenuItem())

        open_item = Gtk.MenuItem(label="Open Control Center")
        open_item.connect("activate", lambda *_: self._toggle_window(force_show=True))
        self.menu.append(open_item)

        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", self.quit)
        self.menu.append(quit_item)

        self._suppress_menu = False
        self._sync_menu_checks()
        self.menu.show_all()

    def _sync_menu_checks(self) -> None:
        self._suppress_menu = True
        try:
            for k, item in self.mode_items.items():
                item.set_active(k == self.config.mode)
            for p, item in self.profile_items.items():
                item.set_active(p == self.config.profile)
        finally:
            self._suppress_menu = False

    def _ensure_window(self) -> FanControlWindow:
        if self._window is None:
            self._window = FanControlWindow(
                config=self.config,
                controller=self.controller,
                curve_engine=self.curve_engine,
                on_config_changed=self._on_window_config_changed,
                embedded_in_tray=True,
                on_quit_requested=self.quit,
            )
        return self._window

    def _on_window_config_changed(self, cfg: FanConfig) -> None:
        self.config = cfg
        self._sync_menu_checks()
        if cfg.poll_interval_ms != self._poll_interval_ms:
            self._restart_poll_timer()

    def _on_icon_activate(self, *_args: object) -> None:
        self._toggle_window(force_show=False)

    def _toggle_window(self, force_show: bool = False) -> bool:
        win = self._ensure_window()
        if win.is_visible() and not force_show:
            win.hide()
        else:
            win.show_all()
            win.present()
            if self._last_snap is not None:
                win.update_from_snapshot(self._last_snap, self._last_decision)
        return False

    def _on_menu_mode_toggled(self, item: Gtk.CheckMenuItem, mode: str) -> None:
        if self._suppress_menu or not item.get_active():
            return
        prev_mode = self.config.mode
        self.config.mode = mode
        self.config.save()
        self._sync_menu_checks()
        if self._window:
            self._window._sync_controls_from_config()

        if mode == "smart":
            self.curve_engine.reset()
            self._notify("Smart Curve Enabled", f"Boosts at {self.config.boost_temp_c}°C")
            return

        def worker() -> None:
            ok, msg = self.controller.set_fan_mode(mode)
            if not ok:
                GLib.idle_add(self._revert_on_error, prev_mode, None, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_menu_preset_activated(self, _item: Gtk.MenuItem, preset_key: str) -> None:
        self.config.apply_preset(preset_key)
        self.config.save()
        self.curve_engine.reset()
        self._sync_menu_checks()
        if self._window:
            self._window._sync_controls_from_config()
        pdata = CURVE_PRESETS[preset_key]
        self._notify(
            f"Preset: {pdata['label']}",
            f"Idle {pdata['idle_profile']}, Boost at {pdata['boost_temp_c']}°C",
        )

    def _on_menu_profile_toggled(self, item: Gtk.CheckMenuItem, profile: str) -> None:
        if self._suppress_menu or not item.get_active():
            return
        prev_mode = self.config.mode
        prev_profile = self.config.profile
        self.config.profile = profile
        if self.config.mode == "smart":
            self.config.mode = "auto"
        self.config.save()
        self._sync_menu_checks()
        if self._window:
            self._window._sync_controls_from_config()

        def worker() -> None:
            ok, msg = self.controller.set_platform_profile(profile)
            if not ok:
                GLib.idle_add(self._revert_on_error, prev_mode, prev_profile, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _revert_on_error(
        self, prev_mode: str, prev_profile: Optional[str], msg: str
    ) -> bool:
        self.config.mode = prev_mode
        if prev_profile is not None:
            self.config.profile = prev_profile
        self.config.save()
        self._sync_menu_checks()
        if self._window:
            self._window._sync_controls_from_config()
            self._window.feedback_lbl.set_text(f"Cancelled/Error: {msg}")
        self._notify("Action Failed", msg)
        return False

    def _restart_poll_timer(self) -> None:
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None
        self._poll_interval_ms = self.config.poll_interval_ms
        self._poll()
        self._poll_source_id = GLib.timeout_add(self._poll_interval_ms, self._poll)

    def _poll(self) -> bool:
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
                self._apply_decision(snap, decision)
            GLib.idle_add(self._on_poll_done, snap, decision)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _apply_decision(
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

    def _on_poll_done(
        self, snap: TelemetrySnapshot, decision: Optional[CurveDecision]
    ) -> bool:
        self._busy_poll = False
        self._last_snap = snap
        self._last_decision = decision

        if decision is not None and self._last_boost_state is not None:
            if decision.boost_active != self._last_boost_state:
                if decision.boost_active:
                    self._notify(
                        "Max Fan Boost Engaged",
                        f"Temp reached {decision.active_temp_c:.1f}°C",
                    )
                else:
                    self._notify(
                        "Returned to Auto Cooling",
                        f"Temp cooled to {decision.active_temp_c:.1f}°C",
                    )
        self._last_boost_state = decision.boost_active if decision is not None else None

        rpm = max((r for r in (snap.fan1_rpm, snap.fan2_rpm) if r is not None), default=None)
        temp = snap.max_cpu_gpu_temp
        rpm_txt = f"{rpm} RPM" if rpm is not None else "-- RPM"
        temp_txt = f"{temp:.0f}°C" if temp is not None else "--°C"
        panel_label = f"{rpm_txt} · {temp_txt}"

        f1 = f"{snap.fan1_rpm}" if snap.fan1_rpm is not None else "--"
        f2 = f"{snap.fan2_rpm}" if snap.fan2_rpm is not None else "--"
        cpu_t = f"{snap.cpu_temp_c:.1f}°C" if snap.cpu_temp_c is not None else "--"
        gpu_t = (
            "Sleep"
            if snap.gpu_sleeping
            else (f"{snap.gpu_temp_c:.1f}°C" if snap.gpu_temp_c is not None else "Idle")
        )
        nvme_t = f"{snap.nvme_temp_c:.1f}°C" if snap.nvme_temp_c is not None else "--"

        fans_txt = f"{f1} / {f2} RPM" if snap.fan2_rpm is not None else f"{f1} RPM"
        self.item_status.set_label(
            f"Fans: {fans_txt}  [{snap.pwm_mode.upper()} · {snap.platform_profile}]"
        )
        self.item_temps.set_label(f"CPU: {cpu_t}  |  GPU: {gpu_t}  |  NVMe: {nvme_t}")

        tooltip = (
            f"{APP_NAME}\n"
            f"Fans: {fans_txt}\n"
            f"CPU: {cpu_t} | GPU: {gpu_t} | NVMe: {nvme_t}\n"
            f"Mode: {self.config.mode.upper()} (HW: {snap.pwm_mode}) | Profile: {snap.platform_profile}"
        )

        if HAS_XAPP:
            self.status_icon.set_label(panel_label)
            self.status_icon.set_tooltip_text(tooltip)
            self.status_icon.set_icon_name(
                self._icon_boost if snap.pwm_mode == "max" else self._icon_idle
            )
        else:
            self.indicator.set_label(panel_label, "8888 RPM · 88°C")

        if self._window and self._window.is_visible():
            self._window.update_from_snapshot(snap, decision)

        return False

    def _notify(self, title: str, body: str) -> None:
        if not (HAS_NOTIFY and self.config.notifications_enabled):
            return
        try:
            n = Notify.Notification.new(title, body, self._icon_idle)
            n.show()
        except Exception:
            pass

    def quit(self, *_args: object) -> None:
        self._ipc_running = False
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None
        if self._ipc_socket is not None:
            try:
                self._ipc_socket.close()
            except OSError:
                pass
            sock_path = get_ipc_socket_path()
            try:
                if sock_path.exists():
                    sock_path.unlink()
            except OSError:
                pass
        if self.config.mode == "smart" and self.config.restore_auto_on_exit:
            self.controller.set_fan_mode("auto")
        if HAS_NOTIFY:
            Notify.uninit()
        if Gtk.main_level() > 0:
            Gtk.main_quit()


def main(argv: Optional[list[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    start_hidden = "--show" not in args
    if notify_existing_instance("SHOW" if not start_hidden else "PING"):
        return 0
    applet = VictusTrayApplet(start_hidden=start_hidden, enable_ipc=True)
    signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(applet.quit))
    signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(applet.quit))
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
