import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
import requests
from PIL import Image

from aic_page.backup import backup, restore
from aic_page.generation import BODY_MAX, Gemini, WorkflowError, validate
from aic_page.media import build_media
from aic_page.publishing import Meta, confirm_manual, export_posts, release_uncertain
from aic_page.sources import valid_url
from aic_page.storage import Store, now
from aic_page.workflow import (SERIES_CATEGORIES, approve, caption, edit, generate_week, payload, reject,
                               series_category)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "data")


def make_content(topic="testing"):
    sentence = "Hãy mô tả rõ nhiệm vụ và thông tin đầu vào để người đọc hiểu cách thực hành. "
    # The title tracks the topic: two drafts that differ only by an invented topic id now count as repeats.
    return {"title": f"Cách {topic}", "body": sentence * 13,
            "topic": topic, "slides": ["Mô tả nhiệm vụ rõ ràng.", "Cung cấp thông tin đầu vào.",
                                       "Nêu kết quả bạn cần.", "Đọc lại nội dung trả về.",
                                       "Kiểm tra với nguồn chính thức.", "Ví dụ minh họa, chưa kiểm thử."],
            "evidence": [{"claim": "Nêu yêu cầu rõ ràng", "quote": "Provide clear instructions and context."}]}


def add_post(store, kind="image"):
    sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                        ("Official", "https://ai.google.dev/test", "work"))
    did = store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                        (sid, "https://ai.google.dev/test", "Guide", "Provide clear instructions and context. " * 10, "abc", now()))
    c = make_content()
    return store.execute("""INSERT INTO posts(document_id,title,body,slides,evidence,topic,kind,scheduled,created)
      VALUES (?,?,?,?,?,?,?,?,?)""", (did, c["title"], c["body"], json.dumps(c["slides"]), json.dumps(c["evidence"]),
                                    c["topic"], kind, (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(), now()))


def test_approval_requires_evidence_media_and_human(store):
    pid = add_post(store)
    with pytest.raises(WorkflowError, match="review_required"):
        approve(store, pid, False)
    with pytest.raises(WorkflowError, match="media_required"):
        approve(store, pid, True)
    build_media(store, pid)
    approve(store, pid, True)
    post = store.post(pid)
    assert post["status"] == "approved"
    assert post["approved_revision"] == post["revision"]
    changed = payload(post)
    changed["body"] += " Kiểm tra lại."
    edit(store, pid, changed, post["scheduled"])
    post = store.post(pid)
    assert post["status"] == "pending" and post["asset"] is None and post["approved_revision"] is None
    with pytest.raises(WorkflowError, match="approval_required"):
        export_posts(store, [pid])


def test_reject_needs_review_frees_the_slot_and_is_blocked_once_remote(store):
    pid = add_post(store)
    build_media(store, pid)
    with pytest.raises(WorkflowError, match="review_required"):
        reject(store, pid, False)
    reject(store, pid, True, "  chưa đủ ví dụ minh họa  ")
    post = store.post(pid)
    assert post["status"] == "rejected" and post["approved_revision"] is None
    events = store.rows("SELECT * FROM events WHERE post_id=? AND action='rejected'", (pid,))
    assert len(events) == 1 and events[0]["details"] == "chưa đủ ví dụ minh họa"
    with pytest.raises(WorkflowError, match="approval_required"):
        export_posts(store, [pid])
    # editing (or regenerating) a rejected post revives it to pending and keeps its schedule slot
    edit(store, pid, payload(store.post(pid)), post["scheduled"])
    assert store.post(pid)["status"] == "pending"
    reject(store, pid, True)
    store.execute("UPDATE posts SET status='scheduled',remote_id='123_456' WHERE id=?", (pid,))
    with pytest.raises(WorkflowError, match="remote_locked"):
        reject(store, pid, True)


def test_false_quote_and_stale_source_block_approval(store):
    pid = add_post(store)
    post = store.post(pid)
    doc = store.document(post["document_id"])
    content = payload(post)
    content["evidence"][0]["quote"] = "This quote was entirely fabricated."
    assert "evidence_invalid" in validate(content, doc)
    doc["fetched"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    assert "source_stale" in validate(content, doc)
    content["conflicts"] = ["unverified claim"]
    assert "content_conflict" in validate(content, doc)


def test_export_does_not_schedule_and_backup_restores(store, tmp_path):
    pid = add_post(store)
    build_media(store, pid)
    approve(store, pid, True)
    bundle = export_posts(store, [pid])
    assert store.post(pid)["status"] == "approved"
    with ZipFile(BytesIO(bundle)) as archive:
        assert "schedule.json" in archive.namelist()
        # the caption is what gets posted, so it carries no source line; the operator's copy sits beside it
        caption_text = archive.read(f"{pid}-r1/caption.txt").decode("utf-8")
        assert "Nguồn:" not in caption_text and store.post(pid)["body"] in caption_text
        assert "Nguồn:" in archive.read(f"{pid}-r1/nguon.txt").decode("utf-8")
        assert not any("token" in name or "credential" in name for name in archive.namelist())
    restored = restore(backup(store), tmp_path / "restored")
    assert restored.setting("paused") is True
    assert restored.post(pid)["status"] == "uncertain"
    assert (restored.root / restored.post(pid)["asset"]).is_file()
    with pytest.raises(WorkflowError):
        export_posts(restored, [pid])


def test_backup_path_traversal_rejected(tmp_path):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("../outside.txt", "bad")
    with pytest.raises(WorkflowError, match="backup_invalid"):
        restore(buffer.getvalue(), tmp_path / "restore")
    assert not (tmp_path / "outside.txt").exists()


def test_image_dimensions(store):
    pid = add_post(store)
    output = build_media(store, pid)
    with Image.open(output) as image:
        assert image.size == (1080, 1350)


def test_video_render_and_dimensions(store, monkeypatch):
    from test_narration import tone
    def speech(text, voice, cache):
        return tone(store.root / "test-voice.wav", 5.65)
    monkeypatch.setattr("aic_page.narration.synthesize", speech)
    pid = add_post(store, "video")
    output = build_media(store, pid)
    assert output.stat().st_size > 10000
    import imageio_ffmpeg
    frames = imageio_ffmpeg.read_frames(str(output))
    metadata = next(frames)
    frames.close()
    assert metadata["size"] == (1080, 1920)
    # hook + 6 slides + call to action, each padded to the 5.65 s clip
    assert 8 * 5.65 <= metadata["duration"] <= 8 * 6.2


def next_monday():
    return date.today() + timedelta(days=(7 - date.today().weekday()) % 7 or 7)


def counting_generator():
    # Lexically distinct topics (a shared prefix like "doc topic alpha" vs "doc topic bravo" reads as near-identical
    # to SequenceMatcher), simulating a real model that picks a different, unrelated angle each time.
    topics = iter(["setting clear goals", "reviewing generated code", "writing a system prompt",
                  "comparing two outputs", "handling a rate limit", "citing the original source",
                  "keeping a changelog", "onboarding a new teammate", "measuring token usage", "naming conventions"])

    class Generator:
        # The nonce is accepted because the real generator accepts it: a draft that is turned away is asked
        # again with one, and a fake that could not take it would fail the moment a retry happened.
        def generate(self, doc, angle, nonce=""):
            return make_content(next(topics))
    return Generator()


def test_series_category_is_deterministic_and_configurable(store):
    monday = date(2026, 1, 5)
    assert series_category(store, monday) == series_category(store, monday)
    assert series_category(store, monday) == "work"  # Preserve the ISO 2026 phase used before the fix.
    assert series_category(store, monday) != series_category(store, monday + timedelta(weeks=1)) or len(SERIES_CATEGORIES) == 1
    store.set("series_order", ["image", "video"])
    assert series_category(store, monday) in ("image", "video")
    store.set("series_order", ["not-a-real-category"])  # an invalid setting must not break selection
    assert series_category(store, monday) in SERIES_CATEGORIES


def test_series_week_stays_on_one_topic_reusing_its_only_document(store):
    start = next_monday()
    category = series_category(store, start)
    other_category = next(c for c in SERIES_CATEGORIES if c != category)
    sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                        ("Primary", "https://ai.google.dev/primary", category))
    store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                  (sid, "https://ai.google.dev/primary", "Primary doc", "Provide clear instructions and context. " * 10, "abc", now()))
    other_sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                              ("Other", "https://ai.google.dev/other", other_category))
    store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                  (other_sid, "https://ai.google.dev/other", "Other doc", "Provide clear instructions and context. " * 10, "def", now()))
    result = generate_week(store, start, counting_generator())
    assert result["created"] == 7 and result["series"] == category and "series_fallback" not in result["issues"]
    posts = store.rows("SELECT p.*,d.url AS doc_url FROM posts p JOIN documents d ON d.id=p.document_id ORDER BY scheduled")
    assert all(p["doc_url"] == "https://ai.google.dev/primary" for p in posts)  # the unrelated document was never needed
    assert [p["kind"] for p in posts] == ["video"] * 7           # one press drafts one kind
    assert all(p["status"] == "pending" for p in posts)
    assert generate_week(store, start, counting_generator())["created"] == 0

    class Stubborn:
        """A model that will not be budged: every attempt offers a topic the week already has.

        A list of topics that runs out would prove nothing here - the run would stop because the fake ran
        dry, not because the duplicate guard held. This one never runs dry, so a week of it must still
        produce nothing.
        """
        def generate(self, doc, angle, nonce=""):
            return make_content("setting clear goals")

    stubborn = Stubborn()
    assert generate_week(store, start + timedelta(days=7), stubborn)["created"] == 0
    assert not store.rows("SELECT id FROM posts WHERE topic='setting clear goals' AND scheduled>=?",
                          ((start + timedelta(days=7)).isoformat(),)), "a repeat was written anyway"


def test_video_and_image_weeks_are_drafted_separately_one_of_each_per_day(store):
    """Two presses, two kinds, fourteen posts: one video and one card a day, at their own times."""
    from zoneinfo import ZoneInfo
    start = next_monday()
    category = series_category(store, start)
    sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                        ("Primary", "https://ai.google.dev/primary", category))
    store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                  (sid, "https://ai.google.dev/primary", "Primary doc", "Provide clear instructions and context. " * 10, "abc", now()))
    store.set("timezone", "Asia/Tokyo")
    store.set("publish_time", "20:00")
    store.set("publish_time_image", "12:00")
    # One generator across both runs, so topics keep advancing; lexically distinct, as SequenceMatcher reads
    # a shared prefix as a near-duplicate.
    topics = iter(["setting clear goals", "reviewing generated code", "writing a system prompt",
                   "comparing two outputs", "handling a rate limit", "citing the original source",
                   "keeping a changelog", "onboarding a new teammate", "measuring token usage",
                   "naming conventions", "splitting a long document", "choosing an output format",
                   "verifying a quoted number", "drafting release notes"])

    class Generator:
        def generate(self, doc, angle):
            return make_content(next(topics))

    generator = Generator()
    videos = generate_week(store, start, generator, kind="video")
    images = generate_week(store, start, generator, kind="image")
    assert (videos["created"], images["created"]) == (7, 7) and videos["kind"] == "video"
    zone = ZoneInfo("Asia/Tokyo")
    posts = store.rows("SELECT * FROM posts ORDER BY scheduled")
    assert len(posts) == 14
    by_day = {}
    for post in posts:
        local = datetime.fromisoformat(post["scheduled"]).astimezone(zone)
        by_day.setdefault(local.date(), []).append((post["kind"], local.strftime("%H:%M")))
    assert len(by_day) == 7
    for day, entries in by_day.items():
        assert sorted(entries) == [("image", "12:00"), ("video", "20:00")], (day, entries)
    assert len({p["topic"] for p in posts}) == 14           # the two weeks never repeat a topic
    with pytest.raises(WorkflowError, match="content_invalid"):
        generate_week(store, start, counting_generator(), kind="carousel")


def test_series_week_falls_back_and_flags_it_when_topic_has_no_source(store):
    start = next_monday()
    category = series_category(store, start)
    other_category = next(c for c in SERIES_CATEGORIES if c != category)
    sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                        ("Other", "https://ai.google.dev/only", other_category))
    store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                  (sid, "https://ai.google.dev/only", "Only doc", "Provide clear instructions and context. " * 10, "abc", now()))
    result = generate_week(store, start, counting_generator())
    assert result["created"] == 7
    assert result["issues"] == ["series_fallback"]    # said once, not repeated for every day of the week


def meta_client(store, monkeypatch):
    store.set("page_id", "123")
    store.set("graph_version", "v26.0")
    store.set("meta_schedule_enabled", True)
    monkeypatch.setattr("aic_page.publishing.get_secret", lambda _: "test-secret")
    client = Meta(store)
    monkeypatch.setattr(client, "preflight", lambda: {"id": "123"})
    return client


def test_timeout_never_retries_after_restart(store, monkeypatch):
    pid = add_post(store)
    build_media(store, pid)
    approve(store, pid, True)
    client = meta_client(store, monkeypatch)
    calls = []
    def request(*args, **kwargs):
        calls.append(args)
        raise WorkflowError("meta_uncertain")
    monkeypatch.setattr(client, "request", request)
    with pytest.raises(WorkflowError):
        client.schedule(pid)
    assert store.post(pid)["status"] == "uncertain"
    client.store = Store(store.root)
    with pytest.raises(WorkflowError, match="approval_required"):
        client.schedule(pid)
    assert len(calls) == 1
    release_uncertain(store, pid, True)
    assert store.post(pid)["status"] == "pending"


def test_remote_schedule_confirmed_and_lock(store, monkeypatch):
    pid = add_post(store)
    build_media(store, pid)
    approve(store, pid, True)
    client = meta_client(store, monkeypatch)
    stamp = int(datetime.fromisoformat(store.post(pid)["scheduled"]).timestamp())
    replies = iter([{"id": "555"}, {"id": "123_789"}, {"id": "123_789", "is_published": False, "scheduled_publish_time": stamp}])
    monkeypatch.setattr(client, "request", lambda *a, **k: next(replies))
    client.schedule(pid)
    assert store.post(pid)["status"] == "scheduled"
    post = store.post(pid)
    with pytest.raises(WorkflowError, match="remote_locked"):
        edit(store, pid, payload(post), post["scheduled"])
    monkeypatch.setattr(client, "request", lambda *a, **k: {"id": "123_789", "is_published": True})
    client.reconcile(pid)
    assert store.post(pid)["status"] == "published"


def test_a_schedule_moved_on_facebook_is_adopted_not_rejected(store, monkeypatch):
    """Once a post is on Facebook the schedule lives there, so Business Suite is the authority on the time."""
    pid = add_post(store)
    build_media(store, pid)
    approve(store, pid, True)
    original = store.post(pid)["scheduled"]
    moved = datetime.now(timezone.utc) + timedelta(days=5, hours=3)
    client = meta_client(store, monkeypatch)
    replies = iter([{"id": "555"}, {"id": "123_789"},
                    {"id": "123_789", "is_published": False, "scheduled_publish_time": int(moved.timestamp())}])
    monkeypatch.setattr(client, "request", lambda *a, **k: next(replies))
    assert client.schedule(pid) == "scheduled"   # schedule() confirms by reading the post back
    post = store.post(pid)
    assert post["status"] == "scheduled" and post["error"] is None
    assert datetime.fromisoformat(post["scheduled"]) == moved.replace(microsecond=0)
    history = store.rows("SELECT details FROM events WHERE post_id=? AND action='schedule_adopted'", (pid,))
    assert len(history) == 1 and original in history[0]["details"]


def test_quota_blocks_before_network(store, monkeypatch):
    pid = add_post(store)
    store.set("free_project_confirmed", True)
    store.set("daily_limit", 1)
    store.execute("INSERT INTO api_usage(created) VALUES (?)", (now(),))
    monkeypatch.setattr("aic_page.generation.get_secret", lambda _: "test")
    monkeypatch.setattr("requests.post", lambda *a, **k: pytest.fail("Network must not be called"))
    with pytest.raises(WorkflowError, match="quota_internal_limit"):
        Gemini(store).generate(store.document(store.post(pid)["document_id"]), "work")


def test_official_domain_guard():
    assert valid_url("https://ai.google.dev/gemini-api/docs")
    for url in ["http://ai.google.dev/", "https://ai.google.dev.evil.test/", "https://localhost/", "https://user:secret@ai.google.dev/"]:
        assert not valid_url(url)


def test_localizations_have_identical_keys():
    root = Path(__file__).resolve().parents[1] / "locales"
    locales = [json.loads((root / f"{lang}.json").read_text(encoding="utf-8")) for lang in ("vi", "en", "ja")]
    assert set(locales[0]) == set(locales[1]) == set(locales[2])
    assert all(value for locale in locales for value in locale.values())


def test_source_change_invalidates_approval(store, monkeypatch):
    from aic_page.sources import collect
    pid = add_post(store)
    build_media(store, pid)
    approve(store, pid, True)
    new_html = "<html><title>Changed</title><main>" + "Updated instructions about AI. " * 20 + "</main></html>"
    monkeypatch.setattr("aic_page.sources.fetch", lambda url: (url, new_html))
    assert collect(store)["ok"] == 1
    post = store.post(pid)
    assert post["status"] == "pending"
    assert post["revision"] == 2
    assert post["approved_revision"] is None and post["asset"] is None
    assert "evidence_invalid" in validate(payload(post), store.document(post["document_id"]))


def test_429_cooldown_and_secret_not_sent_in_url(store, monkeypatch):
    pid = add_post(store)
    store.set("free_project_confirmed", True)
    monkeypatch.setattr("aic_page.generation.get_secret", lambda _: "hidden-test-key")
    calls = []
    def post(url, **kwargs):
        calls.append(url)
        assert "hidden-test-key" not in url
        assert kwargs["headers"]["x-goog-api-key"] == "hidden-test-key"
        return type("Response", (), {"status_code": 429})()
    monkeypatch.setattr("requests.post", post)
    for _ in range(2):
        with pytest.raises(WorkflowError, match="quota_provider_wait"):
            Gemini(store).generate(store.document(store.post(pid)["document_id"]), "work")
    assert len(calls) == 1


def test_media_cannot_escape_data_folder(store):
    with pytest.raises(ValueError, match="media_required"):
        store.asset_path("../../private.txt")


def test_collection_due_respects_window_and_switch(store, monkeypatch):
    from aic_page.sources import collection_due
    assert collection_due(store) is True                      # never collected yet
    store.set("collected_at", now())
    assert collection_due(store) is False
    store.set("collected_at", (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat())
    assert collection_due(store) is True
    store.set("auto_collect_hours", 48)
    assert collection_due(store) is False
    store.set("auto_collect", False)
    store.set("auto_collect_hours", 1)
    assert collection_due(store) is False                     # switched off entirely
    store.set("auto_collect", True)
    store.set("collected_at", "not a timestamp")
    assert collection_due(store) is True                      # unreadable value means collect again


def test_every_configured_source_is_on_an_allowed_official_host():
    from aic_page.sources import valid_url
    path = Path(__file__).resolve().parents[1] / "config/sources.json"
    configured = json.loads(path.read_text(encoding="utf-8"))
    assert len(configured) >= 30
    assert all(valid_url(s["url"]) for s in configured), [s["url"] for s in configured if not valid_url(s["url"])]
    assert len({s["url"] for s in configured}) == len(configured)          # no duplicates
    assert len({s["name"] for s in configured}) == len(configured)
    categories = {s["category"] for s in configured}
    assert categories == {"work", "coding", "prompt", "image", "video", "news"}
    for category in categories:                                            # a week-long series needs depth
        assert sum(s["category"] == category for s in configured) >= 3, category


def test_quote_must_be_real_text_even_when_sentences_are_stitched():
    from aic_page.generation import quoted
    document = ("Clear instructions help the model. Instructions can be a question or a task. "
                "Far later in the page: We recommend to always include few-shot examples.")
    assert quoted("Clear instructions help the model.", document)
    assert quoted("Clear instructions help the model. Instructions can be a question or a task.", document)
    # two genuine sentences taken from different places still pass: each one is verbatim
    assert quoted("Clear instructions help the model. We recommend to always include few-shot examples.", document)
    # anything invented, reworded or translated does not
    assert not quoted("Clear instructions always double the model's accuracy.", document)
    assert not quoted("Clear instructions help the model. They also make it faster.", document)
    assert not quoted("Hướng dẫn rõ ràng giúp mô hình trả lời tốt hơn.", document)
    assert quoted("Instructions can be a question", document)       # a verbatim fragment is still real text
    # but a stitched quote may not smuggle a tiny fragment in beside a real sentence
    assert not quoted("Clear instructions help the model. or a task", document)


def test_numbered_steps_each_get_their_own_line():
    from aic_page.workflow import format_steps
    run_on = "Vậy làm sao? 1. Nói rõ yêu cầu. 2. Đưa ví dụ. 3. Thêm ngữ cảnh. 4. Chọn định dạng."
    fixed = format_steps(run_on)
    assert fixed.split("\n") == ["Vậy làm sao?", "1. Nói rõ yêu cầu.", "2. Đưa ví dụ.",
                                 "3. Thêm ngữ cảnh.", "4. Chọn định dạng."]
    assert format_steps(fixed) == fixed                       # idempotent: reformatting changes nothing
    # paragraphs and the rest of the post survive untouched
    body = "Mở đầu.\n\n" + run_on + "\n\nKết lại một câu."
    assert format_steps(body).startswith("Mở đầu.\n\n") and format_steps(body).endswith("\n\nKết lại một câu.")
    # ordinary numbers are never mistaken for a list
    for plain in ("Gói này tốn 2.5 đô mỗi tháng. Có 3 mức dùng thử.",
                  "Bước 1. Mở ứng dụng lên rồi kiểm tra cấu hình.",
                  "Phiên bản 2. 0 đã ngừng hỗ trợ."):
        assert format_steps(plain) == plain


def test_caption_puts_the_steps_on_separate_lines(store):
    pid = add_post(store)
    store.execute("UPDATE posts SET body=? WHERE id=?",
                  ("Mở đầu. 1. Bước một. 2. Bước hai. 3. Bước ba.", pid))
    text = caption(store, store.post(pid))
    assert "\n1. Bước một.\n2. Bước hai.\n3. Bước ba." in text


def test_illustration_labels_must_already_be_in_the_post():
    """The model picks the shape and the words in it, but every word has to come from the post itself."""
    from aic_page.generation import sanitize_visuals
    content = {"body": "Mô tả nhiệm vụ rõ ràng rồi nêu kết quả bạn cần. Đọc lại nội dung trả về và kiểm tra "
                       "với nguồn chính thức. Cung cấp thông tin đầu vào đầy đủ trước khi hỏi.",
               "slides": ["Mô tả nhiệm vụ rõ ràng.", "Cung cấp thông tin đầu vào.", "Nêu kết quả bạn cần.",
                          "Đọc lại nội dung trả về.", "Kiểm tra với nguồn chính thức.", "Ví dụ minh họa."]}
    content["visuals"] = [
        {"kind": "steps", "icon": "gear", "labels": ["mô tả nhiệm vụ", "nêu kết quả", "đọc lại"]},
        {"kind": "compare", "icon": "target", "labels": ["Claude Pro", "GPT-5"]},
        {"kind": "meter", "labels": ["tăng 99% tốc độ"]},
        {"kind": "list", "labels": ["nhiệm vụ", "đây là một nhãn quá dài để hiển thị", "kết quả"]},
        {"kind": "hologram", "labels": ["nhiệm vụ", "kết quả"]},
        {"kind": "compare", "icon": "fake-icon", "labels": ["thông tin", "kết quả"]},
    ]
    result = sanitize_visuals(content, content["slides"])
    assert [v["kind"] for v in result] == ["steps", "panel", "panel", "list", "list", "compare"]
    assert result[0]["labels"] == ["mô tả nhiệm vụ", "nêu kết quả", "đọc lại"] and result[0]["icon"] == "gear"
    assert result[3]["labels"] == ["nhiệm vụ", "kết quả"]       # the over-long one is dropped, the rest stay
    assert result[4]["labels"] == ["nhiệm vụ", "kết quả"]       # unknown shape, but the words are real
    assert "icon" not in result[5] and result[5]["labels"] == ["thông tin", "kết quả"]
    assert len(sanitize_visuals({"body": ""}, content["slides"])) == len(content["slides"])


def test_a_shape_is_fitted_to_the_labels_that_survive():
    """Labels that pass checking are never thrown away just because the shape the model asked for needs more."""
    from aic_page.generation import sanitize_visuals
    content = {"body": "Chọn mô hình rồi đặt câu hỏi cụ thể về ảnh.",
               "slides": ["Chọn mô hình có khả năng đọc ảnh.", "Đặt câu hỏi cụ thể về ảnh.",
                          "Chọn mô hình rồi đặt câu hỏi."]}
    content["visuals"] = [{"kind": "steps", "labels": ["chọn mô hình"]},          # a sequence of one
                          {"kind": "panel", "labels": ["đặt câu hỏi"]},           # a symbol that has a phrase
                          {"kind": "compare", "labels": ["chọn mô hình", "đặt câu hỏi", "thừa"]}]
    result = sanitize_visuals(content, content["slides"])
    assert [v["kind"] for v in result] == ["note", "note", "compare"]
    assert [v["labels"] for v in result] == [["chọn mô hình"], ["đặt câu hỏi"],
                                             ["chọn mô hình", "đặt câu hỏi"]]


def test_editing_the_spoken_lines_drops_illustrations_that_no_longer_fit(store):
    pid = add_post(store)
    specs = [{"kind": "list", "labels": ["nhiệm vụ", "kết quả"]}] * 6
    store.execute("UPDATE posts SET visuals=? WHERE id=?", (json.dumps(specs, ensure_ascii=False), pid))
    later = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    content = make_content()
    edit(store, pid, content, later)
    assert payload(store.post(pid))["visuals"] == specs       # untouched lines keep their illustrations
    content["slides"] = content["slides"][:-1] + ["Một câu hoàn toàn khác về chủ đề khác."]
    edit(store, pid, content, later)
    assert payload(store.post(pid))["visuals"] == []          # a rewritten line loses its old labels


class FakeResponse:
    def __init__(self, status, payload=None):
        self.status_code, self._payload = status, payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


def good_reply():
    content = make_content("a quiet topic")
    text = json.dumps({**content, "conflicts": [], "visuals": []}, ensure_ascii=False)
    return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


@pytest.fixture
def ready_store(store):
    store.set("free_project_confirmed", True)
    store.set("daily_limit", 10)
    return store


def call(store, monkeypatch, replies):
    from aic_page import generation
    monkeypatch.setattr(generation, "sleep", lambda _s: None)       # no real backoff in tests
    monkeypatch.setattr(generation, "get_secret", lambda name: "key")
    sent = iter(replies)
    monkeypatch.setattr(generation.requests, "post", lambda *a, **k: next(sent))
    document = {"body": "Provide clear instructions and context. " * 10}
    return generation.Gemini(store).generate(document, "work")


def used_today(store):
    return store.rows("SELECT COUNT(*) c FROM api_usage WHERE created > datetime('now','-1 day')")[0]["c"]


def test_an_overloaded_provider_is_retried_and_does_not_cost_a_quota_slot(ready_store, monkeypatch):
    """A 503 from Gemini used to abandon the week and still charge the day's quota."""
    with pytest.raises(WorkflowError, match="provider_unavailable"):
        call(ready_store, monkeypatch, [FakeResponse(503)] * 3)
    assert used_today(ready_store) == 0
    assert "503" in ready_store.setting("last_generation_error", "")


def test_a_provider_hiccup_recovers_on_the_retry(ready_store, monkeypatch):
    content = call(ready_store, monkeypatch, [FakeResponse(503), good_reply()])
    assert content["topic"] == "a quiet topic"
    assert used_today(ready_store) == 1                    # one post, one slot, however many attempts
    assert ready_store.setting("last_generation_error") == ""


def test_a_rejected_request_is_not_retried(ready_store, monkeypatch):
    """A bad key or a blocked answer reads the same way next time, so asking again only wastes seconds."""
    # the second reply is never consumed: a StopIteration here would mean the tool asked again
    with pytest.raises(WorkflowError, match="generation_failed"):
        call(ready_store, monkeypatch, [FakeResponse(403)])
    assert used_today(ready_store) == 0
    assert "HTTPError" in ready_store.setting("last_generation_error", "")


def test_a_rate_limit_still_parks_the_tool_and_refunds_the_slot(ready_store, monkeypatch):
    with pytest.raises(WorkflowError, match="quota_provider_wait"):
        call(ready_store, monkeypatch, [FakeResponse(429)])
    assert used_today(ready_store) == 0
    assert ready_store.setting("quota_until", "") > now()


def test_a_rejected_draft_is_retried_with_the_reason_and_never_from_cache(store):
    """A draft that fails a check used to sink the whole week: every later day hit the same cached rejection."""
    from aic_page.workflow import drafted, rejection_notes
    document = {"body": "Provide clear instructions and context. " * 10, "verified": 1, "fetched": now()}
    # Tied to the limit rather than written out, so raising the limit cannot quietly make this body legal
    # and leave the test passing without ever exercising the retry it exists to check.
    too_long = {**make_content("first try"), "body": "từ " * (BODY_MAX + 50)}
    asked = []

    class Generator:
        def generate(self, doc, angle, nonce=""):
            asked.append((angle, nonce))
            return make_content("second try") if nonce else too_long

    content, errors = drafted(store, Generator(), document, "work")
    assert not errors and content["topic"] == "second try"
    assert len(asked) == 2 and asked[0][1] == "" and asked[1][1] != ""     # the retry bypasses the cache
    # and says what was wrong: how long the refused draft actually was, and the limit it has to come under
    assert str(BODY_MAX + 50) in asked[1][0] and str(BODY_MAX) in asked[1][0]
    assert "rejected" in asked[1][0]

    class Stubborn:
        def generate(self, doc, angle, nonce=""):
            return too_long

    content, errors = drafted(store, Stubborn(), document, "work")
    assert content is None and "content_length" in errors                 # two tries, then give up


def test_rejection_notes_counts_the_quotes_that_were_not_in_the_document():
    from aic_page.workflow import rejection_notes
    document = {"body": "Provide clear instructions and context."}
    content = {"body": "x", "evidence": [{"claim": "a", "quote": "Provide clear instructions and context."},
                                         {"claim": "b", "quote": "This sentence was invented."},
                                         {"claim": "c", "quote": "So was this one."}]}
    notes = rejection_notes(content, document, ["evidence_invalid"])
    assert "2 of your previous quotes" in notes
    assert rejection_notes(content, document, ["source_stale"]) == ""     # nothing the model can fix


def test_a_week_spreads_over_every_source_instead_of_mining_one(store):
    """Four sources and seven days should give 2/2/2/1, not 4 posts off the first page and 3 off nothing."""
    start = next_monday()
    category = series_category(store, start)
    for n in range(4):
        sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                            (f"Source {n}", f"https://ai.google.dev/doc{n}", category))
        store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                      (sid, f"https://ai.google.dev/doc{n}", f"Doc {n}",
                       "Provide clear instructions and context. " * 10, f"digest{n}", now()))
    assert generate_week(store, start, counting_generator())["created"] == 7
    used = Counter(p["url"] for p in store.rows(
        "SELECT d.url FROM posts p JOIN documents d ON d.id=p.document_id"))
    assert sorted(used.values()) == [1, 2, 2, 2], used
    assert len(used) == 4


def test_two_drafts_off_one_page_are_caught_by_their_titles(store):
    """The real week that prompted this: four near-identical audio posts slipped past a topic-only check."""
    from aic_page.workflow import repeats
    history = [{"topic": "audio_understanding_and_transcription",
                "title": "Biến ghi âm thành văn bản: Cách mình làm để tiết kiệm thời gian"}]
    assert repeats({"topic": "audio_analysis_and_transcription",
                    "title": "Biến file ghi âm thành văn bản: Cách mình làm nhanh hơn"}, history)
    assert not repeats({"topic": "video_generation_model_choice",
                        "title": "Tạo video: Khi nào dùng Veo?"}, history)


@pytest.mark.parametrize("start", [date(2025, 12, 8), date(2026, 12, 7)])
def test_rotation_is_continuous_across_52_and_53_week_years(store, start):
    for kind in ("image", "video"):
        categories = [series_category(store, start + timedelta(weeks=n), kind) for n in range(12)]
        assert set(categories[:6]) == set(SERIES_CATEGORIES)
        assert categories[:6] == categories[6:]


def test_week_boundary_does_not_rewrite_existing_posts(store):
    start = date(2027, 1, 4)
    store.set("timezone", "UTC")
    for offset in range(7):
        stamp = datetime.combine(start + timedelta(days=offset), time(20), timezone.utc).isoformat()
        store.execute("""INSERT INTO posts(title,body,caption,kind,scheduled,status,revision,created)
                         VALUES ('Existing title','Existing body','Existing caption','video',?,'approved',3,?)""",
                      (stamp, stamp))
    before = store.rows("SELECT * FROM posts ORDER BY id")
    result = generate_week(store, start, generator=object())
    assert result["created"] == 0 and result["skipped"] == 7
    assert store.rows("SELECT * FROM posts ORDER BY id") == before


def test_each_format_runs_its_own_theme_in_the_same_week(store):
    """Both formats on one theme would have them competing for the same pages and rejecting each other."""
    start = next_monday()
    video, image = series_category(store, start, "video"), series_category(store, start, "image")
    assert video != image
    assert series_category(store, start) == video          # video stays the default
    weeks = [(series_category(store, start + timedelta(weeks=w), "video"),
              series_category(store, start + timedelta(weeks=w), "image")) for w in range(6)]
    assert all(v != i for v, i in weeks)
    assert len({v for v, _ in weeks}) == len(SERIES_CATEGORIES)    # the rotation still covers everything


def test_drafting_a_week_reports_the_posts_it_made_so_media_can_follow(store):
    """One press writes the week and renders it, so generate_week has to say which rows are new."""
    from aic_page.media import build_many
    start = next_monday()
    category = series_category(store, start)
    sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                        ("Primary", "https://ai.google.dev/primary", category))
    store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                  (sid, "https://ai.google.dev/primary", "Primary doc",
                   "Provide clear instructions and context. " * 10, "abc", now()))
    result = generate_week(store, start, counting_generator(), kind="image")
    assert result["ids"] == [p["id"] for p in store.rows("SELECT id FROM posts ORDER BY id")]
    assert len(result["ids"]) == result["created"] == 7

    seen = []
    built = build_many(store, result["ids"], lambda done, total: seen.append((done, total)))
    assert (built["built"], built["failed"], built["issues"]) == (7, 0, [])
    assert seen == [(n, 7) for n in range(1, 8)]          # the progress bar is driven all the way to the end
    assert all(store.post(pid)["asset"] for pid in result["ids"])

    # a second run makes nothing new, so there is nothing to render either
    assert generate_week(store, start, counting_generator(), kind="image")["ids"] == []


def test_one_bad_render_does_not_cost_the_rest_of_the_week(store):
    from aic_page.media import build_many
    first = add_post(store, "image")
    post = store.post(first)
    second = store.execute("""INSERT INTO posts(document_id,title,body,slides,evidence,topic,kind,scheduled,created)
      VALUES (?,?,?,?,?,?,?,?,?)""",
                           (post["document_id"], post["title"], post["body"], post["slides"], post["evidence"],
                            "another topic", "image",
                            (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(), now()))
    ids = [first, second]
    store.execute("UPDATE posts SET slides=? WHERE id=?", (json.dumps(["x"]), first))   # fails validation
    built = build_many(store, ids, None)
    assert built["built"] == 1 and built["failed"] == 1
    assert store.post(ids[0])["asset"] is None and store.post(ids[1])["asset"]
    assert store.post(ids[0])["error"] == built["issues"][0]
    assert store.rows("SELECT action FROM events WHERE post_id=? AND action='media_failed'", (ids[0],))


def test_hashtags_are_built_from_the_post_and_never_invented():
    """A hashtag is where an invented product name would travel furthest, so the same rule as the labels."""
    from aic_page.generation import as_hashtag, sanitize_hashtags
    content = {"title": "Chuyển đổi âm thanh thành văn bản",
               "body": "Ghi âm cuộc họp rồi để AI tóm tắt, tiết kiệm thời gian cho cả nhóm."}
    content["hashtags"] = ["chuyển đổi âm thanh", "ghi âm cuộc họp", "tóm tắt",
                           "Whisper của OpenAI", "tăng 300% hiệu quả",
                           "một cụm từ dài quá mức cho một thẻ"]
    tags = sanitize_hashtags(content, ["StudioDemoAIThucChien", "AIThucChien"])
    assert tags[:2] == ["#StudioDemoAIThucChien", "#AIThucChien"]      # the page's own tags always lead
    assert tags[2:] == ["#ChuyểnĐổiÂmThanh", "#GhiÂmCuộcHọp", "#TómTắt"]
    assert all(len(tag) <= 24 for tag in tags)
    assert as_hashtag("ghi âm cuộc họp") == "#GhiÂmCuộcHọp"      # diacritics kept: readers search with them


def test_no_more_than_six_tags_and_no_repeats():
    from aic_page.generation import sanitize_hashtags
    content = {"title": "Ghi âm", "body": "Ghi âm cuộc họp, tóm tắt, văn bản, thời gian, nhóm, kết quả."}
    content["hashtags"] = ["ghi âm", "GHI ÂM", "tóm tắt", "văn bản", "thời gian", "nhóm", "kết quả"]
    tags = sanitize_hashtags(content, ["StudioDemoAIThucChien"])
    assert len(tags) == 6
    assert len({tag.casefold() for tag in tags}) == 6


def test_the_caption_carries_the_tags_on_their_own_line(store):
    from aic_page.workflow import caption, hashtags
    pid = add_post(store)
    assert "#" not in caption(store, store.post(pid))            # a post written before tags existed
    store.execute("UPDATE posts SET hashtags=? WHERE id=?",
                  (json.dumps(["#StudioDemoAIThucChien", "#GhiÂmCuộcHọp"], ensure_ascii=False), pid))
    post = store.post(pid)
    text = caption(store, post)
    assert hashtags(post) == ["#StudioDemoAIThucChien", "#GhiÂmCuộcHọp"]
    assert text.endswith("\n\n#StudioDemoAIThucChien #GhiÂmCuộcHọp")
    assert post["body"] in text and "Nguồn:" not in text         # the source line still stays in the tool


def test_rewriting_the_words_drops_the_tags_built_from_them(store):
    from aic_page.workflow import hashtags
    pid = add_post(store)
    store.execute("UPDATE posts SET hashtags=? WHERE id=?", (json.dumps(["#GhiÂm"]), pid))
    post = store.post(pid)
    later = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    edit(store, pid, payload(post), later)                       # same words: the tags still fit
    assert hashtags(store.post(pid)) == ["#GhiÂm"]
    changed = payload(store.post(pid))
    changed["body"] += " Một câu hoàn toàn mới về chủ đề khác."
    edit(store, pid, changed, later)
    assert hashtags(store.post(pid)) == []


def test_a_format_can_be_pinned_to_one_category_for_good(store):
    """The cards run daily AI news, so they stop taking a turn at it one week in six."""
    monday = next_monday()
    store.set("series_pin", {"image": "news"})
    assert series_category(store, monday, "image") == "news"
    assert series_category(store, monday + timedelta(weeks=1), "image") == "news"
    assert series_category(store, monday + timedelta(weeks=5), "image") == "news"


def test_a_pinned_category_leaves_the_other_formats_rotation(store):
    """Both formats on 'news' in the same week would compete for the same few pages and reject each other."""
    monday = next_monday()
    store.set("series_pin", {"image": "news"})
    weeks = [series_category(store, monday + timedelta(weeks=n), "video") for n in range(12)]
    assert "news" not in weeks, weeks
    assert len(set(weeks)) == len(SERIES_CATEGORIES) - 1, weeks   # still visits every other theme


def test_no_pin_means_the_rotation_is_exactly_what_it_was(store):
    monday = next_monday()
    for kind in ("video", "image"):
        before = [series_category(store, monday + timedelta(weeks=n), kind) for n in range(12)]
        store.set("series_pin", {})
        assert [series_category(store, monday + timedelta(weeks=n), kind) for n in range(12)] == before
        store.set("series_pin", "not a mapping at all")
        assert [series_category(store, monday + timedelta(weeks=n), kind) for n in range(12)] == before
