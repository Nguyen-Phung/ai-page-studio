"""Pressing "draft the week" a second time has to finish the week, not repeat it and not sit on its hands.

A real week came out with two posts of seven. Three separate things were wrong at once, and each of them
would on its own have been enough to lose the other five days:

  - the daily cap counted the voice calls that share the usage table, so a week of video used up the
    allowance and the week of images was refused before a single word was written;
  - a draft that failed validation was still written to the cache, so every later press was handed the same
    rejection back for free and the day could never fill;
  - the "is this day already written" question was asked by exact timestamp, which stops being the right
    question the moment Facebook moves a post to a different hour.

Each test below fails if one of those comes back.
"""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from aic_page.generation import Gemini, WorkflowError
from aic_page.storage import Store, now
from aic_page.workflow import generate_week
from test_end_to_end import DOCUMENT, content_for, monday_after

ZONE = "Asia/Tokyo"


@pytest.fixture
def store(tmp_path):
    """Enough verified sources for a full week, and nothing that reaches the network."""
    store = Store(tmp_path / "data")
    store.set("timezone", ZONE)
    store.set("publish_time", "20:00")
    store.set("publish_time_image", "12:00")
    store.set("free_project_confirmed", True)
    for index, category in enumerate(("coding", "prompt", "work", "image", "video", "news")):
        for copy in range(4):
            url = f"https://ai.google.dev/{category}/{copy}"
            sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                                (f"{category} {copy}", url, category))
            store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                          (sid, url, f"Doc {category} {copy}", DOCUMENT, f"d{index}{copy}", now()))
    return store


# Topics have to read as genuinely different subjects, not "topic 1" and "topic 2": the drafting step turns
# away a title that is 70% like one already in the week, so numbered topics would all be rejected as repeats
# and every test below would fail for a reason that has nothing to do with what it is testing.
TOPICS = ["setting clear goals", "reviewing generated code", "writing a system prompt",
          "comparing two outputs", "handling a rate limit", "citing the original source",
          "keeping a changelog", "onboarding a new teammate", "measuring token usage",
          "naming conventions", "splitting a long document", "choosing an output format",
          "verifying a quoted number", "drafting release notes", "tidying a prompt library",
          "labelling an experiment", "reading an error message", "picking a sample size",
          "storing an API key safely", "timing a scheduled job", "trimming a noisy log",
          "sketching a data flow", "retiring an old model", "writing a rollback plan"]


class Flaky:
    """A model that comes back unusable on the days you name and writes properly on the rest.

    Days are counted, not calls: a failing day costs two calls, because generate_week asks again with the
    validator's complaint attached, and both belong to the same day. A retry is recognised by its nonce -
    the caller only sends one when it is asking a second time - so a day takes one topic however many
    attempts it needs.

    `tag` gives each model its own stretch of the topic list. Two presses offering the same topics would be
    turned away as repeats, which would hide whatever the test meant to show.
    """
    STRETCH = {"a": 0, "b": 8, "c": 16}

    def __init__(self, refuse=(), tag="a"):
        self.refuse = set(refuse)
        self.topics = iter(TOPICS[self.STRETCH[tag]:])
        self.calls, self.day, self.topic = 0, 0, None

    def generate(self, document, angle, nonce=""):
        self.calls += 1
        if not nonce:
            self.day += 1
            self.topic = next(self.topics)
        content = content_for(self.topic)
        if self.day in self.refuse:
            content["body"] = content["body"] * 4        # far past BODY_MAX, so validation throws it away
        return content


def days_written(store, kind):
    zone = ZoneInfo(ZONE)
    return sorted(datetime.fromisoformat(p["scheduled"]).astimezone(zone).date()
                  for p in store.rows("SELECT scheduled FROM posts WHERE kind=?", (kind,)))


def test_a_second_press_writes_the_missing_days_and_leaves_the_others_alone(store):
    """The whole point: a short week is finished by pressing again, not started over."""
    start = monday_after()
    first = generate_week(store, start, Flaky({2, 4, 6}), kind="image")
    assert first["created"] == 4 and first["failed"] == 3, first
    written = days_written(store, "image")
    assert len(written) == 4

    second = generate_week(store, start, Flaky(tag="b"), kind="image")
    assert second["created"] == 3, second
    assert second["skipped"] == 4, "the four days already written were drafted a second time"
    assert second["failed"] == 0
    filled = days_written(store, "image")
    assert len(filled) == len(set(filled)) == 7, "the week has a duplicate or a hole"
    assert written == sorted(set(written) & set(filled)), "a day that was already written got rewritten"


def test_a_third_press_on_a_full_week_does_nothing_at_all(store):
    start = monday_after()
    generate_week(store, start, Flaky(), kind="image")
    model = Flaky(tag="b")
    again = generate_week(store, start, model, kind="image")
    assert again == {**again, "created": 0, "skipped": 7, "failed": 0}
    assert model.calls == 0, "a full week still cost API calls"


def test_a_post_moved_on_facebook_does_not_get_its_day_written_twice(store):
    """Facebook owns the schedule once a post is sent, so the old timestamp goes free. The day is not free."""
    start = monday_after()
    generate_week(store, start, Flaky(), kind="image")
    moved = store.rows("SELECT id,scheduled FROM posts ORDER BY scheduled")[3]
    # the same calendar day in Ho Chi Minh/Tokyo terms, three hours earlier - what Business Suite does
    earlier = (datetime.fromisoformat(moved["scheduled"]) - timedelta(hours=3)).isoformat()
    store.execute("UPDATE posts SET scheduled=?,status='scheduled',remote_id='123_9' WHERE id=?",
                  (earlier, moved["id"]))
    again = generate_week(store, start, Flaky(tag="b"), kind="image")
    assert again["created"] == 0, "the moved post's day was written a second time"
    assert again["skipped"] == 7
    assert len(store.rows("SELECT id FROM posts")) == 7


def test_the_two_formats_still_share_a_week_without_colliding(store):
    """Video and image sit at different hours of the same days; neither may block the other."""
    start = monday_after()
    assert generate_week(store, start, Flaky(), kind="video")["created"] == 7
    images = generate_week(store, start, Flaky(tag="b"), kind="image")
    assert images["created"] == 7, images
    assert images["skipped"] == 0
    assert days_written(store, "video") == days_written(store, "image")


class OneAnswer:
    """A model that answers once and fails the check, so the cache is the only thing that can repeat it."""

    def __init__(self, store):
        self.store, self.calls = store, 0

    def generate(self, document, angle, nonce=""):
        self.calls += 1
        content = content_for(f"topic {self.calls}")
        content["body"] = content["body"] * 4
        key = f"fake-{angle}-{nonce}"
        self.store.execute("INSERT OR REPLACE INTO cache VALUES (?,?)",
                           (key, json.dumps(content, ensure_ascii=False)))
        self.last_key = key
        return content

    def forget(self):
        if self.last_key:
            self.store.execute("DELETE FROM cache WHERE key=?", (self.last_key,))
            self.last_key = None


def test_a_draft_that_failed_its_checks_is_not_kept(store):
    """Keeping it is what turned one bad day into a week that could never be finished by pressing again."""
    model = OneAnswer(store)
    generate_week(store, monday_after(), model, kind="image")
    assert model.calls > 0
    assert store.rows("SELECT key FROM cache") == [], "a rejected draft stayed in the cache"


def test_the_real_generator_drops_a_rejected_answer_from_its_cache(store, monkeypatch):
    """The same guarantee through Gemini itself, since that is the object generate_week is given in life."""
    from aic_page import generation

    reply = {"candidates": [{"content": {"parts": [{"text": json.dumps(content_for("a topic"))}]}}],
             "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 30}}

    class Reply:
        status_code = 200

        def json(self):
            return reply

        def raise_for_status(self):
            pass

    monkeypatch.setattr(generation, "get_secret", lambda _: "key")
    monkeypatch.setattr(generation.requests, "post", lambda *a, **k: Reply())
    model = Gemini(store, "image")
    document = {"body": DOCUMENT}
    model.generate(document, "work")
    assert store.rows("SELECT key FROM cache"), "nothing was cached, so this proves nothing"
    model.forget()
    assert store.rows("SELECT key FROM cache") == []


def test_speech_calls_do_not_use_up_the_days_drafting_allowance(store, monkeypatch):
    """Voice shares the usage table for the billing figures, but the cap is about how many posts are written.

    While voice rows counted, a week of video (seven drafts plus its voice calls) left no room to draft the
    week of images, and the refusal named the tool's own limit rather than anything Google had said.
    """
    reached_network = []

    def record(*args, **kwargs):
        reached_network.append(True)
        raise RuntimeError("got past the cap")

    store.set("daily_limit", 3)
    monkeypatch.setattr("aic_page.generation.get_secret", lambda _: "key")
    monkeypatch.setattr("aic_page.generation.requests.post", record)
    for _ in range(20):
        store.execute("INSERT INTO api_usage(created,model,kind) VALUES (?,?,'tts')",
                      (now(), "gemini-2.5-flash-preview-tts"))
    # twenty voice calls and the day is untouched; the cap still counts the three drafts it is about
    for _ in range(3):
        store.execute("INSERT INTO api_usage(created,model,kind) VALUES (?,?,'text')",
                      (now(), "gemini-2.5-flash"))
    with pytest.raises(WorkflowError, match="quota_internal_limit"):
        Gemini(store, "image").generate({"body": DOCUMENT}, "work")
    assert not reached_network, "the cap should have been checked before the network"

    store.execute("DELETE FROM api_usage WHERE kind='text'")
    # Only the twenty voice rows are left. The day's drafting allowance is untouched, so this call must get
    # as far as the network - where the stub above refuses it, which is how the test knows it got there.
    with pytest.raises(RuntimeError, match="got past the cap"):
        Gemini(store, "image").generate({"body": DOCUMENT}, "work")
    assert reached_network, "voice calls were still counted against the drafting allowance"


def test_the_prompt_asks_for_the_same_length_the_validator_measures(store):
    """The length rule the model is given and the length rule it is judged by must be one rule.

    They were not. The validator split on spaces - which in Vietnamese counts every syllable - while the
    prompt asked for "300-380 words", which the model read as words. So it aimed at roughly 340 and landed
    at 470, and eighteen drafts in a row were thrown away for obeying their instructions. Nothing in the
    code connected the two numbers, so nothing noticed.
    """
    from aic_page import generation

    body = generation.POST_PROMPT
    assert str(generation.BODY_MAX) in body, "the prompt never states the limit the validator enforces"
    assert str(generation.BODY_MIN) in body, "the prompt never states the minimum the validator enforces"
    assert f"{generation.BODY_AIM[0]}-{generation.BODY_AIM[1]}" in body, "the prompt aims at a different target"
    assert "480" not in body.replace(f"{generation.BODY_AIM[0]}-{generation.BODY_AIM[1]}", ""), \
        "an old length number is still in the prompt"
    # The unit has to be spelled out, or the model falls back on counting the way it usually does.
    assert "syllable" in body.lower(), "the prompt does not say how the pieces are counted"
    assert generation.BODY_AIM[1] < generation.BODY_MAX, "the target leaves no room before the hard limit"


def test_a_body_at_the_new_limit_is_accepted_and_one_past_it_is_not(store):
    from aic_page.generation import BODY_MAX, BODY_MIN, validate

    document = {"body": DOCUMENT, "verified": 1, "fetched": now()}
    content = content_for("a topic")
    word = "một "
    for length, expected in ((BODY_MIN - 1, True), (BODY_MIN, False), (BODY_MAX, False), (BODY_MAX + 1, True)):
        content["body"] = (word * length).strip()
        assert len(content["body"].split()) == length
        assert ("content_length" in validate(content, document)) is expected, length


class Insistent:
    """A model that offers a topic the week already has, and only moves on when told what it collided with.

    This is what the live Page actually did. The draft passed every validator - it was a perfectly good
    post - and was turned away only for being a near-repeat. That check used to live in the caller, after
    the draft had already been cached, so pressing again replayed it forever.
    """

    def __init__(self, copy: str):
        self.copy, self.calls, self.told = copy, 0, False

    def generate(self, document, angle, nonce=""):
        self.calls += 1
        self.told = self.copy in angle
        return content_for(TOPICS[20] if self.told else self.copy)


def test_a_near_repeat_is_asked_again_instead_of_being_cached_forever(store):
    """The failure the user hit: 0 created, 2 failed, and pressing again changed nothing at all."""
    start = monday_after()
    generate_week(store, start, Flaky(), kind="video")          # seven video posts hold the week's topics
    taken = store.rows("SELECT topic FROM posts ORDER BY id")[0]["topic"]

    model = Insistent(taken)
    result = generate_week(store, start, model, kind="image")
    assert model.calls > 7, "a repeat was never asked again"
    assert model.told, "the retry never told the model which post it had written a second time"
    assert result["created"] > 0, "the week produced nothing even though the model would move on when asked"


def test_the_model_is_shown_the_titles_it_will_be_judged_against(store):
    """A draft is refused for a title too close to an existing one, so the titles have to be in the question.

    They were not: the question listed only the topic identifiers the model invents for itself. Five posts
    in one week came back as rewordings of each other's titles, and the model was never told.
    """
    start = monday_after()
    generate_week(store, start, Flaky(), kind="video")
    existing = store.rows("SELECT title FROM posts ORDER BY id")[0]["title"]

    seen = []

    class Watcher:
        def generate(self, document, angle, nonce=""):
            seen.append(angle)
            return content_for(TOPICS[21])

    generate_week(store, start, Watcher(), kind="image")
    assert seen, "nothing was drafted, so this proves nothing"
    assert any(existing in angle for angle in seen), "the model was never shown the titles already scheduled"


def sent_payload(store, monkeypatch, reply_content=None):
    """Capture the JSON body of the one request the generator makes."""
    from aic_page import generation

    captured = {}
    body = reply_content or content_for("a topic")
    answer = {"candidates": [{"content": {"parts": [{"text": json.dumps(body)}]}}],
              "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 30}}

    class Reply:
        status_code = 200

        def json(self):
            return answer

        def raise_for_status(self):
            pass

    def post(url, **kwargs):
        captured.update(kwargs["json"])
        return Reply()

    monkeypatch.setattr(generation, "get_secret", lambda _: "key")
    monkeypatch.setattr(generation.requests, "post", post)
    return captured


def test_reasoning_depth_is_sent_only_to_the_models_that_accept_it(store, monkeypatch):
    """gemini-3 reads thinkingLevel; the 2.5 family rejects the whole request with HTTP 400 over it.

    The image posts run on 2.5 and the video posts on 3.x, so a setting sent to both would turn every image
    post into a failed call - a setting meant to save money would stop half the week being written at all.
    """
    from aic_page.generation import Gemini, thinking_for

    store.set("gemini_model", "gemini-2.5-flash")
    store.set("gemini_model_video", "gemini-3.1-pro-preview")
    store.set("thinking_level", "medium")

    assert thinking_for(store, "gemini-3.1-pro-preview") == {"thinkingConfig": {"thinkingLevel": "medium"}}
    assert thinking_for(store, "gemini-2.5-flash") == {}, "2.5 would refuse the request outright"

    captured = sent_payload(store, monkeypatch)
    Gemini(store, "video").generate({"body": DOCUMENT}, "work")
    assert captured["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "medium"}

    captured.clear()
    Gemini(store, "image").generate({"body": DOCUMENT}, "work")
    assert "thinkingConfig" not in captured["generationConfig"], "the 2.5 model was sent a field it refuses"


def test_an_unset_or_unknown_depth_sends_nothing_at_all(store, monkeypatch):
    """Sending nothing leaves each model on its own default, which is the behaviour that already works.

    "minimal" is a real value in Google's enum that gemini-3.1-pro refuses with HTTP 400, and a typo in a
    settings box must not be able to break every draft either, so only known-good values are ever sent.
    """
    from aic_page.generation import Gemini, thinking_for

    store.set("gemini_model_video", "gemini-3.1-pro-preview")
    for level in ("", "  ", "lowest", "HIGH", "definitely-not-a-level"):
        store.set("thinking_level", level)
        assert thinking_for(store, "gemini-3.1-pro-preview") == {}, level

    store.set("thinking_level", "")
    captured = sent_payload(store, monkeypatch)
    Gemini(store, "video").generate({"body": DOCUMENT}, "work")
    assert "thinkingConfig" not in captured["generationConfig"]


def test_lowering_the_depth_asks_again_rather_than_serving_the_deeper_answer(store, monkeypatch):
    """The depth is part of the question, so the cache must not answer a shallow question with a deep reply."""
    from aic_page.generation import Gemini

    store.set("gemini_model_video", "gemini-3.1-pro-preview")
    store.set("thinking_level", "high")
    sent_payload(store, monkeypatch)
    Gemini(store, "video").generate({"body": DOCUMENT}, "work")
    deep = {row["key"] for row in store.rows("SELECT key FROM cache")}
    assert deep

    store.set("thinking_level", "low")
    Gemini(store, "video").generate({"body": DOCUMENT}, "work")
    keys = {row["key"] for row in store.rows("SELECT key FROM cache")}
    assert keys - deep, "the shallower question reused the answer written at the deeper setting"
