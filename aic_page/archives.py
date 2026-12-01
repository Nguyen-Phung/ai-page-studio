import re
from stat import S_ISLNK
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo


WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])$", re.I)
INVALID_PATH_CHARACTER = re.compile(r'[<>:"\\|?*\x00-\x1f]')


class ArchiveLimitError(ValueError):
    pass


def bounded_members(archive: ZipFile, *, max_entries: int, max_unpacked: int) -> dict[str, ZipInfo]:
    """Check the directory before opening entries. Names must map unambiguously on Windows."""
    entries = archive.infolist()
    if len(entries) > max_entries or sum(entry.file_size for entry in entries) > max_unpacked:
        raise ArchiveLimitError("archive_size")

    members = {}
    seen = set()
    for entry in entries:
        name = entry.orig_filename
        parts = name.removesuffix("/").split("/")
        key = name.rstrip("/").casefold()
        if (name != entry.filename or key in seen or INVALID_PATH_CHARACTER.search(name)
                or any(not part or part.endswith((".", " ")) or WINDOWS_DEVICE.fullmatch(part.split(".")[0].rstrip())
                       for part in parts)):
            raise ValueError("archive_path")
        if (entry.flag_bits & 1 or S_ISLNK(entry.external_attr >> 16)
                or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)):
            raise ValueError("archive_entry")
        seen.add(key)
        members[name] = entry
    return members
