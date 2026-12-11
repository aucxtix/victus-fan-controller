"""Comprehensive unit and integration tests for Victus Fan Controller."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from victus_fan.config import CURVE_PRESETS, FanConfig
from victus_fan.hardware import (
    TelemetrySnapshot,
    discover_system,
    find_hwmon_by_name,
    is_nvidia_gpu_sleeping,
    read_ac_online,
    read_telemetry,
)
from victus_fan.smart_curve import SmartCurveEngine, interpolate_curve_pct


def _load_ctl_module():
    ctl_path = PROJECT_ROOT / "bin" / "victus-fan-ctl"
    loader = SourceFileLoader("victus_fan_ctl", str(ctl_path))
    spec = importlib.util.spec_from_loader("victus_fan_ctl", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestConfigAndPresets(unittest.TestCase):
    def test_load_missing_returns_defaults_and_clamps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "missing.json"
            cfg = FanConfig.load(cfg_path)
            self.assertEqual(cfg.mode, "auto")
            self.assertEqual(cfg.boost_temp_c, 82)
            self.assertEqual(cfg.poll_interval_ms, 3000)

            cfg.mode = "invalid"
            cfg.idle_profile = "bad"
            cfg.boost_temp_c = 150
            cfg.hysteresis_c = 0
            cfg.save(cfg_path)

            reloaded = FanConfig.load(cfg_path)
            self.assertEqual(reloaded.mode, "auto")
            self.assertEqual(reloaded.idle_profile, "quiet")
            self.assertEqual(reloaded.boost_temp_c, 98)
            self.assertEqual(reloaded.hysteresis_c, 2)

    def test_presets_apply_cleanly(self) -> None:
        for key in CURVE_PRESETS:
            cfg = FanConfig()
            cfg.apply_preset(key)
            self.assertEqual(cfg.mode, "smart")
            self.assertLess(cfg.warm_temp_c, cfg.perf_temp_c)
            self.assertLess(cfg.perf_temp_c, cfg.boost_temp_c)

    def test_corrupt_json_falls_back_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "bad.json"
            cfg_path.write_text("{not valid json", encoding="utf-8")
            cfg = FanConfig.load(cfg_path)
            self.assertEqual(cfg.profile, "balanced")


class TestHardwareDiscoveryAndGuards(unittest.TestCase):
    def test_mock_sysfs_discovery_ac_and_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hwmon = root / "hwmon"
            hp = hwmon / "hwmon6"
            core = hwmon / "hwmon7"
            nvme = hwmon / "hwmon4"
            acpitz = hwmon / "hwmon2"
            for d in (hp, core, nvme, acpitz):
                d.mkdir(parents=True)

            (hp / "name").write_text("hp\n", encoding="utf-8")
            (hp / "fan1_input").write_text("2650\n", encoding="utf-8")
            (hp / "fan2_input").write_text("2400\n", encoding="utf-8")
            (hp / "pwm1_enable").write_text("2\n", encoding="utf-8")

            (core / "name").write_text("coretemp\n", encoding="utf-8")
            (core / "temp1_label").write_text("Package id 0\n", encoding="utf-8")
            (core / "temp1_input").write_text("61000\n", encoding="utf-8")

            (nvme / "name").write_text("nvme\n", encoding="utf-8")
            (nvme / "temp1_input").write_text("35000\n", encoding="utf-8")

            (acpitz / "name").write_text("acpitz\n", encoding="utf-8")
            (acpitz / "temp1_input").write_text("54000\n", encoding="utf-8")

            dmi = root / "dmi"
            dmi.mkdir()
            (dmi / "sys_vendor").write_text("HP\n", encoding="utf-8")
            (dmi / "product_name").write_text("Victus 15\n", encoding="utf-8")
            (dmi / "board_name").write_text("8DCD\n", encoding="utf-8")

            ps = root / "power_supply" / "ADP1"
            ps.mkdir(parents=True)
            (ps / "type").write_text("Mains\n", encoding="utf-8")
            (ps / "online").write_text("1\n", encoding="utf-8")

            choices = root / "choices"
            choices.write_text("cool quiet balanced performance\n", encoding="utf-8")
            profile = root / "profile"
            profile.write_text("balanced\n", encoding="utf-8")

            self.assertEqual(find_hwmon_by_name("hp", hwmon), hp)
            self.assertTrue(read_ac_online(root / "power_supply"))

            info = discover_system(hwmon_root=hwmon, dmi_root=dmi, profile_choices_path=choices)
            self.assertEqual(info.board_name, "8DCD")
            self.assertFalse(info.manual_pwm_supported)
            self.assertEqual(info.profile_choices, ["cool", "quiet", "balanced", "performance"])

            snap = read_telemetry(
                hwmon_root=hwmon,
                thermal_root=root / "thermal",
                profile_path=profile,
                include_gpu=False,
                ps_root=root / "power_supply",
            )
            self.assertEqual(snap.fan1_rpm, 2650)
            self.assertEqual(snap.fan2_rpm, 2400)
            self.assertEqual(snap.pwm_mode, "auto")
            self.assertEqual(snap.platform_profile, "balanced")
            self.assertEqual(snap.cpu_temp_c, 61.0)
            self.assertEqual(snap.nvme_temp_c, 35.0)
            self.assertEqual(snap.acpi_temp_c, 54.0)
            self.assertTrue(snap.ac_online)

    def test_nvidia_d3cold_sleep_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pci = Path(tmp) / "pci"
            gpu = pci / "0000:01:00.0"
            (gpu / "power").mkdir(parents=True)
            (gpu / "vendor").write_text("0x10de\n", encoding="utf-8")
            (gpu / "class").write_text("0x030000\n", encoding="utf-8")
            (gpu / "power" / "runtime_status").write_text("suspended\n", encoding="utf-8")
            self.assertTrue(is_nvidia_gpu_sleeping(pci))

            (gpu / "power" / "runtime_status").write_text("active\n", encoding="utf-8")
            self.assertFalse(is_nvidia_gpu_sleeping(pci))


class TestSmartCurveEngine(unittest.TestCase):
    def _snap(
        self, cpu: float, gpu: float | None = None, ac_online: bool = True
    ) -> TelemetrySnapshot:
        return TelemetrySnapshot(
            timestamp=0.0,
            fan1_rpm=2500,
            fan2_rpm=2400,
            acpi_fan_rpm=2500,
            pwm_mode="auto",
            pwm1_pct=None,
            pwm2_pct=None,
            platform_profile="balanced",
            cpu_temp_c=cpu,
            gpu_temp_c=gpu,
            nvme_temp_c=35.0,
            acpi_temp_c=50.0,
            ac_online=ac_online,
        )

    def test_boost_hysteresis_and_min_hold(self) -> None:
        cfg = FanConfig(
            mode="smart",
            idle_profile="cool",
            warm_temp_c=60,
            perf_temp_c=72,
            boost_temp_c=82,
            hysteresis_c=8,
            min_hold_secs=20,
        )
        engine = SmartCurveEngine()

        d1 = engine.evaluate(self._snap(50.0), cfg, now=100.0)
        self.assertEqual(d1.target_mode, "auto")
        self.assertEqual(d1.target_profile, "cool")
        self.assertFalse(d1.boost_active)

        d2 = engine.evaluate(self._snap(83.0), cfg, now=110.0)
        self.assertEqual(d2.target_mode, "max")
        self.assertEqual(d2.target_profile, "performance")
        self.assertTrue(d2.boost_active)

        d3 = engine.evaluate(self._snap(70.0), cfg, now=120.0)
        self.assertEqual(d3.target_mode, "max")
        self.assertTrue(d3.boost_active)

        d4 = engine.evaluate(self._snap(75.0), cfg, now=135.0)
        self.assertEqual(d4.target_mode, "max")
        self.assertTrue(d4.boost_active)

        d5 = engine.evaluate(self._snap(73.0), cfg, now=136.0)
        self.assertEqual(d5.target_mode, "auto")
        self.assertFalse(d5.boost_active)

    def test_battery_saver_softens_aggressiveness(self) -> None:
        cfg = FanConfig(
            mode="smart",
            idle_profile="cool",
            warm_temp_c=60,
            perf_temp_c=72,
            boost_temp_c=82,
            battery_saver_auto=True,
        )
        engine = SmartCurveEngine()
        # On battery at 83C (boost threshold shifted +6 to 88C) -> no boost, stays balanced
        d_bat = engine.evaluate(self._snap(83.0, ac_online=False), cfg, now=10.0)
        self.assertEqual(d_bat.target_mode, "auto")
        self.assertEqual(d_bat.target_profile, "balanced")
        self.assertFalse(d_bat.boost_active)

    def test_interpolation(self) -> None:
        pts = [{"temp_c": 40, "speed_pct": 20}, {"temp_c": 80, "speed_pct": 100}]
        self.assertEqual(interpolate_curve_pct(35, pts), 20)
        self.assertEqual(interpolate_curve_pct(60, pts), 60)
        self.assertEqual(interpolate_curve_pct(90, pts), 100)


class TestGuiAndTrayIntegration(unittest.TestCase):
    def test_gui_and_tray_ipc_roundtrip(self) -> None:
        import gi

        gi.require_version("Gtk", "3.0")
        from victus_fan.gui import FanControlWindow
        from victus_fan.tray import VictusTrayApplet, notify_existing_instance

        with tempfile.TemporaryDirectory() as tmp:
            sock_dir = Path(tmp)
            cfg_file = Path(tmp) / "config.json"
            with (
                mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(sock_dir)}),
                mock.patch("victus_fan.config.CONFIG_FILE", cfg_file),
            ):
                tray = VictusTrayApplet(start_hidden=True, enable_ipc=True)
                try:
                    self.assertTrue((sock_dir / "victus-fan-controller.sock").exists())
                    self.assertTrue(notify_existing_instance("PING"))

                    win = tray._ensure_window()
                    snap = read_telemetry(include_gpu=False)
                    win.update_from_snapshot(snap)
                    win._on_curve_dragged("boost", 85)
                    self.assertEqual(win.config.boost_temp_c, 85)
                    win._on_preset_clicked(None, "gaming")
                    self.assertEqual(win.config.boost_temp_c, 75)
                finally:
                    # Clean up socket & timer without spawning pkexec
                    tray.config.restore_auto_on_exit = False
                    tray.quit()

            # Standalone window instantiation check
            w2 = FanControlWindow()
            w2.update_from_snapshot(read_telemetry(include_gpu=False))
            w2.destroy()


class TestHelperCli(unittest.TestCase):
    def test_helper_writes_and_rejects_invalid_inputs(self) -> None:
        ctl = _load_ctl_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hwmon = root / "hwmon"
            hp = hwmon / "hwmon6"
            hp.mkdir(parents=True)
            (hp / "name").write_text("hp\n", encoding="utf-8")
            (hp / "pwm1_enable").write_text("2\n", encoding="utf-8")
            (hp / "fan1_input").write_text("2600\n", encoding="utf-8")
            (hp / "fan2_input").write_text("2400\n", encoding="utf-8")

            prof = root / "profile"
            choices = root / "choices"
            prof.write_text("balanced\n", encoding="utf-8")
            choices.write_text("cool quiet balanced performance\n", encoding="utf-8")

            with (
                mock.patch.object(ctl, "SYS_HWMON", hwmon),
                mock.patch.object(ctl, "WMI_PROFILE", prof),
                mock.patch.object(ctl, "WMI_CHOICES", choices),
            ):
                rc = ctl.main(["victus-fan-ctl", "apply", "max", "cool"])
                self.assertEqual(rc, 0)
                self.assertEqual((hp / "pwm1_enable").read_text(encoding="utf-8").strip(), "0")
                self.assertEqual(prof.read_text(encoding="utf-8").strip(), "cool")

                rc_manual = ctl.main(["victus-fan-ctl", "set-mode", "manual"])
                self.assertEqual(rc_manual, 1)

                rc_bad = ctl.main(["victus-fan-ctl", "set-profile", "turbo_bogus"])
                self.assertEqual(rc_bad, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
