import io
import json
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mpris import (
    MAX_TEXT_LEN,
    MAX_TIME_MS,
    NO_TRACK,
    MprisService,
    extract_id3_art,
    parse_state_line,
    resolve_art_url,
    sanitize_text,
    track_id_for,
)


def test_sanitize_text_strips_controls_and_bounds_length():
    assert sanitize_text("  Al-Fatiha\x00\n\x1b[31m  ") == "Al-Fatiha[31m"
    assert len(sanitize_text("a" * (MAX_TEXT_LEN + 50))) == MAX_TEXT_LEN
    assert sanitize_text(123) == ""


def test_parse_state_line_validates_and_clamps():
    raw = json.dumps({
        "status": "Playing",
        "hasMedia": True,
        "surah": 2,
        "reciter": "ar.alafasy",
        "title": "Al-Baqara\n",
        "artist": "Mishary",
        "durationMs": 120000,
        "positionMs": 5000,
        "seekable": True,
    })
    st = parse_state_line(raw)
    assert st == {
        "status": "Playing",
        "hasMedia": True,
        "surah": 2,
        "reciter": "ar.alafasy",
        "title": "Al-Baqara",
        "artist": "Mishary",
        "durationMs": 120000,
        "positionMs": 5000,
        "seekable": True,
    }

    assert parse_state_line("not json") is None
    assert parse_state_line("[]") is None
    assert parse_state_line("{" + " " * 9000 + "}") is None

    bad = parse_state_line(json.dumps({
        "status": "Bogus",
        "surah": 999,
        "reciter": "../../etc/passwd",
        "durationMs": -10,
        "positionMs": MAX_TIME_MS + 999,
    }))
    assert bad["status"] == "Stopped"
    assert bad["surah"] == 114
    assert bad["reciter"] == ""
    assert bad["durationMs"] == 0
    assert bad["positionMs"] == MAX_TIME_MS


def test_handle_action_allowlist_and_guardrails():
    emitted = []
    svc = MprisService(emit_command=emitted.append, logger=lambda _: None)
    svc.update_state({
        "status": "Playing",
        "hasMedia": True,
        "surah": 1,
        "title": "Al-Fatiha",
        "artist": "Reciter",
        "durationMs": 60000,
        "positionMs": 10000,
        "seekable": True,
    })

    for method, expected in [
        ("Play", "play"),
        ("Pause", "pause"),
        ("PlayPause", "play_pause"),
        ("Stop", "stop"),
        ("Next", "next"),
        ("Previous", "previous"),
    ]:
        assert svc.handle_action(method) is True
        assert emitted[-1] == expected

    assert svc.handle_action("Seek", (5_000_000,)) is True
    assert emitted[-1] == "seek 5000"

    assert svc.handle_action("Seek", (-10_000_000,)) is True
    assert emitted[-1] == "seek -10000"

    tid = track_id_for(1, True)
    assert svc.handle_action("SetPosition", (tid, 30_000_000)) is True
    assert emitted[-1] == "set_position 30000"

    # Wrong track id must be ignored
    before = len(emitted)
    assert svc.handle_action("SetPosition", (NO_TRACK, 15_000_000)) is False
    assert len(emitted) == before

    # OpenUri, Quit, Raise must never emit commands
    assert svc.handle_action("OpenUri", ("file:///etc/passwd",)) is False
    assert svc.handle_action("Quit") is False
    assert svc.handle_action("Raise") is False
    assert len(emitted) == before


def test_position_interpolation():
    svc = MprisService(emit_command=lambda _: None, logger=lambda _: None)
    svc.update_state({
        "status": "Playing",
        "hasMedia": True,
        "surah": 1,
        "title": "Al-Fatiha",
        "artist": "Reciter",
        "durationMs": 15000,
        "positionMs": 10000,
        "seekable": True,
    })
    t0 = svc._pos_updated_at
    assert svc.current_position_us(now=t0 + 2.0) == 12_000_000
    assert svc.current_position_us(now=t0 + 10.0) == 15_000_000

    svc.update_state({
        "status": "Paused",
        "hasMedia": True,
        "surah": 1,
        "title": "Al-Fatiha",
        "artist": "Reciter",
        "durationMs": 15000,
        "positionMs": 12000,
        "seekable": True,
    })
    t1 = svc._pos_updated_at
    assert svc.current_position_us(now=t1 + 5.0) == 12_000_000


def test_metadata_never_exposes_url():
    svc = MprisService(emit_command=lambda _: None, logger=lambda _: None)
    svc.update_state({
        "status": "Playing",
        "hasMedia": True,
        "surah": 1,
        "title": "Al-Fatiha",
        "artist": "Reciter",
        "durationMs": 60000,
        "positionMs": 0,
        "seekable": True,
    })
    meta = svc.metadata_dict()
    assert "xesam:url" not in meta
    assert meta["xesam:title"] == "Al-Fatiha"
    assert meta["xesam:artist"] == ["Reciter"]
    assert meta["mpris:length"] == 60_000_000


def test_watch_stdin_applies_valid_lines():
    from mpris import watch_stdin
    svc = MprisService(emit_command=lambda _: None, logger=lambda _: None)
    buf = io.StringIO(
        "garbage\n"
        + json.dumps({
            "status": "Paused",
            "hasMedia": True,
            "surah": 3,
            "title": "Al-Imran",
            "artist": "Husary",
            "durationMs": 90000,
            "positionMs": 4000,
            "seekable": True,
        })
        + "\n"
    )
    t = watch_stdin(svc, stream=buf)
    t.join(timeout=2.0)
    assert svc._state["surah"] == 3
    assert svc._state["title"] == "Al-Imran"


def _encode_synchsafe(n):
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def _make_id3_mp3(version, frames):
    body = b""
    for fid, payload in frames:
        size_bytes = _encode_synchsafe(len(payload)) if version == 4 else struct.pack(">I", len(payload))
        body += fid + size_bytes + b"\x00\x00" + payload
    header = b"ID3" + bytes([version, 0, 0]) + _encode_synchsafe(len(body))
    return header + body + b"\xff\xfb\x90\x00" + b"\x00" * 64


def _apic_payload(mime, pic_type, img_bytes, desc=b""):
    return b"\x00" + mime.encode("latin-1") + b"\x00" + bytes([pic_type]) + desc + b"\x00" + img_bytes


FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
FAKE_JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


def test_extract_id3_art_v23_and_v24_prefers_front_cover(tmp_path):
    mp3_v24 = tmp_path / "v24.mp3"
    mp3_v24.write_bytes(
        _make_id3_mp3(
            4,
            [
                (b"APIC", _apic_payload("image/jpeg", 4, FAKE_JPG)),  # back cover
                (b"APIC", _apic_payload("image/png", 3, FAKE_PNG)),   # front cover
            ],
        )
    )
    assert extract_id3_art(str(mp3_v24)) == ("png", FAKE_PNG)

    mp3_v23 = tmp_path / "v23.mp3"
    mp3_v23.write_bytes(_make_id3_mp3(3, [(b"APIC", _apic_payload("image/jpeg", 3, FAKE_JPG))]))
    assert extract_id3_art(str(mp3_v23)) == ("jpg", FAKE_JPG)

    bad_magic = tmp_path / "bad.mp3"
    bad_magic.write_bytes(_make_id3_mp3(3, [(b"APIC", _apic_payload("image/png", 3, b"not-an-image-at-all"))]))
    assert extract_id3_art(str(bad_magic)) is None

    no_id3 = tmp_path / "plain.mp3"
    no_id3.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 128)
    assert extract_id3_art(str(no_id3)) is None


def test_resolve_art_url_extracts_caches_and_falls_back(tmp_path):
    state_dir = tmp_path / "state"
    cache_dir = tmp_path / "cache"
    fallback = tmp_path / "cover.svg"
    fallback.write_text("<svg/>", encoding="utf-8")

    # Downloaded surah with embedded PNG art
    rec_dir = state_dir / "ar.alafasy"
    rec_dir.mkdir(parents=True)
    (rec_dir / "1.mp3").write_bytes(_make_id3_mp3(4, [(b"APIC", _apic_payload("image/png", 3, FAKE_PNG))]))

    uri, is_fb = resolve_art_url("ar.alafasy", 1, str(state_dir), str(cache_dir), str(fallback))
    assert is_fb is False
    assert uri.startswith("file://")
    assert uri.endswith("/_art/ar.alafasy_1.png")
    cached_file = cache_dir / "_art" / "ar.alafasy_1.png"
    assert cached_file.read_bytes() == FAKE_PNG

    # Surah without embedded art falls back to cover.svg
    (rec_dir / "2.mp3").write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 64)
    uri2, is_fb2 = resolve_art_url("ar.alafasy", 2, str(state_dir), str(cache_dir), str(fallback))
    assert is_fb2 is True
    assert uri2.endswith("/cover.svg")

    # Unsafe reciter identifier is rejected and falls back cleanly
    uri_bad, is_fb_bad = resolve_art_url("../evil", 1, str(state_dir), str(cache_dir), str(fallback))
    assert is_fb_bad is True
    assert uri_bad.endswith("/cover.svg")


def test_mpris_service_upgrades_from_fallback_when_stream_caches_art(tmp_path):
    cache_dir = tmp_path / "cache"
    fallback = tmp_path / "cover.svg"
    fallback.write_text("<svg/>", encoding="utf-8")

    svc = MprisService(
        emit_command=lambda _: None,
        logger=lambda _: None,
        state_dir=str(tmp_path / "state"),
        cache_dir=str(cache_dir),
        fallback_art=str(fallback),
    )

    base_state = {
        "status": "Playing",
        "hasMedia": True,
        "surah": 1,
        "reciter": "mp3quran_191",
        "title": "1. Al-Fatiha",
        "artist": "Reciter",
        "durationMs": 45000,
        "positionMs": 0,
        "seekable": True,
    }

    # Before stream chunk lands -> fallback cover.svg
    svc.update_state(base_state)
    assert svc.metadata_dict()["mpris:artUrl"].endswith("/cover.svg")

    # First range chunk lands in cache_dir/<reciter>/<surah>.dat
    dat_dir = cache_dir / "mp3quran_191"
    dat_dir.mkdir(parents=True)
    (dat_dir / "1.dat").write_bytes(_make_id3_mp3(3, [(b"APIC", _apic_payload("image/jpeg", 3, FAKE_JPG))]))

    # Next state sync (e.g. file-loaded / duration) upgrades to extracted art
    svc.update_state(base_state)
    assert svc.metadata_dict()["mpris:artUrl"].endswith("/_art/mp3quran_191_1.jpg")
