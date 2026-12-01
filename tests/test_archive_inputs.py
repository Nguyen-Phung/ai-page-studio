from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest
from openpyxl import Workbook
from openpyxl.drawing.image import Image as WorkbookImage
from PIL import Image

from aic_page import drive_import
from aic_page import backup as backup_module
from aic_page.generation import WorkflowError
from aic_page.storage import Store


def zip_bytes(entries):
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buffer.getvalue()


@pytest.fixture
def workbook():
    book = Workbook()
    sheet = book.active
    sheet.append(["Reference", "Caption"])
    sheet.append(["AI-20261202-01", "A synthetic caption for verifying the complete spreadsheet import path."])
    picture = BytesIO()
    Image.new("RGB", (32, 32), "white").save(picture, "PNG")
    picture.seek(0)
    sheet.add_image(WorkbookImage(picture), "C2")
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def test_bounded_workbook_can_read_a_synthetic_picture(workbook):
    entry, = drive_import.rows_from(workbook)
    assert entry["reference"] == "AI-20261202-01"
    assert entry["picture"].startswith(b"\x89PNG")


@pytest.mark.parametrize(("limit", "reason"), [
    ("MAX_WORKBOOK", "drive_file_too_large"),
    ("MAX_WORKBOOK_UNPACKED", "drive_file_too_large"),
    ("MAX_WORKBOOK_ENTRIES", "drive_file_too_large"),
    ("MAX_WORKBOOK_MEMBER", "drive_file_too_large"),
    ("MAX_PICTURE", "import_picture_large"),
    ("MAX_PICTURE_PIXELS", "import_picture_large"),
])
def test_workbook_limits_apply_before_openpyxl(workbook, monkeypatch, limit, reason):
    monkeypatch.setattr(drive_import, limit, 1)
    monkeypatch.setattr(drive_import, "load_workbook", lambda *a, **k: pytest.fail("openpyxl was called"))
    with pytest.raises(WorkflowError, match=reason):
        drive_import.rows_from(workbook)


def test_workbook_xml_with_doctype_is_rejected_before_openpyxl(monkeypatch):
    workbook = zip_bytes([("xl/workbook.xml", b"<!DOCTYPE workbook><workbook/>")])
    monkeypatch.setattr(drive_import, "load_workbook", lambda *a, **k: pytest.fail("openpyxl was called"))
    with pytest.raises(WorkflowError, match="drive_file_unreadable"):
        drive_import.rows_from(workbook)


def test_workbook_relationship_xml_has_an_element_limit(monkeypatch):
    workbook = zip_bytes([("xl/drawings/_rels/drawing1.xml.rels", b"<Relationships><Relationship/></Relationships>")])
    monkeypatch.setattr(drive_import, "MAX_XML_ELEMENTS", 1)
    monkeypatch.setattr(drive_import, "load_workbook", lambda *a, **k: pytest.fail("openpyxl was called"))
    with pytest.raises(WorkflowError, match="drive_file_too_large"):
        drive_import.rows_from(workbook)


def test_unreadable_workbook_picture_is_rejected_before_openpyxl(workbook, monkeypatch):
    with ZipFile(BytesIO(workbook)) as archive:
        entries = [(name, b"invalid image" if name == "xl/media/image1.png" else archive.read(name))
                   for name in archive.namelist()]
    broken = zip_bytes(entries)
    monkeypatch.setattr(drive_import, "load_workbook", lambda *a, **k: pytest.fail("openpyxl was called"))
    with pytest.raises(WorkflowError, match="import_picture_unreadable"):
        drive_import.rows_from(broken)


@pytest.mark.parametrize("limit", ["MAX_BACKUP_BYTES", "MAX_BACKUP_UNPACKED", "MAX_BACKUP_ENTRIES", "MAX_MANIFEST_BYTES"])
def test_backup_limits_leave_no_restore_directory(tmp_path, monkeypatch, limit):
    backup = zip_bytes([("page.sqlite3", b"unused"), ("backup.json", b'{"version":1}')])
    monkeypatch.setattr(backup_module, limit, 1)
    destination = tmp_path / "restored"
    with pytest.raises(WorkflowError, match="backup_invalid"):
        backup_module.restore(backup, destination)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("extras", [
    [("media/photo.png", b"photo"), ("media/PHOTO.PNG", b"other")],
    [("media/photo.png.", b"photo")],
    [("media/CON.txt", b"photo")],
])
def test_ambiguous_windows_paths_are_rejected(tmp_path, extras):
    data = zip_bytes([("page.sqlite3", b"unused"), ("backup.json", b'{"version":1}'), *extras])
    with pytest.raises(WorkflowError, match="backup_invalid"):
        backup_module.restore(data, tmp_path / "restored")
    assert list(tmp_path.iterdir()) == []


def test_backup_rejects_zip_symlink_metadata(tmp_path):
    link = ZipInfo("media/symbolic-link")
    link.create_system = 3
    link.external_attr = 0o120777 << 16
    data = zip_bytes([("page.sqlite3", b"unused"), ("backup.json", b'{"version":1}'), (link, b"elsewhere")])
    with pytest.raises(WorkflowError, match="backup_invalid"):
        backup_module.restore(data, tmp_path / "restored")
    assert list(tmp_path.iterdir()) == []


def test_invalid_database_leaves_destination_available_for_retry(tmp_path):
    destination = tmp_path / "restored"
    invalid = zip_bytes([("page.sqlite3", b"invalid database"), ("backup.json", b'{"version":1}')])
    with pytest.raises(WorkflowError, match="backup_invalid"):
        backup_module.restore(invalid, destination)
    assert list(tmp_path.iterdir()) == []

    source = Store(tmp_path / "source")
    source.set("meta_schedule_enabled", True)
    restored = backup_module.restore(backup_module.backup(source), destination)
    assert restored.setting("paused") is True
    assert restored.setting("meta_schedule_enabled") is False
    assert source.setting("meta_schedule_enabled") is True
