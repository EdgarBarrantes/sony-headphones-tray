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

class TestKdeTooltipBridge(unittest.TestCase):
    def _make_bridge(self) -> tuple[t._KdeSniBridge, MagicMock, MagicMock]:
        mock_bus = MagicMock()
        mock_gio = MagicMock()
        mock_gio.BusType.SESSION = 2
        mock_gio.BusNameOwnerFlags.NONE = 0
        mock_gio.bus_get_sync.return_value = mock_bus

        mock_glib = MagicMock()
        mock_glib.Variant.side_effect = lambda sig, val: (sig, val)

        mock_ai = MagicMock()
        mock_ai.IndicatorStatus.ACTIVE = 1
        mock_ai.IndicatorStatus.PASSIVE = 0

        mock_menu = MagicMock()
        mock_menu.get_children.return_value = []

        with (
            patch.object(t, "AI", mock_ai),
            patch.dict("sys.modules", {"gi.repository": MagicMock(Gio=mock_gio, GLib=mock_glib)}),
        ):
            bridge = t._KdeSniBridge("sony-headphones-tray", mock_menu)
        return bridge, mock_bus, mock_ai

    def test_initial_properties_and_tooltip_format(self) -> None:
        bridge, _, _ = self._make_bridge()
        self.assertEqual(bridge._sni_prop(None, "", "", "", "Category"), ("s", "Hardware"))
        self.assertEqual(bridge._sni_prop(None, "", "", "", "Id"), ("s", "sony-headphones-tray"))
        self.assertEqual(bridge._sni_prop(None, "", "", "", "Status"), ("s", "Passive"))
        self.assertEqual(bridge._sni_prop(None, "", "", "", "ItemIsMenu"), ("b", True))
        self.assertEqual(bridge._sni_prop(None, "", "", "", "Menu"), ("o", "/StatusNotifierMenu"))
        self.assertEqual(
            bridge._sni_prop(None, "", "", "", "ToolTip"),
            ("(sa(iiay)ss)", ("", [], "Sony Headphones", "")),
        )

    def test_setters_emit_signals_and_deduplicate(self) -> None:
        bridge, mock_bus, mock_ai = self._make_bridge()
        mock_bus.emit_signal.reset_mock()

        with patch.object(t, "AI", mock_ai):
            bridge.set_title("WH-1000XM4 · 78%")
            bridge.set_tooltip("WH-1000XM4", "Battery: 78%")
            bridge.set_status(mock_ai.IndicatorStatus.ACTIVE)

            self.assertEqual(
                bridge._sni_prop(None, "", "", "", "ToolTip"),
                ("(sa(iiay)ss)", ("", [], "WH-1000XM4", "Battery: 78%")),
            )
            self.assertEqual(bridge._sni_prop(None, "", "", "", "Status"), ("s", "Active"))
            emitted = [call.args[3] for call in mock_bus.emit_signal.call_args_list]
            self.assertIn("NewTitle", emitted)
            self.assertIn("NewToolTip", emitted)
            self.assertIn("NewStatus", emitted)
            self.assertNotIn("NewIcon", emitted)

            # Calling setters again with identical values should not emit duplicate SNI signals
            mock_bus.emit_signal.reset_mock()
            bridge.set_title("WH-1000XM4 · 78%")
            bridge.set_tooltip("WH-1000XM4", "Battery: 78%")
            bridge.set_icon_full("audio-headphones-symbolic", "")
            mock_bus.emit_signal.assert_not_called()

            # Toggling back to PASSIVE emits NewStatus
            bridge.set_status(mock_ai.IndicatorStatus.PASSIVE)
            self.assertEqual(bridge._sni_prop(None, "", "", "", "Status"), ("s", "Passive"))
            emitted = [call.args[3] for call in mock_bus.emit_signal.call_args_list]
            self.assertIn("NewStatus", emitted)

if __name__ == "__main__":
    unittest.main(verbosity=1)
