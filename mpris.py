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
import os
import stat
import struct
import sys
import threading
import time
from pathlib import Path

from session import create_exclusive_tmp
from urlsafety import is_safe_identifier

BUS_NAME = "org.mpris.MediaPlayer2.quran"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
IFACE_ROOT = "org.mpris.MediaPlayer2"
IFACE_PLAYER = "org.mpris.MediaPlayer2.Player"
IFACE_PROPS = "org.freedesktop.DBus.Properties"
NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"

MAX_TEXT_LEN = 256
MAX_LINE_BYTES = 8192
MAX_TIME_MS = 86400000
MAX_ID3_TAG_BYTES = 2 * 1024 * 1024
MAX_ART_BYTES = 2 * 1024 * 1024
ART_EXTS = ("png", "jpg", "webp")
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


def _detect_image_ext(data):
    if len(data) < 12:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _unsync_decode(data):
    return data.replace(b"\xff\x00", b"\xff")


def _synchsafe_int(b):
    return ((b[0] & 0x7F) << 21) | ((b[1] & 0x7F) << 14) | ((b[2] & 0x7F) << 7) | (b[3] & 0x7F)


def _skip_id3_text(body, start, encoding):
    if encoding in (1, 2):  # UTF-16
        i = start
        end = len(body)
        while i + 1 < end:
            if body[i] == 0 and body[i + 1] == 0:
                return i + 2
            i += 2
        return -1
    idx = body.find(b"\x00", start)
    return idx + 1 if idx != -1 else -1


def _parse_apic_body(body, is_v22=False):
    if len(body) < 8:
        return None
    enc = body[0]
    if is_v22:
        # PIC: 1 byte encoding, 3 bytes image format, 1 byte picture type, null-term desc, data
        pic_type = body[4]
        img_start = _skip_id3_text(body, 5, enc)
    else:
        # APIC: 1 byte encoding, null-term MIME, 1 byte picture type, null-term desc, data
        mime_end = body.find(b"\x00", 1)
        if mime_end == -1 or mime_end + 2 >= len(body):
            return None
        pic_type = body[mime_end + 1]
        img_start = _skip_id3_text(body, mime_end + 2, enc)
    if img_start < 0 or img_start >= len(body):
        return None
    img = body[img_start:]
    if len(img) > MAX_ART_BYTES:
        return None
    ext = _detect_image_ext(img)
    if ext is None:
        return None
    return (pic_type, ext, img)


def extract_id3_art(path):
    """Extract embedded ID3v2 cover art (APIC/PIC) from an audio file.

    Returns (ext, image_bytes) or None if no valid embedded image is present.
    """
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            return None
        with open(path, "rb") as f:
            hdr = f.read(10)
            if len(hdr) < 10 or hdr[:3] != b"ID3":
                return None
            ver = hdr[3]
            if ver not in (2, 3, 4):
                return None
            flags = hdr[5]
            tag_size = _synchsafe_int(hdr[6:10])
            if tag_size <= 0 or tag_size > MAX_ID3_TAG_BYTES:
                return None
            data = f.read(tag_size)
    except OSError:
        return None

    if len(data) < 10:
        return None
    if (flags & 0x80) and ver in (2, 3):
        data = _unsync_decode(data)

    pos = 0
    if (flags & 0x40) and ver in (3, 4) and len(data) >= 4:
        ext_size = _synchsafe_int(data[:4]) if ver == 4 else struct.unpack(">I", data[:4])[0] + 4
        if ext_size <= 0 or ext_size >= len(data):
            return None
        pos = ext_size

    fallback_match = None
    frame_hdr_len = 6 if ver == 2 else 10

    while pos + frame_hdr_len <= len(data):
        if data[pos] == 0:
            break
        if ver == 2:
            fid = data[pos:pos + 3]
            fsize = (data[pos + 3] << 16) | (data[pos + 4] << 8) | data[pos + 5]
            fflags = 0
        else:
            fid = data[pos:pos + 4]
            fsize = _synchsafe_int(data[pos + 4:pos + 8]) if ver == 4 else struct.unpack(">I", data[pos + 4:pos + 8])[0]
            fflags = struct.unpack(">H", data[pos + 8:pos + 10])[0]
        pos += frame_hdr_len
        if fsize <= 0 or pos + fsize > len(data):
            break
        body = data[pos:pos + fsize]
        pos += fsize

        if (ver == 2 and fid == b"PIC") or (ver in (3, 4) and fid == b"APIC"):
            if ver == 4:
                if fflags & 0x0002 or (flags & 0x80):
                    body = _unsync_decode(body)
                if fflags & 0x0001:
                    body = body[4:]
            parsed = _parse_apic_body(body, is_v22=(ver == 2))
            if parsed is not None:
                pic_type, ext, img = parsed
                if pic_type == 3:  # Front cover
                    return (ext, img)
                if fallback_match is None:
                    fallback_match = (ext, img)

    return fallback_match


def _is_safe_regular_file(path, check_owner=False):
    if not path:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return False
    return not (check_owner and st.st_uid != os.geteuid())


def _ensure_art_dir(cache_dir):
    if not cache_dir:
        return ""
    art_dir = os.path.join(os.path.abspath(cache_dir), "_art")
    try:
        os.makedirs(art_dir, mode=0o700, exist_ok=True)
        st = os.lstat(art_dir)
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode) and st.st_uid == os.geteuid():
            return art_dir
    except OSError:
        pass
    return ""


def _write_art_atomic(dest_path, img_bytes):
    tmp_name = create_exclusive_tmp(dest_path + ".tmp")
    if not tmp_name:
        return False
    try:
        with open(tmp_name, "wb") as f:
            f.write(img_bytes)
        os.rename(tmp_name, dest_path)
        return True
    except OSError:
        return False
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def resolve_art_url(reciter, surah, state_dir="", cache_dir="", fallback_art=""):
    """Resolve file:// URI for the surah's embedded art, or fallback cover art.

    Returns (uri, is_fallback).
    """
    fallback_uri = ""
    if fallback_art and _is_safe_regular_file(fallback_art):
        fallback_uri = Path(os.path.abspath(fallback_art)).as_uri()

    if not is_safe_identifier(reciter):
        return (fallback_uri, True)

    n = clamp_int(surah, 1, 114)
    art_dir = _ensure_art_dir(cache_dir)

    if art_dir:
        for ext in ART_EXTS:
            cached = os.path.join(art_dir, f"{reciter}_{n}.{ext}")
            if _is_safe_regular_file(cached, check_owner=True):
                return (Path(cached).as_uri(), False)

    candidates = []
    if state_dir:
        candidates.append(os.path.join(os.path.abspath(state_dir), reciter, f"{n}.mp3"))
    if cache_dir:
        candidates.append(os.path.join(os.path.abspath(cache_dir), reciter, f"{n}.mp3"))
        candidates.append(os.path.join(os.path.abspath(cache_dir), reciter, f"{n}.dat"))

    for src in candidates:
        if not _is_safe_regular_file(src):
            continue
        extracted = extract_id3_art(src)
        if extracted is not None and art_dir:
            ext, img_bytes = extracted
            dest = os.path.join(art_dir, f"{reciter}_{n}.{ext}")
            if _write_art_atomic(dest, img_bytes):
                return (Path(dest).as_uri(), False)

    return (fallback_uri, True)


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
    raw_reciter = data.get("reciter", "")
    reciter = raw_reciter if is_safe_identifier(raw_reciter) else ""
    title = sanitize_text(data.get("title", ""))
    artist = sanitize_text(data.get("artist", ""))
    duration_ms = clamp_int(data.get("durationMs", 0), 0, MAX_TIME_MS)
    position_ms = clamp_int(data.get("positionMs", 0), 0, MAX_TIME_MS)
    seekable = bool(data.get("seekable", False))

    return {
        "status": status,
        "hasMedia": has_media,
        "surah": surah,
        "reciter": reciter,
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
        "reciter": "",
        "title": "",
        "artist": "",
        "durationMs": 0,
        "positionMs": 0,
        "seekable": False,
    }


class MprisService:
    """Thread-safe MPRIS 2.2 service backed by Gio.DBus."""

    def __init__(
        self,
        emit_command=None,
        logger=None,
        state_dir="",
        cache_dir="",
        fallback_art="",
    ):
        self._emit = emit_command or self._default_emit
        self._logger = logger or (lambda msg: print(f"quranproxyd: {msg}", file=sys.stderr))
        self._state_dir = state_dir
        self._cache_dir = cache_dir
        self._fallback_art = fallback_art
        self._lock = threading.Lock()
        self._emit_lock = threading.Lock()
        self._state = _default_state()
        self._art_url = ""
        self._art_is_fallback = True
        self._art_key = ("", 0)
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

        has_media = bool(new_state.get("hasMedia", False))
        reciter = new_state.get("reciter", "")
        surah = clamp_int(new_state.get("surah", 1), 1, 114)
        art_key = (reciter, surah)

        with self._lock:
            need_art = has_media and (art_key != self._art_key or self._art_is_fallback)
            resolved_art = self._art_url if has_media else ""
            resolved_fallback = self._art_is_fallback if has_media else True

        if need_art:
            resolved_art, resolved_fallback = resolve_art_url(
                reciter,
                surah,
                state_dir=self._state_dir,
                cache_dir=self._cache_dir,
                fallback_art=self._fallback_art,
            )

        with self._lock:
            prev = self._state
            prev_art = self._art_url
            prev_pos_ms = prev["positionMs"]
            if prev["status"] == "Playing":
                prev_pos_ms += int(max(0.0, (now - self._pos_updated_at) * 1000.0))

            self._state = dict(new_state)
            self._state.setdefault("reciter", "")
            self._art_url = resolved_art
            self._art_is_fallback = resolved_fallback
            self._art_key = art_key if has_media else ("", 0)
            self._pos_updated_at = now

            if prev["status"] != new_state["status"]:
                changed["PlaybackStatus"] = True
            if (
                prev["hasMedia"] != new_state["hasMedia"]
                or prev["surah"] != new_state["surah"]
                or prev["title"] != new_state["title"]
                or prev["artist"] != new_state["artist"]
                or prev["durationMs"] != new_state["durationMs"]
                or prev_art != resolved_art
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
            art_url = self._art_url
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
            if art_url:
                meta["mpris:artUrl"] = art_url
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
        if "mpris:artUrl" in raw:
            meta["mpris:artUrl"] = GLib.Variant("s", raw["mpris:artUrl"])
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
