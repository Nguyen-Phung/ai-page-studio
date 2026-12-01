import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from aic_page.generation import WorkflowError
from aic_page.manual import create_request, import_response, inspect_response, parse_response
from aic_page.storage import Store
from test_workflow import add_post, make_content


@pytest.fixture
def context(tmp_path, monkeypatch):
    store = Store(tmp_path / "manual")
    original = add_post(store)
    doc_id = store.post(original)["document_id"]
    schedule = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    monkeypatch.setattr("requests.post", lambda *a, **k: pytest.fail("Manual import must never call an API"))
    request_id = create_request(store, doc_id, "image", schedule)
    content = make_content("new-topic-for-chatgpt")
    content.update(request_id=request_id, source_digest=store.document(doc_id)["digest"], conflicts=[])
    return store, request_id, content


def test_import_one_post_no_api_and_no_automatic_approval(context):
    store, request_id, content = context
    raw = json.dumps(content)
    pid = import_response(store, request_id, raw)
    post = store.post(pid)
    assert post["status"] == "pending"
    assert post["asset"] is None and post["approved_revision"] is None and post["remote_id"] is None
    assert import_response(store, request_id, raw) == pid
    assert len(store.rows("SELECT * FROM posts")) == 2
    assert not store.rows("SELECT * FROM api_usage")


@pytest.mark.parametrize("field,value,key", [
    ("request_id", "wrong", "import_request_mismatch"),
    ("source_digest", "wrong", "import_request_mismatch"),
    ("body", "short", "content_length"),
    ("evidence", [{"claim": "claim", "quote": "Entirely fabricated quotation"}], "evidence_invalid"),
    ("conflicts", ["Unsupported fact"], "content_conflict"),
    ("slides", 12, "slides_invalid"),
])
def test_invalid_import_does_not_create_post(context, field, value, key):
    store, request_id, content = context
    content[field] = value
    with pytest.raises(WorkflowError, match=key):
        import_response(store, request_id, json.dumps(content))
    assert len(store.rows("SELECT * FROM posts")) == 1


def test_import_cannot_inject_publication_state(context):
    store, rid, content = context
    content["status"] = "approved"
    with pytest.raises(WorkflowError, match="import_schema_invalid"):
        import_response(store, rid, json.dumps(content))


def test_changed_source_rejects_exported_request(context):
    store, rid, content = context
    doc = store.document(store.rows("SELECT document_id FROM writing_requests WHERE id=?", (rid,))[0]["document_id"])
    store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                  (doc["source_id"], doc["url"], "changed", doc["body"], "new", datetime.now(timezone.utc).isoformat()))
    with pytest.raises(WorkflowError, match="source_changed"):
        import_response(store, rid, json.dumps(content))


def test_expired_schedule_does_not_create_post(context):
    store, rid, content = context
    store.execute("UPDATE writing_requests SET scheduled=? WHERE id=?", ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), rid))
    with pytest.raises(WorkflowError, match="future_required"):
        import_response(store, rid, json.dumps(content))


def test_fenced_json_and_invalid_json(context):
    _, _, content = context
    assert parse_response("```json\n" + json.dumps(content) + "\n```") == content
    for raw in ['{"x":1,"x":2}', "[]", "bad json"]:
        with pytest.raises(WorkflowError, match="import_json_invalid"):
            parse_response(raw)
    with pytest.raises(WorkflowError, match="import_too_large"):
        parse_response("x" * 200001)


def test_prompt_has_source_binding_and_no_credentials(context):
    store, rid, _ = context
    prompt = store.rows("SELECT prompt FROM writing_requests WHERE id=?", (rid,))[0]["prompt"]
    assert rid in prompt and "Provide clear instructions and context." in prompt
    assert "https://ai.google.dev/test" in prompt
    assert "access_token" not in prompt and "api_key" not in prompt


def test_ui_import_stays_pending(context, monkeypatch):
    store, rid, content = context
    monkeypatch.setenv("AUTOMATIONFACE_DATA_DIR", str(store.root))
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("create").run()
    assert not app.exception
    app.text_area(key=f"response_{rid}").set_value(json.dumps(content)).run()
    app.button(key="inspect_manual").click().run()
    assert not app.exception and not app.error
    app.button(key="import_manual").click().run()
    assert not app.exception and not app.error
    assert store.rows("SELECT status FROM posts ORDER BY id DESC LIMIT 1")[0]["status"] == "pending"
