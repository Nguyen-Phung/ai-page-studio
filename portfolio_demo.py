"""Launch an offline AI Page Studio demonstration with synthetic data."""
import argparse
import hashlib
import ipaddress
import json
import os
import socket
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from streamlit.web import cli

from aic_page import credentials, insights, manual
from aic_page.media import build_media
from aic_page.publishing import confirm_manual
from aic_page.storage import Store, now
from aic_page.workflow import approve


ROOT = Path(__file__).resolve().parent
SOURCE_URL = "https://example.invalid/synthetic/editorial-review"
SOURCE_TEXT = "Mỗi bài cần có nguồn, bước kiểm tra nội dung và lịch đăng được duyệt."
POST_BODY = """Bạn chuẩn bị một bài mới cho trang và muốn biết lúc nào bản nháp có thể chuyển sang duyệt.
Trong ví dụ giả lập này, mỗi bài có một tài liệu tham chiếu và một khung giờ dự kiến.
Nhóm biên tập lưu hai thông tin đó cùng với nội dung để khi mở lại, mọi người thấy được bài đang dựa vào đâu.

1. Bắt đầu bằng cách chọn một nguồn và đọc đoạn minh họa trước khi soạn.
2. Ghi lại câu trích có liên quan rồi viết phần giải thích bằng lời của mình. Chỉ giữ các ý có thể đối chiếu.
3. Xem ảnh minh họa và kiểm tra giờ đăng trước khi đánh dấu đã xem. Nếu còn chỉnh sửa, dành thời gian để kiểm tra bản mới.

Ví dụ trong bộ demo, người duyệt đọc đoạn nói về việc gắn nguồn với từng bài và đối chiếu nó với câu mở đầu.
Sau đó họ xem ảnh, chuyển trạng thái và xem bản ghi xuất hiện trong lịch. Nhóm có thể quay lại kiểm tra từng bước qua các màn hình riêng.
Nếu tài liệu thay đổi thì cần đọc lại phần liên quan trước khi quyết định. Điều cần nhớ là bản nháp và bản đã duyệt có hai mục đích khác nhau.
"""
SLIDES = ["Chọn một tài liệu làm nguồn", "Ghi đoạn trích để đối chiếu", "Viết bản nháp từ nguồn",
          "Đọc lại ảnh trước khi duyệt", "Kiểm tra lịch của bản đã duyệt"]


def block_external_io():
    def loopback(host):
        try:
            return ipaddress.ip_address(host).is_loopback
        except (TypeError, ValueError):
            return host == "localhost"

    def guard(method):
        def guarded(sock, address, *args, **kwargs):
            if not isinstance(address, tuple) or not loopback(address[0]):
                raise OSError("External network is disabled in the demo.")
            return method(sock, address, *args, **kwargs)
        return guarded

    resolve = socket.getaddrinfo

    def local_dns(host, *args, **kwargs):
        if not loopback(host):
            raise OSError("External DNS is disabled in the demo.")
        return resolve(host, *args, **kwargs)

    def disabled(*args, **kwargs):
        raise RuntimeError("demo_external_io_disabled")

    socket.getaddrinfo = local_dns
    socket.socket.connect = guard(socket.socket.connect)
    socket.socket.connect_ex = guard(socket.socket.connect_ex)
    requests.sessions.Session.request = disabled
    credentials.api = disabled


def make_response(store, document_id, scheduled, title, topic):
    request = manual.create_request(store, document_id, "image", scheduled.isoformat())
    return {"request_id": request, "source_digest": store.document(document_id)["digest"],
            "title": title, "topic": topic, "body": POST_BODY, "slides": SLIDES,
            "evidence": [{"claim": "Đối chiếu nguồn và lịch trước khi duyệt", "quote": SOURCE_TEXT}], "conflicts": []}


def populate(store):
    for name, value in {"timezone": "Asia/Tokyo", "auto_collect": False, "meta_schedule_enabled": False,
                        "drive_import_enabled": False, "auto_approve": False}.items():
        store.set(name, value)
    source = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                           ("デモ資料（架空）", SOURCE_URL, "work"))
    digest = hashlib.sha256(SOURCE_TEXT.encode()).hexdigest()
    document = store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                             (source, SOURCE_URL, "公開前レビューの手順（架空）", SOURCE_TEXT, digest, now()))
    current = datetime.now(timezone.utc).replace(hour=11, minute=0, second=0, microsecond=0)
    samples = [("Kiểm tra nguồn trước khi duyệt", "source-check", "pending"),
               ("Cách phân biệt bản nháp và bản duyệt", "revision-gate", "approved"),
               ("Sắp xếp bài theo lịch biên tập", "weekly-calendar", "scheduled"),
               ("Ghi lại kết quả sau khi đăng", "reporting-example", "published")]
    for offset, (title, topic, status) in enumerate(samples, 1):
        response = make_response(store, document, current + timedelta(days=offset), title, topic)
        post = manual.import_response(store, response["request_id"], json.dumps(response, ensure_ascii=False))
        build_media(store, post)
        if status != "pending":
            approve(store, post, True)
        if status in {"scheduled", "published"}:
            confirm_manual(store, post, f"100_{offset}", published=status == "published")
        if status == "published":
            store.execute("UPDATE posts SET scheduled=? WHERE id=?", ((current - timedelta(days=2)).isoformat(), post))
            insights.store_readings(store, post, {"post_clicks": 21, "post_reactions_by_type_total": 8})
    response = make_response(store, document, current + timedelta(days=6), "Chuẩn bị bài từ nguồn mẫu", "new-draft")
    response_file = store.root / "demo-response.json"
    response_file.write_text(json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8")
    return response_file


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8501)
    options = parser.parse_args()
    block_external_io()
    with tempfile.TemporaryDirectory(prefix="ai-page-studio-demo-") as folder:
        os.environ["AUTOMATIONFACE_DATA_DIR"] = folder
        os.environ["AUTOMATIONFACE_NO_AUTO_COLLECT"] = "1"
        response = populate(Store(Path(folder)))
        print(f"Synthetic response JSON: {response}", flush=True)
        cli.main(args=["run", str(ROOT / "app.py"), "--server.address=127.0.0.1", f"--server.port={options.port}",
                       "--server.headless=true", "--browser.gatherUsageStats=false"], standalone_mode=False)


if __name__ == "__main__":
    main()
