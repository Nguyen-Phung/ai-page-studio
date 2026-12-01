"""The whole chain in one test: draft a week, render it, approve it, send it, and settle it with Facebook.

Every bug this project has shipped lived at a join between two steps, not inside one: a rejected draft that
the cache turned into a whole empty week, a scene boundary read from the wrong pause, a schedule moved on
Facebook that the tool called an error. Each step here asserts what the previous one handed over, so a join
that stops carrying its meaning fails here rather than in a video someone is watching.

Only the three places that touch the network are stood in for - the Gemini text call, the Gemini voice, and
the Graph API. Everything else is the real thing: SQLite, the validators, Pillow, ffmpeg, the aligner.
"""
import array
import json
import math
import wave
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from aic_page import align, narration
from aic_page.backup import backup, restore
from aic_page.generation import WorkflowError
from aic_page.media import build_many
from aic_page.publishing import Meta, approve_and_schedule, export_posts, reconcile_many, unsettled
from aic_page.storage import Store, now
from aic_page.workflow import edit, generate_week, payload, series_category, visuals

ZONE = "Asia/Tokyo"
VIDEO_AT, IMAGE_AT = "20:00", "12:00"
DOCUMENT = ("Provide clear instructions and context. Keep the request short and specific. "
            "Check the answer against the source before you rely on it. ") * 12

SLIDES = ["Bạn hỏi trợ lý nhưng kết quả trả về chưa đúng ý mình.",
          "Mô hình chỉ đoán theo những gì bạn đưa vào, nên thiếu bối cảnh là đoán sai.",
          "Đầu tiên, mô tả rõ nhiệm vụ bạn cần làm.",
          "Tiếp theo, cung cấp thông tin đầu vào đầy đủ.",
          "Sau đó, nêu kết quả bạn muốn nhận được.",
          "Điều cần nhớ là kiểm tra lại với nguồn chính thức."]
VISUALS = [{"kind": "panel", "icon": "question", "labels": []},
           {"kind": "note", "icon": "bulb", "labels": ["thiếu bối cảnh"]},
           {"kind": "steps", "icon": "target", "labels": ["mô tả nhiệm vụ", "thông tin đầu vào", "nêu kết quả"]},
           {"kind": "list", "icon": "document", "labels": ["nhiệm vụ", "đầu vào"]},
           {"kind": "note", "icon": "check", "labels": ["nêu kết quả"]},
           {"kind": "note", "icon": "search", "labels": ["nguồn chính thức"]}]


def content_for(topic: str) -> dict:
    body = ("Bạn hỏi trợ lý nhưng kết quả trả về chưa đúng ý mình. "
            "Mô hình chỉ đoán theo những gì bạn đưa vào, nên thiếu bối cảnh là đoán sai. "
            "Đầu tiên, mô tả rõ nhiệm vụ bạn cần làm. Tiếp theo, cung cấp thông tin đầu vào đầy đủ. "
            "Sau đó, nêu kết quả bạn muốn nhận được. "
            "Điều cần nhớ là kiểm tra lại với nguồn chính thức trước khi dùng. ") * 5
    return {"title": f"Cách {topic}", "body": body, "topic": topic, "slides": SLIDES, "visuals": VISUALS,
            "evidence": [{"claim": "Nêu yêu cầu rõ ràng", "quote": "Provide clear instructions and context."}],
            "conflicts": []}


class FakeGemini:
    """Stands in for the model: distinct topics, and a count of how often it was asked."""

    def __init__(self):
        self.calls = 0
        self.topics = iter(["setting clear goals", "reviewing generated code", "writing a system prompt",
                            "comparing two outputs", "handling a rate limit", "citing the original source",
                            "keeping a changelog", "onboarding a new teammate", "measuring token usage",
                            "naming conventions", "splitting a long document", "choosing an output format",
                            "verifying a quoted number", "drafting release notes", "tidying a prompt library",
                            "labelling an experiment"])

    def generate(self, document, angle, nonce=""):
        self.calls += 1
        return content_for(next(self.topics))


def synthetic_speech(texts: list[str]) -> array.array:
    """A recording shaped like the script: one burst per word, a real pause between scenes.

    The aligner runs for real against this, so a regression in how scenes are cut shows up as captions that
    do not sit on their own speech - the same way it would with the real voice.
    """
    rate = align.SAMPLE_RATE
    pcm = array.array("h", bytes(2 * int(.2 * rate)))
    for index, text in enumerate(texts):
        for _ in text.split():
            pcm += array.array("h", (int(6000 * math.sin(2 * math.pi * 300 * i / rate))
                                     for i in range(int(.26 * rate))))
            pcm += array.array("h", bytes(2 * int(.07 * rate)))
        pcm += array.array("h", bytes(2 * int((.7 if index < len(texts) - 1 else .2) * rate)))
    return pcm


class FakeGraph:
    """A Graph API that records what it was sent and answers the way Facebook does."""

    def __init__(self, page="123"):
        self.page, self.uploads, self.finishes, self.reels = page, [], [], {}
        self.moved = {}          # video id -> the time the post was 'moved to' in Business Suite

    def __call__(self, method, url, **kwargs):
        path = url.split("/v26.0/", 1)[1]
        data = kwargs.get("data") or {}
        if method == "GET" and path in ("me", self.page):
            return Response(200, {"id": self.page, "name": "Test Page"})
        if method == "POST" and path.endswith("/video_reels"):
            if data.get("upload_phase") == "start":
                video_id = f"70{len(self.reels)}"
                self.reels[video_id] = "started"
                return Response(200, {"video_id": video_id, "upload_url": f"https://rupload.facebook.com/{video_id}"})
            self.finishes.append(data["video_id"])
            self.reels[data["video_id"]] = int(data["scheduled_publish_time"])
            return Response(200, {"success": True})
        if method == "POST" and path.endswith("/photos"):
            self.uploads.append(("photo", kwargs["files"]["source"].read()))
            return Response(200, {"id": "900"})
        if method == "POST" and path.endswith("/feed"):
            self.reels[f"{self.page}_901"] = int(data["scheduled_publish_time"])
            return Response(200, {"id": f"{self.page}_901"})
        if method == "GET":                                       # reconcile
            when = self.moved.get(path, self.reels.get(path))
            video = "_" not in path
            body = {"id": path, "scheduled_publish_time": when}
            body["published" if video else "is_published"] = False
            if video:
                body["status"] = {"video_status": "ready"}
            return Response(200, body)
        raise AssertionError(f"unexpected call {method} {path}")

    def upload(self, url, **kwargs):
        """The Reels byte upload, which goes straight to rupload.facebook.com rather than the Graph host."""
        assert url.startswith("https://rupload.facebook.com/"), url
        assert kwargs["headers"]["Authorization"].startswith("OAuth ")
        self.uploads.append(("reel", kwargs["data"].read()))
        return Response(200, {"success": True})


class Response:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(self.status_code)


@pytest.fixture
def page(tmp_path, monkeypatch):
    """A store with one verified source per category, the network stood in for, and nothing else faked."""
    store = Store(tmp_path / "data")
    store.set("timezone", ZONE)
    store.set("publish_time", VIDEO_AT)
    store.set("publish_time_image", IMAGE_AT)
    store.set("free_project_confirmed", True)
    store.set("voice", "gemini:Charon")   # the stubbed path; the Microsoft voice would reach the network
    store.set("page_id", "123")
    store.set("graph_version", "v26.0")
    store.set("meta_schedule_enabled", True)
    for index, category in enumerate(("coding", "prompt", "work", "image", "video", "news")):
        for copy in range(4):
            url = f"https://ai.google.dev/{category}/{copy}"
            sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                                (f"{category} {copy}", url, category))
            store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                          (sid, url, f"Doc {category} {copy}", DOCUMENT, f"d{index}{copy}", now()))
    graph = FakeGraph()
    monkeypatch.setattr("aic_page.publishing.get_secret", lambda _: "test-secret")
    # Nothing here may reach the network: edge-tts is the one remaining path that would.
    monkeypatch.setattr(narration, "edge_clips",
                        lambda *a, **k: pytest.fail("fell back to the Microsoft voice, which needs the network"))
    monkeypatch.setattr("aic_page.publishing.requests.request", graph)
    monkeypatch.setattr("aic_page.publishing.requests.post", graph.upload)
    monkeypatch.setattr(narration.gemini_tts, "synthesize_script",
                        lambda texts, voice, cache, on_usage=None: synthetic_speech(texts))
    return store, graph


def monday_after(days: int = 7) -> date:
    today = date.today()
    return today + timedelta(days=(7 - today.weekday()) % 7 or days)


def test_a_week_goes_from_sources_to_scheduled_posts(page):
    store, graph = page
    start = monday_after()
    zone = ZoneInfo(ZONE)
    model = FakeGemini()

    # 1 - drafting: one video and one card a day, each format on its own theme
    videos = generate_week(store, start, model, kind="video")
    images = generate_week(store, start, model, kind="image")
    assert (videos["created"], images["created"]) == (7, 7), (videos["issues"], images["issues"])
    assert videos["series"] != images["series"]
    assert model.calls == 14, "a draft was asked for more than once"

    posts = store.rows("SELECT * FROM posts ORDER BY scheduled")
    assert len(posts) == 14
    by_day = {}
    for post in posts:
        local = datetime.fromisoformat(post["scheduled"]).astimezone(zone)
        by_day.setdefault(local.date(), []).append((post["kind"], local.strftime("%H:%M")))
    assert len(by_day) == 7
    for day, entries in by_day.items():
        assert sorted(entries) == [("image", IMAGE_AT), ("video", VIDEO_AT)], (day, entries)
    assert len({p["title"] for p in posts}) == 14, "two posts carry the same title"
    used = {}
    for post in posts:
        used.setdefault(store.document(post["document_id"])["url"], 0)
        used[store.document(post["document_id"])["url"]] += 1
    assert max(used.values()) <= 2, f"one source was mined for the whole week: {used}"
    assert all(visuals(p) and len(visuals(p)) == len(SLIDES) for p in posts), "drawing specs were not stored"

    # 2 - media: render one of each kind for real, and check the captions sit on the speech
    first_video = next(p["id"] for p in posts if p["kind"] == "video")
    first_image = next(p["id"] for p in posts if p["kind"] == "image")
    built = build_many(store, [first_video, first_image])
    assert (built["built"], built["failed"], built["issues"]) == (2, 0, [])

    video_path = store.asset_path(store.post(first_video)["asset"])
    timeline = json.loads((video_path.parent / "timeline.json").read_text(encoding="utf-8"))
    assert timeline["voice"] == "gemini:Charon", "the narration did not come from the stubbed voice"
    assert len(timeline["slides"]) == len(SLIDES) + 2          # hook and call to action wrap the slides
    with wave.open(str(video_path.parent / "narration.wav"), "rb") as audio:
        pcm = array.array("h")
        pcm.frombytes(audio.readframes(audio.getnframes()))
    levels = align.envelope(pcm)
    for slide in timeline["slides"]:
        window = levels[int(slide["start"] * 100):int((slide["start"] + slide["duration"]) * 100)]
        lead = align.speech_span(window)[0] / 100
        assert lead < .3, f"a scene starts {lead:.2f}s before its speech: {slide['text'][:40]}"
        words = slide.get("words") or []
        assert words, "a scene carries no word timings"
        gap = slide["speech_duration"] - words[-1][1]
        assert -.1 < gap < .35, f"captions and voice end {gap:.2f}s apart: {slide['text'][:40]}"
    pace = [len(s["text"].split()) / s["speech_duration"] for s in timeline["slides"]]
    assert max(pace) / min(pace) < 2.0, f"scenes are paced very differently: {pace}"

    import imageio_ffmpeg
    frames = imageio_ffmpeg.read_frames(str(video_path))
    metadata = next(frames)
    frames.close()
    assert metadata["size"] == (1080, 1920)
    with Image.open(store.asset_path(store.post(first_image)["asset"])) as card:
        assert card.size == (1080, 1350)

    # 3 and 4 - approval is a human act, and each approved post reaches Facebook exactly once
    ready = [first_video, first_image]
    with pytest.raises(WorkflowError, match="review_required"):
        approve_and_schedule(store, ready, False)
    assert all(store.post(pid)["status"] == "pending" for pid in ready)

    sent = approve_and_schedule(store, ready, True)
    assert (sent["approved"], sent["sent"], sent["failed"]) == (2, 2, 0), sent["issues"]
    assert len(graph.finishes) == 1 and len(set(graph.finishes)) == 1, "the reel was finished more than once"
    assert [kind for kind, _ in graph.uploads] == ["reel", "photo"]
    assert all(payload_bytes for _, payload_bytes in graph.uploads), "an empty file was uploaded"
    for pid in ready:
        assert store.post(pid)["remote_id"], "a sent post kept no remote id"
    assert store.post(first_video)["status"] in {"scheduled", "uncertain"}

    # 5 - the schedule is moved in Business Suite, and the tool takes Facebook's word for it
    video_remote = store.post(first_video)["remote_id"]
    moved = (datetime.now(timezone.utc) + timedelta(days=3, hours=5)).replace(microsecond=0)
    graph.moved[video_remote] = int(moved.timestamp())
    settled = reconcile_many(store, unsettled(store))
    assert settled["failed"] == 0, settled["issues"]
    assert datetime.fromisoformat(store.post(first_video)["scheduled"]) == moved
    trail = store.rows("SELECT details FROM events WHERE post_id=? AND action='schedule_adopted'", (first_video,))
    assert len(trail) == 1 and str(moved.isoformat()) in trail[0]["details"]

    # 6 - the export bundle carries the work and none of the credentials
    store.execute("UPDATE posts SET status='approved',approved_revision=revision,remote_id=NULL WHERE id=?",
                  (first_image,))
    bundle = export_posts(store, [first_image])
    with ZipFile(BytesIO(bundle)) as archive:
        names = archive.namelist()
        assert any(n.endswith("card.png") for n in names) and "schedule.json" in names
        assert store.post(first_image)["body"] in archive.read(
            f"{first_image}-r{store.post(first_image)['revision']}/caption.txt").decode("utf-8")
        blob = b"".join(archive.read(n) for n in names if n.endswith((".txt", ".json"))).decode("utf-8")
        assert "test-secret" not in blob and "token" not in blob.lower()

    # 7 - editing after approval puts the post back in the queue and invalidates the media
    post = store.post(first_image)
    changed = payload(post)
    changed["body"] += " Một câu kiểm tra thêm."
    edit(store, first_image, changed, post["scheduled"])
    post = store.post(first_image)
    assert post["status"] == "pending" and post["asset"] is None and post["approved_revision"] is None
    with pytest.raises(WorkflowError, match="approval_required"):
        export_posts(store, [first_image])

    # and the whole thing survives a backup round trip, paused and unschedulable on the other side
    restored = restore(backup(store), store.root.parent / "restored")
    assert restored.setting("paused") is True
    assert len(restored.rows("SELECT id FROM posts")) == 14


def test_a_failed_render_does_not_stop_the_batch_or_the_send(page):
    """One bad post among fourteen must cost only itself."""
    store, graph = page
    start = monday_after()
    generate_week(store, start, FakeGemini(), kind="image")
    ids = [p["id"] for p in store.rows("SELECT id FROM posts ORDER BY scheduled")][:3]
    store.execute("UPDATE posts SET slides=? WHERE id=?", (json.dumps(["x"]), ids[1]))   # fails validation

    built = build_many(store, ids)
    assert (built["built"], built["failed"]) == (2, 1)
    assert store.post(ids[1])["error"] == "content_length" or "slides_invalid" in built["issues"]

    sent = approve_and_schedule(store, ids, True)
    assert sent["approved"] == 2 and sent["sent"] == 2 and sent["failed"] == 1
    assert store.post(ids[1])["remote_id"] is None
    assert all(store.post(pid)["remote_id"] for pid in (ids[0], ids[2]))


def test_nothing_is_sent_while_the_tool_is_paused(page):
    store, _ = page
    generate_week(store, monday_after(), FakeGemini(), kind="image")
    ids = [p["id"] for p in store.rows("SELECT id FROM posts ORDER BY scheduled")][:1]
    assert build_many(store, ids)["built"] == 1
    store.set("paused", True)
    result = approve_and_schedule(store, ids, True)
    assert result["approved"] == 1 and result["sent"] == 0
    assert "paused_error" in result["issues"]
    assert store.post(ids[0])["remote_id"] is None


def test_a_rejected_post_is_skipped_rather_than_breaking_the_batch(page):
    from aic_page.workflow import reject
    store, _ = page
    generate_week(store, monday_after(), FakeGemini(), kind="image")
    ids = [p["id"] for p in store.rows("SELECT id FROM posts ORDER BY scheduled")][:2]
    assert build_many(store, ids)["built"] == 2
    reject(store, ids[0], True, "chưa đủ ví dụ")
    built = build_many(store, ids)
    assert built["failed"] == 1 and "media_locked" in built["issues"]
    assert built["built"] == 1
    sent = approve_and_schedule(store, ids, True)
    assert sent["sent"] == 1 and store.post(ids[0])["status"] == "rejected"


def test_two_kinds_cannot_be_given_the_same_minute(page):
    """posts.scheduled is unique, so a clash has to be reported rather than silently dropping a post."""
    store, _ = page
    store.set("publish_time_image", VIDEO_AT)          # both formats aimed at the same time of day
    start = monday_after()
    model = FakeGemini()
    assert generate_week(store, start, model, kind="video")["created"] == 7
    images = generate_week(store, start, model, kind="image")
    assert images["created"] == 0
    assert images["skipped"] == 7, images
    assert len(store.rows("SELECT id FROM posts")) == 7
