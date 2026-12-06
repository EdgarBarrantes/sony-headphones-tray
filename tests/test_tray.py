#!/usr/bin/python3
"""Tests for the tray's logic and its use of the CLI. No GTK, D-Bus or headphones needed:
the CLI runs in its demo mode (a simulated WH-1000XM4)."""
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import sony_headphones_tray as t  # noqa: E402

XM4 = "AC:80:0A:00:00:01"
OTHER = "11:22:33:44:55:66"


def device(address, connected=True, sony=True, name="WH-1000XM4", paired=True):
    uuids = ["0000110b-0000-1000-8000-00805f9b34fb"] + ([t.SONY_UUID] if sony else [])
    return {"org.bluez.Device1": {"Address": address, "Alias": name, "Connected": connected,
                                  "Paired": paired, "UUIDs": uuids}}


def objects(*devices, powered=True):
    objs = {"/org/bluez/hci0": {"org.bluez.Adapter1": {"Powered": powered}}}
    for i, d in enumerate(devices):
        objs[f"/org/bluez/hci0/dev_{i}"] = d
    return objs


class Discovery(unittest.TestCase):
    def test_only_sony_devices(self):
        found = t.sony_devices(objects(device(XM4), device(OTHER, sony=False, name="Mouse")))
        self.assertEqual([d["address"] for d in found], [XM4])

    def test_connected_first(self):
        found = t.sony_devices(objects(device(OTHER, connected=False, name="A"), device(XM4, name="B")))
        self.assertEqual(found[0]["address"], XM4)

    def test_pick_preferred(self):
        found = t.sony_devices(objects(device(XM4), device(OTHER, name="WH-1000XM3")))
        self.assertEqual(t.pick_device(found, OTHER.lower())["address"], OTHER)
        self.assertIsNone(t.pick_device(found, "00:00:00:00:00:00"))
        self.assertIsNone(t.pick_device([], None))

    def test_adapter(self):
        self.assertTrue(t.adapter_powered(objects()))
        self.assertFalse(t.adapter_powered(objects(powered=False)))
        self.assertFalse(t.adapter_powered({}))  # bluetoothd not running


class Situations(unittest.TestCase):
    def test_situation_for(self):
        dev = {"connected": True}
        self.assertEqual(t.situation_for(False, dev), t.NO_BLUETOOTH)
        self.assertEqual(t.situation_for(True, None), t.NO_DEVICE)
        self.assertEqual(t.situation_for(True, {"connected": False}), t.DISCONNECTED)
        self.assertEqual(t.situation_for(True, dev), t.READING)

    def test_classify(self):
        self.assertEqual(t.classify({"connected": True, "battery": 50}, None), t.OK)
        self.assertEqual(t.classify({"connected": False, "battery": None}, "refused"), t.UNAVAILABLE)
        self.assertEqual(t.classify(None, "this device speaks Sony's v2 protocol, ..."), t.UNSUPPORTED)
        self.assertEqual(t.classify(None, None), t.UNAVAILABLE)

    def test_headline(self):
        self.assertEqual(t.headline(t.OK, "XM4", {"battery": 60, "charging": True}), "XM4  60% (charging)")
        self.assertEqual(t.headline(t.DISCONNECTED, "XM4", {}), "XM4: not connected")
        self.assertEqual(t.headline(t.NO_DEVICE, None, {}), "No Sony headphones paired")

    def test_low_battery(self):
        self.assertTrue(t.low_battery({"battery": 15, "charging": False}))
        self.assertFalse(t.low_battery({"battery": 15, "charging": True}))
        self.assertFalse(t.low_battery({"battery": None}))


class Cli(unittest.TestCase):
    def test_demo_status(self):
        code, state, error = t.call_cli(t.DEFAULT_CLI, XM4, ["status"], demo=True)
        self.assertEqual(code, 0, error)
        self.assertEqual(t.classify(state, error), t.OK)
        self.assertIn("speak-to-chat", state["features"])

    def test_demo_set(self):
        code, state, error = t.call_cli(t.DEFAULT_CLI, XM4, ["set", "speak-to-chat", "on"], demo=True)
        self.assertEqual(code, 0, error)
        self.assertTrue(state["speak_to_chat"])
        code, state, _ = t.call_cli(t.DEFAULT_CLI, XM4, ["set", "nc", "ambient-sound"], demo=True)
        self.assertEqual(state["nc_mode"], "ambient-sound")

    def test_missing_cli(self):
        code, state, error = t.call_cli("/nonexistent/sony-headphones", XM4, ["status"])
        self.assertNotEqual(code, 0)
        self.assertIsNone(state)
        self.assertTrue(error)

    def test_garbage_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            junk = os.path.join(tmp, "junk")
            with open(junk, "w") as fh:
                fh.write("import sys, time\nprint('not json')\nif 'slow' in sys.argv: time.sleep(5)\n")
            code, state, error = t.call_cli(junk, XM4, ["status"])
            self.assertIsNone(state)
            self.assertNotEqual(code, 0)
            code, state, error = t.call_cli(junk, XM4, ["slow"], timeout=0.5)
            self.assertEqual(error, "the headphones did not answer in time")


def card(address=XM4, active="a2dp-sink", msbc=True):
    """A headset's sound card as `pactl -f json list cards` shows it (a real WH-1000XM4's shape)."""
    profiles = {
        "off": {"description": "Off", "sinks": 0, "sources": 0, "priority": 0, "available": True},
        "headset-head-unit": {"description": "Headset Head Unit (HSP/HFP)",
                              "sinks": 1, "sources": 1, "priority": 1, "available": True},
        "a2dp-sink-sbc": {"description": "High Fidelity Playback (A2DP Sink, codec SBC)",
                          "sinks": 1, "sources": 0, "priority": 18, "available": True},
        "a2dp-sink-aac": {"description": "High Fidelity Playback (A2DP Sink, codec AAC)",
                          "sinks": 1, "sources": 0, "priority": 19, "available": True},
        "a2dp-sink": {"description": "High Fidelity Playback (A2DP Sink, codec LDAC)",
                      "sinks": 1, "sources": 0, "priority": 20, "available": True},
        "headset-head-unit-cvsd": {"description": "Headset Head Unit (HSP/HFP, codec CVSD)",
                                   "sinks": 1, "sources": 1, "priority": 2, "available": True},
        "headset-head-unit-msbc": {"description": "Headset Head Unit (HSP/HFP, codec mSBC)",
                                   "sinks": 1, "sources": 1, "priority": 3, "available": msbc},
    }
    return {"name": "bluez_card." + address.replace(":", "_"), "active_profile": active,
            "properties": {"api.bluez5.address": address}, "profiles": profiles}


class CallMode(unittest.TestCase):
    def test_finds_the_headsets_card(self):
        cards = [{"name": "alsa_card.pci", "properties": {}}, card(OTHER), card(XM4)]
        self.assertEqual(t.audio_card(cards, XM4.lower())["name"], "bluez_card.AC_80_0A_00_00_01")
        self.assertIsNone(t.audio_card(cards, "00:00:00:00:00:00"))
        self.assertIsNone(t.audio_card(cards, None))
        self.assertIsNone(t.audio_card([], XM4))

    def test_best_profiles(self):
        c = card()
        self.assertEqual(t.call_profile(c), "headset-head-unit-msbc")
        self.assertEqual(t.music_profile(c), "a2dp-sink")
        self.assertEqual(t.codec(c, "headset-head-unit-msbc"), "mSBC")
        self.assertEqual(t.codec(c, "a2dp-sink"), "LDAC")
        self.assertEqual(t.codec(c, "headset-head-unit"), "")

    def test_without_msbc_falls_back_to_cvsd(self):
        self.assertEqual(t.call_profile(card(msbc=False)), "headset-head-unit-cvsd")

    def test_no_mic_profiles(self):
        c = card()
        c["profiles"] = {k: v for k, v in c["profiles"].items() if v["sources"] == 0}
        self.assertIsNone(t.call_profile(c))

    def test_in_call_mode(self):
        self.assertFalse(t.in_call_mode(card(active="a2dp-sink")))
        self.assertTrue(t.in_call_mode(card(active="headset-head-unit-msbc")))
        self.assertFalse(t.in_call_mode(card(active="off")))

    def test_list_shaped_profiles(self):
        c = card()
        c["profiles"] = [dict(v, name=k) for k, v in c["profiles"].items()]
        self.assertEqual(t.call_profile(c), "headset-head-unit-msbc")

class TestBatteryIcon(unittest.TestCase):
    def _make_tray(self, fg_luminance: float = 0.9) -> t.Tray:
        tray = t.Tray.__new__(t.Tray)
        color = MagicMock(red=fg_luminance, green=fg_luminance, blue=fg_luminance)
        ctx = MagicMock()
        ctx.lookup_color.return_value = (True, color)
        tray.header = MagicMock()
        tray.header.get_style_context.return_value = ctx
        return tray

    def test_none_battery_returns_symbolic(self) -> None:
        tray = self._make_tray()
        self.assertEqual(tray.render_battery_icon(None), "audio-headphones-symbolic")

    def test_thresholds_and_viewbox_scaling(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": tmpdir, "XDG_CURRENT_DESKTOP": "GNOME"}
        ):
            sample_svg = os.path.join(tmpdir, "audio-headphones-symbolic.svg")
            with open(sample_svg, "w", encoding="utf-8") as f:
                f.write(
                    '<svg xmlns="http://w3.org" viewBox="0 0 16 16">'
                    '<path d="M 8 2 A 6 6 0 0 0 2 8 L 2 14 L 5 14 L 5 9 L 3 9 L 3 8 A 5 5 0 0 1 13 8 L 13 9 L 11 9 L 11 14 L 14 14 L 14 8 A 6 6 0 0 0 8 2 z" />'
                    "</svg>"
                )

            info = MagicMock()
            info.get_filename.return_value = sample_svg
            theme = MagicMock()
            theme.lookup_icon.return_value = info

            mock_gtk = MagicMock()
            mock_gtk.IconTheme.get_default.return_value = theme
            mock_gtk.StateFlags.NORMAL = 0

            with patch.object(t, "Gtk", mock_gtk, create=True):
                tray = self._make_tray(fg_luminance=0.9)

                high_path = tray.render_battery_icon(85)
                self.assertTrue(os.path.exists(high_path))
                with open(high_path, encoding="utf-8") as f:
                    high_svg = f.read()
                self.assertIn("#27ae60", high_svg)
                self.assertIn('fill="#fcfcfc"', high_svg)
                self.assertIn("scale(1.3750 1.3750)", high_svg)

                med_path = tray.render_battery_icon(30)
                with open(med_path, encoding="utf-8") as f:
                    self.assertIn("#f67400", f.read())

                low_path = tray.render_battery_icon(15)
                with open(low_path, encoding="utf-8") as f:
                    self.assertIn("#da4453", f.read())

    def test_light_panel_and_nonzero_viewbox_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": tmpdir, "XDG_CURRENT_DESKTOP": "XFCE"}
        ):
            sample_svg = os.path.join(tmpdir, "audio-headphones.svg")
            with open(sample_svg, "w", encoding="utf-8") as f:
                f.write(
                    '<svg xmlns="http://w3.org" viewBox="2 2 22 22">'
                    '<rect x="4" y="4" width="14" height="14" />'
                    "</svg>"
                )

            info = MagicMock()
            info.get_filename.return_value = sample_svg
            theme = MagicMock()
            theme.lookup_icon.return_value = info

            mock_gtk = MagicMock()
            mock_gtk.IconTheme.get_default.return_value = theme
            mock_gtk.StateFlags.NORMAL = 0

            with patch.object(t, "Gtk", mock_gtk, create=True):
                tray = self._make_tray(fg_luminance=0.1)
                path = tray.render_battery_icon(60)
                with open(path, encoding="utf-8") as f:
                    svg = f.read()
                self.assertIn('fill="#232629"', svg)
                self.assertIn("translate(-2.0000 -2.0000)", svg)

    def test_missing_theme_falls_back_to_symbolic(self) -> None:
        mock_gtk = MagicMock()
        mock_gtk.IconTheme.get_default.return_value = None
        with patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME"}), patch.object(
            t, "Gtk", mock_gtk, create=True
        ):
            tray = self._make_tray()
            self.assertEqual(tray.render_battery_icon(50), "audio-headphones-symbolic")

    def test_cleanup_old_icons_removes_only_stale_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": tmpdir}
        ):
            uid = os.getuid()
            stale = os.path.join(tmpdir, f"sony-headphones-bat-{uid}-99999-12345-fcfcfc-80.svg")
            unrelated = os.path.join(tmpdir, "other-app-icon.svg")
            for p in (stale, unrelated):
                with open(p, "w", encoding="utf-8") as f:
                    f.write("<svg/>")

            tray = self._make_tray()
            tray._cleanup_old_icons()

            self.assertFalse(os.path.exists(stale))
            self.assertTrue(os.path.exists(unrelated))

if __name__ == "__main__":
    unittest.main(verbosity=1)
