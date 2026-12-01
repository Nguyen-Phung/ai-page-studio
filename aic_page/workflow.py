import json
import re
import uuid
from pathlib import Path
from datetime import date, datetime, time, timedelta, timezone
from collections import Counter
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

from .generation import (BODY_AIM, BODY_MAX, Gemini, WorkflowError, model_for, quoted, sanitize_hashtags,
                         sanitize_visuals, validate)
from .storage import Store, now

# Rotation for the one-topic-per-week series; override with the "series_order" setting (list of these names).
SERIES_CATEGORIES = ["coding", "prompt", "work", "image", "video", "news"]


# Videos and cards run different themes in the same week. No category holds the fourteen distinct angles a
# week of both formats needs, so sharing one would have the two formats competing for the same few pages and
# rejecting each other as duplicates. Half the rotation apart keeps them clear of each other.
SERIES_OFFSET = {"video": 0, "image": 3}
SERIES_EPOCH = date(2025, 12, 29)  # ISO 2026-W01, keeping the original phase in 2026.


def series_category(store: Store, monday: date, kind: str = "video") -> str:
    """The single category one week of one format is dedicated to. Deterministic across year boundaries, so it
    needs no stored pointer and regenerating the same week always yields the same topic.

    A format can instead be pinned to one category for good, through the `series_pin` setting - the cards
    run daily AI news rather than taking a turn at it one week in six. A pinned category is then taken out
    of every other format's rotation, so the two formats never end up working the same theme on the same
    day and rejecting each other as repeats.
    """
    pinned = store.setting("series_pin", {})
    pinned = pinned if isinstance(pinned, dict) else {}
    if pinned.get(kind) in SERIES_CATEGORIES:
        return pinned[kind]
    spoken_for = {c for k, c in pinned.items() if k != kind and c in SERIES_CATEGORIES}
    order = [c for c in store.setting("series_order", SERIES_CATEGORIES)
             if c in SERIES_CATEGORIES and c not in spoken_for] or SERIES_CATEGORIES
    week = (monday - SERIES_EPOCH).days // 7 + 1
    return order[(week + SERIES_OFFSET.get(kind, 0)) % len(order)]


def page_hashtags() -> list[str]:
    """The page's own tags, the same on every post so followers can find the rest of the series."""
    branding = json.loads((Path(__file__).resolve().parents[1] / "config/branding.json").read_text(encoding="utf-8"))
    return branding.get("hashtags") or []


def payload(post: dict) -> dict:
    return {"title": post["title"], "body": post["body"], "topic": post["topic"],
            "slides": json.loads(post["slides"]), "evidence": json.loads(post["evidence"]),
            "visuals": visuals(post)}


def visuals(post: dict) -> list[dict]:
    """The per-slide drawing specs, or [] for a post written before they existed (the renderer then falls back
    to its own keyword-matched symbol, exactly as it used to)."""
    try:
        stored = json.loads(post["visuals"] or "[]")
    except (KeyError, TypeError, ValueError):
        return []
    return stored if isinstance(stored, list) else []


STEP_MARKER = re.compile(r"(?:(?<=^)|(?<=\s))(\d{1,2})\.(?=\s+\S)")


def format_steps(body: str) -> str:
    """Put each numbered step on its own line.

    Models often return "1. ... 2. ... 3. ..." inside a single paragraph, which lands on Facebook as a wall of
    text. Only a genuine run is broken apart - markers that start at 1 and count up - so an ordinary sentence
    that happens to contain a number, a decimal or a version is left alone. Running it twice changes nothing.
    """
    paragraphs = []
    for paragraph in body.split("\n"):
        run, expected = [], 1
        for match in STEP_MARKER.finditer(paragraph):
            if int(match.group(1)) == expected:
                run.append(match)
                expected += 1
        if len(run) < 2:
            paragraphs.append(paragraph)
            continue
        pieces, previous = [], 0
        for match in run:
            piece = paragraph[previous:match.start()].strip()
            if piece:
                pieces.append(piece)
            previous = match.start()
        pieces.append(paragraph[previous:].strip())
        paragraphs.append("\n".join(pieces))
    return "\n".join(paragraphs)


def hashtags(post: dict) -> list[str]:
    """The tags stored with a post, or none for one written before they existed."""
    try:
        stored = json.loads(post["hashtags"] or "[]")
    except (KeyError, TypeError, ValueError):
        return []
    return [str(tag) for tag in stored] if isinstance(stored, list) else []


def imported(post: dict) -> bool:
    """Written and reviewed outside the tool, so there is no stored source document to check it against.

    These arrive from the daily spreadsheet already settled by the operator. Every other gate still applies -
    media present, approval recorded, schedule in the future - but the draft validators exist to compare a
    post against the document it was written from, and this kind of post has no such document.
    """
    return post["document_id"] is None


def caption(store: Store, post: dict) -> str:
    """What goes on Facebook: title, body, and the tags on their own line at the end.

    The source URL and the date it was checked stay in the tool - the review screen and the exported bundle -
    so the post itself still reads like something a person wrote.

    A post that arrived with its wording already settled carries that wording verbatim instead. It was read
    and approved as one piece of text, so reassembling it from parts here could only change what was agreed.
    """
    if post.get("caption"):
        return post["caption"]
    tags = hashtags(post)
    body = f"{post['title']}\n\n{format_steps(post['body'])}"
    return f"{body}\n\n{' '.join(tags)}" if tags else body


# Each kind gets its own slot in the day, because posts.scheduled is unique and a video and a card should
# not land on the follower's feed at the same minute anyway.
PUBLISH_SETTING = {"video": ("publish_time", "20:00"), "image": ("publish_time_image", "12:00")}


TOPIC_RATIO, TITLE_RATIO = .75, .7


def closest(content: dict, history: list[dict]) -> dict | None:
    """The scheduled post this draft treads on, or None if it is different enough from all of them.

    The topic is an identifier the model invents, so two posts off the same page can come back as
    "audio_understanding_and_transcription" and "audio_analysis_and_transcription" and slip past a check on
    the topic alone. The title is what a follower actually reads, so it is compared too.

    Which post was matched is returned, not just the fact of a match: the model cannot avoid a collision it
    has not been told about, and "pick a different topic" is far weaker advice than naming the post it has
    just written a second time.
    """
    found, best = None, 0.0
    for field, limit in (("topic", TOPIC_RATIO), ("title", TITLE_RATIO)):
        mine = str(content.get(field, "")).casefold()
        for post in history:
            ratio = SequenceMatcher(None, mine, str(post[field]).casefold()).ratio()
            if ratio > limit and ratio > best:
                found, best = post, ratio
    return found


def repeats(content: dict, history: list[dict]) -> bool:
    return closest(content, history) is not None


def rejection_notes(content: dict, document: dict, errors: list[str], repeated: dict | None = None) -> str:
    """Turn the validator's verdict into an instruction the model can act on.

    The checks already know exactly what was wrong, and saying so is far more likely to produce a usable
    draft than asking the same question again and hoping.
    """
    notes = []
    if "content_length" in errors:
        # Said in the unit that is actually measured, and with the count of the draft just refused, because
        # "too long" on its own leaves the model guessing by how much.
        notes.append(f"Your previous draft's body came to {len(content.get('body', '').split())} pieces when "
                     f"split on spaces - Vietnamese counts every syllable as a piece. The hard limit is "
                     f"{BODY_MAX} and the target is {BODY_AIM[0]}-{BODY_AIM[1]}. Cut it down.")
    if "evidence_invalid" in errors:
        normalized = " ".join(document["body"].split())
        bad = [item.get("quote", "") for item in content.get("evidence") or []
               if not isinstance(item, dict) or not quoted(str(item.get("quote", "")), normalized)]
        notes.append(f"{len(bad)} of your previous quotes were not in the document word for word. Choose "
                     "plain prose sentences you can copy exactly, and give only three to five of them.")
    if "content_conflict" in errors:
        notes.append("Do not return conflicts. If the document cannot support a claim, write about something "
                     "else it does support.")
    if "slides_invalid" in errors:
        notes.append("Return exactly six slides, each a short spoken sentence of at most 180 characters.")
    if "duplicate_topic" in errors and repeated:
        notes.append(f'Your previous draft covered ground already taken by a post called '
                     f'"{repeated["title"]}" (topic: {repeated["topic"]}). Do not write that post again. '
                     f'Pick a different question the document answers - a different stage of the work, a '
                     f'different thing that goes wrong - and give it a title no one could confuse with '
                     f'that one. Changing a few words of the same title is not enough.')
    return (" Your previous attempt was rejected. " + " ".join(notes)) if notes else ""


def drafted(store: Store, generator, document: dict, angle: str,
            history: list[dict] = ()) -> tuple[dict | None, list[str]]:
    """One day's content, with a second try when the first draft is turned away.

    Two different things turn a draft away and both have to be handled the same way here. A draft can fail
    the validators, or it can be a near-repeat of a post already scheduled. The repeat used to be caught by
    the caller, after this function had returned success - which meant the draft was never dropped from the
    cache. Pressing "draft the week" again then replayed that very draft, found the same repeat, and the day
    could never fill however many times you pressed, without so much as an API call to show for it.

    The first call carries no nonce so an identical question reuses the cached answer. A retry must carry
    one, or it would be handed back the draft that was just refused.
    """
    forget = getattr(generator, "forget", None)
    ask, errors = angle, []
    for attempt in range(2):
        # The first ask carries no nonce at all, so an identical question reuses the cached answer.
        nonce = (uuid.uuid4().hex,) if attempt else ()
        content = generator.generate(document, ask, *nonce)
        errors = validate(content, document)
        repeated = closest(content, history) if not errors else None
        if repeated:
            errors = ["duplicate_topic"]
        if not errors:
            return content, []
        if forget:
            forget()      # a refused draft left in the cache is replayed on every later press
        if attempt:
            break
        notes = rejection_notes(content, document, errors, repeated)
        if not notes:
            break
        ask = angle + notes
    return None, errors


def generate_week(store: Store, start: date, generator=None, *, kind: str = "video") -> dict:
    """One week of one kind. Video and image posts are drafted separately so each press costs seven Gemini
    calls rather than fourteen, and so a failure on one kind leaves the other week intact."""
    if start.weekday() != 0:
        raise WorkflowError("monday_required")
    if kind not in PUBLISH_SETTING:
        raise WorkflowError("content_invalid")
    generator = generator or Gemini(store, kind)
    model = model_for(store, kind)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    documents = store.rows("""SELECT d.*,s.verified,s.category FROM documents d
      JOIN sources s ON s.id=d.source_id WHERE s.enabled=1 AND s.verified=1
      AND d.id=(SELECT d2.id FROM documents d2 WHERE d2.url=d.url ORDER BY d2.fetched DESC,d2.id DESC LIMIT 1)
      AND d.fetched>=? ORDER BY d.fetched DESC""", ((datetime.now(timezone.utc) - timedelta(days=7)).isoformat(),))
    history = store.rows("SELECT p.*,d.url FROM posts p JOIN documents d ON d.id=p.document_id WHERE p.created>=?", (cutoff,))
    zone = ZoneInfo(store.setting("timezone", "Asia/Ho_Chi_Minh"))
    setting, fallback = PUBLISH_SETTING[kind]
    publish_time = time.fromisoformat(store.setting(setting, fallback))
    # "ids" lets the caller build the media for exactly these posts, without guessing which rows are new.
    result = {"created": 0, "skipped": 0, "failed": 0, "issues": [], "kind": kind, "ids": []}
    # How often each source has already been drawn on this week. A set would only say "used at all", and once
    # every source was used the same one got picked for every remaining day - four of one week's six posts
    # came off a single page. Counting spreads the week evenly over whatever sources the category has.
    week_uses = Counter(p["url"] for p in history
                        if start <= datetime.fromisoformat(p["scheduled"]).astimezone(zone).date() < start + timedelta(days=7))
    category = series_category(store, start, kind)
    result["series"] = category
    for day in range(7):
        today = start + timedelta(days=day)
        scheduled = datetime.combine(today, publish_time, zone).astimezone(timezone.utc).isoformat()
        # Is this day already written? Two separate reasons to skip, and both are needed.
        #
        # By calendar day, for this kind: pressing again is how a week that came out short gets filled, so
        # the question has to be "is Tuesday's video written" rather than "is that exact minute taken".
        # Once Facebook has moved a post to a different hour the old timestamp is free again, and a
        # by-the-second check would cheerfully write Tuesday a second time.
        #
        # By exact timestamp, for any kind: posts.scheduled is UNIQUE, so if the two formats are aimed at
        # the same time of day the insert would fail outright. Skipping says so instead of losing the post.
        #
        # Rejected drafts count as occupying their day either way; the slot is genuinely taken.
        span = [datetime.combine(d, time.min, zone).astimezone(timezone.utc).isoformat()
                for d in (today, today + timedelta(days=1))]
        if store.rows("""SELECT id FROM posts
          WHERE (kind=? AND scheduled>=? AND scheduled<?) OR scheduled=?""", (kind, *span, scheduled)):
            result["skipped"] += 1
            continue
        if scheduled <= now():
            result["issues"].append("future_required")
            continue
        if not documents:
            result["issues"].append("documents_missing")
            break
        # Stay on the week's topic first; a document already used earlier this week may be revisited for a
        # different angle (the topic-duplicate check below still guards against an actual repeat). Only spill
        # into another category, flagged, when the series category has no source at all.
        doc = min(documents, key=lambda d: (d["category"] != category, week_uses[d["url"]]))
        if doc["category"] != category:
            result["issues"].append("series_fallback")
        try:
            # Titles, not only topic identifiers. A draft is turned away for a title too close to one
            # already scheduled, and the model was never shown those titles - it was being marked on an
            # answer sheet it could not see. Five posts in one week came back as near-rewordings of each
            # other's titles for exactly that reason.
            taken = [{"title": p["title"], "topic": p["topic"]} for p in history]
            angle = (doc["category"] + "; Choose a distinct useful topic. These posts already exist - do not"
                     " write any of them again, and do not give your post a title that could be confused"
                     " with one of theirs: " + json.dumps(taken, ensure_ascii=False))
            week_uses[doc["url"]] += 1      # counted whether or not it works out, so the next day moves on
            content, errors = drafted(store, generator, doc, angle, history)
            if errors:
                result["issues"].extend(errors)
                # Kept so the cost of a model can be weighed against how often its drafts are thrown away,
                # which is the only honest way to judge whether a dearer model is worth it.
                store.execute("INSERT INTO events(post_id,action,details,created) VALUES (NULL,?,?,?)",
                              ("draft_rejected", f"{model}: {','.join(errors)}", now()))
                continue
            post_id = store.execute("""INSERT INTO posts(document_id,title,body,slides,visuals,hashtags,evidence,topic,kind,scheduled,created,model)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (doc["id"], content["title"], content["body"],
                  json.dumps(content["slides"], ensure_ascii=False),
                  json.dumps(sanitize_visuals(content, content["slides"]), ensure_ascii=False),
                  json.dumps(sanitize_hashtags(content, page_hashtags()), ensure_ascii=False),
                  json.dumps(content["evidence"], ensure_ascii=False),
                  content["topic"], kind, scheduled, now(), model))
            result["ids"].append(post_id)
            history.append({"url": doc["url"], "topic": content["topic"], "title": content["title"]})
            result["created"] += 1
        except WorkflowError as exc:
            result["issues"].append(str(exc))
            break
    # Every day that ended with neither a post nor a post already there. Counted by subtraction rather than
    # by incrementing at each failure, so a day lost to a break - no documents, a dead key - is reported too
    # instead of vanishing from the tally. This is the number that tells you to press again.
    result["failed"] = 7 - result["created"] - result["skipped"]
    # The same complaint from three documents is one thing to fix, not three lines to read.
    result["issues"] = list(dict.fromkeys(result["issues"]))
    return result


def edit(store: Store, post_id: int, content: dict, scheduled: str):
    # Remote schedules must be handled on Facebook, never silently overwritten locally.
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        post = dict(db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone())
        if post["status"] in {"scheduled", "published", "sending", "uncertain"} or post["remote_id"]:
            raise WorkflowError("remote_locked")
        if datetime.fromisoformat(scheduled) <= datetime.now(timezone.utc):
            raise WorkflowError("future_required")
        # Freshly written content brings its own drawing specs. A hand edit does not, so the stored ones are
        # kept while the spoken lines are untouched and dropped the moment they change - a label lifted from
        # the old wording must never stay on screen next to a new sentence.
        if "visuals" in content:
            specs = json.dumps(sanitize_visuals(content, content["slides"]), ensure_ascii=False)
        else:
            specs = post.get("visuals") if content["slides"] == json.loads(post["slides"]) else None
        # Tags are built from the title and body, so a rewrite of either invalidates them.
        if "hashtags" in content:
            tags = json.dumps(sanitize_hashtags(content, page_hashtags()), ensure_ascii=False)
        elif content["title"] == post["title"] and content["body"] == post["body"]:
            tags = post.get("hashtags")
        else:
            tags = None
        db.execute("""UPDATE posts SET title=?,body=?,slides=?,visuals=?,hashtags=?,evidence=?,topic=?,scheduled=?,
          revision=revision+1,approved_revision=NULL,asset=NULL,asset_revision=NULL,status='pending',error=NULL WHERE id=?""",
                   (content["title"], content["body"], json.dumps(content["slides"], ensure_ascii=False), specs, tags,
                    json.dumps(content["evidence"], ensure_ascii=False), content["topic"], scheduled, post_id))
        db.execute("INSERT INTO events(post_id,action,details,created) VALUES (?,?,?,?)", (post_id, "edited", "", now()))


def regenerate(store: Store, post_id: int):
    post = store.post(post_id)
    if post["status"] in {"scheduled", "published", "sending", "uncertain"}:
        raise WorkflowError("remote_locked")
    if imported(post):
        raise WorkflowError("imported_locked")
    doc = store.document(post["document_id"])
    content = Gemini(store, post["kind"]).generate(doc, post["topic"], uuid.uuid4().hex)
    errors = validate(content, doc)
    if errors:
        raise WorkflowError(errors[0])
    # rewritten words always get freshly checked drawings and tags
    content.setdefault("visuals", [])
    content.setdefault("hashtags", [])
    edit(store, post_id, content, post["scheduled"])


def approve(store: Store, post_id: int, reviewed: bool):
    if not reviewed:
        raise WorkflowError("review_required")
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        post = dict(db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone())
        if post["status"] not in {"pending", "approved", "error"} or post["remote_id"]:
            raise WorkflowError("remote_locked")
        if not imported(post):
            errors = validate(payload(post), store.document(post["document_id"]))
            if errors:
                raise WorkflowError(errors[0])
        if not post["asset"] or post["asset_revision"] != post["revision"] or not store.asset_path(post["asset"]).is_file():
            raise WorkflowError("media_required")
        db.execute("UPDATE posts SET status='approved',approved_revision=revision,error=NULL WHERE id=?", (post_id,))
        db.execute("INSERT INTO events(post_id,action,details,created) VALUES (?,?,?,?)", (post_id, "approved", str(post["revision"]), now()))


def reject(store: Store, post_id: int, reviewed: bool, reason: str = ""):
    """Discard a draft without publishing anything. Editing or regenerating a rejected post (unchanged elsewhere)
    brings it back to 'pending' and reuses its time slot, so no schedule gap is left behind."""
    if not reviewed:
        raise WorkflowError("review_required")
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        post = dict(db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone())
        if post["status"] not in {"pending", "approved", "error"} or post["remote_id"]:
            raise WorkflowError("remote_locked")
        db.execute("UPDATE posts SET status='rejected',approved_revision=NULL,error=NULL WHERE id=?", (post_id,))
        db.execute("INSERT INTO events(post_id,action,details,created) VALUES (?,?,?,?)",
                   (post_id, "rejected", reason.strip()[:500], now()))


def ready(store: Store, post: dict):
    if post["status"] != "approved" or post["approved_revision"] != post["revision"]:
        raise WorkflowError("approval_required")
    if post["asset_revision"] != post["revision"] or not post["asset"] or not store.asset_path(post["asset"]).is_file():
        raise WorkflowError("media_required")
    if not imported(post):
        errors = validate(payload(post), store.document(post["document_id"]))
        if errors:
            raise WorkflowError(errors[0])
    if datetime.fromisoformat(post["scheduled"]) <= datetime.now(timezone.utc):
        raise WorkflowError("future_required")
