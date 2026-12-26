#!/usr/bin/env python3
"""MechVibe headless daemon — mechanical keyboard sounds on Wayland/X11.

Controlled over D-Bus (org.rashid.MechVibe) by the GNOME Shell extension.
Uses evdev directly so it works on Wayland without any GNOME Shell hacks.
"""

import json
import os
import signal
import sys
import threading
import time

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from sound_engine import PROFILES, SampleBank, BIG_KEYS
from audio_player import AlsaPlayer
from key_listener import EvdevListener, XRecordListener

BUS_NAME = "org.rashid.MechVibe"
OBJECT_PATH = "/org/rashid/MechVibe"
IFACE = "org.rashid.MechVibe"
CONFIG_FILE = os.path.expanduser("~/.config/mechvibe/settings.json")

DEFAULTS = {
    "enabled": True,
    "profile": "brown",
    "volume": 0.8,
    "release_sound": True,
    "big_key_boost": True,
    "repeat_sound": False,
    "buffer_us": 12000,
}

XML = f"""
<node>
  <interface name="{IFACE}">
    <method name="SetState">
      <arg type="b" name="enabled" direction="in"/>
      <arg type="s" name="profile" direction="in"/>
      <arg type="d" name="volume" direction="in"/>
      <arg type="b" name="release" direction="in"/>
      <arg type="b" name="big" direction="in"/>
      <arg type="b" name="repeat" direction="in"/>
    </method>
    <method name="Test"/>
    <method name="Quit"/>
    <signal name="StateChanged">
      <arg type="b" name="enabled"/>
      <arg type="s" name="profile"/>
      <arg type="d" name="volume"/>
      <arg type="b" name="release"/>
      <arg type="b" name="big"/>
      <arg type="b" name="repeat"/>
    </signal>
    <property name="Active" type="b" access="read"/>
    <property name="Status" type="s" access="read"/>
  </interface>
</node>
"""


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    if cfg["profile"] not in PROFILES:
        cfg["profile"] = "brown"
    return cfg


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_FILE)


class Service:
    def __init__(self):
        self.cfg = load_config()
        self.player = AlsaPlayer(buffer_us=self.cfg["buffer_us"])
        self.bank = SampleBank(self.cfg["profile"])
        self.listeners = []
        self.status = "Idle"
        self._recent = {}
        self._repeat_filter = set()
        self._lock = threading.Lock()
        self._sources = []
        self._idle_source = None
        self._loop = GLib.MainLoop()
        self._disabled_at = time.monotonic()

        self.node = Gio.DBusNodeInfo.new_for_xml(XML)
        self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION,
            BUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            self._on_acquired,
            self._on_name_lost,
            None,
        )
        GLib.timeout_add(1000, self._keepalive)
        self.start_listener()

    def _keepalive(self):
        # Quit when disabled for 30 s to avoid leaving a useless process around
        if not self.cfg["enabled"] and time.monotonic() - getattr(self, "_disabled_at", 0) > 30:
            if not self.listeners:
                self._quit()
                return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _on_acquired(self, conn, name):
        self._reg_id = conn.register_object(
            OBJECT_PATH, self.node.interfaces[0], self._on_method, None, None
        )
        self._ready = True

    def _on_name_lost(self, conn, name):
        # PyGObject can emit name_lost right after acquired; only quit if
        # another connection actually owns the bus name.
        if not getattr(self, '_ready', False):
            return
        try:
            owner = self.conn.call_sync(
                'org.freedesktop.DBus', '/org/freedesktop/DBus',
                'org.freedesktop.DBus', 'GetNameOwner',
                GLib.Variant('(s)', (BUS_NAME,)), GLib.VariantType('(s)'),
                Gio.DBusCallFlags.NONE, 500, None).unpack()[0]
            my_name = self.conn.get_unique_name()
            if owner != my_name:
                self._quit()
        except GLib.Error:
            self._quit()

    def _on_method(self, conn, sender, obj_path, iface, method, params, invocation):
        try:
            if method == "SetState":
                (enabled, profile, volume, release, big, repeat) = params.unpack()
                self.apply(enabled, profile, volume, release, big, repeat)
                invocation.return_value(None)
            elif method == "Test":
                self.test()
                invocation.return_value(None)
            elif method == "Quit":
                invocation.return_value(None)
                self._quit()
            else:
                invocation.return_gerror(
                    GLib.Error.new_literal(Gio.dbus_error_quark(),
                                           Gio.DBusError.UNKNOWN_METHOD,
                                           f"Unknown method {method}"))
        except Exception as e:
            invocation.return_gerror(
                GLib.Error.new_literal(Gio.dbus_error_quark(),
                                       Gio.DBusError.FAILED, str(e)))
        return True

    def apply(self, enabled, profile, volume, release, big, repeat):
        cfg = self.cfg
        cfg["enabled"] = bool(enabled)
        if profile in PROFILES:
            cfg["profile"] = profile
        cfg["volume"] = max(0.0, min(1.0, float(volume)))
        cfg["release_sound"] = bool(release)
        cfg["big_key_boost"] = bool(big)
        cfg["repeat_sound"] = bool(repeat)
        save_config(cfg)
        if self.bank.profile_id != cfg["profile"]:
            self.bank.rebuild(cfg["profile"])
        if enabled and not self.listeners:
            self.start_listener()
        elif not enabled:
            self._disabled_at = time.monotonic()
        self._notify()

    def _notify(self):
        variant = GLib.Variant("(bsdbbb)", (
            self.cfg["enabled"],
            self.cfg["profile"],
            self.cfg["volume"],
            self.cfg["release_sound"],
            self.cfg["big_key_boost"],
            self.cfg["repeat_sound"],
        ))
        self.conn.emit_signal(None, OBJECT_PATH, IFACE, "StateChanged", variant)

    def test(self):
        if not self.cfg["enabled"]:
            return
        for key, delay in [("SPACE", 0), ("A", 110), ("ENTER", 220), ("SPACE", 350)]:
            GLib.timeout_add(delay, self._play, "press", key)
            GLib.timeout_add(delay + 50, self._play, "release", key)

    def _play(self, kind, key):
        if not self.cfg["enabled"]:
            return False
        big = self.cfg["big_key_boost"] and key in BIG_KEYS
        pcm = self.bank.get(kind, big=big)
        self.player.play(pcm, self.cfg["volume"])
        return False

    def _on_key(self, code, is_down, key_name):
        if not self.cfg["enabled"]:
            return
        now = time.monotonic()
        dedup = (code, is_down)
        last = self._recent.get(dedup, 0)
        if now - last < 0.025:
            return
        self._recent[dedup] = now
        if is_down:
            if not self.cfg["repeat_sound"] and code in self._repeat_filter:
                return
            self._repeat_filter.add(code)
        else:
            self._repeat_filter.discard(code)
            if not self.cfg["release_sound"]:
                return
        kind = "press" if is_down else "release"
        GLib.idle_add(self._play, kind, key_name, priority=GLib.PRIORITY_HIGH)

    def start_listener(self):
        for l in self.listeners:
            l.close()
        self.listeners = []
        ev = EvdevListener(self._on_key, lambda msg: None)
        ev.start()
        time.sleep(0.2)
        if ev._fds:
            self.listeners.append(ev)
        display = os.environ.get("DISPLAY")
        if not display and os.path.exists("/tmp/.X11-unix/X0"):
            display = ":0"
        if display:
            os.environ.setdefault("DISPLAY", display)
            xr = XRecordListener(self._on_key, lambda msg: None)
            xr.start()
            if xr._display:
                self.listeners.append(xr)
            else:
                xr.close()
        if self.listeners:
            self.status = f"Listening ({len(ev._fds)} keyboard(s))"
        else:
            self.status = "No keyboard access — check 'input' group"
        print(self.status, file=sys.stderr, flush=True)

    def _quit(self):
        for l in self.listeners:
            l.close()
        self.listeners = []
        self.player.close()
        try:
            Gio.bus_unown_name(self._owner_id)
        except Exception:
            pass
        self._loop.quit()


def main():
    svc = Service()
    signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(svc._quit))
    signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(svc._quit))
    svc._loop.run()


if __name__ == "__main__":
    main()
