"""The day's posts, collected from Drive and put straight on the calendar.

This path skips every check the drafted posts go through, because the posts were written and approved
somewhere else. What it must still guarantee is narrower but absolute: nothing half-read reaches the page,
the wording that was approved is the wording that goes out, and running twice does not post twice.

The synthetic fixture exercises the spreadsheet columns and floating image anchors.
"""
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aic_page import drive_import
from aic_page.generation import WorkflowError
from aic_page.storage import Store

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "day.xlsx"
FOLDER = "fixture-folder-synthetic"
DAY = date(2026, 10, 9)
NAME = "StudioDemo_AI_2026-10-09.xlsx"
ZONE = "Asia/Ho_Chi_Minh"


BEFORE_DAY = datetime(2026, 10, 8, 22, 0, tzinfo=timezone.utc)      # the evening before: every slot still ahead


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The fixtures use a fixed day that is now in the past, and the import refuses slots that have passed."""
    monkeypatch.setattr(drive_import, "current", lambda: BEFORE_DAY)


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "data")
    store.set("timezone", ZONE)
    store.set("drive_folder_id", f"https://drive.google.com/drive/folders/{FOLDER}?hl=vi")
    return store


class Reply:
    def __init__(self, status=200, body=b"", text=""):
        self.status_code, self._body, self.text = status, body, text or body.decode("utf-8", "replace")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(self.status_code)

    def iter_content(self, size):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]


def page_of(files: dict) -> str:
    entries = "".join(
        f'<div class="flip-entry" id="entry-{fid}" tabindex="0" role="link"><div class="flip-entry-info">'
        f'<a href="#"><div class="flip-entry-title">{name}</div></a></div></div>'
        for name, fid in files.items())
    return f'<html><body><div class="flip-entries">{entries}</div></body></html>'


def drive(files=None, workbook=None, listing_status=200, calls=None):
    """A Drive that lists a folder and hands back one workbook, recording what was asked for."""
    files = {NAME: "FILEID"} if files is None else files
    body = FIXTURE.read_bytes() if workbook is None else workbook

    def get(url, **kwargs):
        if calls is not None:
            calls.append(url)
        if "embeddedfolderview" in url:
            if listing_status != 200:
                return Reply(listing_status, b"", "denied")
            return Reply(200, page_of(files).encode())
        return Reply(200, body)
    return get


def test_a_days_spreadsheet_becomes_five_approved_posts_at_the_right_hours(store):
    result = drive_import.import_day(store, DAY, drive())
    assert result["created"] == 5 and result["failed"] == 0, result
    assert result["file"] == NAME

    zone = ZoneInfo(ZONE)
    posts = store.rows("SELECT * FROM posts ORDER BY scheduled")
    assert [datetime.fromisoformat(p["scheduled"]).astimezone(zone).time() for p in posts] == list(drive_import.SLOTS)
    assert {datetime.fromisoformat(p["scheduled"]).astimezone(zone).date() for p in posts} == {DAY}
    for post in posts:
        assert post["kind"] == "image"
        assert post["status"] == "approved" and post["approved_revision"] == post["revision"]
        assert post["remote_id"] is None
        assert post["document_id"] is None, "an imported post has no stored source and must say so"
        assert store.asset_path(post["asset"]).is_file() and post["asset_revision"] == post["revision"]


def test_the_wording_that_was_approved_is_the_wording_that_goes_out(store):
    """It was read and signed off as one piece of text; rebuilding it from parts could only change it."""
    from aic_page.workflow import caption

    drive_import.import_day(store, DAY, drive())
    sheet = drive_import.rows_from(FIXTURE.read_bytes())
    wanted = {entry["reference"]: entry["caption"] for entry in sheet}
    for post in store.rows("SELECT * FROM posts"):
        assert caption(store, post) == wanted[post["topic"]]
        assert "#" in caption(store, post), "the tags written into the caption were lost"
        assert "Nguồn:" in caption(store, post), "the source line written into the caption was lost"


def test_running_the_same_day_twice_does_not_post_twice(store):
    """The task catches up after a reboot, and a second run must be a quiet one."""
    first = drive_import.import_day(store, DAY, drive())
    second = drive_import.import_day(store, DAY, drive())
    assert first["created"] == 5
    assert second["created"] == 0 and second["skipped"] == 5, second
    assert len(store.rows("SELECT id FROM posts")) == 5


def test_disk_write_failure_rolls_back_only_that_row_and_can_retry(store, monkeypatch):
    first = drive_import.rows_from(FIXTURE.read_bytes())[0]
    write_bytes = Path.write_bytes
    attempted_paths = []

    def write_once_with_failure(path, content):
        if not attempted_paths:
            attempted_paths.append(path)
            write_bytes(path, content[:8])
            raise OSError("synthetic write failure")
        return write_bytes(path, content)

    monkeypatch.setattr(Path, "write_bytes", write_once_with_failure)
    failure = drive_import.import_day(store, DAY, drive())
    assert failure["created"] == 4 and failure["failed"] == 1
    assert failure["issues"] == ["import_row_write_failed"]
    assert not attempted_paths[0].exists()
    assert not store.rows("SELECT id FROM posts WHERE topic=?", (first["reference"],))
    assert len(store.rows("SELECT id FROM events WHERE action='imported'")) == 4

    retried = drive_import.import_day(store, DAY, drive())
    assert retried["created"] == 1 and retried["skipped"] == 4 and retried["failed"] == 0
    assert set(failure["ids"]).isdisjoint(retried["ids"])
    assert store.post(retried["ids"][0])["topic"] == first["reference"]
    assert len(store.rows("SELECT id FROM posts")) == len(list((store.root / "media").rglob("card.*"))) == 5


@pytest.mark.parametrize("matching_caption", [True, False])
def test_legacy_partial_import_requires_matching_caption_and_keeps_its_slot(store, matching_caption):
    entry = drive_import.rows_from(FIXTURE.read_bytes())[0]
    caption = entry["caption"] if matching_caption else "Previously approved text"
    original_slot = drive_import.slot_times(store, DAY, (time(10),))[0].isoformat()
    post_id = store.execute("""INSERT INTO posts(title,body,caption,topic,kind,scheduled,created,status,
                              revision,approved_revision) VALUES (?,?,?,?,?,?,?,'approved',1,1)""",
                            ("Previously approved title", caption, caption, entry["reference"], "image",
                             original_slot, original_slot))

    baseline = store.post(post_id)
    result = drive_import.import_day(store, DAY, drive())
    after = store.post(post_id)
    if matching_caption:
        assert result["created"] == 5 and post_id in result["ids"]
        assert store.asset_path(after["asset"]).is_file() and after["asset_revision"] == 1
        assert {**after, "asset": None, "asset_revision": None} == baseline
        assert store.rows("SELECT action FROM events WHERE post_id=?", (post_id,)) == [{"action": "import_recovered"}]
        assert drive_import.import_day(store, DAY, drive())["skipped"] == 5
    else:
        assert result["created"] == 4 and result["issues"] == ["import_partial_conflict"]
        assert post_id not in result["ids"] and after == baseline
    assert len(store.rows("SELECT id FROM posts")) == 5


def test_concurrent_imports_do_not_duplicate_references_or_media(store):
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(drive_import.import_day, store, DAY, drive()) for _ in range(2)]
        reports = [job.result() for job in jobs]
    assert sum(report["created"] for report in reports) == 5
    assert sum(report["skipped"] for report in reports) == 5
    assert sum(report["failed"] for report in reports) == 0
    assert len(store.rows("SELECT DISTINCT topic FROM posts")) == 5
    assert len(list((store.root / "media").rglob("card.*"))) == 5


def test_a_bad_row_is_skipped_and_named_while_the_rest_still_go_out(store):
    """Four good posts and one named failure beats five posts with one broken."""
    import openpyxl

    book = openpyxl.load_workbook(FIXTURE)
    sheet = book.worksheets[0]
    sheet.cell(3, 2).value = "quá ngắn"                       # row 3 loses its text
    sheet._images = [i for i in sheet._images if i.anchor._from.row != 3]   # row 4 loses its picture
    buffer = io.BytesIO()
    book.save(buffer)

    result = drive_import.import_day(store, DAY, drive(workbook=buffer.getvalue()))
    assert result["created"] == 3 and result["failed"] == 2, result
    assert set(result["issues"]) == {"import_caption_short", "import_picture_missing"}
    assert len(store.rows("SELECT id FROM posts")) == 3


def test_a_private_folder_is_told_apart_from_an_empty_one(store):
    """Both look like "no posts today" from the outside, and only one of them is the operator's to fix."""
    with pytest.raises(WorkflowError, match="drive_folder_private"):
        drive_import.import_day(store, DAY, drive(listing_status=401))
    quiet = drive_import.import_day(store, DAY, drive(files={}))
    assert quiet["issues"] == ["import_file_missing"] and quiet["created"] == 0


def test_only_the_day_asked_for_is_read(store):
    """Yesterday's file sitting in the folder must not be published again this morning."""
    calls = []
    files = {"StudioDemo_AI_2026-10-08.xlsx": "OLD", NAME: "FILEID", "StudioDemo_AI_2026-10-10.xlsx": "NEW"}
    result = drive_import.import_day(store, DAY, drive(files=files, calls=calls))
    assert result["created"] == 5 and result["file"] == NAME
    assert any("FILEID" in url for url in calls)
    assert not any("OLD" in url or "NEW" in url for url in calls)


def test_nothing_is_written_to_disk_except_the_pictures(store):
    """The workbook is read in memory, so there is no download left behind to clean up."""
    drive_import.import_day(store, DAY, drive())
    leftovers = [p for p in store.root.rglob("*.xlsx")]
    assert leftovers == [], leftovers
    pictures = list((store.root / "media").rglob("card.*"))
    assert len(pictures) == 5 and all(p.stat().st_size > 0 for p in pictures)


def test_a_folder_that_was_never_set_says_so(tmp_path):
    bare = Store(tmp_path / "bare")
    with pytest.raises(WorkflowError, match="drive_folder_missing"):
        drive_import.import_day(bare, DAY, drive())


def test_a_slot_already_taken_is_reported_rather_than_losing_the_post(store):
    """posts.scheduled is unique, so a clash has to be named, not swallowed by an insert that fails."""
    taken = drive_import.slot_times(store, DAY)[2].isoformat()
    store.execute("""INSERT INTO posts(document_id,title,body,slides,evidence,topic,kind,scheduled,created)
      VALUES (NULL,'cũ','x','[]','[]','khac','image',?,?)""", (taken, taken))
    result = drive_import.import_day(store, DAY, drive())
    assert result["created"] == 4 and result["failed"] == 1
    assert "slot_occupied" in result["issues"]


def test_an_imported_post_is_never_rebuilt_or_regenerated(store):
    """It brought its own picture and its own wording; making another would replace what was agreed."""
    from aic_page.media import build_media
    from aic_page.workflow import regenerate

    drive_import.import_day(store, DAY, drive())
    post_id = store.rows("SELECT id FROM posts ORDER BY scheduled")[0]["id"]
    with pytest.raises(WorkflowError, match="imported_locked"):
        build_media(store, post_id)
    with pytest.raises(WorkflowError, match="imported_locked"):
        regenerate(store, post_id)


def test_an_imported_post_still_has_to_clear_every_other_gate(store):
    """Skipping the draft validators is not the same as skipping the gates that keep a post sendable."""
    from aic_page.workflow import ready

    drive_import.import_day(store, DAY, drive())
    post = store.rows("SELECT * FROM posts ORDER BY scheduled")[0]
    future = datetime.now(timezone.utc) + timedelta(days=1)
    store.execute("UPDATE posts SET scheduled=? WHERE id=?", (future.isoformat(), post["id"]))
    ready(store, store.post(post["id"]))                       # the normal case: nothing raised

    store.execute("UPDATE posts SET asset=NULL WHERE id=?", (post["id"],))
    with pytest.raises(WorkflowError, match="media_required"):
        ready(store, store.post(post["id"]))

    store.execute("UPDATE posts SET asset=?,status='pending' WHERE id=?", (post["asset"], post["id"]))
    with pytest.raises(WorkflowError, match="approval_required"):
        ready(store, store.post(post["id"]))


def test_the_folder_setting_takes_a_pasted_link_or_a_bare_id(store):
    for value in (f"https://drive.google.com/drive/folders/{FOLDER}?hl=vi",
                  f"https://drive.google.com/drive/folders/{FOLDER}", FOLDER, f"  {FOLDER}  "):
        store.set("drive_folder_id", value)
        assert drive_import.folder_id(store) == FOLDER
    for bad in ("", "   ", "khong phai link"):
        store.set("drive_folder_id", bad)
        with pytest.raises(WorkflowError, match="drive_folder_missing"):
            drive_import.folder_id(store)


def test_what_drive_hands_back_is_checked_before_it_is_opened(store):
    """Drive answers a half-shared file with an HTML page, and openpyxl on HTML is a confusing crash."""
    with pytest.raises(WorkflowError, match="drive_file_unreadable"):
        drive_import.import_day(store, DAY, drive(workbook=b"<html>Sign in to continue</html>"))


def test_every_screen_opens_with_an_imported_post_in_the_calendar(tmp_path, monkeypatch):
    """An imported post has no source document, and half the screens used to look one up unconditionally.

    That is a crash the operator would meet at eight in the morning with five posts waiting, so it is worth
    a test that simply opens every screen with one of these posts present.
    """
    from streamlit.testing.v1 import AppTest

    location = tmp_path / "ui"
    monkeypatch.setenv("AUTOMATIONFACE_DATA_DIR", str(location))
    monkeypatch.setenv("AUTOMATIONFACE_NO_AUTO_COLLECT", "1")
    store = Store(location)
    store.set("timezone", ZONE)
    store.set("drive_folder_id", FOLDER)
    assert drive_import.import_day(store, DAY, drive())["created"] == 5
    # one of them published, so the History and Reports screens have an imported post to group as well
    store.execute("UPDATE posts SET status='published',remote_id='123_1' WHERE id=(SELECT MIN(id) FROM posts)")

    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=30).run()
    for screen in ("overview", "create", "sources", "review", "calendar", "history", "reports"):
        app.sidebar.radio[0].set_value(screen).run()
        assert not app.exception, (screen, app.exception)


def test_slots_that_have_already_passed_are_not_turned_into_posts(store, monkeypatch):
    """An approved post whose time has gone cannot be sent, and would sit in the calendar looking as though
    it were on its way. Found the day the task was first set up: the file arrived at 18:45 for a day whose
    slots ran 09:00-17:00, and every one of the five would have been created already unsendable."""
    zone = ZoneInfo(ZONE)
    noon = datetime.combine(DAY, time(12, 0), zone).astimezone(timezone.utc)
    monkeypatch.setattr(drive_import, "current", lambda: noon)
    result = drive_import.import_day(store, DAY, drive())
    assert [datetime.fromisoformat(p["scheduled"]).astimezone(zone).hour
            for p in store.rows("SELECT scheduled FROM posts ORDER BY scheduled")] == [13, 15, 17]
    assert result["created"] == 3 and result["failed"] == 2
    assert result["issues"] == ["import_slot_passed"]


def test_a_slot_inside_the_lead_time_is_also_refused(store, monkeypatch):
    """Facebook will not take a scheduled post less than twenty minutes ahead."""
    zone = ZoneInfo(ZONE)
    almost = datetime.combine(DAY, time(8, 50), zone).astimezone(timezone.utc)      # nine o'clock is 10 min away
    monkeypatch.setattr(drive_import, "current", lambda: almost)
    result = drive_import.import_day(store, DAY, drive())
    assert result["created"] == 4 and result["failed"] == 1
    assert min(datetime.fromisoformat(p["scheduled"]).astimezone(zone).hour
               for p in store.rows("SELECT scheduled FROM posts")) == 11


def test_a_late_file_can_be_given_its_own_slots(store, monkeypatch):
    """The day's usual hours had passed by the time the file was brought in, so the operator chose new ones."""
    zone = ZoneInfo(ZONE)
    evening = datetime.combine(DAY, time(19, 23), zone).astimezone(timezone.utc)
    monkeypatch.setattr(drive_import, "current", lambda: evening)
    chosen = (time(20, 0), time(21, 0), time(22, 0), time(23, 0), time(23, 30))
    assert drive_import.import_day(store, DAY, drive())["created"] == 0     # the usual hours have all gone
    result = drive_import.import_day(store, DAY, drive(), slots=chosen)
    assert result["created"] == 5 and result["failed"] == 0, result
    got = [datetime.fromisoformat(p["scheduled"]).astimezone(zone).time()
           for p in store.rows("SELECT scheduled FROM posts ORDER BY scheduled")]
    assert got == list(chosen)
    again = drive_import.import_day(store, DAY, drive(), slots=chosen)
    assert again["created"] == 0 and again["skipped"] == 5            # and a second go does not post them twice
