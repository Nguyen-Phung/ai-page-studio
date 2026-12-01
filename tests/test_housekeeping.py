"""Deleting a file is the one thing in this tool that cannot be undone, so the tests are mostly about what
must NOT be deleted: anything unsent, anything recent, and anything that is not this post's own folder."""
from datetime import datetime, timedelta, timezone

import pytest

from aic_page.housekeeping import MIN_KEEP_DAYS, folders_of, keep_days, prune_media
from aic_page.storage import Store, now

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "data")


def post_with_media(store, status="published", age_days=40, remote="123_9", kind="image", folders=1):
    when = (NOW - timedelta(days=age_days)).isoformat()
    post_id = store.execute("""INSERT INTO posts(document_id,title,body,slides,evidence,topic,kind,scheduled,created,
      status,remote_id) VALUES (NULL,'t','b','[]','[]',?,?,?,?,?,?)""",
                            (f"topic {age_days} {status} {remote}", kind, when, now(), status, remote))
    made = []
    for revision in range(1, folders + 1):
        folder = store.root / "media" / f"{post_id}-r{revision}-{'a' * 11}{revision}"
        folder.mkdir(parents=True)
        (folder / ("card.png" if kind == "image" else "video.mp4")).write_bytes(b"x" * 2048)
        made.append(folder)
    store.execute("UPDATE posts SET asset=? WHERE id=?",
                  (str(made[-1].joinpath("card.png" if kind == "image" else "video.mp4").relative_to(store.root)), post_id))
    return post_id, made


def test_media_of_a_post_published_long_ago_is_removed_and_the_post_is_kept(store):
    post_id, folders = post_with_media(store, age_days=40)
    result = prune_media(store, 30, NOW)
    assert result["posts"] == 1 and result["folders"] == 1 and result["bytes"] == 2048
    assert not folders[0].exists()
    kept = store.post(post_id)
    assert kept["status"] == "published" and kept["remote_id"] == "123_9" and kept["asset"] is None
    assert store.rows("SELECT details FROM events WHERE post_id=? AND action='media_pruned'", (post_id,))


def test_a_recent_post_keeps_its_media(store):
    post_id, folders = post_with_media(store, age_days=10)
    assert prune_media(store, 30, NOW)["posts"] == 0
    assert folders[0].exists() and store.post(post_id)["asset"]


def test_only_the_boundary_day_decides(store):
    inside, a = post_with_media(store, age_days=29)
    outside, b = post_with_media(store, age_days=31)
    prune_media(store, 30, NOW)
    assert a[0].exists() and not b[0].exists()


@pytest.mark.parametrize("status", ["pending", "approved", "scheduled", "uncertain", "sending", "error", "rejected"])
def test_nothing_unfinished_is_ever_removed_however_old(store, status):
    """A post that is scheduled or uncertain may still be reconciled or sent again, and needs its file."""
    post_id, folders = post_with_media(store, status=status, age_days=90, remote=None if status in
                                       {"pending", "approved", "error", "rejected"} else "123_9")
    assert prune_media(store, 30, NOW)["posts"] == 0
    assert folders[0].exists() and store.post(post_id)["asset"]


def test_a_published_post_without_a_facebook_id_is_left_alone(store):
    """Published with no remote id is a state this tool should never reach, and not one to delete files in."""
    for remote in (None, ""):
        post_id, folders = post_with_media(store, remote=remote, age_days=60 + (remote == ""))
        prune_media(store, 30, NOW)
        assert folders[0].exists(), repr(remote)


def test_every_revision_folder_of_the_post_goes_but_no_other_posts(store):
    old_id, old = post_with_media(store, age_days=50, folders=3)
    other_id, other = post_with_media(store, age_days=5)
    cache = store.root / "media" / "audio-cache"
    cache.mkdir()
    (cache / "voice.wav").write_bytes(b"y" * 100)
    result = prune_media(store, 30, NOW)
    assert result["folders"] == 3 and not any(f.exists() for f in old)
    assert other[0].exists() and (cache / "voice.wav").exists()


def test_a_folder_that_only_starts_with_the_same_digits_is_not_matched(store):
    """Post 1 must not take post 12's folder with it, nor a folder somebody else put there."""
    post_id, _ = post_with_media(store, age_days=60)
    media = store.root / "media"
    lookalikes = [media / f"{post_id}0-r1-{'b' * 12}", media / f"{post_id}-r1-notahexvalue",
                  media / f"{post_id}-final", media / f"x{post_id}-r1-{'c' * 12}"]
    for folder in lookalikes:
        folder.mkdir()
        (folder / "keep.txt").write_text("mine")
    assert [f.name for f in folders_of(store, post_id)] == [f"{post_id}-r1-{'a' * 11}1"],         "the matcher picked up a folder that is not this post's own"
    prune_media(store, 30, NOW)
    assert all(f.exists() for f in lookalikes)


def test_a_symlink_is_never_followed_out_of_the_media_directory(store, tmp_path):
    post_id, _ = post_with_media(store, age_days=60)
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "file.txt").write_text("do not delete")
    link = store.root / "media" / f"{post_id}-r9-{'d' * 12}"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need privileges on this machine")
    prune_media(store, 30, NOW)
    assert (outside / "file.txt").read_text() == "do not delete"


def test_running_it_twice_is_quiet(store):
    post_with_media(store, age_days=60)
    assert prune_media(store, 30, NOW)["posts"] == 1
    again = prune_media(store, 30, NOW)
    assert again["posts"] == 0 and again["bytes"] == 0
    assert len(store.rows("SELECT id FROM events WHERE action='media_pruned'")) == 1


def test_video_media_is_removed_the_same_way(store):
    post_id, folders = post_with_media(store, kind="video", age_days=45)
    assert prune_media(store, 30, NOW)["posts"] == 1 and not folders[0].exists()


def test_a_missing_media_directory_is_not_an_error(store):
    store.execute("""INSERT INTO posts(document_id,title,body,slides,evidence,topic,kind,scheduled,created,status,remote_id)
      VALUES (NULL,'t','b','[]','[]','x','image',?,?,'published','1_1')""",
                  ((NOW - timedelta(days=60)).isoformat(), now()))
    assert prune_media(store, 30, NOW)["posts"] == 0


def test_the_keep_setting_cannot_be_set_dangerously_low_or_to_nonsense(store):
    assert keep_days(store) == 30
    for value, expected in ((90, 90), (3, MIN_KEEP_DAYS), (0, MIN_KEEP_DAYS), (-5, MIN_KEEP_DAYS),
                            ("abc", 30), (None, 30)):
        store.set("media_keep_days", value)
        assert keep_days(store) == expected, value
    post_id, folders = post_with_media(store, age_days=3)
    store.set("media_keep_days", 0)
    prune_media(store, today=NOW)
    assert folders[0].exists(), "a zero setting wiped media posted three days ago"


def test_a_dry_run_changes_nothing_and_says_what_it_would_do(store):
    post_id, folders = post_with_media(store, age_days=60)
    preview = prune_media(store, 30, NOW, dry_run=True)
    assert preview["posts"] == 1 and preview["bytes"] == 2048 and preview["dry_run"] is True
    assert folders[0].exists() and store.post(post_id)["asset"]
    assert not store.rows("SELECT id FROM events WHERE action='media_pruned'")
    assert prune_media(store, 30, NOW)["posts"] == 1            # and the real run then does exactly that


def test_the_age_is_checked_again_even_if_the_query_matches_everything(store, monkeypatch):
    """The SQL comparison is the first filter, not the only one. This is the failure that actually happened:
    a cutoff that matched every published post deleted sixteen posts' media that was under three weeks old."""
    recent, folders = post_with_media(store, age_days=5)
    real = store.rows

    def everything(sql, args=()):
        return real("SELECT id,scheduled FROM posts WHERE status='published'") if "scheduled<?" in sql else real(sql, args)

    monkeypatch.setattr(store, "rows", everything)
    assert prune_media(store, 30, NOW)["posts"] == 0
    assert folders[0].exists()
