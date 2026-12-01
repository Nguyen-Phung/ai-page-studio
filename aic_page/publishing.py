import sqlite3
import json
import re
from datetime import datetime, timedelta, timezone
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED

from urllib.parse import urlparse

import requests
from .credentials import get_secret
from .generation import WorkflowError
from .storage import Store, now
from .workflow import approve, caption, imported, ready


class MetaAPIError(WorkflowError):
    """Expose numeric diagnostics only; never retain raw responses or tokens."""

    def __init__(self, status: int, error: dict):
        self.http_status = status
        self.code = error.get("code") if type(error.get("code")) is int else None
        self.subcode = error.get("error_subcode") if type(error.get("error_subcode")) is int else None
        key = "meta_failed"
        if self.code == 190:
            # Code 190 covers every token problem; only the subcode says what to actually do about it.
            key = {463: "meta_token_expired", 467: "meta_token_expired", 460: "meta_token_password",
                   458: "meta_token_reauthorise", 492: "meta_token_not_admin"}.get(self.subcode, "meta_token_invalid")
        elif self.code in {10, 200}:
            key = "meta_permission_denied"
        elif self.code == 100:
            key = "meta_request_invalid"
        super().__init__(key)


class Meta:
    def __init__(self, store: Store):
        self.store = store
        self.page = str(store.setting("page_id", ""))
        self.version = store.setting("graph_version", "")
        self.token = get_secret("facebook")
        if not self.page.isdigit() or not re.fullmatch(r"v\d+\.0", self.version) or not self.token:
            raise WorkflowError("meta_config")

    def request(self, method: str, path: str, **kwargs) -> dict:
        try:
            timeout = kwargs.pop("timeout", (10, 90))
            response = requests.request(method, f"https://graph.facebook.com/{self.version}/{path}",
                                        headers={"Authorization": f"Bearer {self.token}"},
                                        timeout=timeout, **kwargs)
            if response.status_code >= 400:
                try:
                    body = response.json()
                    error = body.get("error", {}) if isinstance(body, dict) else {}
                except ValueError:
                    error = {}
                raise MetaAPIError(response.status_code, error if isinstance(error, dict) else {})
            result = response.json()
            if not isinstance(result, dict):
                raise WorkflowError("meta_uncertain")
            return result
        except (requests.RequestException, ValueError):
            raise WorkflowError("meta_uncertain") from None

    def preflight(self) -> dict:
        identity = self.request("GET", "me", params={"fields": "id,name"})
        if str(identity.get("id")) != self.page:
            raise WorkflowError("page_mismatch")
        # tasks belongs to the User /accounts edge, not fields on the Page node.
        page = self.request("GET", self.page, params={"fields": "id,name"})
        if str(page.get("id")) != self.page:
            raise WorkflowError("page_mismatch")
        # Reading Page identity is not proof of permission to publish or schedule.
        return {"id": page["id"], "name": page.get("name", "")}

    def reconcile(self, post_id: int) -> str:
        post = self.store.post(post_id)
        if not post["remote_id"]:
            raise WorkflowError("manual_reconcile")
        # API uploads return Video IDs; manually entered Page post IDs use Post fields.
        video = post["kind"] == "video" and "_" not in post["remote_id"]
        fields = ("id,published,scheduled_publish_time,created_time,status" if video
                  else "id,is_published,scheduled_publish_time,created_time")
        remote = self.request("GET", post["remote_id"], params={"fields": fields})
        if str(remote.get("id")) != post["remote_id"]:
            raise WorkflowError("meta_uncertain")
        if video:
            processing = remote.get("status", {})
            processing = processing.get("video_status") if isinstance(processing, dict) else None
            if processing == "error":
                self.store.execute("UPDATE posts SET status='uncertain',error='video_processing_failed' WHERE id=?", (post_id,))
                raise WorkflowError("video_processing_failed")
            if processing in {"processing", "uploading"}:
                self.store.execute("UPDATE posts SET status='uncertain',error='video_processing' WHERE id=?", (post_id,))
                return "video_processing"
            if processing != "ready":
                raise WorkflowError("meta_uncertain")
        stamp = self.remote_time(remote.get("scheduled_publish_time"), strict=True)
        published = remote.get("published" if video else "is_published")
        if published is True:
            status = "published"
            # Facebook stops reporting a scheduled time once a post is out, so the calendar was left showing
            # a plan that never happened. created_time is when the post actually went live.
            stamp = self.remote_time(remote.get("created_time")) or stamp
        elif published is False and stamp is not None:
            status = "scheduled"
        else:
            raise WorkflowError("meta_uncertain")
        if stamp is not None:
            self.adopt_schedule(post, stamp)
        self.store.execute("UPDATE posts SET status=?,error=NULL WHERE id=?", (status, post_id))
        self.store.event(post_id, "remote_confirmed", status)
        return status

    @staticmethod
    def remote_time(value, strict: bool = False) -> int | None:
        """A Unix second from whatever Facebook sent: an epoch int, or an ISO string like 2026-09-24T02:48:00+0000.

        `strict` is for the scheduled time, where a value that cannot be read means the confirmation itself is
        not trustworthy. The published time is only used to label the calendar, so garbage there is ignored
        rather than failing a reconcile that has already established the post is live.
        """
        if value is None:
            return None
        try:
            return int(value) if str(value).isdigit() else int(datetime.fromisoformat(str(value)).timestamp())
        except (TypeError, ValueError, OverflowError):
            if strict:
                raise WorkflowError("meta_uncertain") from None
            return None

    def adopt_schedule(self, post: dict, stamp: int):
        """Take Facebook's time for a post that is already on Facebook.

        Once a post has been sent, the schedule lives there: moving it in Business Suite is the only way to
        change it, and the tool cannot move it back. Treating the difference as an error left the tool
        showing a time that was simply no longer true, so the remote time is adopted and the change is
        written to the post's history instead.
        """
        moved = datetime.fromtimestamp(stamp, timezone.utc)
        if abs(stamp - int(datetime.fromisoformat(post["scheduled"]).timestamp())) <= 60:
            return
        try:
            self.store.execute("UPDATE posts SET scheduled=? WHERE id=?", (moved.isoformat(), post["id"]))
        except sqlite3.IntegrityError:
            # Another post already holds that minute, so the two would be indistinguishable in the calendar.
            raise WorkflowError("slot_occupied") from None
        self.store.event(post["id"], "schedule_adopted", f"{post['scheduled']} -> {moved.isoformat()}")

    @staticmethod
    def remote_id(result: dict) -> str:
        identifier = str(result.get("id", ""))
        if not re.fullmatch(r"[0-9]+(?:_[0-9]+)?", identifier):
            raise WorkflowError("meta_uncertain")
        return identifier

    def _schedule_photo(self, post: dict, timestamp: int) -> str:
        with self.store.asset_path(post["asset"]).open("rb") as media:
            photo = self.request("POST", f"{self.page}/photos", data={"published": "false"}, files={"source": media})
        photo_id = self.remote_id(photo)
        self.store.event(post["id"], "photo_uploaded", photo_id)
        result = self.request("POST", f"{self.page}/feed", data={
            "message": caption(self.store, post), "published": "false",
            "scheduled_publish_time": timestamp,
            "attached_media[0]": json.dumps({"media_fbid": photo_id})})
        return self.remote_id(result)

    def _schedule_video(self, post: dict, timestamp: int) -> str:
        with self.store.asset_path(post["asset"]).open("rb") as media:
            result = self.request("POST", f"{self.page}/videos", data={
                "title": post["title"], "description": caption(self.store, post),
                "published": "false", "unpublished_content_type": "SCHEDULED",
                "scheduled_publish_time": timestamp},
                files={"source": ("video.mp4", media, "video/mp4")}, timeout=(10, 300))
        return self.remote_id(result)

    def _schedule_reel(self, post: dict, timestamp: int) -> str:
        """Reels Publishing API: start -> upload bytes to rupload -> finish as SCHEDULED."""
        start = self.request("POST", f"{self.page}/video_reels", data={"upload_phase": "start"})
        video_id = self.remote_id({"id": start.get("video_id")})
        # Persist the ID immediately so a failure later can still be reconciled, never re-uploaded blindly.
        self.store.execute("UPDATE posts SET remote_id=? WHERE id=?", (video_id, post["id"]))
        upload_url = start.get("upload_url")
        if not isinstance(upload_url, str) or urlparse(upload_url).hostname != "rupload.facebook.com"                 or not upload_url.startswith("https://"):
            raise WorkflowError("meta_uncertain")
        asset = self.store.asset_path(post["asset"])
        try:
            with asset.open("rb") as media:
                response = requests.post(upload_url, data=media, timeout=(10, 600), headers={
                    "Authorization": f"OAuth {self.token}", "offset": "0", "file_size": str(asset.stat().st_size)})
            uploaded = response.status_code < 400 and response.json().get("success") is True
        except (requests.RequestException, ValueError, AttributeError):
            uploaded = False
        if not uploaded:
            raise WorkflowError("meta_uncertain")
        self.store.event(post["id"], "reel_uploaded", video_id)
        finish = self.request("POST", f"{self.page}/video_reels", data={
            "upload_phase": "finish", "video_id": video_id, "video_state": "SCHEDULED",
            "scheduled_publish_time": timestamp, "title": post["title"],
            "description": caption(self.store, post)})
        if finish.get("success") is not True:
            raise WorkflowError("meta_uncertain")
        return video_id

    def schedule(self, post_id: int) -> str:
        if self.store.setting("paused", False):
            raise WorkflowError("paused_error")
        post = self.store.post(post_id)
        ready(self.store, post)
        if post["kind"] not in {"image", "video"}:
            raise WorkflowError("content_invalid")
        if not self.store.setting("meta_schedule_enabled", False):
            raise WorkflowError("schedule_disabled")
        target = datetime.fromisoformat(post["scheduled"])
        if not datetime.now(timezone.utc) + timedelta(minutes=20) < target < datetime.now(timezone.utc) + timedelta(days=28):
            raise WorkflowError("schedule_window")
        self.preflight()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("""UPDATE posts SET status='sending',error=NULL
              WHERE id=? AND status='approved' AND revision=? AND approved_revision=revision AND remote_id IS NULL""",
                                (post_id, post["revision"]))
            if cursor.rowcount != 1:
                raise WorkflowError("approval_required")
        self.store.event(post_id, "sending")
        try:
            upload = self._schedule_photo
            if post["kind"] == "video":
                upload = self._schedule_reel if self.store.setting("reels_api", True) else self._schedule_video
            remote_id = upload(post, int(target.timestamp()))
            self.store.execute("UPDATE posts SET remote_id=? WHERE id=?", (remote_id, post_id))
            return self.reconcile(post_id)
        except WorkflowError as exc:
            self.store.execute("UPDATE posts SET status='uncertain',error=? WHERE id=?", (str(exc), post_id))
            self.store.event(post_id, "uncertain", str(exc))
            raise
        except (KeyError, OSError, TypeError, ValueError):
            self.store.execute("UPDATE posts SET status='uncertain',error='meta_uncertain' WHERE id=?", (post_id,))
            self.store.event(post_id, "uncertain")
            raise WorkflowError("meta_uncertain") from None


def export_posts(store: Store, post_ids: list[int]) -> bytes:
    buffer = BytesIO()
    manifest = []
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        for post_id in post_ids:
            post = store.post(post_id)
            ready(store, post)
            folder = f"{post_id}-r{post['revision']}"
            archive.writestr(f"{folder}/caption.txt", caption(store, post))
            if imported(post):
                # Its source line is written into the caption itself, which is already in the bundle.
                archive.writestr(f"{folder}/nguon.txt", "Nguồn: xem cuối caption.txt\n")
            else:
                document = store.document(post["document_id"])
                # The caption carries no source line any more; keep it here for the operator's own checking.
                archive.writestr(f"{folder}/nguon.txt", f"Nguồn: {document['url']}\nKiểm tra: {document['fetched'][:10]}\n")
            asset = store.asset_path(post["asset"])
            archive.write(asset, f"{folder}/{asset.name}")
            manifest.append({"id": post_id, "revision": post["revision"], "scheduled_utc": post["scheduled"],
                             "timezone": store.setting("timezone", "Asia/Ho_Chi_Minh"), "kind": post["kind"],
                             "source_url": document["url"], "source_checked": document["fetched"][:10]})
        archive.writestr("schedule.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        archive.writestr("README.txt", "Mở Meta Business Suite → Tạo bài → dán caption, tải media → chọn lịch trong schedule.json.\n"
                         "Xuất gói KHÔNG đồng nghĩa đã lên lịch. Quay lại tool xác nhận từng bài sau khi kiểm tra trên Facebook.\n"
                         "Nếu chỉnh sửa bản nháp, gói cũ không còn hợp lệ; hãy xuất lại.\n")
    for post_id in post_ids:
        store.event(post_id, "exported")
    return buffer.getvalue()


def confirm_manual(store: Store, post_id: int, remote_id: str, published: bool = False):
    if not re.fullmatch(r"[0-9]+(?:_[0-9]+)?", remote_id.strip()):
        raise WorkflowError("remote_id_invalid")
    post = store.post(post_id)
    if post["status"] in {"sending", "uncertain"}:
        # Explicit manual reconciliation preserves the publication lock.
        pass
    elif post["status"] == "scheduled" and published:
        pass
    else:
        ready(store, post)
    store.execute("UPDATE posts SET status=?,remote_id=?,error=NULL WHERE id=?",
                  ("published" if published else "scheduled", remote_id.strip(), post_id))
    store.event(post_id, "manual_confirmed", "published" if published else "scheduled")


def release_uncertain(store: Store, post_id: int, checked: bool):
    if not checked:
        raise WorkflowError("review_required")
    post = store.post(post_id)
    if post["status"] not in {"sending", "uncertain"}:
        raise WorkflowError("remote_locked")
    store.execute("UPDATE posts SET status='pending',remote_id=NULL,approved_revision=NULL,error=NULL WHERE id=?", (post_id,))
    store.event(post_id, "manual_absence_confirmed")


def approve_and_schedule(store: Store, post_ids: list[int], reviewed: bool, on_progress=None) -> dict:
    """Approve a run of posts and hand each approved one straight to Facebook.

    Every post stands alone: one that fails a check, or that Facebook refuses, must not stop the rest. The
    token is checked once up front - if it is dead there is no point uploading anything, so the posts are
    approved and left for the calendar screen rather than each one failing separately against Meta.
    """
    if not reviewed:
        raise WorkflowError("review_required")
    result = {"approved": 0, "sent": 0, "failed": 0, "issues": []}
    meta = None
    if store.setting("meta_schedule_enabled", False):
        try:
            meta = Meta(store)
            meta.preflight()
        except WorkflowError as exc:
            result["issues"].append(str(exc))
            meta = None
    else:
        result["issues"].append("schedule_disabled")
    for index, post_id in enumerate(post_ids, 1):
        try:
            approve(store, post_id, reviewed)
            result["approved"] += 1
        except WorkflowError as exc:
            result["failed"] += 1
            result["issues"].append(str(exc))
            store.execute("UPDATE posts SET error=? WHERE id=?", (str(exc), post_id))
        else:
            if meta:
                try:
                    meta.schedule(post_id)
                    result["sent"] += 1
                except WorkflowError as exc:
                    result["failed"] += 1
                    result["issues"].append(str(exc))
        if on_progress:
            on_progress(index, len(post_ids))
    result["issues"] = list(dict.fromkeys(result["issues"]))
    return result


def unsettled(store: Store) -> list[int]:
    """Posts Facebook may still have something new to say about.

    Anything sent but not yet confirmed published: a scheduled post can be moved, or published early, from
    Business Suite at any moment. It stays in this set until a reconcile finds it live - and that same
    reconcile records when it actually went out - so the set empties itself.
    """
    return [p["id"] for p in store.rows("""SELECT id FROM posts WHERE remote_id IS NOT NULL
      AND status IN ('uncertain','scheduled') ORDER BY scheduled""")]


def reconcile_many(store: Store, post_ids: list[int], on_progress=None) -> dict:
    """Ask Facebook about every post still waiting on an answer, in one pass.

    A Reel takes minutes to process, so the ones uploaded together all sit at "uncertain" together and used
    to need one press each. Anything still processing simply stays as it was and can be asked again later.
    """
    result = {"ok": 0, "failed": 0, "issues": [], "statuses": {}}
    try:
        meta = Meta(store)
    except WorkflowError as exc:
        return {**result, "failed": len(post_ids), "issues": [str(exc)]}
    for index, post_id in enumerate(post_ids, 1):
        try:
            result["statuses"][post_id] = meta.reconcile(post_id)
            result["ok"] += 1
        except WorkflowError as exc:
            result["failed"] += 1
            result["issues"].append(str(exc))
        if on_progress:
            on_progress(index, len(post_ids))
    result["issues"] = list(dict.fromkeys(result["issues"]))
    return result
