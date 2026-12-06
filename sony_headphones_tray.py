#!/usr/bin/python3
# sony-headphones-tray: a tray icon for Sony WH-1000XM2/XM3/XM4 headphones.
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tray icon (StatusNotifierItem / AppIndicator) for Sony's v1-protocol headphones.

The icon follows BlueZ over D-Bus: it appears when a paired Sony headset connects
and goes away when it disconnects (or stays, greyed, with --always-show). Every
read and change runs the bundled `sony-headphones` CLI in a worker thread, one at
a time. No control link is held open between clicks, so a phone app can still
connect to the headphones.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
import queue
import signal
import subprocess
import sys
import time
import threading

VERSION = "0.2.0"
SONY_UUID = "96cc203e-5068-46ad-b32d-e316f5e069ba"  # Sony's control service
HERE = os.path.dirname(os.path.realpath(__file__))
DEFAULT_CLI = os.path.join(HERE, "sony-headphones")

POLL_S = 600              # re-read battery and settings while connected
FIRST_READ_S = 4          # a headset that just connected needs a moment
RETRY_S = (5, 20, 60)     # when the control channel refuses, then back to POLL_S
CLI_TIMEOUT_S = 45
LOW_BATTERY = 20

MODES = [
    ("noise-cancelling", "Noise cancelling"),
    ("wind-noise-reduction", "Wind noise reduction"),
    ("ambient-sound", "Ambient sound"),
    ("off", "Off"),
]
LEVELS = [0, 5, 10, 15, 20]
EQS = ["off", "bass-boost", "treble-boost", "vocal", "speech",
       "bright", "excited", "mellow", "relaxed", "manual"]

# Situations, from nothing to fully working.
NO_BLUETOOTH = "no-bluetooth"
NO_DEVICE = "no-device"
DISCONNECTED = "disconnected"
READING = "reading"
UNAVAILABLE = "unavailable"   # connected, but the control channel did not answer
UNSUPPORTED = "unsupported"   # v2 models (WH-1000XM5 and newer)
OK = "ok"

# ---------------------------------------------------------------------------
# Plain logic (no GTK or D-Bus needed; covered by tests/test_tray.py)
# ---------------------------------------------------------------------------


def sony_devices(objects: dict) -> list[dict]:
    """Sony headsets in BlueZ's managed objects, connected ones first."""
    devices = []
    for path, interfaces in objects.items():
        dev = interfaces.get("org.bluez.Device1")
        if not dev:
            continue
        if SONY_UUID not in [str(u).lower() for u in dev.get("UUIDs", [])]:
            continue
        address = str(dev.get("Address", ""))
        devices.append({
            "path": str(path),
            "address": address,
            "name": str(dev.get("Alias") or dev.get("Name") or address),
            "connected": bool(dev.get("Connected", False)),
            "paired": bool(dev.get("Paired", False)),
        })
    return sorted(devices, key=lambda d: (not d["connected"], not d["paired"], d["name"]))


def adapter_powered(objects: dict) -> bool:
    return any(bool(i["org.bluez.Adapter1"].get("Powered", False))
               for i in objects.values() if "org.bluez.Adapter1" in i)


def pick_device(devices: list[dict], preferred: str | None = None) -> dict | None:
    if preferred:
        return next((d for d in devices if d["address"].lower() == preferred.lower()), None)
    return devices[0] if devices else None


def situation_for(powered: bool, device: dict | None) -> str:
    if not powered:
        return NO_BLUETOOTH
    if device is None:
        return NO_DEVICE
    return READING if device["connected"] else DISCONNECTED


def classify(state: dict | None, error: str | None) -> str:
    """What a CLI answer means for a connected headset."""
    if state and state.get("connected") and state.get("battery") is not None:
        return OK
    if "v2 protocol" in (error or ""):
        return UNSUPPORTED
    return UNAVAILABLE


def headline(situation: str, name: str | None, state: dict) -> str:
    name = name or "Sony headphones"
    if situation == NO_BLUETOOTH:
        return "Bluetooth is off"
    if situation == NO_DEVICE:
        return "No Sony headphones paired"
    if situation == DISCONNECTED:
        return f"{name}: not connected"
    if situation == READING:
        return f"{name}: reading..."
    if situation == UNAVAILABLE:
        return f"{name}: controls unavailable"
    if situation == UNSUPPORTED:
        return f"{name}: model not supported"
    text = name
    if state.get("battery") is not None:
        text += f"  {state['battery']}%" + (" (charging)" if state.get("charging") else "")
    return text


def low_battery(state: dict) -> bool:
    battery = state.get("battery")
    return battery is not None and battery <= LOW_BATTERY and not state.get("charging")


def call_cli(cli: str, address: str | None, args: list[str], demo: bool = False,
             timeout: float = CLI_TIMEOUT_S) -> tuple[int, dict | None, str | None]:
    """Run the CLI with --json. Returns (exit code, state or None, error or None)."""
    cmd = [sys.executable, "-I", cli, "--json"]
    if address and not demo:
        cmd += ["--address", address]
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": os.path.expanduser("~")}
    for key in ("XDG_RUNTIME_DIR", "XDG_CACHE_HOME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if demo:
        env["SONY_HEADPHONES_DEMO"] = "1"
    try:
        done = subprocess.run(cmd + args, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return 1, None, "the headphones did not answer in time"
    except OSError as exc:
        return 1, None, f"cannot run {cli}: {exc}"
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    try:
        state = json.loads(lines[-1])
    except (IndexError, ValueError):
        stderr = done.stderr.strip().splitlines()
        return done.returncode or 1, None, stderr[-1] if stderr else "no answer"
    if not isinstance(state, dict):
        return 1, None, "unexpected answer"
    error = state.get("error")
    if done.returncode and not error:
        error = done.stderr.strip() or "the headphones refused that"
    return done.returncode, state, error


# -- Call mode: the headset's audio profile (PipeWire / PulseAudio, through pactl) ----------
# Bluetooth headphones play music over A2DP (no microphone) and do calls over HFP/HSP, whose
# best codec is mSBC (16 kHz both ways). Call apps can trigger the switch themselves, but a
# switch in the middle of a call swaps the output under the app (it may lose all sound), so the
# tray offers it as a choice made before the call.

def audio_card(cards: list, address: str | None) -> dict | None:
    """The sound card (pactl -f json list cards) of the headset with this Bluetooth address."""
    if not address:
        return None
    for card in cards or []:
        props = card.get("properties") or {}
        if str(props.get("api.bluez5.address", "")).lower() == address.lower():
            return card
    return None


def _profiles(card: dict) -> dict:
    profiles = card.get("profiles") or {}
    if isinstance(profiles, list):  # older pactl: a list of {"name": ...}
        profiles = {p.get("name"): p for p in profiles}
    return {name: p for name, p in profiles.items() if p.get("available", True)}


def _best(card: dict, with_mic: bool) -> str | None:
    candidates = [(p.get("priority", 0), name) for name, p in _profiles(card).items()
                  if p.get("sinks", 0) > 0 and (p.get("sources", 0) > 0) == with_mic]
    return max(candidates)[1] if candidates else None


def call_profile(card: dict) -> str | None:
    """Best profile with a microphone (mSBC before CVSD), or None."""
    return _best(card, with_mic=True)


def music_profile(card: dict) -> str | None:
    """Best playback-only profile (LDAC, aptX, AAC, SBC... as the card ranks them), or None."""
    return _best(card, with_mic=False)


def in_call_mode(card: dict) -> bool:
    active = _profiles(card).get(card.get("active_profile"))
    return bool(active and active.get("sources", 0) > 0)


def codec(card: dict, name: str | None) -> str:
    """The codec a profile uses, from its description ('... codec LDAC)' -> 'LDAC'), or ''."""
    description = str((_profiles(card).get(name) or {}).get("description", ""))
    marker = "codec "
    if marker not in description:
        return ""
    return description.split(marker, 1)[1].rstrip(")").strip()


def pactl(args: list[str], timeout: float = 10) -> tuple[int, str]:
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
    for key in ("XDG_RUNTIME_DIR", "PULSE_SERVER", "HOME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    try:
        done = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=timeout, env=env,
                              check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return done.returncode, done.stdout if done.returncode == 0 else done.stderr.strip()


def read_cards() -> list:
    code, out = pactl(["-f", "json", "list", "cards"])
    if code:
        return []
    try:
        cards = json.loads(out)
    except ValueError:
        return []
    return cards if isinstance(cards, list) else []


# ---------------------------------------------------------------------------
# The tray
# ---------------------------------------------------------------------------

Gtk = GLib = AI = dbus = None


def load_gui() -> None:
    global Gtk, GLib, AI, dbus
    import gi
    gi.require_version("Gtk", "3.0")
    try:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as indicator
    except (ValueError, ImportError):
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3 as indicator
    from gi.repository import GLib as glib, Gtk as gtk
    import dbus as dbus_module
    from dbus.mainloop.glib import DBusGMainLoop
    DBusGMainLoop(set_as_default=True)
    Gtk, GLib, AI, dbus = gtk, glib, indicator, dbus_module


class Tray:
    def __init__(self, args):
        self.args = args
        self.device: dict | None = None
        self.situation = NO_BLUETOOTH
        self.state: dict = {}
        self.message: str | None = None
        self.retry = 0
        self.timer = None
        self.rescan_timer = None
        self.warned_low = False
        self.syncing = False
        self.jobs: queue.Queue = queue.Queue()
        self.pending_status = False
        self.card: dict | None = None        # the headset's sound card (call mode)
        self.audio_timer = None
        threading.Thread(target=self.worker, daemon=True).start()
        if not args.demo:
            threading.Thread(target=self.watch_audio, daemon=True).start()

        self.ind = AI.Indicator.new("sony-headphones-tray", "audio-headphones-symbolic",
                                    AI.IndicatorCategory.HARDWARE)
        self.ind.set_menu(self.build_menu())

        if args.demo:
            self.set_device(True, {"path": "", "address": "00:00:00:00:00:00",
                                   "name": "WH-1000XM4 (demo)", "connected": True, "paired": True})
        else:
            self.bus = dbus.SystemBus()
            self.bus.add_signal_receiver(self.on_properties, "PropertiesChanged",
                                         "org.freedesktop.DBus.Properties", "org.bluez")
            for member in ("InterfacesAdded", "InterfacesRemoved"):
                self.bus.add_signal_receiver(lambda *_: self.schedule_rescan(), member,
                                             "org.freedesktop.DBus.ObjectManager", "org.bluez")
            self.bus.add_signal_receiver(lambda *_: self.schedule_rescan(), "NameOwnerChanged",
                                         "org.freedesktop.DBus", arg0="org.bluez")
            self.rescan()
        GLib.timeout_add_seconds(POLL_S, self.poll)

    # -- menu -----------------------------------------------------------------

    def build_menu(self):
        menu = Gtk.Menu()
        self.header = Gtk.MenuItem(label="")
        self.header.set_sensitive(False)
        menu.append(self.header)
        self.detail = Gtk.MenuItem(label="")
        self.detail.set_sensitive(False)
        menu.append(self.detail)
        self.connect_item = Gtk.MenuItem(label="Connect")
        self.connect_item.connect("activate", lambda _: self.connect_device())
        menu.append(self.connect_item)
        self.call_item = Gtk.CheckMenuItem(label="Call mode (headset mic)")
        self.call_item.connect("toggled", self.on_call_mode)
        menu.append(self.call_item)
        menu.append(Gtk.SeparatorMenuItem())

        self.controls = []
        self.mode_items = {}
        group = None
        for key, label in MODES:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            group = item
            item.connect("toggled", self.on_radio, ["set", "nc", key])
            self.mode_items[key] = item
            menu.append(item)
            self.controls.append(item)

        self.ambient = Gtk.MenuItem(label="Ambient level")
        submenu, group = Gtk.Menu(), None
        self.level_items = {}
        for level in LEVELS:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, str(level))
            group = item
            item.connect("toggled", self.on_radio, ["set", "ambient-level", str(level)])
            self.level_items[level] = item
            submenu.append(item)
        self.voice = Gtk.CheckMenuItem(label="Focus on voice")
        self.voice.connect("toggled", self.on_check, "focus-on-voice")
        submenu.append(Gtk.SeparatorMenuItem())
        submenu.append(self.voice)
        self.ambient.set_submenu(submenu)
        menu.append(self.ambient)
        self.controls.append(self.ambient)
        menu.append(Gtk.SeparatorMenuItem())

        self.checks = {}
        for key, label, feature in (("speak-to-chat", "Speak-to-Chat", "speak-to-chat"),
                                    ("dsee", "DSEE Extreme", "dsee"),
                                    ("pause-when-taken-off", "Pause when taken off",
                                     "pause-when-taken-off")):
            item = Gtk.CheckMenuItem(label=label)
            item.connect("toggled", self.on_check, key)
            self.checks[key] = (item, feature)
            menu.append(item)
            self.controls.append(item)

        self.eq = Gtk.MenuItem(label="Equalizer")
        submenu, group = Gtk.Menu(), None
        self.eq_items = {}
        for preset in EQS:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, preset.replace("-", " ").capitalize())
            group = item
            item.connect("toggled", self.on_radio, ["set", "eq", preset])
            self.eq_items[preset] = item
            submenu.append(item)
        self.eq.set_submenu(submenu)
        menu.append(self.eq)
        self.controls.append(self.eq)
        menu.append(Gtk.SeparatorMenuItem())

        self.refresh_item = Gtk.MenuItem(label="Refresh")
        self.refresh_item.connect("activate", lambda _: self.request_status())
        menu.append(self.refresh_item)
        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda _: Gtk.main_quit())
        menu.append(quit_item)
        menu.show_all()
        return menu

    def _cleanup_old_icons(self) -> None:
        """Remove cached battery SVGs left over from previous runs."""
        icon_dir = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
        prefix = f"sony-headphones-bat-{os.getuid()}-"
        try:
            for name in os.listdir(icon_dir):
                if name.startswith(prefix) and name.endswith(".svg"):
                    os.unlink(os.path.join(icon_dir, name))
        except OSError:
            pass

    def _theme_headphones_inner_svg(self) -> tuple[str | None, str]:
        """Extract the active icon theme's headphone vector shapes normalized to 22x22."""
        fg_hex = "#fcfcfc"
        try:
            ctx = self.header.get_style_context()
            found, color = ctx.lookup_color("theme_fg_color")
            if not found:
                color = ctx.get_color(Gtk.StateFlags.NORMAL)
            luminance = 0.299 * color.red + 0.587 * color.green + 0.114 * color.blue
            fg_hex = "#fcfcfc" if luminance > 0.5 else "#232629"
        except Exception:  # noqa: BLE001
            pass

        try:
            default_theme = Gtk.IconTheme.get_default()
            theme = default_theme
            if "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper():
                kdeglobals = os.path.expanduser("~/.config/kdeglobals")
                if os.path.exists(kdeglobals):
                    import configparser

                    cfg = configparser.ConfigParser(strict=False)
                    cfg.read(kdeglobals)
                    kde_theme = cfg.get("Icons", "Theme", fallback="").strip()
                    if kde_theme and default_theme is not None:
                        custom = Gtk.IconTheme.new()
                        custom.set_search_path(default_theme.get_search_path())
                        custom.set_custom_theme(kde_theme)
                        theme = custom

            if theme is None:
                return None, fg_hex

            info = theme.lookup_icon("audio-headphones-symbolic", 22, 0)
            if info is None:
                info = theme.lookup_icon("audio-headphones", 22, 0)

            if info is not None:
                filename = info.get_filename()
                if filename and filename.endswith(".svg"):
                    import xml.etree.ElementTree as ET

                    tree = ET.parse(filename)
                    root = tree.getroot()
                    vb_attr = root.attrib.get("viewBox")
                    if vb_attr:
                        vb = [float(x) for x in vb_attr.replace(",", " ").split()]
                        vb_x, vb_y, vb_w, vb_h = vb if len(vb) == 4 else (0.0, 0.0, 22.0, 22.0)
                    else:
                        vb_x, vb_y = 0.0, 0.0
                        vb_w = float(root.attrib.get("width", "22").rstrip("px"))
                        vb_h = float(root.attrib.get("height", "22").rstrip("px"))
                    scale_x = 22.0 / vb_w
                    scale_y = 22.0 / vb_h

                    shapes: list[str] = []
                    for elem in root.iter():
                        tag = elem.tag.split("}")[-1]
                        if tag in {"path", "rect", "circle", "ellipse", "polygon"}:
                            attrs = " ".join(
                                f'{k}="{v}"'
                                for k, v in elem.attrib.items()
                                if k not in {"fill", "style", "class"}
                            )
                            shapes.append(
                                f'<{tag} {attrs} fill="{fg_hex}" style="fill:{fg_hex};fill-opacity:1;stroke:none" />'
                            )
                    if shapes:
                        inner = "\n    ".join(shapes)
                        group = (
                            f'<g transform="scale({scale_x:.4f} {scale_y:.4f}) '
                            f'translate({-vb_x:.4f} {-vb_y:.4f})">\n    {inner}\n  </g>'
                        )
                        return group, fg_hex
        except Exception:  # noqa: BLE001
            pass

        return None, fg_hex

    def render_battery_icon(self, battery: int | None) -> str:
        """Draw a centered battery gauge directly on top of the active theme's headphones."""
        if battery is None:
            return "audio-headphones-symbolic"

        if not hasattr(self, "_icon_tag"):
            self._icon_tag = f"{os.getpid()}-{int(time.time())}"
            self._cleanup_old_icons()

        headphone_group, fg_hex = self._theme_headphones_inner_svg()
        if headphone_group is None:
            return "audio-headphones-symbolic"

        level = max(0, min(100, int(battery)))
        if level >= 40:
            fill_hex = "#27ae60"
        elif level >= 21:
            fill_hex = "#f67400"
        else:
            fill_hex = "#da4453"

        # Inner battery cavity spans y=9 to y=18 (total height = 9px)
        height = round((level / 100) * 9, 2)
        y = round(9 + (9 - height), 2)

        svg = f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://w3.org" width="22" height="22" viewBox="0 0 22 22">
  {headphone_group}
  <path fill="{fg_hex}"
        d="M 10 6.5 L 10 7.5 L 8.5 7.5 L 8.5 19 L 13.5 19 L 13.5 7.5 L 12 7.5 L 12 6.5 L 10 6.5 z M 9.5 8.5 L 12.5 8.5 L 12.5 18 L 9.5 18 L 9.5 8.5 z" />
  <rect x="9.75" y="{y}" width="2.5" height="{height}" fill="{fill_hex}" />
</svg>"""

        icon_dir = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
        tag = fg_hex.lstrip("#")
        path = os.path.join(
            icon_dir,
            f"sony-headphones-bat-{os.getuid()}-{self._icon_tag}-{tag}-{level}.svg",
        )
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(svg)
        return path

    def update_ui(self) -> None:
        s, sit = self.state, self.situation
        name = self.device["name"] if self.device else None
        text = headline(sit, name, s)
        self.header.set_label(text)
        self.ind.set_title(text)
        self.detail.set_label(self.message or "")
        self.detail.set_visible(bool(self.message))
        self.connect_item.set_visible(sit == DISCONNECTED)
        self.refresh_item.set_visible(sit in (OK, UNAVAILABLE, READING))
        self.refresh_item.set_sensitive(sit != READING)

        has_state = sit == OK
        features = s.get("features") or []
        card = self.card
        calls = card is not None and call_profile(card) is not None and sit in (OK, UNAVAILABLE, READING)
        self.syncing = True
        try:
            self.call_item.set_visible(calls)
            if calls:
                on = in_call_mode(card)
                self.call_item.set_active(on)
                self.call_item.set_label(
                    f"Call mode: headset mic on ({codec(card, card.get('active_profile')) or 'HFP'})"
                    if on else "Call mode (headset mic)")
            for item in self.controls:
                item.set_visible(sit in (OK, UNAVAILABLE, READING))
                item.set_sensitive(has_state)
            self.mode_items["wind-noise-reduction"].set_visible(bool(s.get("supports_wind")))
            if has_state:
                if s.get("nc_mode") in self.mode_items:
                    self.mode_items[s["nc_mode"]].set_active(True)
                self.ambient.set_sensitive(s.get("nc_mode") in ("ambient-sound", "off"))
                level = s.get("ambient_level")
                if level is not None:
                    self.level_items[min(LEVELS, key=lambda x: abs(x - level))].set_active(True)
                self.voice.set_active(bool(s.get("focus_on_voice")))
                state_keys = {"speak-to-chat": "speak_to_chat", "dsee": "dsee",
                              "pause-when-taken-off": "pause_when_taken_off"}
                for key, (item, feature) in self.checks.items():
                    item.set_visible(feature in features)
                    item.set_active(bool(s.get(state_keys[key])))
                self.eq.set_visible("equalizer" in features)
                if s.get("eq_preset") in self.eq_items:
                    self.eq_items[s["eq_preset"]].set_active(True)
        finally:
            self.syncing = False

        if sit == NO_BLUETOOTH:
            self.ind.set_icon_full("bluetooth-disabled-symbolic", text)
        elif has_state and s.get("battery") is not None:
            self.ind.set_icon_full(self.render_battery_icon(s["battery"]), text)
        else:
            self.ind.set_icon_full("audio-headphones-symbolic", text)
        if self.args.label:
            label = f"{s['battery']}%" if has_state and s.get("battery") is not None else ""
            self.ind.set_label(label, "100%")
        shown = self.args.always_show or sit in (READING, OK, UNAVAILABLE, UNSUPPORTED)
        self.ind.set_status(AI.IndicatorStatus.ACTIVE if shown else AI.IndicatorStatus.PASSIVE)

    # -- clicks ---------------------------------------------------------------

    def on_radio(self, item, args):
        if item.get_active() and not self.syncing:
            self.submit(args)

    def on_check(self, item, key):
        if not self.syncing:
            self.submit(["set", key, "on" if item.get_active() else "off"])

    def on_call_mode(self, item):
        card = self.card
        if self.syncing or not card:
            return
        want = call_profile(card) if item.get_active() else music_profile(card)
        if not want:
            return
        name = card["name"]

        def run():
            code, err = pactl(["set-card-profile", name, want])
            GLib.idle_add(self.after_profile_change, code, err)
        threading.Thread(target=run, daemon=True).start()

    def after_profile_change(self, code, err):
        self.message = f"Could not switch: {err or 'pactl failed'}" if code else None
        self.schedule_audio_refresh(0)
        return False

    def connect_device(self):
        if not self.device:
            return
        self.message = "Connecting..."
        self.update_ui()

        def failed(err):
            self.message = f"Could not connect: {err.get_dbus_message() or err.get_dbus_name()}"
            self.update_ui()
        try:
            proxy = self.bus.get_object("org.bluez", self.device["path"])
            proxy.Connect(dbus_interface="org.bluez.Device1", timeout=30,
                          reply_handler=lambda: None, error_handler=failed)
        except dbus.DBusException as exc:
            failed(exc)

    # -- the CLI, one call at a time -------------------------------------------

    def submit(self, args):
        if not self.device:
            return
        if args == ["status"]:
            if self.pending_status:
                return
            self.pending_status = True
        self.jobs.put((self.device["address"], args))

    def request_status(self):
        self.submit(["status"])

    def worker(self):
        while True:
            address, args = self.jobs.get()
            if args == ["status"]:
                self.pending_status = False
            result = call_cli(self.args.cli, address, args, demo=self.args.demo)
            GLib.idle_add(self.on_result, address, args, result)

    def on_result(self, address, args, result):
        code, state, error = result
        if not self.device or self.device["address"] != address or not self.device["connected"]:
            return False  # the answer is about a headset that has gone since
        verdict = classify(state, error)
        if verdict == OK:
            self.state = state
            self.situation = OK
            self.retry = 0
            self.message = f"Could not change that: {error}" if code and args[0] == "set" else None
            self.check_battery()
        elif args[0] == "set" and self.situation == OK:
            self.message = f"Could not change that: {error or 'no answer'}"
        else:
            self.situation = verdict
            if verdict == UNSUPPORTED:
                self.message = None
            elif error and error.startswith("cannot run"):
                self.message = error
            else:
                self.message = "Busy or out of reach (is a phone app connected?)"
            if verdict == UNAVAILABLE:
                self.schedule_status(RETRY_S[min(self.retry, len(RETRY_S) - 1)]
                                     if self.retry < len(RETRY_S) else POLL_S)
                self.retry += 1
        self.update_ui()
        return False

    def check_battery(self):
        if not low_battery(self.state):
            self.warned_low = False
            return
        if self.warned_low:
            return
        self.warned_low = True
        try:
            notify = dbus.Interface(dbus.SessionBus().get_object(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications"),
                "org.freedesktop.Notifications")
            notify.Notify("Sony headphones", 0, "battery-low-symbolic",
                          f"{self.device['name']} battery low",
                          f"{self.state['battery']}% left", [], {}, -1)
        except Exception:  # noqa: BLE001  (a notification is a nicety, never fatal)
            pass

    # -- audio profile (call mode) ---------------------------------------------

    def watch_audio(self):
        """Follow `pactl subscribe`: any change to a sound card re-reads the headset's profile,
        so the menu stays right when something else (a shortcut, the sound settings) switches it."""
        while True:
            GLib.idle_add(self.schedule_audio_refresh, 0)
            try:
                proc = subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True)
                for line in proc.stdout:
                    if " on card " in line:
                        GLib.idle_add(self.schedule_audio_refresh, 300)
                proc.wait()
            except OSError:
                pass  # no pactl: the call-mode item just stays hidden
            threading.Event().wait(5)  # the sound server restarted or isn't up yet

    def schedule_audio_refresh(self, delay_ms=300):
        if self.audio_timer is None:
            self.audio_timer = GLib.timeout_add(delay_ms, self.refresh_audio)
        return False

    def refresh_audio(self):
        self.audio_timer = None
        address = self.device["address"] if self.device and self.device["connected"] else None

        def run():
            card = audio_card(read_cards(), address) if address else None
            GLib.idle_add(self.set_card, card)
        threading.Thread(target=run, daemon=True).start()
        return False

    def set_card(self, card):
        self.card = card
        self.update_ui()
        return False

    # -- timers ---------------------------------------------------------------

    def schedule_status(self, seconds):
        if self.timer:
            GLib.source_remove(self.timer)

        def fire():
            self.timer = None
            self.request_status()
            return False
        self.timer = GLib.timeout_add_seconds(seconds, fire)

    def poll(self):
        if self.situation == OK:
            self.request_status()
        return True

    # -- Bluetooth --------------------------------------------------------------

    def on_properties(self, interface, changed, _invalidated):
        if interface in ("org.bluez.Device1", "org.bluez.Adapter1") and \
                set(changed) & {"Connected", "Powered", "UUIDs", "Paired", "Alias"}:
            self.schedule_rescan()

    def schedule_rescan(self):
        if self.rescan_timer is None:
            self.rescan_timer = GLib.timeout_add(500, self.rescan)

    def rescan(self):
        self.rescan_timer = None
        try:
            manager = dbus.Interface(self.bus.get_object("org.bluez", "/"),
                                     "org.freedesktop.DBus.ObjectManager")
            objects = manager.GetManagedObjects()
        except dbus.DBusException:
            objects = {}
        self.set_device(adapter_powered(objects),
                        pick_device(sony_devices(objects), self.args.address))
        return False

    def set_device(self, powered, device):
        before = self.device
        self.device = device
        situation = situation_for(powered, device)
        newly_connected = situation == READING and not (
            before and before["connected"] and before["address"] == device["address"]
            and self.situation in (OK, UNAVAILABLE, UNSUPPORTED))
        if situation != READING:
            self.situation, self.state, self.message, self.retry = situation, {}, None, 0
            self.warned_low = False
            if self.timer:
                GLib.source_remove(self.timer)
                self.timer = None
        elif newly_connected:
            self.situation, self.state, self.message, self.retry = READING, {}, None, 0
            self.schedule_status(0 if self.args.demo else FIRST_READ_S)
        if not self.args.demo:
            self.schedule_audio_refresh()
        self.update_ui()


def single_instance() -> object | None:
    directory = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    path = os.path.join(directory, f"sony-headphones-tray-{os.getuid()}.lock")
    handle = open(path, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return handle


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="sony-headphones-tray", description=__doc__.splitlines()[0])
    parser.add_argument("--address", help="only this headset (Bluetooth MAC)")
    parser.add_argument("--always-show", action="store_true",
                        help="keep the icon while disconnected (with a Connect item)")
    parser.add_argument("--label", action="store_true",
                        help="show the battery percentage next to the icon (if the tray supports labels)")
    parser.add_argument("--demo", action="store_true", help="a pretend WH-1000XM4, no Bluetooth needed")
    parser.add_argument("--cli", default=DEFAULT_CLI, help="path to the sony-headphones CLI")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    args = parser.parse_args(argv)

    lock = single_instance()
    if lock is None:
        print("sony-headphones-tray is already running", file=sys.stderr)
        return 0
    try:
        load_gui()
    except (ImportError, ValueError) as exc:
        print(f"missing a dependency ({exc}); see the README", file=sys.stderr)
        return 1
    try:
        Tray(args)
    except dbus.DBusException as exc:
        print(f"cannot reach D-Bus: {exc}", file=sys.stderr)
        return 1
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: Gtk.main_quit() or False)
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
