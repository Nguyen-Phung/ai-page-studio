"""Reading performance back from Facebook, where the metric names cannot be trusted to stay put."""
from datetime import datetime, timedelta, timezone

import pytest

from aic_page import insights
from aic_page.storage import Store, now
from test_end_to_end import Response
from test_workflow import add_post, meta_client


@pytest.fixture
def page(tmp_path, monkeypatch):
    store = Store(tmp_path / "data")
    meta_client(store, monkeypatch)
    return store


def a_post(store, kind="video"):
    """add_post seeds one source and its URL is unique, so later posts clone the first one's document."""
    first = store.rows("SELECT * FROM posts ORDER BY id LIMIT 1")
    if not first:
        return add_post(store, kind)
    base = first[0]
    return store.execute("""INSERT INTO posts(document_id,title,body,slides,evidence,topic,kind,scheduled,created)
      VALUES (?,?,?,?,?,?,?,?,?)""",
                         (base["document_id"], base["title"], base["body"], base["slides"], base["evidence"],
                          f"topic {len(store.rows('SELECT id FROM posts'))}", kind,
                          datetime.now(timezone.utc).isoformat(), now()))


def published(store, kind="video", remote_id="700", days_ago=1):
    pid = a_post(store, kind)
    when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    store.execute("UPDATE posts SET status='published',remote_id=?,scheduled=? WHERE id=?",
                  (remote_id, when, pid))
    return pid


def graph(answers, calls=None, refuse=()):
    """A Graph that answers for some metric names and refuses any request that contains a refused one.

    A bare video id is answered with the post that wraps it, the way Facebook does.
    """
    def request(method, url, **kwargs):
        path = url.split("/v26.0/", 1)[1]
        if "/" not in path and "fields" in (kwargs.get("params") or {}):
            return Response(200, {"id": path, "post_id": f"900{path}"})
        asked = (kwargs.get("params") or {}).get("metric", "").split(",")
        if calls is not None:
            calls.append((path, tuple(asked)))
        if any(name in refuse for name in asked):
            return Response(400, {"error": {"code": 100, "message": "unsupported metric"}})
        data = [{"name": name, "values": [{"value": answers[name]}]} for name in asked if name in answers]
        return Response(200, {"data": data})
    return request


def test_a_reel_is_asked_about_through_the_post_that_wraps_it(page, monkeypatch):
    store = page
    calls = []
    monkeypatch.setattr("aic_page.publishing.requests.request",
                        graph({"post_video_views": 120, "post_clicks": 90}, calls))
    reel = published(store, "video", "700")
    photo = published(store, "image", "123_800", days_ago=2)
    assert insights.kind_of(store.post(reel)) == "video"
    assert insights.kind_of(store.post(photo)) == "photo"
    result = insights.collect(store)
    assert result["failed"] == 0 and result["ok"] == 2
    # both families ask the same edge; the Reel just had to find its post id first
    assert {path.split("/")[1] for path, _ in calls} == {"insights"}
    assert store.post(reel)["insight_id"] == "123_900700", "the Reel did not resolve to its post"
    assert store.post(photo)["insight_id"] == "123_800", "a photo post already is a post"


def test_one_bad_metric_name_does_not_take_the_good_ones_down(page, monkeypatch):
    """Graph refuses the whole request over a single unknown name, so a fixed list would lose the lot."""
    store = page
    calls = []
    answers = {"post_video_views": 500, "post_video_avg_time_watched": 4200}
    refused = {"blue_reels_play_count", "post_video_view_time", "post_reactions_by_type_total",
               "post_clicks"}
    monkeypatch.setattr("aic_page.publishing.requests.request", graph(answers, calls, refuse=refused))
    pid = published(store, "video", "700")
    result = insights.collect(store)
    assert result["ok"] == 1 and result["failed"] == 0
    stored = {row["metric"]: row["value"] for row in
              store.rows("SELECT metric,value FROM post_metrics WHERE post_id=?", (pid,))}
    assert stored == answers, "the metrics Facebook does answer for were lost"
    assert set(result["unavailable"]["video"]) == refused
    assert insights.learned(store, "video") == ["post_video_views", "post_video_avg_time_watched"]
    # the first request asks for everything at once, then falls back to one name at a time
    assert len(calls[0][1]) > 1 and all(len(asked) == 1 for _, asked in calls[1:])


def test_what_was_learned_is_not_asked_again(page, monkeypatch):
    store = page
    calls = []
    monkeypatch.setattr("aic_page.publishing.requests.request",
                        graph({"post_video_views": 10}, calls, refuse={"blue_reels_play_count"}))
    published(store, "video", "700")
    insights.collect(store)
    first = len(calls)
    calls.clear()
    published(store, "video", "701", days_ago=3)
    insights.collect(store)
    assert all("blue_reels_play_count" not in asked for _, asked in calls)
    assert len(calls) < first, "the second run asked as many questions as the first"


def test_a_page_that_answers_for_nothing_stops_being_asked(page, monkeypatch):
    store = page
    calls = []
    monkeypatch.setattr("aic_page.publishing.requests.request",
                        graph({}, calls, refuse=set(insights.CANDIDATES["video"])))
    published(store, "video", "700")
    insights.collect(store)
    assert insights.learned(store, "video") == []
    calls.clear()
    published(store, "video", "701", days_ago=2)
    result = insights.collect(store)
    assert calls == [] and result["ok"] == 2, "it kept asking a Page that answers for nothing"


def test_only_recently_published_posts_are_asked_about(page, monkeypatch):
    store = page
    calls = []
    monkeypatch.setattr("aic_page.publishing.requests.request", graph({"post_video_views": 1}, calls))
    a_post(store, "video")                                     # pending, never sent
    still_waiting = published(store, "video", "702")
    store.execute("UPDATE posts SET status='scheduled' WHERE id=?", (still_waiting,))
    published(store, "video", "703", days_ago=insights.FRESH_DAYS + 5)     # settled long ago
    live = published(store, "video", "704")
    assert [p["id"] for p in insights.due(store)] == [live]
    insights.collect(store)
    assert {path.split("/")[0] for path, _ in calls} == {"123_900704"}


def test_fetching_twice_updates_rather_than_duplicates(page, monkeypatch):
    store = page
    answers = {"post_video_views": 100}
    monkeypatch.setattr("aic_page.publishing.requests.request", graph(answers))
    pid = published(store, "video", "700")
    insights.collect(store)
    answers["post_video_views"] = 250
    insights.collect(store)
    rows = store.rows("SELECT metric,value FROM post_metrics WHERE post_id=?", (pid,))
    assert len(rows) == 1 and rows[0]["value"] == 250


def test_a_breakdown_is_skipped_rather_than_made_into_a_meaningless_number(page, monkeypatch):
    def request(method, url, **kwargs):
        path = url.split("/v26.0/", 1)[1]
        if "/" not in path:
            return Response(200, {"id": path, "post_id": f"900{path}"})
        return Response(200, {"data": [
            {"name": "post_video_views", "values": [{"value": 42}]},
            {"name": "post_reactions_by_type_total", "values": [{"value": {"like": 3, "love": 1}}]},
            {"name": "broken", "values": []}]})

    store = page
    monkeypatch.setattr("aic_page.publishing.requests.request", request)
    pid = published(store, "video", "700")
    insights.collect(store)
    stored = {row["metric"] for row in store.rows("SELECT metric FROM post_metrics WHERE post_id=?", (pid,))}
    assert stored == {"post_video_views"}


def test_grouping_says_how_many_posts_each_number_rests_on(page, monkeypatch):
    """One post against one post is not a comparison, and the table has to say so."""
    store = page
    # one Graph answering for both families, so a single fetch covers the Reel and the photo post
    monkeypatch.setattr("aic_page.publishing.requests.request",
                        graph({"post_video_views": 200, "post_clicks": 50}))
    published(store, "video", "700")
    published(store, "image", "123_800", days_ago=2)
    insights.collect(store)
    rows = {row["label"]: row for row in insights.by_dimension(store, lambda post: post["kind"])}
    assert rows["video"]["posts"] == 1 and rows["video"]["measured"] == 1
    assert rows["video"]["average"] == 200 and rows["image"]["average"] == 50


def test_a_post_with_no_numbers_yet_still_shows_in_its_group(page, monkeypatch):
    store = page
    monkeypatch.setattr("aic_page.publishing.requests.request", graph({}))
    published(store, "video", "700")
    rows = insights.by_dimension(store, lambda post: post["kind"])
    assert rows == [{"label": "video", "posts": 1, "measured": 0, "average": None, "best": None}]


def test_a_misconfigured_page_fails_once_not_once_per_post(page):
    store = page
    store.set("page_id", "")
    published(store, "video", "700")
    published(store, "video", "701", days_ago=2)
    result = insights.collect(store)
    assert result["issues"] == ["meta_config"] and result["failed"] == 2 and result["ok"] == 0


def test_a_post_with_no_comparable_number_is_counted_as_unmeasured(page, monkeypatch):
    """Two metrics that measure different things must never be averaged into one column.

    `headline` used to fall back to whatever reading came first when none of the ranking metrics were
    present. A photo post answering only with `post_clicks` (tens) and a Reel answering only with
    `post_video_view_time` (hundreds of thousands of milliseconds) then landed in the same average, and the
    Reports table presented it as a comparison. Saying "not measured" is the honest answer, and the table
    already carries the count a figure rests on.
    """
    store = page
    monkeypatch.setattr("aic_page.publishing.requests.request",
                        graph({"post_video_avg_time_watched": 250000}))
    published(store, "video", "700")
    insights.collect(store)

    assert insights.headline("video", {"post_video_avg_time_watched": 250000}) is None
    assert insights.headline("video", {}) is None
    rows = insights.by_dimension(store, lambda post: post["kind"])
    assert rows == [{"label": "video", "posts": 1, "measured": 0, "average": None, "best": None}]


def test_a_ranking_metric_is_still_used_when_it_is_there():
    assert insights.headline("video", {"post_clicks": 5, "post_video_views": 90}) == 90
    assert insights.headline("image", {"post_clicks": 5}) == 5
