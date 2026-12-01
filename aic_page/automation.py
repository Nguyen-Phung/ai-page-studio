"""Unattended weekly cycle: collect -> draft -> build media -> optional auto-approve -> schedule -> reconcile -> alert."""
import logging
from datetime import date, datetime, timedelta, timezone

import requests

from .credentials import get_secret
from .drive_import import import_day
from .generation import WorkflowError
from .housekeeping import prune_media
from .media import build_media
from .insights import collect as collect_insights
from .publishing import Meta, unsettled
from .sources import collect
from .storage import Store, now
from .workflow import approve, generate_week

LOG = logging.getLogger(__name__)
BUILD_LIMIT = 4  # media builds per run; each video takes about a minute
MIN_BUFFER_DAYS = 3


def notify(store: Store, message: str):
    """Always logged; also sent to Telegram when a 'BOT_TOKEN:CHAT_ID' secret is stored."""
    LOG.warning(message)
    store.execute("INSERT INTO events(post_id,action,details,created) VALUES (NULL,'automation',?,?)", (message[:900], now()))
    try:
        token, _, chat = get_secret("telegram").rpartition(":")
        if token and chat:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": f"[AutomationFace] {message}"[:3900]}, timeout=15)
    except Exception:  # alerting must never crash the run, and never leak the bot token
        LOG.warning("Telegram notification failed")


def _step(report: dict, name: str, action):
    try:
        return action()
    except WorkflowError as exc:
        report["problems"].append(f"{name}: {exc}")
    except Exception as exc:  # one failing step (network, disk) must not stop the later ones
        report["problems"].append(f"{name}: {type(exc).__name__}")
    return None


def next_mondays(today: date, count: int = 2) -> list[date]:
    first = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
    return [first + timedelta(days=7 * i) for i in range(count)]


def run_cycle(store: Store, today: date | None = None, generator=None) -> dict:
    report = {"created": 0, "imported": 0, "pruned": 0, "built": 0, "approved": 0, "scheduled": 0, "confirmed": 0,
              "measured": 0, "problems": []}
    if store.setting("paused", False):
        report["problems"].append("paused")
        return report
    today = today or date.today()
    meta = None
    if store.setting("meta_schedule_enabled", False):
        meta = _step(report, "meta_config", lambda: Meta(store))
        if meta and _step(report, "meta_token", meta.preflight) is None:
            meta = None  # token or Page problem: do not attempt to send anything this run
    # The day's own posts come first, and are sent before anything slow runs. They are already written and
    # approved and the first goes out at 09:00, while everything below takes minutes: collecting seventy-odd
    # sources, then drafting two weeks of video on the dearer model. Facebook takes a scheduled post no closer
    # than twenty minutes ahead, so a 09:00 post still waiting its turn at the end of that would be too late.
    if store.setting("drive_import_enabled", False):
        brought = _step(report, "drive import", lambda: import_day(store, today))
        if brought:
            report["imported"] = brought["created"]
            report["problems"] += [f"drive import: {issue}" for issue in brought["issues"]]
            for post_id in brought["ids"] if meta else []:
                if _step(report, f"schedule #{post_id}", lambda p=post_id: meta.schedule(p)):
                    report["scheduled"] += 1
    _step(report, "collect", lambda: collect(store))
    for monday in next_mondays(today, int(store.setting("weeks_ahead", 2))):
        for kind in store.setting("weekly_kinds", ["video", "image"]):
            result = _step(report, f"generate {kind} {monday}",
                           lambda m=monday, k=kind: generate_week(store, m, generator, kind=k))
            if result:
                report["created"] += result["created"]
                report["problems"] += [f"generate {kind} {monday}: {issue}" for issue in result["issues"]]
    pending = [p for p in store.rows("SELECT * FROM posts WHERE status IN ('pending','error') ORDER BY scheduled")
               if p["asset_revision"] != p["revision"]][:BUILD_LIMIT]
    for post in pending:
        if _step(report, f"media #{post['id']}", lambda p=post: build_media(store, p["id"])):
            report["built"] += 1
    if store.setting("auto_approve", False):
        # A waiting period leaves time to review and edit; any edit resets approval anyway.
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=int(store.setting("auto_approve_hours", 24)))).isoformat()
        for post in store.rows("SELECT * FROM posts WHERE status='pending' AND asset_revision=revision AND created<=?", (cutoff,)):
            _step(report, f"approve #{post['id']}", lambda p=post: approve(store, p["id"], True))
            report["approved"] += store.post(post["id"])["status"] == "approved"
    if meta:
        early, late = datetime.now(timezone.utc) + timedelta(minutes=25), datetime.now(timezone.utc) + timedelta(days=27)
        for post in store.rows("SELECT * FROM posts WHERE status='approved' AND remote_id IS NULL ORDER BY scheduled"):
            if early < datetime.fromisoformat(post["scheduled"]) < late:
                if _step(report, f"schedule #{post['id']}", lambda p=post: meta.schedule(p["id"])):
                    report["scheduled"] += 1
        # Every sent post that is not confirmed published, so a schedule moved in Business Suite is picked
        # up on the next run rather than after its old time has already passed.
        for post_id in unsettled(store):
            if _step(report, f"reconcile #{post_id}", lambda p=post_id: meta.reconcile(p)):
                report["confirmed"] += 1
        # Reading performance costs nothing and the numbers move for a few days, so ask every run.
        measured = _step(report, "insights", lambda: collect_insights(store))
        if measured:
            report["measured"] = measured["ok"]
            report["problems"] += [f"insights: {issue}" for issue in measured["issues"]]
    # After reconcile, so a post whose time Facebook has just corrected is judged on the corrected time.
    freed = _step(report, "prune media", lambda: prune_media(store))
    if freed:
        report["pruned"] = freed["posts"]
    last = store.rows("SELECT MAX(scheduled) AS last FROM posts WHERE status IN ('approved','scheduled') AND scheduled>?", (now(),))[0]["last"]
    if not last or datetime.fromisoformat(last) < datetime.now(timezone.utc) + timedelta(days=MIN_BUFFER_DAYS):
        report["problems"].append(f"buffer_low: under {MIN_BUFFER_DAYS} days of approved or scheduled posts")
    review = store.rows("SELECT COUNT(*) AS n FROM posts WHERE status='pending' AND asset_revision=revision")[0]["n"]
    summary = (f"created {report['created']}, media {report['built']}, approved {report['approved']}, "
               f"scheduled {report['scheduled']}, confirmed {report['confirmed']}, "
               f"measured {report['measured']}, awaiting review {review}")
    if report["problems"]:
        notify(store, "Needs attention: " + "; ".join(report["problems"][:8]) + " | " + summary)
    elif report["created"] or report["scheduled"] or report["approved"]:
        notify(store, "OK: " + summary)
    return report
