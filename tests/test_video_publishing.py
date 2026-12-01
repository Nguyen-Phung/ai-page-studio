from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from streamlit.testing.v1 import AppTest

from aic_page.generation import WorkflowError
from aic_page.publishing import Meta, MetaAPIError
from aic_page.storage import Store, now
from aic_page.workflow import approve, edit, payload
from test_meta_connection import Response
from test_workflow import add_post, meta_client


@pytest.fixture
def video(tmp_path, monkeypatch):
    store = Store(tmp_path / "data")
    pid = add_post(store, "video")
    asset = store.root / "media" / "test.mp4"
    asset.parent.mkdir()
    asset.write_bytes(b"test-mp4-upload")
    store.execute("UPDATE posts SET asset=?,asset_revision=revision WHERE id=?", ("media/test.mp4", pid))
    approve(store, pid, True)
    client = meta_client(store, monkeypatch)
    store.set("reels_api", False)  # legacy /videos flow; the Reels flow has its own tests below
    return store, pid, client


@pytest.fixture
def store(tmp_path, monkeypatch):
    made = Store(tmp_path / "data")
    meta_client(made, monkeypatch)          # page id, graph version and a stand-in token
    return made


def make_ready_post(store, days=2):
    """A post that has passed every check and is waiting on the reviewer: media built, revision current.

    Later calls clone the first post's document, because add_post seeds one source and its URL is unique.
    """
    scheduled = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    first = store.rows("SELECT * FROM posts ORDER BY id LIMIT 1")
    if first:
        base = first[0]
        pid = store.execute("""INSERT INTO posts(document_id,title,body,slides,evidence,topic,kind,scheduled,created)
          VALUES (?,?,?,?,?,?,?,?,?)""",
                            (base["document_id"], base["title"], base["body"], base["slides"], base["evidence"],
                             f"topic for day {days}", "video", scheduled, now()))
    else:
        pid = add_post(store, "video")
        store.execute("UPDATE posts SET scheduled=? WHERE id=?", (scheduled, pid))
    asset = store.root / "media" / f"ready-{pid}.mp4"
    asset.parent.mkdir(exist_ok=True)
    asset.write_bytes(b"test-mp4-upload")
    store.execute("UPDATE posts SET asset=?,asset_revision=revision WHERE id=?", (f"media/ready-{pid}.mp4", pid))
    return pid


def remote_video(store, pid, state="ready", **changes):
    result = {"id": "789", "published": False, "status": {"video_status": state},
              "scheduled_publish_time": int(datetime.fromisoformat(store.post(pid)["scheduled"]).timestamp())}
    result.update(changes)
    return result


def test_upload_video_processing_then_confirm_without_reupload(video, monkeypatch):
    store, pid, client = video
    calls = []
    responses = iter([{"id": "789"}, remote_video(store, pid, "processing"),
                      remote_video(store, pid), remote_video(store, pid, published=True)])

    def request(method, url, **kwargs):
        calls.append((method, url))
        assert kwargs["headers"]["Authorization"] == "Bearer test-secret"
        assert "test-secret" not in url
        if method == "POST":
            assert url == "https://graph.facebook.com/v26.0/123/videos"
            assert kwargs["timeout"] == (10, 300)
            data = kwargs["data"]
            assert data["published"] == "false" and data["unpublished_content_type"] == "SCHEDULED"
            assert data["scheduled_publish_time"] == remote_video(store, pid)["scheduled_publish_time"]
            assert data["title"] == store.post(pid)["title"]
            assert store.post(pid)["body"] in data["description"]
            assert kwargs["files"]["source"][2] == "video/mp4"
            assert kwargs["files"]["source"][1].read() == b"test-mp4-upload"
            assert store.post(pid)["status"] == "sending"
        else:
            assert url.endswith("/789")
            assert kwargs["params"]["fields"] == "id,published,scheduled_publish_time,created_time,status"
        return Response(200, next(responses))

    monkeypatch.setattr("aic_page.publishing.requests.request", request)
    assert client.schedule(pid) == "video_processing"
    assert store.post(pid)["remote_id"] == "789"
    assert store.post(pid)["status"] == "uncertain"
    client.store = Store(store.root)  # Simulate a restart while Meta processes the video.
    with pytest.raises(WorkflowError, match="approval_required"):
        client.schedule(pid)
    assert client.reconcile(pid) == "scheduled"
    assert store.post(pid)["error"] is None
    assert client.reconcile(pid) == "published"
    assert sum(method == "POST" for method, _ in calls) == 1


@pytest.mark.parametrize("changes,error", [
    ({"scheduled_publish_time": "invalid"}, "meta_uncertain"),
    ({"scheduled_publish_time": None}, "meta_uncertain"),
    ({"published": "false"}, "meta_uncertain"),
    ({"id": "999"}, "meta_uncertain"),
    ({"status": {}}, "meta_uncertain"),
    ({"status": {"video_status": "error"}}, "video_processing_failed"),
])
def test_video_is_not_scheduled_without_valid_remote_confirmation(video, monkeypatch, changes, error):
    store, pid, client = video
    responses = iter([{"id": "789"}, remote_video(store, pid, **changes)])
    monkeypatch.setattr(client, "request", lambda *a, **k: next(responses))
    with pytest.raises(WorkflowError, match=error):
        client.schedule(pid)
    assert store.post(pid)["status"] == "uncertain"
    assert store.post(pid)["remote_id"] == "789"
    assert store.post(pid)["error"] == error


@pytest.mark.parametrize("failure", ["timeout", "permission", "invalid_id"])
def test_upload_failure_retains_lock_and_safe_diagnostics(video, monkeypatch, failure):
    store, pid, client = video
    calls = []
    def request(*args, **kwargs):
        calls.append(args)
        if failure == "timeout":
            raise requests.Timeout("test-secret")
        if failure == "permission":
            return Response(400, {"error": {"code": 200, "message": "test-secret"}})
        return Response(200, {"id": None})
    monkeypatch.setattr("aic_page.publishing.requests.request", request)
    with pytest.raises(WorkflowError) as caught:
        client.schedule(pid)
    if failure == "permission":
        assert isinstance(caught.value, MetaAPIError)
        assert caught.value.code == 200
    assert store.post(pid)["status"] == "uncertain"
    assert store.post(pid)["remote_id"] is None
    assert "test-secret" not in str(caught.value) + str(store.rows("SELECT * FROM events"))
    client.store = Store(store.root)
    with pytest.raises(WorkflowError, match="approval_required"):
        client.schedule(pid)
    assert len(calls) == 1


@pytest.mark.parametrize("guard", ["unapproved", "edited", "paused", "disabled", "too_soon", "expired"])
def test_video_preconditions_prevent_network(video, monkeypatch, guard):
    store, pid, client = video
    if guard == "unapproved":
        store.execute("UPDATE posts SET status='pending' WHERE id=?", (pid,))
    elif guard == "edited":
        post = store.post(pid)
        edit(store, pid, payload(post), post["scheduled"])
    elif guard == "paused":
        store.set("paused", True)
    elif guard == "disabled":
        store.set("meta_schedule_enabled", False)
    else:
        offset = 10 if guard == "too_soon" else -10
        store.execute("UPDATE posts SET scheduled=? WHERE id=?",
                      ((datetime.now(timezone.utc) + timedelta(minutes=offset)).isoformat(), pid))
    monkeypatch.setattr(client, "preflight", lambda: pytest.fail("Must block before Meta"))
    monkeypatch.setattr(client, "request", lambda *a, **k: pytest.fail("Must not upload"))
    with pytest.raises(WorkflowError):
        client.schedule(pid)


def test_manual_video_post_id_uses_post_fields(video, monkeypatch):
    store, pid, client = video
    store.execute("UPDATE posts SET remote_id='123_789',status='scheduled' WHERE id=?", (pid,))
    def request(method, path, **kwargs):
        assert kwargs["params"]["fields"] == "id,is_published,scheduled_publish_time,created_time"
        return {"id": "123_789", "is_published": True}
    monkeypatch.setattr(client, "request", request)
    assert client.reconcile(pid) == "published"


def test_calendar_offers_video_schedule_and_refreshes_status(video, monkeypatch):
    store, pid, _ = video
    monkeypatch.setenv("AUTOMATIONFACE_DATA_DIR", str(store.root))
    calls = []
    def schedule(client, post_id):
        calls.append(post_id)
        client.store.execute("UPDATE posts SET remote_id='789',status='uncertain',error='video_processing' WHERE id=?", (post_id,))
        return "video_processing"
    monkeypatch.setattr(Meta, "schedule", schedule)
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("calendar").run()
    for language in ("vi", "en", "ja"):
        app.sidebar.selectbox[0].set_value(language).run()
        assert not app.exception
        assert not app.button(key=f"schedule{pid}").disabled
    app.button(key=f"schedule{pid}").click().run()
    assert not app.exception
    assert calls == [pid]
    assert f"schedule{pid}" not in [button.key for button in app.button]
    assert app.button(key=f"sync{pid}")
    assert any("Meta" in warning.value for warning in app.warning)


def test_reel_flow_start_upload_finish_and_confirm(tmp_path, monkeypatch):
    store = Store(tmp_path / "data")
    pid = add_post(store, "video")
    asset = store.root / "media" / "test.mp4"
    asset.parent.mkdir()
    asset.write_bytes(b"reel-bytes")
    store.execute("UPDATE posts SET asset=?,asset_revision=revision WHERE id=?", ("media/test.mp4", pid))
    approve(store, pid, True)
    client = meta_client(store, monkeypatch)
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url))
        if method == "POST":
            data = kwargs["data"]
            if data["upload_phase"] == "start":
                return Response(200, {"video_id": "789", "upload_url": "https://rupload.facebook.com/video-upload/v26.0/789"})
            assert data["upload_phase"] == "finish" and data["video_id"] == "789"
            assert data["video_state"] == "SCHEDULED"
            assert store.post(pid)["remote_id"] == "789"
            assert data["scheduled_publish_time"] == remote_video(store, pid)["scheduled_publish_time"]
            return Response(200, {"success": True})
        return Response(200, remote_video(store, pid))

    def upload(url, **kwargs):
        assert url.startswith("https://rupload.facebook.com/") and kwargs["data"].read() == b"reel-bytes"
        assert kwargs["headers"]["Authorization"] == "OAuth test-secret"
        assert kwargs["headers"]["offset"] == "0" and kwargs["headers"]["file_size"] == "10"
        return Response(200, {"success": True})

    monkeypatch.setattr("aic_page.publishing.requests.request", request)
    monkeypatch.setattr("aic_page.publishing.requests.post", upload)
    assert client.schedule(pid) == "scheduled"
    assert store.post(pid)["remote_id"] == "789" and store.post(pid)["status"] == "scheduled"
    assert [u for m, u in calls if m == "POST"] == [f"https://graph.facebook.com/v26.0/123/video_reels"] * 2


def test_reel_upload_failure_keeps_id_and_never_finishes(tmp_path, monkeypatch):
    store = Store(tmp_path / "data")
    pid = add_post(store, "video")
    asset = store.root / "media" / "test.mp4"
    asset.parent.mkdir()
    asset.write_bytes(b"reel-bytes")
    store.execute("UPDATE posts SET asset=?,asset_revision=revision WHERE id=?", ("media/test.mp4", pid))
    approve(store, pid, True)
    client = meta_client(store, monkeypatch)
    phases = []

    def request(method, url, **kwargs):
        phases.append(kwargs["data"]["upload_phase"])
        return Response(200, {"video_id": "789", "upload_url": "https://rupload.facebook.com/video-upload/v26.0/789"})

    monkeypatch.setattr("aic_page.publishing.requests.request", request)
    monkeypatch.setattr("aic_page.publishing.requests.post", lambda *a, **k: Response(500, {}))
    with pytest.raises(WorkflowError, match="meta_uncertain"):
        client.schedule(pid)
    assert phases == ["start"] and store.post(pid)["status"] == "uncertain" and store.post(pid)["remote_id"] == "789"


def test_reel_upload_url_must_be_meta_upload_host(tmp_path, monkeypatch):
    store = Store(tmp_path / "data")
    pid = add_post(store, "video")
    asset = store.root / "media" / "test.mp4"
    asset.parent.mkdir()
    asset.write_bytes(b"x")
    store.execute("UPDATE posts SET asset=?,asset_revision=revision WHERE id=?", ("media/test.mp4", pid))
    approve(store, pid, True)
    client = meta_client(store, monkeypatch)
    monkeypatch.setattr("aic_page.publishing.requests.request",
                        lambda *a, **k: Response(200, {"video_id": "789", "upload_url": "https://evil.example/upload"}))
    monkeypatch.setattr("aic_page.publishing.requests.post", lambda *a, **k: pytest.fail("token must not be sent"))
    with pytest.raises(WorkflowError, match="meta_uncertain"):
        client.schedule(pid)


def test_one_press_approves_everything_and_schedules_each_one(store, monkeypatch):
    """The review screen's single button: approve the lot, then hand each approved post to Facebook."""
    from aic_page.publishing import approve_and_schedule
    store.set("meta_schedule_enabled", True)
    ids = [make_ready_post(store, days=2), make_ready_post(store, days=3), make_ready_post(store, days=4)]
    sent, seen = [], []
    monkeypatch.setattr("aic_page.publishing.Meta.preflight", lambda self: {"id": "1", "name": "Page"})
    monkeypatch.setattr("aic_page.publishing.Meta.schedule", lambda self, pid: sent.append(pid))
    result = approve_and_schedule(store, ids, True, lambda done, total: seen.append((done, total)))
    assert (result["approved"], result["sent"], result["failed"]) == (3, 3, 0)
    assert sent == ids and seen == [(1, 3), (2, 3), (3, 3)]
    assert all(store.post(pid)["status"] == "approved" for pid in ids)


def test_the_batch_refuses_without_the_review_tick(store):
    from aic_page.publishing import approve_and_schedule
    with pytest.raises(WorkflowError, match="review_required"):
        approve_and_schedule(store, [make_ready_post(store)], False)


def test_a_dead_token_still_approves_but_uploads_nothing(store, monkeypatch):
    """No point pushing four videos at a token Facebook has already rejected once."""
    from aic_page.generation import WorkflowError as Error
    from aic_page.publishing import approve_and_schedule
    store.set("meta_schedule_enabled", True)
    ids = [make_ready_post(store, days=2), make_ready_post(store, days=3)]
    attempts = []
    monkeypatch.setattr("aic_page.publishing.Meta.preflight",
                        lambda self: (_ for _ in ()).throw(Error("meta_token_expired")))
    monkeypatch.setattr("aic_page.publishing.Meta.schedule", lambda self, pid: attempts.append(pid))
    result = approve_and_schedule(store, ids, True)
    assert (result["approved"], result["sent"]) == (2, 0)
    assert attempts == [], "the token was already known to be dead"
    assert "meta_token_expired" in result["issues"]
    assert all(store.post(pid)["status"] == "approved" for pid in ids)


def test_one_post_that_cannot_be_approved_does_not_stop_the_others(store, monkeypatch):
    from aic_page.publishing import approve_and_schedule
    store.set("meta_schedule_enabled", True)
    good, bad = make_ready_post(store, days=2), make_ready_post(store, days=3)
    store.execute("UPDATE posts SET asset=NULL,asset_revision=NULL WHERE id=?", (bad,))   # media missing
    sent = []
    monkeypatch.setattr("aic_page.publishing.Meta.preflight", lambda self: {"id": "1", "name": "Page"})
    monkeypatch.setattr("aic_page.publishing.Meta.schedule", lambda self, pid: sent.append(pid))
    result = approve_and_schedule(store, [good, bad], True)
    assert (result["approved"], result["sent"], result["failed"]) == (1, 1, 1)
    assert sent == [good] and "media_required" in result["issues"]
    assert store.post(bad)["status"] == "pending" and store.post(bad)["error"] == "media_required"


def test_with_meta_switched_off_the_button_only_approves(store):
    from aic_page.publishing import approve_and_schedule
    store.set("meta_schedule_enabled", False)
    ids = [make_ready_post(store, days=2)]
    result = approve_and_schedule(store, ids, True)
    assert (result["approved"], result["sent"]) == (1, 0)
    assert result["issues"] == ["schedule_disabled"]
    assert store.post(ids[0])["status"] == "approved"


def test_one_press_asks_facebook_about_every_unsettled_post(store, monkeypatch):
    """A week of Reels all finish processing together, so they should be checked together."""
    from aic_page.generation import WorkflowError as Error
    from aic_page.publishing import reconcile_many
    ids = [make_ready_post(store, days=2), make_ready_post(store, days=3), make_ready_post(store, days=4)]
    answers = {ids[0]: "scheduled", ids[1]: "video_processing"}
    seen = []

    def reconcile(self, pid):
        if pid not in answers:
            raise Error("meta_uncertain")
        return answers[pid]

    monkeypatch.setattr("aic_page.publishing.Meta.reconcile", reconcile)
    result = reconcile_many(store, ids, lambda done, total: seen.append((done, total)))
    assert (result["ok"], result["failed"]) == (2, 1)
    assert result["statuses"] == {ids[0]: "scheduled", ids[1]: "video_processing"}
    assert result["issues"] == ["meta_uncertain"] and seen == [(1, 3), (2, 3), (3, 3)]


def test_reconcile_batch_reports_a_bad_configuration_once(store, monkeypatch):
    from aic_page.publishing import reconcile_many
    store.set("page_id", "")                       # Meta() refuses to build at all
    result = reconcile_many(store, [1, 2, 3])
    assert result == {"ok": 0, "failed": 3, "issues": ["meta_config"], "statuses": {}}


def test_a_time_moved_on_facebook_replaces_the_stored_one(video, monkeypatch):
    """The user moved four Reels forward in Business Suite; the tool has to follow, not complain."""
    store, pid, client = video
    original = store.post(pid)["scheduled"]
    moved = datetime.now(timezone.utc) + timedelta(days=1, hours=7)
    replies = iter([{"id": "789"},
                    remote_video(store, pid, scheduled_publish_time=int(moved.timestamp()))])
    monkeypatch.setattr(client, "request", lambda *a, **k: next(replies))
    assert client.schedule(pid) == "scheduled"
    post = store.post(pid)
    assert datetime.fromisoformat(post["scheduled"]) == moved.replace(microsecond=0)
    assert post["status"] == "scheduled" and post["error"] is None
    trail = store.rows("SELECT details FROM events WHERE post_id=? AND action='schedule_adopted'", (pid,))
    assert len(trail) == 1 and trail[0]["details"] == f"{original} -> {moved.replace(microsecond=0).isoformat()}"


def test_a_time_that_barely_moved_is_left_alone(video, monkeypatch):
    """Meta rounds to the second, so a few seconds of drift is not a change worth recording."""
    store, pid, client = video
    original = store.post(pid)["scheduled"]
    near = int(datetime.fromisoformat(original).timestamp()) + 30
    replies = iter([{"id": "789"}, remote_video(store, pid, scheduled_publish_time=near)])
    monkeypatch.setattr(client, "request", lambda *a, **k: next(replies))
    assert client.schedule(pid) == "scheduled"
    assert store.post(pid)["scheduled"] == original
    assert not store.rows("SELECT id FROM events WHERE post_id=? AND action='schedule_adopted'", (pid,))


def test_adopting_a_time_another_post_already_holds_is_refused(video, monkeypatch):
    """Two posts on the same minute would be indistinguishable in the calendar, so say so instead."""
    store, pid, client = video
    original = store.post(pid)["scheduled"]
    # UNIQUE(scheduled) compares the stored text, and an adopted time is written to the second, so the
    # post already holding the slot has to be stored the same way for this to be a real collision.
    taken = (datetime.now(timezone.utc) + timedelta(days=6)).replace(microsecond=0)
    other = make_ready_post(store, days=6)
    store.execute("UPDATE posts SET scheduled=? WHERE id=?", (taken.isoformat(), other))
    replies = iter([{"id": "789"}, remote_video(store, pid, scheduled_publish_time=int(taken.timestamp()))])
    monkeypatch.setattr(client, "request", lambda *a, **k: next(replies))
    with pytest.raises(WorkflowError, match="slot_occupied"):
        client.schedule(pid)
    assert store.post(pid)["scheduled"] == original      # nothing half-written
    assert store.post(pid)["remote_id"] == "789"


def test_a_published_post_shows_when_it_actually_went_out(video, monkeypatch):
    """Facebook drops the scheduled time once a post is live, so the calendar kept showing a plan."""
    store, pid, client = video
    went_out = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(microsecond=0)
    replies = iter([{"id": "789"},
                    remote_video(store, pid, published=True, scheduled_publish_time=None,
                                 created_time=went_out.strftime("%Y-%m-%dT%H:%M:%S+0000"))])
    monkeypatch.setattr(client, "request", lambda *a, **k: next(replies))
    assert client.schedule(pid) == "published"
    post = store.post(pid)
    assert post["status"] == "published"
    assert datetime.fromisoformat(post["scheduled"]) == went_out
    trail = store.rows("SELECT details FROM events WHERE post_id=? AND action='schedule_adopted'", (pid,))
    assert len(trail) == 1 and trail[0]["details"].endswith(went_out.isoformat())


def test_an_unreadable_published_time_does_not_fail_the_check(video, monkeypatch):
    """The time is only a label by then; the post is live either way and that is the answer that matters."""
    store, pid, client = video
    original = store.post(pid)["scheduled"]
    replies = iter([{"id": "789"},
                    remote_video(store, pid, published=True, scheduled_publish_time=None, created_time="not a time")])
    monkeypatch.setattr(client, "request", lambda *a, **k: next(replies))
    assert client.schedule(pid) == "published"
    assert store.post(pid)["scheduled"] == original
    assert store.post(pid)["status"] == "published"


@pytest.mark.parametrize("value,expected", [
    (1790247600, 1790247600), ("1790247600", 1790247600),
    ("2026-09-24T02:48:00+0000", 1790218080), ("2026-09-24T02:48:00+00:00", 1790218080),
    (None, None), ("not a time", None), ([], None)])
def test_remote_time_reads_both_shapes_facebook_sends(value, expected):
    from aic_page.publishing import Meta
    assert Meta.remote_time(value) == expected
    if expected is None and value is not None:
        with pytest.raises(WorkflowError, match="meta_uncertain"):
            Meta.remote_time(value, strict=True)


def test_a_scheduled_post_keeps_being_asked_about_until_it_is_out(store):
    """A scheduled post can be moved, or published early, in Business Suite at any moment."""
    from aic_page.publishing import unsettled
    ids = [make_ready_post(store, days=n) for n in (2, 3, 4, 5)]
    for pid, status in zip(ids, ("uncertain", "scheduled", "published", "approved")):
        store.execute("UPDATE posts SET status=?,remote_id=? WHERE id=?", (status, f"90{pid}", pid))
    store.execute("UPDATE posts SET remote_id=NULL WHERE id=?", (ids[3],))     # never sent
    assert unsettled(store) == [ids[0], ids[1]]      # published has nothing left to say; unsent, nothing yet
