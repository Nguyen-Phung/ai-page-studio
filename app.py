import json
import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import streamlit as st

from aic_page import billing, drive_import, gemini_tts, insights
from aic_page.backup import backup, restore
from aic_page.credentials import save_secret
from aic_page.generation import DRAFTING_CALLS, THINKING_LEVELS, WorkflowError, validate
from aic_page.media import build_many, build_media
from aic_page.narration import GEMINI_SPEED, RECOMMENDED_VOICE, VOICES
from aic_page.manual_ui import render_create
from aic_page.publishing import (Meta, MetaAPIError, approve_and_schedule, confirm_manual, export_posts,
                                 reconcile_many, release_uncertain,
                                 unsettled)
from aic_page.sources import collect, collection_due, seed, valid_url
from aic_page.storage import Store
from aic_page.workflow import (approve, caption, edit, generate_week, imported, payload, regenerate,
                               reject, series_category, visuals)

ROOT = Path(__file__).resolve().parent
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
st.set_page_config(page_title="AI Page Studio", page_icon="📘", layout="wide")
store = Store(Path(os.environ.get("AUTOMATIONFACE_DATA_DIR", str(ROOT / "data"))))
seed(store)
language = st.sidebar.selectbox("VI / EN / JA", ["vi", "en", "ja"], key="language")
messages = json.loads((ROOT / "locales" / f"{language}.json").read_text(encoding="utf-8"))


def t(key):
    return messages.get(key, messages["generic_error"])


def run(action, success=True):
    try:
        result = action()
        if success:
            st.success(t("done"))
        return result
    except (WorkflowError, ValueError, RuntimeError) as exc:
        st.error(t(str(exc)))
        if isinstance(exc, MetaAPIError):
            st.caption(t("meta_error_details").format(status=exc.http_status,
                       code=exc.code if exc.code is not None else "—",
                       subcode=exc.subcode if exc.subcode is not None else "—"))
    except Exception as exc:
        # Log type only: HTTP exceptions may include a secret or credential-bearing URL.
        logging.error("Action failed (%s)", type(exc).__name__)
        st.error(t("generic_error"))
    return None


def stats(result):
    if result is not None:
        # Nothing new is only bad news if there was room for something new: a week already written in full
        # comes back created 0, skipped 7, and that is the run working exactly as asked.
        if result.get("created") == 0 and not result.get("skipped"):
            st.warning(t("no_posts_generated"))
        for key in ("created", "imported", "skipped", "built", "approved", "sent", "ok", "failed"):
            if key in result:
                st.write(f"{t(key)}: {result[key]}")
        if result.get("failed"):
            st.info(t("draft_again_help").format(count=result["failed"]))
        for issue in set(result.get("issues", [])):
            st.warning(t(issue))


def has_media(post):
    """Whether this post's own media exists for the text it currently carries.

    An asset made before the last edit is not this post's media: it still shows the old wording, so a post
    whose asset is a revision behind counts as missing. Otherwise the review screen would call a post ready
    and the wrong picture would go out.
    """
    return bool(post["asset"]) and post["asset_revision"] == post["revision"] \
        and store.asset_path(post["asset"]).is_file()


def table(posts):
    zone = ZoneInfo(store.setting("timezone", "Asia/Ho_Chi_Minh"))
    st.dataframe([{t("title"): p["title"], t("date"): datetime.fromisoformat(p["scheduled"]).astimezone(zone).strftime("%Y-%m-%d %H:%M"),
                   t("status"): t(p["status"]), t("kind"): t(p["kind"]), t("revision"): p["revision"]} for p in posts],
                 width="stretch", hide_index=True)


def settings():
    with st.expander(t("settings")):
        with st.form("settings"):
            model = st.text_input(t("model"), store.setting("gemini_model", "gemini-2.5-flash"))
            model_video = st.text_input(t("model_video"), store.setting("gemini_model_video", ""))
            st.caption(t("model_video_help"))
            levels = ["", *THINKING_LEVELS]
            saved_level = store.setting("thinking_level", "")
            thinking = st.selectbox(t("thinking_level"), levels,
                                    index=levels.index(saved_level) if saved_level in levels else 0,
                                    format_func=lambda v: t("thinking_default") if not v else v)
            st.caption(t("thinking_level_help"))
            drive_folder = st.text_input(t("drive_folder"), store.setting("drive_folder_id", ""))
            drive_auto = st.checkbox(t("drive_import_enabled"), store.setting("drive_import_enabled", False))
            st.caption(t("drive_folder_help"))
            limit = st.number_input(t("daily_limit"), min_value=1, max_value=200, value=store.setting("daily_limit", 10))
            st.markdown(f"**{t('billing_header')}**")
            st.caption(t("billing_help"))
            money = st.number_input(t("monthly_budget"), min_value=0.0, max_value=1000.0, step=1.0,
                                    value=float(store.setting("monthly_budget_usd", 0) or 0))
            tokens = st.number_input(t("monthly_token_limit"), min_value=0, max_value=100000000, step=100000,
                                     value=int(store.setting("monthly_token_limit", 0) or 0))
            saved_rates = store.setting("pricing", {}) or {}
            rate_inputs = {}
            for name in dict.fromkeys([n for n in (store.setting("gemini_model", "gemini-2.5-flash"),
                                                   store.setting("gemini_model_video", ""),
                                                   gemini_tts.MODEL) if n]):
                entry = saved_rates.get(name) or billing.DEFAULTS.get(name) or {}
                columns = st.columns(2)
                rate_inputs[name] = {
                    "input": columns[0].number_input(t("rate_input").format(model=name), min_value=0.0,
                                                     step=.01, format="%.4f", value=float(entry.get("input") or 0)),
                    "output": columns[1].number_input(t("rate_output").format(model=name), min_value=0.0,
                                                      step=.01, format="%.4f", value=float(entry.get("output") or 0))}
            st.caption(t("rate_help"))
            free = st.checkbox(t("billing_ack"),
                               store.setting("billing_acknowledged", store.setting("free_project_confirmed", False)))
            zone = st.text_input(t("timezone"), store.setting("timezone", "Asia/Ho_Chi_Minh"))
            publish = st.time_input(t("publish_time"), time.fromisoformat(store.setting("publish_time", "20:00")))
            publish_image = st.time_input(t("publish_time_image"),
                                          time.fromisoformat(store.setting("publish_time_image", "12:00")))
            st.caption(t("publish_time_help"))
            page = st.text_input(t("page_id"), store.setting("page_id", ""))
            version = st.text_input(t("graph_version"), store.setting("graph_version", ""))
            enabled = st.checkbox(t("enable_meta"), store.setting("meta_schedule_enabled", False))
            st.caption(t("meta_help"))
            default_voice = st.selectbox(t("narration_voice"), list(VOICES), format_func=lambda v: t(VOICES[v]),
                                         index=list(VOICES).index(store.setting("voice", RECOMMENDED_VOICE))
                                         if store.setting("voice", RECOMMENDED_VOICE) in VOICES else 0, key="default_voice")
            auto_collect = st.checkbox(t("auto_collect"), store.setting("auto_collect", True))
            collect_hours = st.number_input(t("auto_collect_hours"), min_value=1, max_value=168,
                                            value=int(store.setting("auto_collect_hours", 20)))
            st.caption(t("auto_collect_help"))
            speed = st.number_input(t("voice_speed"), min_value=.8, max_value=1.6, step=.05,
                                    value=float(store.setting("voice_speed", GEMINI_SPEED)))
            reels = st.checkbox(t("reels_api"), store.setting("reels_api", True))
            auto = st.checkbox(t("auto_approve"), store.setting("auto_approve", False))
            hours = st.number_input(t("auto_approve_hours"), min_value=1, max_value=168, value=int(store.setting("auto_approve_hours", 24)))
            st.caption(t("auto_help"))
            if st.form_submit_button(t("save")):
                def save_settings():
                    ZoneInfo(zone)
                    pricing = dict(saved_rates)
                    for name, entry in rate_inputs.items():
                        # zero means "not entered": the tool then reports the price as unknown rather than
                        # reporting a spend of nothing
                        pricing[name] = {"input": entry["input"] or None, "output": entry["output"] or None}
                    for key, value in {"gemini_model": model.strip(), "thinking_level": thinking,
                                       "drive_folder_id": drive_folder.strip(),
                                       "drive_import_enabled": bool(drive_auto),
                                       "gemini_model_video": model_video.strip(), "daily_limit": int(limit),
                                       "billing_acknowledged": free, "free_project_confirmed": free,
                                       "monthly_budget_usd": float(money), "monthly_token_limit": int(tokens),
                                       "pricing": pricing,
                                       "timezone": zone, "publish_time": publish.isoformat(),
                                       "publish_time_image": publish_image.isoformat(), "page_id": page.strip(),
                                       "graph_version": version.strip(), "meta_schedule_enabled": enabled,
                                       "reels_api": reels, "auto_collect": auto_collect, "auto_collect_hours": int(collect_hours),
                                       "voice": default_voice, "voice_speed": float(speed), "auto_approve": auto, "auto_approve_hours": int(hours)}.items():
                        store.set(key, value)
                run(save_settings)
        with st.form("credentials", clear_on_submit=True):
            st.caption(t("secret_help"))
            gemini = st.text_input(t("gemini_key"), type="password")
            facebook = st.text_input(t("facebook_token"), type="password")
            if st.form_submit_button(t("save_secrets")):
                def secrets():
                    if gemini:
                        save_secret("gemini", gemini)
                    if facebook:
                        save_secret("facebook", facebook)
                run(secrets)
        if st.button(t("preflight")):
            result = run(lambda: Meta(store).preflight())
            if result:
                st.json(result)
                st.caption(t("meta_read_only_success"))


st.title(t("app_title"))
st.caption(t("tagline"))
navigation = st.sidebar.radio(t("app_title"),
                              ["overview", "create", "sources", "review", "calendar", "history", "reports"],
                              format_func=t, key="navigation")
paused = st.sidebar.toggle(t("pause"), store.setting("paused", False))
if paused != store.setting("paused", False):
    store.set("paused", paused)
st.sidebar.caption(t("pause_help"))
posts = store.rows("SELECT * FROM posts ORDER BY scheduled")

if navigation == "overview":
    columns = st.columns(4)
    for column, status in zip(columns, ("pending", "approved", "scheduled", "published")):
        column.metric(t(status), sum(p["status"] == status for p in posts))
    st.info(t("reserve_help"))
    settings()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    # The same rows the cap is enforced against, or the number on screen would not be the number that blocks.
    used = store.rows(f"SELECT COUNT(*) AS total FROM api_usage WHERE created>? AND {DRAFTING_CALLS}",
                      (cutoff,))[0]["total"]
    st.caption(t("quota_usage").format(used=used, limit=store.setting("daily_limit", 10)))
    month = billing.spent(store)
    allowance = billing.budget(store)
    spend = st.columns(3)
    spend[0].metric(t("month_calls"), month["calls"])
    spend[1].metric(t("month_tokens"), f"{month['tokens']:,}".replace(",", "."))
    spend[2].metric(t("month_cost"), f"${month['cost']:.2f}" + (f" / ${allowance:.0f}" if allowance else ""))
    if month["unpriced"]:
        st.warning(t("month_unpriced").format(calls=month["unpriced"]))
    elif allowance and month["cost"] >= allowance:
        st.error(t("budget_exhausted"))
    cooldown = store.setting("quota_until", "")
    if cooldown > datetime.now(timezone.utc).isoformat():
        st.caption(t("quota_cooldown").format(until=datetime.fromisoformat(cooldown).astimezone(ZoneInfo(store.setting("timezone", "Asia/Ho_Chi_Minh"))).strftime("%Y-%m-%d %H:%M %Z")))
    collected = store.setting("collected_at", "")
    zone_name = store.setting("timezone", "Asia/Ho_Chi_Minh")
    if collected:
        st.caption(t("collected_at").format(
            time=datetime.fromisoformat(collected).astimezone(ZoneInfo(zone_name)).strftime("%Y-%m-%d %H:%M")))
    else:
        st.caption(t("collected_never"))
    # AUTOMATIONFACE_NO_AUTO_COLLECT=1 keeps this process off the network (tests, or working offline)
    if (collection_due(store) and not os.environ.get("AUTOMATIONFACE_NO_AUTO_COLLECT")
            and not st.session_state.get("auto_collected")):
        st.session_state["auto_collected"] = True   # once per session; the daily task does the unattended runs
        with st.spinner(t("collect")):
            stats(run(lambda: collect(store)))
        st.rerun()
    next_monday = date.today() + timedelta(days=(7 - date.today().weekday()) % 7 or 7)
    start = st.date_input(t("start_week"), next_monday)
    st.caption(t("series_week_help").format(category=t(series_category(store, start, "video"))))
    st.caption(t("series_week_image_help").format(category=t(series_category(store, start, "image"))))
    st.caption(t("generate_split_help").format(
        video=store.setting("publish_time", "20:00")[:5], image=store.setting("publish_time_image", "12:00")[:5]))
    collect_col, video_col, image_col, right = st.columns(4)
    if collect_col.button(t("collect")):
        with st.spinner(t("collect")):
            stats(run(lambda: collect(store)))
    def draft_week(kind):
        """Write the week and render its media in one press, so nothing is left half done to click through."""
        with st.spinner(t(f"generate_{kind}")):
            result = run(lambda: generate_week(store, start, kind=kind), success=False)
        stats(result)
        if not result or not result["ids"]:
            return
        bar = st.progress(0.0, text=t("media_progress").format(done=0, total=len(result["ids"])))

        def advance(done, total):
            bar.progress(done / total, text=t("media_progress").format(done=done, total=total))

        stats(run(lambda: build_many(store, result["ids"], advance), success=False))

    if store.setting("drive_folder_id", ""):
        if st.button(t("drive_import_now")):
            with st.spinner(t("drive_import_now")):
                brought = run(lambda: drive_import.import_day(store, date.today()), success=False)
            if brought:
                stats(brought)
                if brought["ids"]:
                    st.rerun()
    if video_col.button(t("generate_video")):
        draft_week("video")
    if image_col.button(t("generate_image")):
        draft_week("image")
    last_error = store.setting("last_generation_error", "")
    if last_error:
        st.caption(t("last_generation_error").format(detail=last_error))
    if right.button(t("build_all")):
        pending = [p for p in posts if p["status"] == "pending" and p["asset_revision"] != p["revision"]]
        progress = st.progress(0)
        for index, post in enumerate(pending):
            run(lambda p=post: build_media(store, p["id"]))
            progress.progress((index + 1) / len(pending))
    if posts:
        table(posts)
    else:
        st.info(t("empty"))

elif navigation == "create":
    render_create(store, t, run)

elif navigation == "sources":
    st.info(t("source_help"))
    if st.button(t("collect")):
        stats(run(lambda: collect(store)))
    for source in store.rows("SELECT * FROM sources ORDER BY id"):
        with st.expander(source["name"]):
            st.write(source["url"])
            st.write(f"{t('category')}: {t(source['category'])}")
            st.write(f"{t('verified')}: {'✓' if source['verified'] else '—'}")
            enabled = st.checkbox(t("enabled"), bool(source["enabled"]), key=f"source{source['id']}")
            if enabled != bool(source["enabled"]):
                store.execute("UPDATE sources SET enabled=? WHERE id=?", (int(enabled), source["id"]))
            if source["error"]:
                st.warning(t(source["error"]))
    with st.form("source_add"):
        name = st.text_input(t("source_name"))
        url = st.text_input(t("url"))
        category = st.selectbox(t("category"), ["work", "coding", "prompt", "image", "video", "news"], format_func=t)
        if st.form_submit_button(t("add_source")):
            def add_source():
                if not name.strip() or not valid_url(url):
                    raise WorkflowError("source_host")
                store.execute("INSERT INTO sources(name,url,category) VALUES (?,?,?)", (name.strip(), url, category))
            run(add_source)

elif navigation == "review":
    selected = []
    if not posts:
        st.info(t("empty"))
    waiting = [p for p in posts if p["status"] in {"pending", "approved", "error"} and not has_media(p)]
    if waiting:
        st.warning(t("media_missing_count").format(
            count=len(waiting),
            videos=sum(1 for p in waiting if p["kind"] == "video"),
            images=sum(1 for p in waiting if p["kind"] == "image")))
    for post in posts:
        if post["status"] not in {"pending", "approved", "error", "rejected"}:
            continue
        pid = post["id"]
        # The kind first, because which posts still need a video is the reason this screen is being read.
        mark = "🎬" if post["kind"] == "video" else "🖼️"
        label = f"{mark} {t(post['kind'])} · {post['title']} · {t(post['status'])}"
        if not has_media(post):
            label += f" · ⚠️ {t('media_missing')}"
        with st.expander(label):
            left, right = st.columns([3, 2])
            with left:
                st.text(caption(store, post))
                if imported(post):
                    # Written and checked outside the tool, so there is no stored document to show beside
                    # it and nothing for the draft validators to compare against.
                    st.caption(t("imported_post_help"))
                else:
                    doc = store.document(post["document_id"])
                    st.markdown(f"[{t('source_document')}]({doc['url']})")
                    st.json(json.loads(post["evidence"]), expanded=True)
                    with st.expander(t("source_document")):
                        st.text(doc["body"])
                    for issue in validate(payload(post), doc):
                        st.warning(t(issue))
            with right:
                if post["asset"] and store.asset_path(post["asset"]).is_file():
                    if post["kind"] == "image":
                        st.image(str(store.asset_path(post["asset"])), width="stretch")
                    else:
                        st.video(str(store.asset_path(post["asset"])))
                        timeline_path = store.asset_path(post["asset"]).parent / "timeline.json"
                        if timeline_path.is_file():
                            timing = json.loads(timeline_path.read_text(encoding="utf-8"))
                            with st.expander(t("timeline")):
                                st.caption(t("total_duration").format(seconds=round(timing["duration"], 2)))
                                st.dataframe([{t("slide_number"): entry["slide"],
                                               t("speech_seconds"): round(entry["speech_duration"], 2),
                                               t("display_seconds"): round(entry["duration"], 2)}
                                              for entry in timing["slides"]], hide_index=True)
                        else:
                            st.caption(t("legacy_silent_video"))
                if not has_media(post):
                    st.warning(t("media_missing_help"))
                st.caption(t("media_choice_help"))
                locked = bool(post["remote_id"]) or post["status"] not in {"pending", "approved", "error"}
                if st.button(t("render_image"), key=f"render_image{pid}", disabled=locked):
                    with st.spinner(t("media_creating")):
                        output = run(lambda: build_media(store, pid, kind="image"))
                    if output:
                        st.rerun()
                saved = store.setting("voice", RECOMMENDED_VOICE)
                voice = st.selectbox(t("narration_voice"), list(VOICES), format_func=lambda v: t(VOICES[v]),
                                     index=list(VOICES).index(saved) if saved in VOICES else 0,
                                     key=f"voice{pid}", disabled=locked)
                st.caption(t("narration_help"))
                if st.button(t("render_video"), key=f"render_video{pid}", disabled=locked):
                    with st.spinner(t("media_creating")):
                        output = run(lambda: build_media(store, pid, kind="video", voice=voice))
                    if output:
                        st.rerun()
                if st.button(t("regenerate"), key=f"regen{pid}"):
                    run(lambda: regenerate(store, pid))
            with st.expander(t("illustrations")):
                specs = visuals(post)
                if not specs:
                    st.caption(t("illustration_none"))
                else:
                    st.caption(t("illustration_help"))
                    st.dataframe([{t("slide_number"): n + 1, t("slides"): line,
                                   t("illustration_kind"): spec.get("kind", ""),
                                   t("illustration_labels"): " · ".join(spec.get("labels") or [])}
                                  for n, (line, spec) in enumerate(zip(json.loads(post["slides"]), specs))],
                                 hide_index=True, width="stretch")
            with st.form(f"edit{pid}r{post['revision']}"):
                title = st.text_input(t("title"), post["title"])
                body = st.text_area(t("body"), post["body"], height=250)
                slides = st.text_area(t("slides"), "\n".join(json.loads(post["slides"])))
                evidence = st.text_area(t("evidence_json"), json.dumps(json.loads(post["evidence"]), ensure_ascii=False, indent=2))
                topic = st.text_input(t("topic"), post["topic"])
                zone = ZoneInfo(store.setting("timezone", "Asia/Ho_Chi_Minh"))
                local = datetime.fromisoformat(post["scheduled"]).astimezone(zone)
                target_date = st.date_input(t("date"), local.date())
                target_time = st.time_input(t("publish_time"), local.time())
                if st.form_submit_button(t("edit_save")):
                    run(lambda: edit(store, pid, {"title": title, "body": body, "slides": slides.splitlines(),
                                                  "evidence": json.loads(evidence), "topic": topic},
                                     datetime.combine(target_date, target_time, zone).astimezone(timezone.utc).isoformat()))
            if post["status"] == "rejected":
                last = store.rows("SELECT details FROM events WHERE post_id=? AND action='rejected' ORDER BY id DESC LIMIT 1", (pid,))
                st.warning(t("rejected_note").format(reason=last[0]["details"] if last and last[0]["details"] else t("no_reason")))
                st.caption(t("rejected_help"))
            else:
                checked = st.checkbox(t("review_check"), key=f"checked{pid}r{post['revision']}")
                if checked:
                    selected.append(pid)
                reason = st.text_input(t("reject_reason"), key=f"reason{pid}r{post['revision']}")
                approve_col, reject_col = st.columns(2)
                if approve_col.button(t("approve"), key=f"approve{pid}", disabled=not checked):
                    run(lambda: approve(store, pid, checked))
                if reject_col.button(t("reject"), key=f"reject{pid}", disabled=not checked):
                    run(lambda: reject(store, pid, checked, reason))
    if st.button(t("batch_approve"), disabled=not selected):
        for pid in selected:
            run(lambda p=pid: approve(store, p, True))
    # Everything still waiting: already sent posts and rejected ones are left alone.
    waiting = [p["id"] for p in posts
               if p["status"] in {"pending", "approved", "error"} and not p["remote_id"]]
    if waiting:
        st.divider()
        st.caption(t("approve_all_help").format(count=len(waiting)))
        confirmed = st.checkbox(t("approve_all_check"), key="approve_all_check")
        if st.button(t("approve_all"), disabled=not confirmed or paused, type="primary"):
            bar = st.progress(0.0, text=t("media_progress").format(done=0, total=len(waiting)))

            def advance(done, total):
                bar.progress(done / total, text=t("media_progress").format(done=done, total=total))

            with st.spinner(t("meta_sending")):
                stats(run(lambda: approve_and_schedule(store, waiting, confirmed, advance), success=False))

elif navigation == "calendar":
    # Posts that have landed move to the History screen. They need nothing from you, and leaving them here
    # meant the handful of posts that do need reconciling had to be found among a list that only ever grows.
    pipeline = [p for p in posts if p["status"] != "published"]
    if not pipeline:
        st.info(t("calendar_clear"))
    else:
        table(pipeline)
    st.caption(t("history_hint").format(count=sum(p["status"] == "published" for p in posts)))
    # Everything still sent-but-unsettled: Reels processing, and scheduled posts that may have been moved.
    waiting_on_meta = unsettled(store)
    if waiting_on_meta:
        st.caption(t("reconcile_all_help").format(count=len(waiting_on_meta)))
        if st.button(t("reconcile_all")):
            with st.spinner(t("meta_sending")):
                stats(run(lambda: reconcile_many(store, waiting_on_meta), success=False))
            st.rerun()
    st.info(t("export_help"))
    approved = [p for p in posts if p["status"] == "approved"]
    if st.button(t("export"), disabled=not approved):
        bundle = run(lambda: export_posts(store, [p["id"] for p in approved]))
        if bundle:
            st.download_button(t("download"), bundle, "facebook-week.zip", "application/zip")
    for post in pipeline:
        if post["status"] in {"pending", "rejected"}:
            continue
        pid = post["id"]
        mark = "🎬" if post["kind"] == "video" else "🖼️"
        with st.expander(f"{mark} {t(post['kind'])} · {post['title']} · {t(post['status'])}"):
            if post["error"]:
                st.warning(t(post["error"]))
            if post["status"] == "approved" and post["kind"] in {"image", "video"}:
                local = datetime.fromisoformat(post["scheduled"]).astimezone(ZoneInfo(store.setting("timezone", "Asia/Ho_Chi_Minh")))
                st.caption(t("schedule_target").format(time=local.strftime("%Y-%m-%d %H:%M"), zone=str(local.tzinfo)))
                st.caption(t("schedule_window"))
                if post["kind"] == "video":
                    st.info(t("video_api_help"))
                if st.button(t("schedule_video_api" if post["kind"] == "video" else "schedule_api"), key=f"schedule{pid}", disabled=paused):
                    with st.spinner(t("meta_sending")):
                        result = run(lambda: Meta(store).schedule(pid), success=False)
                    if result:
                        st.rerun()
            if post["remote_id"]:
                st.write(post["remote_id"])
                if st.button(t("reconcile"), key=f"sync{pid}"):
                    result = run(lambda: Meta(store).reconcile(pid), success=False)
                    if result:
                        st.rerun()
            if post["remote_id"] or post["status"] in {"sending", "uncertain", "scheduled", "published"}:
                st.caption(t("remote_help"))
            if post["status"] != "published":
                with st.form(f"manual{pid}"):
                    remote = st.text_input(t("remote_id"), post["remote_id"] or "")
                    published = st.checkbox(t("is_published"))
                    checked = st.checkbox(t("manual_check"))
                    if st.form_submit_button(t("confirm_manual")):
                        if checked:
                            run(lambda: confirm_manual(store, pid, remote, published))
                        else:
                            st.error(t("review_required"))
            if post["status"] in {"uncertain", "sending"}:
                absent = st.checkbox(t("absence_check"), key=f"absent{pid}")
                if st.button(t("release"), key=f"release{pid}", disabled=not absent):
                    run(lambda: release_uncertain(store, pid, absent))

elif navigation == "history":
    # Posts that have landed and been reconciled. Read-only on purpose: there is nothing left to decide
    # about them, and the point of moving them off the Calendar was to stop them crowding out the ones
    # that still need a decision.
    done = [p for p in posts if p["status"] == "published"]
    if not done:
        st.info(t("history_empty"))
    else:
        st.caption(t("history_help").format(count=len(done)))
        table(list(reversed(done)))     # newest first: the recent ones are the ones worth looking at
        if st.button(t("refresh_insights")):
            with st.spinner(t("meta_sending")):
                measured = run(lambda: insights.collect(store), success=False)
            if measured:
                st.write(f"{t('measured_posts')}: {measured['ok']} · {t('measured_metrics')}: {measured['metrics']}")
                for kind, names in (measured.get("unavailable") or {}).items():
                    st.caption(t("metrics_unavailable").format(kind=kind, names=", ".join(names)))
                for issue in measured["issues"]:
                    st.warning(t(issue))
        readings = insights.readings_for(store)
        zone = ZoneInfo(store.setting("timezone", "Asia/Ho_Chi_Minh"))
        for post in reversed(done):
            mark = "🎬" if post["kind"] == "video" else "🖼️"
            when = datetime.fromisoformat(post["scheduled"]).astimezone(zone).strftime("%Y-%m-%d %H:%M")
            with st.expander(f"{mark} {t(post['kind'])} · {when} · {post['title']}"):
                st.text(caption(store, post))
                if post["remote_id"]:
                    st.write(post["remote_id"])
                numbers = readings.get(post["id"], {})
                if numbers:
                    st.dataframe([{t("metric_name"): name, t("value"): value}
                                  for name, value in sorted(numbers.items())],
                                 hide_index=True, width="stretch")
                else:
                    st.caption(t("performance_none"))

elif navigation == "reports":
    counts = {t(status): sum(p["status"] == status for p in posts) for status in ("pending", "approved", "scheduled", "published", "uncertain")}
    st.bar_chart(counts)
    st.metric(t("reserve"), sum(p["status"] == "approved" for p in posts))
    st.subheader(t("performance"))
    measured = insights.readings_for(store)
    if not measured:
        st.caption(t("performance_none"))
    else:
        st.caption(t("performance_help"))
        zone = ZoneInfo(store.setting("timezone", "Asia/Ho_Chi_Minh"))
        cuts = {
            t("kind"): lambda post: t(post["kind"]),
            t("series_theme"): lambda post: post["topic"],
            t("publish_hour"): lambda post: datetime.fromisoformat(post["scheduled"]).astimezone(zone).strftime("%H:%M"),
            # An imported post has no stored document; by_dimension drops a row whose label is None.
            t("source_document"): lambda post: (None if imported(post)
                                                else urlparse(store.document(post["document_id"])["url"]).netloc),
            t("model"): lambda post: post["model"] or "?",
        }
        for label, cut in cuts.items():
            rows = insights.by_dimension(store, cut)
            if not rows:
                continue
            st.dataframe([{label: row["label"], t("posts_counted"): row["posts"],
                           t("measured_posts"): row["measured"], t("average"): row["average"],
                           t("best"): row["best"]} for row in rows], hide_index=True, width="stretch")
    st.subheader(t("model_quality"))
    st.caption(t("model_quality_help"))
    st.dataframe([{t("model"): row["model"], t("kept"): row["kept"], t("rejected"): row["rejected"],
                   t("reject_rate"): f"{row['reject_rate'] * 100:.0f}%",
                   t("reject_reasons"): ", ".join(f"{k} ({v})" for k, v in sorted(row["reasons"].items()))}
                  for row in billing.draft_quality(store)], hide_index=True, width="stretch")
    with st.form("metrics"):
        st.subheader(t("metrics"))
        week = st.date_input(t("start_week"), date.today() - timedelta(days=date.today().weekday()))
        reach = st.number_input(t("reach"), min_value=0, step=1)
        interactions = st.number_input(t("interactions"), min_value=0, step=1)
        minutes = st.number_input(t("review_minutes"), min_value=0, step=1)
        notes = st.text_area(t("notes"))
        if st.form_submit_button(t("save")):
            run(lambda: store.execute("INSERT OR REPLACE INTO metrics VALUES (?,?,?,?,?)", (week.isoformat(), reach, interactions, minutes, notes)))
    metrics = store.rows("SELECT * FROM metrics ORDER BY week DESC")
    if metrics:
        st.dataframe([{t("date"): m["week"], t("reach"): m["reach"], t("interactions"): m["interactions"],
                       t("review_minutes"): m["review_minutes"], t("notes"): m["notes"]} for m in metrics], hide_index=True)
    with st.expander(t("events")):
        st.dataframe(store.rows("SELECT * FROM events ORDER BY id DESC LIMIT 200"), hide_index=True)
    if st.button(t("backup")):
        content = run(lambda: backup(store))
        if content:
            st.download_button(t("backup_download"), content, "aipage-backup.zip", "application/zip")
    st.caption(t("restore_help"))
    upload = st.file_uploader(t("restore_file"), type=["zip"])
    if upload and st.button(t("restore")):
        destination = store.root.parent / f"restored-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        restored = run(lambda: restore(upload.getvalue(), destination))
        if restored:
            st.success(f"{t('restored_path')}: {destination}")
