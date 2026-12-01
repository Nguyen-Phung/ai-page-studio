import json
import math
import struct
import wave
from pathlib import Path

import pytest
from PIL import Image
from streamlit.testing.v1 import AppTest

from aic_page.generation import WorkflowError
from aic_page.media import build_media
from aic_page.narration import DEFAULT_VOICE, FPS, SAMPLE_RATE, ffmpeg, prepare_narration, synthesize
from aic_page.storage import Store
from aic_page.workflow import approve
from test_workflow import add_post


def tone(path: Path, seconds: float) -> Path:
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(SAMPLE_RATE)
        audio.writeframes(b"".join(struct.pack("<h", int(5000 * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE)))
                                   for i in range(round(seconds * SAMPLE_RATE))))
    return path


def test_variable_audio_durations_pad_to_whole_frames(tmp_path, monkeypatch):
    clips = {"short": tone(tmp_path / "short.wav", .6), "long": tone(tmp_path / "long.wav", 3.13)}
    monkeypatch.setattr("aic_page.narration.synthesize", lambda text, voice, cache: clips[text])
    timing = prepare_narration(["short", "long"], DEFAULT_VOICE, tmp_path, tmp_path / "cache")
    assert timing["slides"][0]["duration"] == 2
    second = timing["slides"][1]
    assert second["start"] == 2
    assert second["duration"] >= 3.13 + .35
    assert second["duration"] - (3.13 + .35) < 1 / FPS
    with wave.open(str(tmp_path / "narration.wav"), "rb") as audio:
        assert audio.getnframes() / audio.getframerate() == timing["duration"]
    # every scene boundary lands on a whole frame, so captions cannot drift against the audio
    assert all(round(slide["start"] * FPS) == slide["start"] * FPS for slide in timing["slides"])


def test_switch_format_resets_approval_only_after_success(tmp_path, monkeypatch):
    store = Store(tmp_path / "data")
    pid = add_post(store)
    original = build_media(store, pid, kind="image")
    approve(store, pid, True)
    def fail(*args):
        raise WorkflowError("tts_failed")
    monkeypatch.setattr("aic_page.media.prepare_narration", fail)
    before = store.post(pid)
    with pytest.raises(WorkflowError, match="tts_failed"):
        build_media(store, pid, kind="video")
    assert store.post(pid) == before
    assert original.is_file()

    def fake_timing(slides, voice, directory, cache, speed=1.25, store=None):
        return {"slides": [], "duration": 10}
    def fake_encode(directory, timing, scenes, font, title, seed=None):
        output = directory / "video.mp4"
        output.write_bytes(b"test-only")
        return output
    monkeypatch.setattr("aic_page.media.prepare_narration", fake_timing)
    monkeypatch.setattr("aic_page.media.render_reel", fake_encode)
    video = build_media(store, pid, kind="video")
    post = store.post(pid)
    assert post["kind"] == "video" and post["status"] == "pending"
    assert post["approved_revision"] is None and post["revision"] == 2
    assert post["asset_revision"] == 2 and video.is_file() and original.is_file()
    image = build_media(store, pid, kind="image")
    assert store.post(pid)["kind"] == "image"
    assert store.post(pid)["revision"] == 3 and image.is_file() and video.is_file()


def test_tts_cache_and_service_failure(tmp_path, monkeypatch):
    import edge_tts
    calls = []
    class Speech:
        def __init__(self, text, voice, rate, boundary=None):
            calls.append((text, voice, rate))
        async def stream(self):
            yield {"type": "audio", "data": b"cached-test-audio"}
            yield {"type": "WordBoundary", "offset": 0, "duration": 3_000_000, "text": "test"}
    monkeypatch.setattr(edge_tts, "Communicate", Speech)
    first = synthesize("test slide", DEFAULT_VOICE, tmp_path)
    assert synthesize("test slide", DEFAULT_VOICE, tmp_path) == first
    assert len(calls) == 1
    synthesize("different text", DEFAULT_VOICE, tmp_path)
    assert len(calls) == 2
    def failure(*args, **kwargs):
        raise RuntimeError("private service response")
    monkeypatch.setattr(edge_tts, "Communicate", failure)
    with pytest.raises(WorkflowError, match="tts_failed"):
        synthesize("new text", DEFAULT_VOICE, tmp_path)


def test_scheduled_post_cannot_change_media(tmp_path):
    store = Store(tmp_path / "data")
    pid = add_post(store)
    store.execute("UPDATE posts SET status='scheduled',remote_id='123_456' WHERE id=?", (pid,))
    for kind in ("image", "video"):
        with pytest.raises(WorkflowError, match="media_locked"):
            build_media(store, pid, kind=kind)


def test_review_has_separate_format_buttons(tmp_path, monkeypatch):
    store = Store(tmp_path / "data")
    pid = add_post(store)
    monkeypatch.setenv("AUTOMATIONFACE_DATA_DIR", str(store.root))
    calls = []
    def record(store, post_id, kind=None, voice=DEFAULT_VOICE):
        calls.append((post_id, kind, voice))
        return None
    monkeypatch.setattr("aic_page.media.build_media", record)
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("review").run()
    app.button(key=f"render_image{pid}").click().run()
    app.selectbox(key=f"voice{pid}").set_value("vi-VN-NamMinhNeural").run()
    app.button(key=f"render_video{pid}").click().run()
    assert calls == [(pid, "image", DEFAULT_VOICE), (pid, "video", "vi-VN-NamMinhNeural")]
    assert not app.exception
    for language in ("en", "ja"):
        app.sidebar.selectbox[0].set_value(language).run()
        assert not app.exception
        assert app.button(key=f"render_image{pid}")
        assert app.button(key=f"render_video{pid}")


def test_soundtrack_adds_ducked_music_and_effects(tmp_path):
    from aic_page.soundtrack import mix_soundtrack
    voice = tone(tmp_path / "narration.wav", 3)
    mixed = mix_soundtrack(voice, [1.5], tmp_path / "mix.wav")
    with wave.open(str(voice), "rb") as a, wave.open(str(mixed), "rb") as b:
        assert a.getnframes() == b.getnframes()
        original, result = a.readframes(a.getnframes()), b.readframes(b.getnframes())
    assert original != result and max(struct.unpack(f"<{len(result) // 2}h", result), key=abs) < 32767
