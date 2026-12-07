import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mpris import (
    MAX_TEXT_LEN,
    MAX_TIME_MS,
    NO_TRACK,
    MprisService,
    parse_state_line,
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
        "durationMs": -10,
        "positionMs": MAX_TIME_MS + 999,
    }))
    assert bad["status"] == "Stopped"
    assert bad["surah"] == 114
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
