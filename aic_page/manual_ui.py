from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import streamlit as st
from .manual import available_documents, create_request, inspect_response, import_response
from .storage import Store


def render_create(store: Store, t, run):
    st.info(t("manual_help"))
    zone = ZoneInfo(store.setting("timezone", "Asia/Ho_Chi_Minh"))
    st.caption(f"{t('timezone')}: {zone.key}")
    documents = available_documents(store)
    if documents:
        documents_by_id = {d["id"]: d for d in documents}
        with st.form("single_request"):
            selected = st.selectbox(t("choose_document"), list(documents_by_id),
                                    format_func=lambda i: f"{documents_by_id[i]['source_name']} — {documents_by_id[i]['title']}")
            kind = st.selectbox(t("kind"), ["image", "video"], format_func=t)
            target = (datetime.now(zone) + timedelta(hours=1)).replace(second=0, microsecond=0)
            target_date = st.date_input(t("date"), target.date())
            target_time = st.time_input(t("publish_time"), target.time())
            if st.form_submit_button(t("prepare_prompt")):
                request_id = run(lambda: create_request(store, selected, kind,
                    datetime.combine(target_date, target_time, zone).astimezone(timezone.utc).isoformat()))
                if request_id:
                    st.session_state["active_request"] = request_id
    else:
        st.warning(t("documents_missing"))
    requests = store.rows("SELECT r.*,d.title FROM writing_requests r JOIN documents d ON d.id=r.document_id ORDER BY r.created DESC")
    if not requests:
        return
    by_id = {r["id"]: r for r in requests}
    selected_id = st.session_state.get("active_request", requests[0]["id"])
    ids = list(by_id)
    selected_id = st.selectbox(t("choose_request"), ids, index=ids.index(selected_id) if selected_id in ids else 0,
                              format_func=lambda i: f"{by_id[i]['title']} · {datetime.fromisoformat(by_id[i]['scheduled']).astimezone(zone):%Y-%m-%d %H:%M} · {i[:8]}")
    request = by_id[selected_id]
    if request["post_id"] is not None:
        st.info(t("already_imported").format(id=request["post_id"]))
    with st.expander(t("prompt_copy"), expanded=request["post_id"] is None):
        st.code(request["prompt"], language=None)
    st.download_button(t("prompt_download"), request["prompt"], f"chatgpt-{selected_id[:8]}.txt", "text/plain")
    mode = st.radio(t("import_method"), ["paste_json", "upload_json"], format_func=t, horizontal=True)
    raw = ""
    if mode == "paste_json":
        raw = st.text_area(t("response_json"), height=260, key=f"response_{selected_id}")
    else:
        file = st.file_uploader(t("response_json"), type=["json"], key=f"file_{selected_id}")
        if file is not None:
            if file.size > 200_000:
                st.error(t("import_too_large"))
            else:
                try:
                    raw = file.getvalue().decode("utf-8-sig")
                except UnicodeDecodeError:
                    st.error(t("import_json_invalid"))
    if st.button(t("inspect_import"), disabled=not raw, key="inspect_manual"):
        result = run(lambda: inspect_response(store, selected_id, raw), success=False)
        if result:
            content, errors = result
            body = content.get("body", "")
            st.caption(t("word_count").format(count=len(body.split()) if isinstance(body, str) else 0))
            if errors:
                for error in errors:
                    st.warning(t(error))
            else:
                st.success(t("import_ok"))
                st.text(content["title"] + "\n\n" + body)
                st.json(content["evidence"])
    if st.button(t("import_draft"), disabled=not raw, key="import_manual"):
        post_id = run(lambda: import_response(store, selected_id, raw))
        if post_id:
            st.success(t("draft_created").format(id=post_id))
