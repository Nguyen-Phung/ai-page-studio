"""Clearing out the pictures and videos of posts that went out long ago.

Every post keeps its rendered media on disk until it is sent. After that the copy on Facebook is the one that
matters, and the local one only costs space: five pictures a day at about 2 MB each is close to 4 GB a year
before a single video is counted.

What is deleted is deliberately narrow, because a file removed by mistake cannot be brought back:

  - only posts whose status is "published" AND that carry a Facebook id - a post that is merely scheduled,
    or sent and not yet confirmed, may still be reconciled or have to be sent again, and keeps its files;
  - only once the post's schedule is more than the keep-days in the past, measured on the time Facebook
    reports (the tool adopts it on reconcile), not the time the tool first planned;
  - only folders named exactly like the ones this tool creates for that post, inside the media directory.
    The shared voice cache and every other post's folder are never matched, and a symlink is never followed.

The post row stays, with its text, its Facebook id and its metrics, so History and Reports are unchanged.
Only the pointer to the file is cleared, and an event records how much came back.
"""
import re
import shutil
from datetime import datetime, timedelta, timezone

from .storage import Store

KEEP_SETTING = "media_keep_days"
DEFAULT_KEEP_DAYS = 30
# A typo in the setting must not be able to wipe media that was posted this morning.
MIN_KEEP_DAYS = 7


def keep_days(store: Store) -> int:
    try:
        days = int(store.setting(KEEP_SETTING, DEFAULT_KEEP_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_KEEP_DAYS
    return max(MIN_KEEP_DAYS, days)


def folder_size(path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file() and not item.is_symlink())


def folders_of(store: Store, post_id: int) -> list:
    """The media folders this tool made for one post, and nothing else.

    Matched by the exact name the tool gives them - the post id, the revision, twelve hex characters - so a
    folder that merely starts with the same digits, such as another post's, is not caught.
    """
    media = (store.root / "media").resolve()
    if not media.is_dir():
        return []
    pattern = re.compile(rf"^{post_id}-r\d+-[0-9a-f]{{12}}$")
    found = []
    for item in media.iterdir():
        if item.is_symlink() or not item.is_dir() or not pattern.match(item.name):
            continue
        if item.resolve().is_relative_to(media):
            found.append(item)
    return found


def prune_media(store: Store, days: int | None = None, today: datetime | None = None,
                dry_run: bool = False) -> dict:
    """Delete the local media of posts published more than `days` ago. Safe to run as often as you like.

    With `dry_run` nothing is deleted or changed; the result says what would be. Run it first whenever this
    is about to be pointed at real data for the first time.
    """
    days = keep_days(store) if days is None else max(MIN_KEEP_DAYS, days)
    cutoff_at = (today or datetime.now(timezone.utc)) - timedelta(days=days)
    result = {"posts": 0, "folders": 0, "bytes": 0, "days": days, "dry_run": dry_run}
    candidates = store.rows("""SELECT id,scheduled FROM posts WHERE status='published' AND remote_id IS NOT NULL
      AND remote_id<>'' AND scheduled<?""", (cutoff_at.isoformat(),))
    for post in candidates:
        # The query narrows the field, but the age is checked again here in Python, on parsed datetimes. A
        # delete must not rest on a single string comparison: if that query were ever wrong, every post
        # published this week would be matched, and the folders cannot be got back.
        if datetime.fromisoformat(post["scheduled"]) >= cutoff_at:
            continue
        folders = folders_of(store, post["id"])
        if not folders:
            continue
        freed = sum(folder_size(folder) for folder in folders)
        if not dry_run:
            for folder in folders:
                shutil.rmtree(folder)
            store.execute("UPDATE posts SET asset=NULL WHERE id=?", (post["id"],))
            store.event(post["id"], "media_pruned", f"{len(folders)} folders, {freed} bytes, kept {days} days")
        result["posts"] += 1
        result["folders"] += len(folders)
        result["bytes"] += freed
    return result
