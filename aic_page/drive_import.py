"""The day's posts, written and approved elsewhere, collected from a Google Drive folder.

The operator writes five AI-news posts a day in a spreadsheet, each with its own picture, and drops the
file into a shared Drive folder at 07:00. This reads that file and puts the five straight into the calendar,
already approved, at 09:00, 11:00, 13:00, 15:00 and 17:00.

Three things about this path are deliberately different from the rest of the tool, and all three follow from
the same fact: **the posts were written and checked outside the tool.**

  - There is no stored source document, so the draft validators have nothing to compare against and are
    skipped. The anti-fabrication guarantee that covers drafted posts does not cover these. That is the
    operator's decision, made knowingly; what the tool can still promise is that it never publishes a post
    it could not read in full.
  - The caption goes out exactly as written. It was approved as one piece of text, so it is stored verbatim
    rather than taken apart into title, body and tags and reassembled.
  - A row that is wrong in any way is skipped and reported, never half-published. Four good posts going out
    and one named failure is a better morning than five posts where one is broken.

Access: the folder is shared as "anyone with the link", so no credential is needed and none is stored.
Google's own `embeddedfolderview` endpoint lists it as plain HTML. The workbook is read in memory and never
written to disk, so there is no download to clean up afterwards - only the pictures are kept, because those
are what gets uploaded to Facebook.
"""
import io
import posixpath
import re
import shutil
import sqlite3
import uuid
import zlib
from contextlib import suppress
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

import requests
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from PIL import Image

from .archives import ArchiveLimitError, bounded_members
from .generation import WorkflowError
from .storage import Store, now

# When the day's posts go out, in the page's own timezone. Five posts, five slots, in sheet order.
SLOTS = (time(9, 0), time(11, 0), time(13, 0), time(15, 0), time(17, 0))
FOLDER_SETTING = "drive_folder_id"
# Facebook will not take a scheduled post less than twenty minutes ahead, and the cycle sends with a margin.
# A slot closer than this can never go out, so no post is made for it - an approved post that can no longer
# be sent would only sit in the calendar looking as though it were on its way.
MIN_LEAD = timedelta(minutes=25)
NAME_PATTERN = "StudioDemo_AI_{day}.xlsx"
# A spreadsheet of five full-size pictures runs to about 9 MB. The ceiling is generous enough for a bad day
# and small enough that a wrong link cannot pull down something enormous.
MAX_WORKBOOK = 60_000_000
MAX_WORKBOOK_UNPACKED = 96_000_000
MAX_WORKBOOK_ENTRIES = 512
MAX_WORKBOOK_MEMBER = 16_000_000
MAX_WORKBOOK_ROWS = 10_000
MAX_XML_ELEMENTS = 250_000
MAX_PICTURE = 12_000_000
MAX_PICTURE_PIXELS = 25_000_000
PICTURE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "BMP", "TIFF")
LISTING = "https://drive.google.com/embeddedfolderview?id={folder}#list"
DOWNLOAD = "https://drive.google.com/uc?export=download&id={file_id}"
AGENT = {"User-Agent": "AutomationFace/1.0 (personal editorial research)"}
# "01\nAI-20261009-03" - the second line is the stable identifier, and the only thing that keeps a second run
# of the same day from writing the same five posts again.
REFERENCE = re.compile(r"\b(AI-\d{8}-\d{2,})\b")
ENTRY = re.compile(r'<div class="flip-entry" id="entry-([-\w]+)".*?'
                   r'<div class="flip-entry-title">([^<]+)</div>', re.S)


def folder_id(store: Store) -> str:
    """The folder to read, taken from settings and checked to be an id rather than a pasted URL."""
    raw = (store.setting(FOLDER_SETTING, "") or "").strip()
    found = re.search(r"folders/([-\w]{10,})", raw) or re.fullmatch(r"([-\w]{10,})", raw)
    if not found:
        raise WorkflowError("drive_folder_missing")
    return found.group(1)


def listing(folder: str, get=requests.get) -> dict[str, str]:
    """{file name: file id} for a link-shared folder, through Google's own listing endpoint.

    A folder that is still private answers 401 here rather than returning an empty list, so "no files today"
    and "you have not shared the folder" never look the same.
    """
    response = get(LISTING.format(folder=folder), timeout=(10, 30), headers=AGENT)
    if response.status_code in (401, 403, 404):
        raise WorkflowError("drive_folder_private")
    response.raise_for_status()
    return {name.strip(): file_id for file_id, name in ENTRY.findall(response.text)}


def download(file_id: str, get=requests.get) -> bytes:
    """The file itself, straight into memory. Nothing is written to disk, so nothing has to be tidied away."""
    response = get(DOWNLOAD.format(file_id=file_id), timeout=(10, 120), headers=AGENT,
                   allow_redirects=True, stream=True)
    response.raise_for_status()
    chunks, size = [], 0
    for chunk in response.iter_content(65536):
        size += len(chunk)
        if size > MAX_WORKBOOK:
            raise WorkflowError("drive_file_too_large")
        chunks.append(chunk)
    content = b"".join(chunks)
    if content[:2] != b"PK":
        # Drive serves an HTML interstitial instead of the bytes when a file is not really shared.
        raise WorkflowError("drive_file_unreadable")
    return content


def check_picture(data: bytes):
    if len(data) > MAX_PICTURE:
        raise WorkflowError("import_picture_large")
    try:
        with Image.open(io.BytesIO(data), formats=PICTURE_FORMATS) as image:
            if image.width * image.height > MAX_PICTURE_PIXELS:
                raise WorkflowError("import_picture_large")
            image.verify()
    except Image.DecompressionBombError:
        raise WorkflowError("import_picture_large") from None
    except (OSError, SyntaxError, ValueError):
        raise WorkflowError("import_picture_unreadable") from None


def workbook_picture_paths(archive: ZipFile, members: dict) -> set[str]:
    paths = set()
    for name, member in members.items():
        if not name.lower().endswith((".xml", ".vml", ".rels")):
            continue
        is_relationships = name.endswith(".rels")
        base = posixpath.dirname(posixpath.dirname(name))
        with archive.open(member) as xml:
            for count, (_, element) in enumerate(ElementTree.iterparse(xml, forbid_dtd=True), 1):
                if count > MAX_XML_ELEMENTS:
                    raise WorkflowError("drive_file_too_large")
                if is_relationships and element.get("Type", "").endswith("/image"):
                    target = element.get("Target", "")
                    if not target or element.get("TargetMode") == "External":
                        raise ValueError("workbook_picture_target")
                    path = target[1:] if target.startswith("/") else posixpath.normpath(posixpath.join(base, target))
                    paths.add(path)
                element.clear()
    return paths


def checked_workbook(workbook: bytes):
    if len(workbook) > MAX_WORKBOOK:
        raise WorkflowError("drive_file_too_large")
    checked = io.BytesIO()
    try:
        with ZipFile(io.BytesIO(workbook)) as archive:
            members = bounded_members(archive, max_entries=MAX_WORKBOOK_ENTRIES, max_unpacked=MAX_WORKBOOK_UNPACKED)
            if any(member.file_size > MAX_WORKBOOK_MEMBER for member in members.values()):
                raise WorkflowError("drive_file_too_large")
            for path in workbook_picture_paths(archive, members):
                member = members[path]
                if member.file_size > MAX_PICTURE:
                    raise WorkflowError("import_picture_large")
                with archive.open(member) as source:
                    check_picture(source.read(member.file_size + 1))

            # Give openpyxl a stored copy so its unbounded reads never inflate the original entries.
            with ZipFile(checked, "w") as normalized:
                for name, member in members.items():
                    with archive.open(member) as source, normalized.open(name, "w") as target:
                        shutil.copyfileobj(source, target)
        checked.seek(0)
        return load_workbook(checked, keep_links=False)
    except ArchiveLimitError:
        raise WorkflowError("drive_file_too_large") from None
    except (BadZipFile, DefusedXmlException, InvalidFileException, ParseError, zlib.error,
            AttributeError, IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        raise WorkflowError("drive_file_unreadable") from None


def rows_from(workbook: bytes) -> list[dict]:
    """One entry per spreadsheet row: its reference, its caption, and its picture.

    Column A carries the reference, column B the caption. The pictures are not cell values at all - they are
    floating images anchored to a row - so they are matched to their row by that anchor rather than by
    position in the file, which is the only thing that stays true if a row is ever reordered.
    """
    book = checked_workbook(workbook)
    if not book.worksheets:
        raise WorkflowError("drive_file_unreadable")
    sheet = book.worksheets[0]
    if sheet.max_row > MAX_WORKBOOK_ROWS:
        raise WorkflowError("drive_file_too_large")
    pictures: dict[int, bytes] = {}
    for picture in sheet._images:
        anchor = getattr(picture.anchor, "_from", None)
        if anchor is not None and anchor.row + 1 not in pictures:
            try:
                pictures[anchor.row + 1] = picture._data()
            except (OSError, SyntaxError, ValueError):
                pictures[anchor.row + 1] = b""
    entries = []
    for number in range(2, sheet.max_row + 1):                    # row 1 is the header
        first = str(sheet.cell(number, 1).value or "")
        caption = sheet.cell(number, 2).value
        reference = REFERENCE.search(first)
        if not reference and not caption:
            continue                                              # a trailing blank row, not a missing post
        entries.append({"row": number,
                        "reference": reference.group(1) if reference else "",
                        "caption": str(caption or "").strip(),
                        "picture": pictures.get(number)})
    return entries


def complaint(entry: dict) -> str:
    """Why this row cannot be published, or an empty string when it can.

    Checked before anything is written, because a row that is wrong should cost the operator a line in the
    morning report, not a broken post on the page.
    """
    if not entry["reference"]:
        return "import_reference_missing"
    if len(entry["caption"]) < 80:
        return "import_caption_short"
    if entry["picture"] is None:
        return "import_picture_missing"
    try:
        check_picture(entry["picture"])
    except WorkflowError as exc:
        return str(exc)
    return ""


def current() -> datetime:
    """The moment this import is judged against. A function so a test can hold it still."""
    return datetime.now(timezone.utc)


def slot_times(store: Store, day: date, slots: tuple = SLOTS) -> list[datetime]:
    zone = ZoneInfo(store.setting("timezone", "Asia/Ho_Chi_Minh"))
    return [datetime.combine(day, slot, zone).astimezone(timezone.utc) for slot in slots]


def discard_picture(path: Path):
    with suppress(OSError):
        path.unlink(missing_ok=True)
    with suppress(OSError):
        path.parent.rmdir()


def store_picture(store: Store, post_id: int, picture: bytes) -> str:
    """Keep the picture beside the post, the same way a rendered one is kept."""
    with Image.open(io.BytesIO(picture), formats=PICTURE_FORMATS) as image:
        suffix = image.format.lower()
    folder = store.root / "media" / f"{post_id}-r1-{uuid.uuid4().hex[:12]}"
    folder.mkdir(parents=True)
    path = folder / f"card.{'jpg' if suffix == 'jpeg' else suffix}"
    try:
        path.write_bytes(picture)
    except OSError:
        discard_picture(path)
        raise
    return str(path.relative_to(store.root))


def title_of(caption: str) -> str:
    """The first line, for the calendar and the review list. The caption itself still goes out whole."""
    first = next((line.strip() for line in caption.splitlines() if line.strip()), "")
    return first[:100] or "(không có tiêu đề)"


def save_row(store: Store, entry: dict, slot: datetime, filename: str) -> tuple[int | None, str]:
    asset = None
    try:
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM posts WHERE topic=? LIMIT 2", (entry["reference"],)).fetchall()
            previous = existing[0] if len(existing) == 1 else None
            if existing:
                if (previous is None or previous["document_id"] is not None or previous["kind"] != "image"
                        or previous["status"] != "approved" or previous["remote_id"] is not None
                        or previous["asset"] is not None or previous["asset_revision"] is not None
                        or previous["revision"] != 1 or previous["approved_revision"] != 1):
                    return None, ""
                if previous["caption"] != entry["caption"]:
                    return None, "import_partial_conflict"
                slot = datetime.fromisoformat(previous["scheduled"])
            if slot < current() + MIN_LEAD:
                return None, "import_slot_passed"

            if previous is None:
                if db.execute("SELECT 1 FROM posts WHERE scheduled=?", (slot.isoformat(),)).fetchone():
                    return None, "slot_occupied"
                post_id = db.execute(
                    """INSERT INTO posts(document_id,title,body,caption,slides,visuals,hashtags,evidence,topic,kind,
                      scheduled,created,status,revision,approved_revision)
                      VALUES (NULL,?,?,?,'[]','[]','[]','[]',?,'image',?,?,'approved',1,1)""",
                    (title_of(entry["caption"]), entry["caption"], entry["caption"], entry["reference"],
                     slot.isoformat(), now())).lastrowid
            else:
                post_id = previous["id"]

            asset = store_picture(store, post_id, entry["picture"])
            db.execute("UPDATE posts SET asset=?,asset_revision=1 WHERE id=?", (asset, post_id))
            db.execute("INSERT INTO events(post_id,action,details,created) VALUES (?,?,?,?)",
                       (post_id, "import_recovered" if previous else "imported",
                        f"{filename} row {entry['row']} · {entry['reference']}", now()))
    except (OSError, sqlite3.Error):
        if asset is not None:
            discard_picture(store.root / asset)
        return None, "import_row_write_failed"
    return post_id, ""


def import_day(store: Store, day: date, get=requests.get, slots: tuple = SLOTS) -> dict:
    """Read one day's spreadsheet and put its posts in the calendar, approved and timed.

    `slots` replaces the usual five times for a day when the file arrives too late for them - the operator
    picks the new times, and the same lead-time and duplicate checks apply to whatever they are.

    Returns a report rather than raising on a bad row: the point of the morning run is to get as much of the
    day onto the page as is actually sound, and to say plainly what it could not.
    """
    result = {"created": 0, "skipped": 0, "failed": 0, "issues": [], "ids": [], "file": ""}
    files = listing(folder_id(store), get)
    wanted = NAME_PATTERN.format(day=day.isoformat())
    if wanted not in files:
        result["issues"].append("import_file_missing")
        return result
    result["file"] = wanted
    entries = rows_from(download(files[wanted], get))
    if not entries:
        result["issues"].append("import_sheet_empty")
        return result
    times = slot_times(store, day, slots)
    for index, entry in enumerate(entries):
        if index >= len(times):
            result["issues"].append("import_extra_rows")      # more posts than slots: say so, drop none quietly
            break
        reason = complaint(entry)
        post_id = None
        if not reason:
            post_id, reason = save_row(store, entry, times[index], wanted)
        if reason:
            result["failed"] += 1
            result["issues"].append(reason)
        elif post_id is None:
            result["skipped"] += 1
        else:
            result["ids"].append(post_id)
            result["created"] += 1
    result["issues"] = list(dict.fromkeys(result["issues"]))
    return result
