from datetime import date, datetime, timedelta, timezone

import pytest

from aic_page import automation
from aic_page.automation import next_mondays, run_cycle
from aic_page.generation import WorkflowError
from aic_page.media import build_media
from aic_page.storage import Store
from aic_page.workflow import approve
from test_workflow import add_post


class FakeMeta:
    instances = []

    def __init__(self, store):
        self.store, self.sent, self.fail_token = store, [], False
        FakeMeta.instances.append(self)

    def preflight(self):
        if self.fail_token:
            raise WorkflowError("meta_token_invalid")
        return {"id": "123"}

    def schedule(self, post_id):
        self.sent.append(post_id)
        self.store.execute("UPDATE posts SET status='scheduled',remote_id='555' WHERE id=?", (post_id,))
        return "scheduled"

    def reconcile(self, post_id):
        return "published"


@pytest.fixture
def cycle(tmp_path, monkeypatch):
    store = Store(tmp_path / "data")
    FakeMeta.instances.clear()
    monkeypatch.setattr(automation, "Meta", FakeMeta)
    monkeypatch.setattr(automation, "collect", lambda s: {"ok": 1, "failed": 0})
    monkeypatch.setattr(automation, "generate_week", lambda s, m, g=None: {"created": 0, "skipped": 0, "issues": []})
    monkeypatch.setattr(automation, "get_secret", lambda name: "")
    store.set("meta_schedule_enabled", True)
    return store


def test_next_mondays_are_future_mondays():
    assert next_mondays(date(2026, 9, 21), 2) == [date(2026, 9, 28), date(2026, 10, 5)]
    assert next_mondays(date(2026, 9, 23), 1) == [date(2026, 9, 28)]


def test_pending_post_is_built_but_not_approved_without_opt_in(cycle):
    pid = add_post(cycle)
    report = run_cycle(cycle)
    post = cycle.post(pid)
    assert report["built"] == 1 and post["status"] == "pending" and post["asset_revision"] == post["revision"]
    assert FakeMeta.instances[0].sent == []


def test_auto_approve_waits_then_schedules(cycle):
    pid = add_post(cycle)
    build_media(cycle, pid)
    cycle.set("auto_approve", True)
    assert run_cycle(cycle)["approved"] == 0  # still inside the review window
    cycle.execute("UPDATE posts SET created=? WHERE id=?", ((datetime.now(timezone.utc) - timedelta(days=2)).isoformat(), pid))
    report = run_cycle(cycle)
    assert report["approved"] == 1 and report["scheduled"] == 1
    assert cycle.post(pid)["status"] == "scheduled"


def test_invalid_token_blocks_sending_and_reports(cycle, monkeypatch):
    pid = add_post(cycle)
    build_media(cycle, pid)
    approve(cycle, pid, True)
    monkeypatch.setattr(FakeMeta, "preflight", lambda self: (_ for _ in ()).throw(WorkflowError("meta_token_invalid")))
    report = run_cycle(cycle)
    assert report["scheduled"] == 0 and any("meta_token_invalid" in p for p in report["problems"])
    assert cycle.post(pid)["status"] == "approved"


def test_paused_does_nothing(cycle):
    cycle.set("paused", True)
    assert run_cycle(cycle)["problems"] == ["paused"]
    assert not FakeMeta.instances


def test_failing_step_does_not_stop_later_steps(cycle, monkeypatch):
    def broken(store):
        raise RuntimeError("network down")
    monkeypatch.setattr(automation, "collect", broken)
    pid = add_post(cycle)
    report = run_cycle(cycle)
    assert any(p.startswith("collect") for p in report["problems"]) and report["built"] == 1


def test_low_buffer_is_reported(cycle):
    report = run_cycle(cycle)
    assert any(p.startswith("buffer_low") for p in report["problems"])


def test_the_days_posts_are_imported_and_sent_before_anything_slow_runs(cycle, monkeypatch):
    """The 09:00 post must go to Facebook at least twenty minutes ahead. Collecting seventy sources and drafting
    two weeks of video come first in the old order, and could easily eat that margin on a morning that also had
    a week to write - the post then missed its window and only the next day's run could have noticed."""
    order = []
    monkeypatch.setattr(automation, "collect", lambda s: order.append("collect") or {"ok": 1, "failed": 0})
    monkeypatch.setattr(automation, "generate_week",
                        lambda s, m, g=None, kind="video": order.append("generate") or
                        {"created": 0, "skipped": 0, "issues": []})

    def fake_import(store, day):
        order.append("import")
        ids = []
        for hour in (9, 11):
            ids.append(store.execute("""INSERT INTO posts(document_id,title,body,slides,evidence,topic,kind,scheduled,
              created,status,revision,approved_revision,asset,asset_revision) VALUES (NULL,'t','b','[]','[]',?,
              'image',?,?,'approved',1,1,'media/x/card.png',1)""",
                                     (f"AI-{hour}", (datetime.now(timezone.utc) + timedelta(hours=hour)).isoformat(),
                                      datetime.now(timezone.utc).isoformat())))
        return {"created": 2, "skipped": 0, "failed": 0, "issues": ["import_slot_passed"], "ids": ids}

    monkeypatch.setattr(automation, "import_day", fake_import)
    original = FakeMeta.schedule
    monkeypatch.setattr(FakeMeta, "schedule",
                        lambda self, post_id: order.append(f"send {post_id}") or original(self, post_id))
    cycle.set("drive_import_enabled", True)
    report = run_cycle(cycle)
    assert order[0] == "import" and order[1:3] == ["send 1", "send 2"], order
    assert order.index("collect") > order.index("send 2") and order.index("generate") > order.index("collect")
    assert report["imported"] == 2 and report["scheduled"] >= 2
    assert "drive import: import_slot_passed" in report["problems"]


def test_nothing_is_sent_when_the_facebook_token_is_bad_but_the_posts_are_still_imported(cycle, monkeypatch):
    sent = []
    monkeypatch.setattr(automation, "import_day", lambda s, d: {"created": 1, "skipped": 0, "failed": 0,
                                                                "issues": [], "ids": [7]})
    monkeypatch.setattr(FakeMeta, "preflight", lambda self: (_ for _ in ()).throw(WorkflowError("meta_token_invalid")))
    monkeypatch.setattr(FakeMeta, "schedule", lambda self, post_id: sent.append(post_id))
    cycle.set("drive_import_enabled", True)
    report = run_cycle(cycle)
    assert sent == [] and report["imported"] == 1
    assert any("meta_token" in problem for problem in report["problems"])


def test_a_disabled_import_does_not_touch_drive(cycle, monkeypatch):
    monkeypatch.setattr(automation, "import_day", lambda *a: pytest.fail("Drive was read though it is switched off"))
    run_cycle(cycle)


def test_the_system_is_held_awake_for_the_run_and_released_afterwards(monkeypatch):
    """A laptop woken at 08:00 will sleep again as soon as it looks idle, and a run waiting on the network does
    not look busy. Half a cycle done and the machine asleep again leaves a week half drafted."""
    from aic_page import keepawake

    calls = []
    monkeypatch.setattr(keepawake, "_set", lambda flags: calls.append(flags) or 1)
    with keepawake.keep_awake():
        assert calls == [keepawake.ES_CONTINUOUS | keepawake.ES_SYSTEM_REQUIRED]
    assert calls[-1] == keepawake.ES_CONTINUOUS, "the hold was never released, so the laptop could not sleep again"


def test_the_hold_is_released_even_when_the_run_blows_up(monkeypatch):
    from aic_page import keepawake

    calls = []
    monkeypatch.setattr(keepawake, "_set", lambda flags: calls.append(flags) or 1)
    with pytest.raises(RuntimeError):
        with keepawake.keep_awake():
            raise RuntimeError("the cycle failed")
    assert calls[-1] == keepawake.ES_CONTINUOUS


def test_failing_to_ask_for_wakefulness_does_not_stop_the_run(monkeypatch):
    from aic_page import keepawake

    def broken(flags):
        raise OSError("no such API here")

    monkeypatch.setattr(keepawake, "_set", broken)
    ran = []
    with keepawake.keep_awake():
        ran.append(True)
    assert ran == [True]
