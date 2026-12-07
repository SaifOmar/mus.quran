"""Built-in MPRIS 2.2 D-Bus service for mus.quran using PyGObject (Gio.DBus).

Registers org.mpris.MediaPlayer2.quran on the user's session bus so Omarchy's
omarchy.media, omacenter, playerctl, and media keys can see and control Quran
playback without needing mpv-mpris installed.

Security guardrails:
- Session bus only (same trust boundary as the user's desktop session).
- CanQuit=false, CanRaise=false, OpenUri is ignored.
- xesam:url is never published (never exposes local proxy URL or token).
- Metadata strings are sanitized and length-bounded.
- Outbound control commands use a strict allowlist with clamped integers.
- Fails closed to a no-op if PyGObject or the session D-Bus is unavailable.
"""

import json
import sys
import threading
import time

BUS_NAME = "org.mpris.MediaPlayer2.quran"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
IFACE_ROOT = "org.mpris.MediaPlayer2"
IFACE_PLAYER = "org.mpris.MediaPlayer2.Player"
IFACE_PROPS = "org.freedesktop.DBus.Properties"
NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"

MAX_TEXT_LEN = 256
MAX_LINE_BYTES = 8192
MAX_TIME_MS = 86400000
VALID_STATUSES = ("Playing", "Paused", "Stopped")

MPRIS_XML = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek">
      <arg direction="in" name="Offset" type="x"/>
    </method>
    <method name="SetPosition">
      <arg direction="in" name="TrackId" type="o"/>
      <arg direction="in" name="Position" type="x"/>
    </method>
    <method name="OpenUri">
      <arg direction="in" name="Uri" type="s"/>
    </method>
    <signal name="Seeked">
      <arg name="Position" type="x"/>
    </signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""


def sanitize_text(value, max_len=MAX_TEXT_LEN):
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value if ord(ch) >= 32 and ord(ch) != 127).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def clamp_int(value, low, high):
    try:
        n = int(value)
    except (ValueError, TypeError):
        return low
    if n < low:
        return low
    if n > high:
        return high
    return n


def track_id_for(surah_number, has_media):
    if not has_media:
        return NO_TRACK
    n = clamp_int(surah_number, 1, 114)
    return f"/org/mpris/MediaPlayer2/quran/surah_{n}"


def parse_state_line(raw_line):
    if not isinstance(raw_line, str) or len(raw_line) > MAX_LINE_BYTES:
        return None
    line = raw_line.strip()
    if not line or not line.startswith("{"):
        return None
    try:
        data = json.loads(line)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    status = data.get("status", "Stopped")
    if status not in VALID_STATUSES:
        status = "Stopped"

    has_media = bool(data.get("hasMedia", False))
    surah = clamp_int(data.get("surah", 1), 1, 114)
    title = sanitize_text(data.get("title", ""))
    artist = sanitize_text(data.get("artist", ""))
    duration_ms = clamp_int(data.get("durationMs", 0), 0, MAX_TIME_MS)
    position_ms = clamp_int(data.get("positionMs", 0), 0, MAX_TIME_MS)
    seekable = bool(data.get("seekable", False))

    return {
        "status": status,
        "hasMedia": has_media,
        "surah": surah,
        "title": title,
        "artist": artist,
        "durationMs": duration_ms,
        "positionMs": position_ms,
        "seekable": seekable,
    }


def _default_state():
    return {
        "status": "Stopped",
        "hasMedia": False,
        "surah": 1,
        "title": "",
        "artist": "",
        "durationMs": 0,
        "positionMs": 0,
        "seekable": False,
    }


class MprisService:
    """Thread-safe MPRIS 2.2 service backed by Gio.DBus."""

    def __init__(self, emit_command=None, logger=None):
        self._emit = emit_command or self._default_emit
        self._logger = logger or (lambda msg: print(f"quranproxyd: {msg}", file=sys.stderr))
        self._lock = threading.Lock()
        self._emit_lock = threading.Lock()
        self._state = _default_state()
        self._pos_updated_at = time.monotonic()

        self._gi_loaded = False
        self._GLib = None
        self._Gio = None
        self._conn = None
        self._owner_id = 0
        self._reg_ids = []
        self._loop = None
        self._thread = None
        self._started = False

    def _default_emit(self, cmd):
        with self._emit_lock:
            sys.stdout.write(f"mpris {cmd}\n")
            sys.stdout.flush()

    def current_position_us(self, now=None):
        with self._lock:
            pos_ms = self._state["positionMs"]
            if self._state["status"] == "Playing":
                t = time.monotonic() if now is None else now
                elapsed_ms = max(0.0, (t - self._pos_updated_at) * 1000.0)
                pos_ms = pos_ms + int(elapsed_ms)
                dur = self._state["durationMs"]
                if dur > 0 and pos_ms > dur:
                    pos_ms = dur
            return clamp_int(pos_ms, 0, MAX_TIME_MS) * 1000

    def handle_action(self, method_name, params=None):
        """Translate an MPRIS method call into an allowlisted outbound command."""
        simple = {
            "Play": "play",
            "Pause": "pause",
            "PlayPause": "play_pause",
            "Stop": "stop",
            "Next": "next",
            "Previous": "previous",
        }
        if method_name in simple:
            self._emit(simple[method_name])
            return True

        if method_name == "Seek" and params and len(params) == 1:
            offset_ms = clamp_int(int(params[0]) // 1000, -MAX_TIME_MS, MAX_TIME_MS)
            self._emit(f"seek {offset_ms}")
            return True

        if method_name == "SetPosition" and params and len(params) == 2:
            req_track_id, pos_us = params[0], params[1]
            with self._lock:
                cur_track_id = track_id_for(self._state["surah"], self._state["hasMedia"])
                max_ms = max(self._state["durationMs"], MAX_TIME_MS)
            if req_track_id != cur_track_id:
                return False
            pos_ms = clamp_int(int(pos_us) // 1000, 0, max_ms)
            self._emit(f"set_position {pos_ms}")
            return True

        return False

    def update_state(self, new_state):
        if not isinstance(new_state, dict):
            return
        now = time.monotonic()
        seeked_us = None
        changed = {}

        with self._lock:
            prev = self._state
            prev_pos_ms = prev["positionMs"]
            if prev["status"] == "Playing":
                prev_pos_ms += int(max(0.0, (now - self._pos_updated_at) * 1000.0))

            self._state = dict(new_state)
            self._pos_updated_at = now

            if prev["status"] != new_state["status"]:
                changed["PlaybackStatus"] = True
            if (
                prev["hasMedia"] != new_state["hasMedia"]
                or prev["surah"] != new_state["surah"]
                or prev["title"] != new_state["title"]
                or prev["artist"] != new_state["artist"]
                or prev["durationMs"] != new_state["durationMs"]
            ):
                changed["Metadata"] = True
            if prev["hasMedia"] != new_state["hasMedia"]:
                changed["CanGoNext"] = True
                changed["CanGoPrevious"] = True
                changed["CanPause"] = True
            if prev["seekable"] != new_state["seekable"]:
                changed["CanSeek"] = True

            if new_state["hasMedia"] and abs(new_state["positionMs"] - prev_pos_ms) > 1500:
                seeked_us = clamp_int(new_state["positionMs"], 0, MAX_TIME_MS) * 1000

        if self._started and self._GLib is not None and (changed or seeked_us is not None):
            self._GLib.idle_add(self._emit_dbus_updates, changed, seeked_us)

    def start(self):
        if self._started:
            return True
        try:
            import gi
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
            self._Gio = Gio
            self._GLib = GLib
            self._gi_loaded = True
        except (ImportError, ValueError, RuntimeError) as exc:
            self._logger(f"mpris disabled (PyGObject unavailable: {exc})")
            return False

        try:
            conn = self._Gio.bus_get_sync(self._Gio.BusType.SESSION, None)
        except (self._GLib.Error, OSError, RuntimeError) as exc:
            self._logger(f"mpris disabled (session D-Bus unavailable: {exc})")
            return False

        self._conn = conn
        node_info = self._Gio.DBusNodeInfo.new_for_xml(MPRIS_XML)
        for iface in node_info.interfaces:
            reg_id = conn.register_object(
                OBJECT_PATH,
                iface,
                self._on_method_call,
                self._on_get_property,
                self._on_set_property,
            )
            if reg_id:
                self._reg_ids.append(reg_id)

        self._owner_id = self._Gio.bus_own_name_on_connection(
            conn,
            BUS_NAME,
            self._Gio.BusNameOwnerFlags.NONE,
            None,
            None,
        )
        self._loop = self._GLib.MainLoop()
        self._started = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._logger(f"mpris registered as {BUS_NAME}")
        return True

    def _run_loop(self):
        try:
            self._loop.run()
        except (self._GLib.Error, OSError, RuntimeError) as exc:
            self._logger(f"mpris loop error: {exc}")

    def stop(self):
        if not self._started:
            return
        self._started = False
        if self._GLib is not None and self._loop is not None:
            self._GLib.idle_add(self._teardown_on_loop)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _teardown_on_loop(self):
        try:
            if self._conn is not None:
                for reg_id in self._reg_ids:
                    self._conn.unregister_object(reg_id)
                self._reg_ids.clear()
            if self._owner_id:
                self._Gio.bus_unown_name(self._owner_id)
                self._owner_id = 0
        except (self._GLib.Error, OSError, RuntimeError) as exc:
            self._logger(f"mpris teardown error: {exc}")
        if self._loop is not None:
            self._loop.quit()
        return False

    def metadata_dict(self):
        with self._lock:
            st = dict(self._state)
        meta = {
            "mpris:trackid": track_id_for(st["surah"], st["hasMedia"]),
        }
        if st["hasMedia"]:
            if st["durationMs"] > 0:
                meta["mpris:length"] = st["durationMs"] * 1000
            if st["title"]:
                meta["xesam:title"] = st["title"]
            if st["artist"]:
                meta["xesam:artist"] = [st["artist"]]
        return meta

    def _metadata_variant(self):
        GLib = self._GLib
        raw = self.metadata_dict()
        meta = {"mpris:trackid": GLib.Variant("o", raw["mpris:trackid"])}
        if "mpris:length" in raw:
            meta["mpris:length"] = GLib.Variant("x", raw["mpris:length"])
        if "xesam:title" in raw:
            meta["xesam:title"] = GLib.Variant("s", raw["xesam:title"])
        if "xesam:artist" in raw:
            meta["xesam:artist"] = GLib.Variant("as", raw["xesam:artist"])
        return GLib.Variant("a{sv}", meta)

    def _player_property_variant(self, prop_name):
        GLib = self._GLib
        with self._lock:
            st = dict(self._state)

        if prop_name == "PlaybackStatus":
            return GLib.Variant("s", st["status"])
        if prop_name == "Metadata":
            return self._metadata_variant()
        if prop_name == "Position":
            return GLib.Variant("x", self.current_position_us())
        if prop_name in ("Rate", "MinimumRate", "MaximumRate", "Volume"):
            return GLib.Variant("d", 1.0)
        if prop_name in ("CanGoNext", "CanGoPrevious", "CanPause"):
            return GLib.Variant("b", st["hasMedia"])
        if prop_name == "CanSeek":
            return GLib.Variant("b", st["seekable"])
        if prop_name in ("CanPlay", "CanControl"):
            return GLib.Variant("b", True)
        return None

    def _on_get_property(self, conn, sender, obj_path, iface_name, prop_name):
        GLib = self._GLib
        if iface_name == IFACE_ROOT:
            if prop_name in ("CanQuit", "CanRaise", "HasTrackList"):
                return GLib.Variant("b", False)
            if prop_name == "Identity":
                return GLib.Variant("s", "Quran")
            if prop_name == "DesktopEntry":
                return GLib.Variant("s", "mus.quran")
            if prop_name in ("SupportedUriSchemes", "SupportedMimeTypes"):
                return GLib.Variant("as", [])
            return None
        if iface_name == IFACE_PLAYER:
            return self._player_property_variant(prop_name)
        return None

    def _on_set_property(self, conn, sender, obj_path, iface_name, prop_name, value):
        return False

    def _on_method_call(self, conn, sender, obj_path, iface_name, method_name, parameters, invocation):
        try:
            if iface_name == IFACE_PLAYER:
                unpacked = parameters.unpack() if parameters is not None else ()
                self.handle_action(method_name, unpacked)
            invocation.return_value(None)
        except (ValueError, TypeError, OSError, RuntimeError) as exc:
            self._logger(f"mpris method error: {exc}")
            invocation.return_value(None)

    def _emit_dbus_updates(self, changed, seeked_us):
        if not self._started or self._conn is None:
            return False
        GLib = self._GLib
        try:
            if changed:
                props = {}
                for name in changed:
                    val = self._player_property_variant(name)
                    if val is not None:
                        props[name] = val
                if props:
                    self._conn.emit_signal(
                        None,
                        OBJECT_PATH,
                        IFACE_PROPS,
                        "PropertiesChanged",
                        GLib.Variant("(sa{sv}as)", (IFACE_PLAYER, props, [])),
                    )
            if seeked_us is not None:
                self._conn.emit_signal(
                    None,
                    OBJECT_PATH,
                    IFACE_PLAYER,
                    "Seeked",
                    GLib.Variant("(x)", (seeked_us,)),
                )
        except (self._GLib.Error, OSError, RuntimeError) as exc:
            self._logger(f"mpris signal error: {exc}")
        return False


def watch_stdin(mpris_service, stream=None):
    """Read newline-delimited JSON state updates from stdin until EOF."""
    src = stream if stream is not None else sys.stdin

    def _reader():
        try:
            for line in src:
                parsed = parse_state_line(line)
                if parsed is not None:
                    mpris_service.update_state(parsed)
        except OSError:
            pass

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    return t
