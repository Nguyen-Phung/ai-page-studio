import os
import json
import uuid
from pathlib import Path
from urllib.parse import urlparse

from . import billing, gemini_tts
from .generation import WorkflowError, validate
from .infographic import render_infographic
from .storage import Store
from .workflow import payload
from .reel import MAX_SECONDS, MIN_SECONDS, load_branding, render_reel, video_scenes
from .narration import DEFAULT_VOICE, GEMINI_SPEED, VOICES, prepare_narration


def font_path(store: Store) -> str:
    configured = store.setting("font_path", "")
    candidates = [configured, str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/arial.ttf"),
                  "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise WorkflowError("font_missing")


def build_media(store: Store, post_id: int, kind: str | None = None, voice: str | None = None) -> Path:
    post = store.post(post_id)
    if post["status"] not in {"pending", "approved", "error"} or post["remote_id"]:
        raise WorkflowError("media_locked")
    if post["document_id"] is None:
        # It came with its own picture, already approved. There are no slides to draw and no document to
        # check the wording against, so rendering one here could only replace what was agreed with a guess.
        raise WorkflowError("imported_locked")
    kind = kind or post["kind"]
    voice = voice or store.setting("voice", DEFAULT_VOICE)
    if kind not in {"image", "video"}:
        raise WorkflowError("content_invalid")
    if kind == "video" and voice not in VOICES:
        raise WorkflowError("voice_invalid")
    content = payload(post)
    errors = validate(content, store.document(post["document_id"]))
    if errors:
        raise WorkflowError(errors[0])
    # Generate in isolation; failed or concurrent builds must never replace reviewed media.
    revision = post["revision"] + int(bool(post["asset"]) or kind != post["kind"] or post["status"] == "approved")
    directory = store.root / "media" / f"{post_id}-r{revision}-{uuid.uuid4().hex[:12]}"
    directory.mkdir(parents=True, exist_ok=True)
    font = font_path(store)
    slides = content["slides"]
    if kind == "image":
        output = directory / "card.png"
        # Just the domain on the card. The date it was checked stays in the tool, on the review screen and
        # in the exported bundle, where the operator needs it - a reader does not.
        document = store.document(post["document_id"])
        render_infographic(output, font, post["title"], slides, content.get("visuals") or [],
                           load_branding(), f"Nguồn: {urlparse(document['url']).netloc}",
                           seed=f"{post_id}-{revision}")
    else:
        scenes = video_scenes(post["title"], slides, load_branding(), content.get("visuals"))
        if voice.startswith("gemini:"):
            billing.check(store, gemini_tts.MODEL)
        timing = prepare_narration([scene["voice"] for scene in scenes], voice, directory,
                                   store.root / "media" / "audio-cache",
                                   float(store.setting("voice_speed", GEMINI_SPEED)), store)
        if not MIN_SECONDS <= timing["duration"] <= MAX_SECONDS:
            raise WorkflowError("video_length")
        output = render_reel(directory, timing, scenes, font, post["title"], seed=f"{post_id}-{revision}")
    with store.connect() as db:
        result = db.execute("""UPDATE posts SET asset=?,asset_revision=?,revision=?,kind=?,
          status='pending',approved_revision=NULL,error=NULL
          WHERE id=? AND revision=? AND status=? AND asset IS ? AND remote_id IS NULL""",
                            (str(output.relative_to(store.root)), revision, revision, kind,
                             post_id, post["revision"], post["status"], post["asset"]))
        if result.rowcount != 1:
            raise WorkflowError("revision_changed")
        db.execute("INSERT INTO events(post_id,action,details,created) VALUES (?,?,?,datetime('now'))",
                   (post_id, "media_created", json.dumps({"kind": kind, "revision": revision, "voice": voice if kind == "video" else None})))
    return output


def build_many(store: Store, post_ids: list[int], on_progress=None) -> dict:
    """Build the media for a run of posts, carrying on past any that fail.

    A week is drafted and rendered in one press, so one bad render must not cost the other six. Each failure
    is recorded against its post and reported once at the end rather than stopping the batch.
    """
    result = {"built": 0, "failed": 0, "issues": []}
    for index, post_id in enumerate(post_ids, 1):
        try:
            build_media(store, post_id)
            result["built"] += 1
        except (WorkflowError, ValueError) as exc:
            result["failed"] += 1
            result["issues"].append(str(exc))
            store.execute("UPDATE posts SET error=? WHERE id=?", (str(exc), post_id))
            store.event(post_id, "media_failed", str(exc))
        if on_progress:
            on_progress(index, len(post_ids))
    result["issues"] = list(dict.fromkeys(result["issues"]))
    return result
