"""What each published post actually did, read back from Facebook.

The tool used to stop at publishing, so every idea for improving a post - a different hook, a different
hour, a dearer model - could only be argued, never settled. Everything needed to settle them was already
stored beside each post: its format, its theme, its source, the model that wrote it. This fetches the one
missing half.

Two things had to be found out by asking rather than assumed, and both were wrong on the first attempt:

A Reel is uploaded as a video and comes back with a video id, but Facebook answers insight questions about
the *post* that wraps it. Asked about the video id, it refuses with a permission error - which reads like a
missing scope and is really a wrong object. The post id is fetched once from the video and kept.

Metric names change, differ by post type, and one bad name makes Graph refuse the whole request, so a fixed
list would take the good metrics down with it. The names below are candidates: the first fetch finds out
which ones this Page answers for, remembers them, and reports the rest instead of hiding them.
"""
import logging
from datetime import datetime, timedelta, timezone

from .generation import WorkflowError
from .publishing import Meta, MetaAPIError
from .storage import Store, now

LOG = logging.getLogger(__name__)

# Candidate metrics vary by post type and provider support.
CANDIDATES = {
    "photo": ["post_clicks", "post_reactions_by_type_total"],
    "video": ["post_video_views", "post_video_avg_time_watched", "post_video_view_time",
              "blue_reels_play_count", "post_reactions_by_type_total", "post_clicks"],
}
FRESH_DAYS = 30      # a post's numbers move for a few days and then settle; older ones are not re-asked


def kind_of(post: dict) -> str:
    """Which family of metrics a post takes: a Reel upload returns a bare video id, a photo post an id pair."""
    return "video" if post["kind"] == "video" and "_" not in str(post["remote_id"]) else "photo"


def insight_id(store: Store, meta: Meta, post: dict) -> str:
    """The id Facebook answers insight questions about.

    A photo post already has one. A Reel does not: uploading returns a video id, and asking that for
    insights is refused as a permission problem when the real trouble is that it is the wrong object. The
    post that wraps the video is one extra read, so it is fetched once and kept.
    """
    if post.get("insight_id"):
        return post["insight_id"]
    remote = str(post["remote_id"])
    if "_" in remote:
        resolved = remote
    else:
        answer = meta.request("GET", remote, params={"fields": "post_id"})
        wrapper = answer.get("post_id")
        if not wrapper:
            raise WorkflowError("insight_post_missing")
        resolved = str(wrapper) if "_" in str(wrapper) else f"{meta.page}_{wrapper}"
    store.execute("UPDATE posts SET insight_id=? WHERE id=?", (resolved, post["id"]))
    return resolved


def learned(store: Store, kind: str) -> list[str] | None:
    remembered = store.setting("insight_metrics", {}) or {}
    names = remembered.get(kind)
    return list(names) if isinstance(names, list) else None


def remember(store: Store, kind: str, names: list[str]):
    remembered = dict(store.setting("insight_metrics", {}) or {})
    remembered[kind] = names
    store.set("insight_metrics", remembered)


def values_in(payload: dict) -> dict:
    """Pull {name: number} out of an insights reply, ignoring anything that is not a plain number.

    Meta returns a list of metrics, each with a list of period values; some carry a breakdown dict rather
    than a figure. A breakdown is not something this tool can chart, so it is skipped rather than flattened
    into a number that would mean nothing.
    """
    found = {}
    for entry in payload.get("data") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        readings = entry.get("values")
        if not isinstance(readings, list) or not readings:
            continue
        value = readings[-1].get("value") if isinstance(readings[-1], dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        found[str(entry["name"])] = float(value)
    return found


def ask(meta: Meta, target: str, names: list[str]) -> dict:
    return values_in(meta.request("GET", f"{target}/insights", params={"metric": ",".join(names)}))


def discover(meta: Meta, target: str, names: list[str]) -> tuple[dict, list[str]]:
    """Ask for everything at once; if Graph refuses, find out one at a time which names it accepts.

    Returns the readings and the names that worked, so the caller can stop asking for the rest.
    """
    try:
        return ask(meta, target, names), list(names)
    except (MetaAPIError, WorkflowError):
        pass
    readings, usable = {}, []
    for name in names:
        try:
            one = ask(meta, target, [name])
        except (MetaAPIError, WorkflowError):
            LOG.info("Insight metric refused: %s", name)
            continue
        readings.update(one)
        usable.append(name)
    return readings, usable


def due(store: Store) -> list[dict]:
    """Published posts recent enough that their numbers may still be moving."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=FRESH_DAYS)).isoformat()
    return store.rows("""SELECT * FROM posts WHERE status='published' AND remote_id IS NOT NULL
      AND scheduled>=? ORDER BY scheduled DESC""", (cutoff,))


def store_readings(store: Store, post_id: int, readings: dict):
    stamp = now()
    for metric, value in readings.items():
        store.execute("""INSERT INTO post_metrics(post_id,metric,value,fetched) VALUES (?,?,?,?)
          ON CONFLICT(post_id,metric) DO UPDATE SET value=excluded.value,fetched=excluded.fetched""",
                      (post_id, metric, value, stamp))


def collect(store: Store, posts: list[dict] | None = None, on_progress=None) -> dict:
    """Fetch and store what Facebook reports for each post, carrying on past any that fail."""
    result = {"ok": 0, "failed": 0, "metrics": 0, "issues": [], "unavailable": {}}
    targets = due(store) if posts is None else posts
    if not targets:
        return result
    try:
        meta = Meta(store)
    except WorkflowError as exc:
        return {**result, "failed": len(targets), "issues": [str(exc)]}
    for index, post in enumerate(targets, 1):
        kind = kind_of(post)
        names = learned(store, kind)
        try:
            target = insight_id(store, meta, post)
            if names is None:
                readings, usable = discover(meta, target, CANDIDATES[kind])
                remember(store, kind, usable)
                missing = [n for n in CANDIDATES[kind] if n not in usable]
                if missing:
                    result["unavailable"][kind] = missing
            elif names:
                readings = ask(meta, target, names)
            else:
                readings = {}          # nothing this Page answers for; asking again would only waste a call
            store_readings(store, post["id"], readings)
            result["ok"] += 1
            result["metrics"] += len(readings)
        except (MetaAPIError, WorkflowError) as exc:
            result["failed"] += 1
            result["issues"].append(str(exc))
        if on_progress:
            on_progress(index, len(targets))
    result["issues"] = list(dict.fromkeys(result["issues"]))
    return result


def readings_for(store: Store, days: int = FRESH_DAYS) -> dict[int, dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = store.rows("""SELECT m.post_id, m.metric, m.value FROM post_metrics m
      JOIN posts p ON p.id=m.post_id WHERE p.scheduled>=?""", (cutoff,))
    by_post: dict[int, dict] = {}
    for row in rows:
        by_post.setdefault(row["post_id"], {})[row["metric"]] = row["value"]
    return by_post


HEADLINE = {"video": ["post_video_views", "blue_reels_play_count", "post_video_view_time"],
            "photo": ["post_clicks", "post_reactions_by_type_total"]}


def headline(post_kind: str, readings: dict) -> float | None:
    """The one number worth ranking a post by, whichever of the likely names came back.

    None when none of them did. This used to fall back to whatever metric happened to be first in the dict,
    which quietly averaged numbers that measure different things: one post contributing `post_clicks` (tens)
    and another `post_video_view_time` (hundreds of thousands of milliseconds) landed in the same column of
    the Reports table as if they were comparable. A post with nothing comparable is counted as unmeasured -
    the table already shows how many posts a figure rests on, so saying "no number yet" costs nothing and
    inventing one costs the whole comparison.
    """
    for name in HEADLINE["video" if post_kind == "video" else "photo"]:
        if name in readings:
            return readings[name]
    return None


def by_dimension(store: Store, dimension, days: int = FRESH_DAYS) -> list[dict]:
    """Group published posts by some attribute and show what they did.

    `dimension` takes a post row and returns the label to group it under. Every row carries its post count,
    because a difference between two groups of one post each is not a difference, and the table has to say
    so rather than leave the reader to notice.
    """
    readings = readings_for(store, days)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    groups: dict[str, list[float]] = {}
    counted: dict[str, int] = {}
    for post in store.rows("SELECT * FROM posts WHERE status='published' AND scheduled>=?", (cutoff,)):
        label = dimension(post)
        if label is None:
            continue
        counted[label] = counted.get(label, 0) + 1
        score = headline(post["kind"], readings.get(post["id"], {}))
        if score is not None:
            groups.setdefault(label, []).append(score)
    rows = []
    for label, count in sorted(counted.items()):
        scores = groups.get(label, [])
        rows.append({"label": label, "posts": count, "measured": len(scores),
                     "average": round(sum(scores) / len(scores), 1) if scores else None,
                     "best": round(max(scores), 1) if scores else None})
    return sorted(rows, key=lambda row: -(row["average"] or 0))
