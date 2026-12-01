"""Money, not calls, is the guard on a paid key - so the counting has to be right and the stop has to hold."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from aic_page import billing
from aic_page.generation import Gemini, WorkflowError
from aic_page.storage import Store, now


@pytest.fixture
def store(tmp_path):
    made = Store(tmp_path / "data")
    made.set("billing_acknowledged", True)
    return made


def priced(store, model="gemini-2.5-flash", input_rate=0.30, output_rate=2.50):
    store.set("pricing", {model: {"input": input_rate, "output": output_rate}})


def test_no_rates_are_shipped_with_the_tool():
    """A price baked in here would go stale quietly and then read like a fact."""
    for name, entry in billing.DEFAULTS.items():
        if name.startswith("_"):
            continue
        assert entry == {"input": None, "output": None}, f"{name} ships with a price"


def test_a_call_is_priced_from_the_tokens_it_really_used(store):
    priced(store)
    assert billing.cost_of(store, "gemini-2.5-flash", 1_000_000, 0) == pytest.approx(0.30)
    assert billing.cost_of(store, "gemini-2.5-flash", 0, 1_000_000) == pytest.approx(2.50)
    assert billing.cost_of(store, "gemini-2.5-flash", 6_000, 1_900) == pytest.approx(0.30 * .006 + 2.50 * .0019)
    assert billing.cost_of(store, "some-other-model", 1000, 1000) is None


def test_token_counts_come_from_the_service_not_from_a_guess():
    assert billing.usage_of({"usageMetadata": {"promptTokenCount": 120, "totalTokenCount": 9800}}) == (120, 9680)
    assert billing.usage_of({}) == (0, 0)
    assert billing.usage_of({"usageMetadata": "nonsense"}) == (0, 0)


def test_thinking_tokens_are_counted_as_output_because_that_is_how_they_are_billed():
    """A real reply: 919 candidate tokens beside 2,681 of thinking. Reading only the first understates the
    bill by about three times, and Google's price list charges thinking at the output rate."""
    real = {"usageMetadata": {"promptTokenCount": 11617, "candidatesTokenCount": 919,
                              "thoughtsTokenCount": 2681, "totalTokenCount": 15217}}
    assert billing.usage_of(real) == (11617, 3600)
    # a reply that carries no total still has to add the two halves rather than take the smaller one
    assert billing.usage_of({"usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50,
                                               "thoughtsTokenCount": 30}}) == (100, 80)


def test_the_month_adds_up_and_says_what_it_could_not_price(store):
    priced(store)
    billing.record(store, None, "gemini-2.5-flash", "text", 6_000, 1_900)
    billing.record(store, None, "gemini-2.5-flash", "text", 6_000, 1_900)
    billing.record(store, None, "gemini-2.5-flash-preview-tts", "tts", 500, 40_000)   # no rate entered
    month = billing.spent(store)
    assert month["calls"] == 3 and month["tokens"] == 2 * 7_900 + 40_500
    assert month["cost"] == pytest.approx(2 * (0.30 * .006 + 2.50 * .0019), rel=1e-6)
    assert month["unpriced"] == 1
    assert month["models"] == ["gemini-2.5-flash", "gemini-2.5-flash-preview-tts"]


def test_last_month_is_not_charged_to_this_one(store):
    priced(store)
    billing.record(store, None, "gemini-2.5-flash", "text", 1_000_000, 0)
    old = (datetime.fromisoformat(billing.month_start()) - timedelta(days=2)).isoformat()
    store.execute("UPDATE api_usage SET created=?", (old,))
    assert billing.spent(store) == {"calls": 0, "tokens": 0, "cost": 0, "unpriced": 0, "models": []}


def test_the_cap_stops_calls_once_it_is_reached(store):
    priced(store)
    store.set("monthly_budget_usd", 1.0)
    billing.check(store, "gemini-2.5-flash")                 # nothing spent yet
    billing.record(store, None, "gemini-2.5-flash", "text", 3_000_000, 0)   # $0.90
    billing.check(store, "gemini-2.5-flash")
    billing.record(store, None, "gemini-2.5-flash", "text", 500_000, 0)     # takes it past $1.00
    with pytest.raises(WorkflowError, match="budget_exhausted"):
        billing.check(store, "gemini-2.5-flash")


def test_a_cap_with_no_rate_for_the_model_is_refused_rather_than_ignored(store):
    """A budget that cannot see the price of what it is paying for is not a budget."""
    store.set("monthly_budget_usd", 10.0)
    with pytest.raises(WorkflowError, match="pricing_missing"):
        billing.check(store, "gemini-2.5-flash")
    priced(store)
    billing.check(store, "gemini-2.5-flash")


def test_the_token_cap_holds_even_when_no_price_is_known(store):
    """The only cap that needs nothing to work, which is exactly when a runaway would go unnoticed."""
    store.set("monthly_token_limit", 10_000)
    billing.check(store, "gemini-2.5-flash")
    billing.record(store, None, "gemini-2.5-flash", "text", 9_000, 2_000)
    with pytest.raises(WorkflowError, match="token_budget_exhausted"):
        billing.check(store, "gemini-2.5-flash")


class Reply:
    def __init__(self, payload, status=200):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


def content():
    sentence = "Hãy mô tả rõ nhiệm vụ và thông tin đầu vào để người đọc hiểu cách thực hành. "
    return {"title": "Tiêu đề", "body": sentence * 13, "topic": "chi phi", "conflicts": [],
            "slides": ["một.", "hai.", "ba.", "bốn.", "năm.", "sáu."],
            "evidence": [{"claim": "a", "quote": "Provide clear instructions and context."}]}


def gemini_reply(prompt_tokens=6012, output_tokens=1907):
    return Reply({"candidates": [{"content": {"parts": [{"text": json.dumps(content(), ensure_ascii=False)}]}}],
                  "usageMetadata": {"promptTokenCount": prompt_tokens,
                                    "totalTokenCount": prompt_tokens + output_tokens}})


def test_a_real_generation_records_what_it_used(store, monkeypatch):
    from aic_page import generation
    priced(store)
    store.set("monthly_budget_usd", 5.0)
    monkeypatch.setattr(generation, "get_secret", lambda _: "key")
    monkeypatch.setattr(generation.requests, "post", lambda *a, **k: gemini_reply())
    Gemini(store).generate({"body": "Provide clear instructions and context. " * 10}, "work")
    rows = store.rows("SELECT * FROM api_usage")
    assert len(rows) == 1
    row = rows[0]
    assert (row["model"], row["kind"]) == ("gemini-2.5-flash", "text")
    assert (row["prompt_tokens"], row["output_tokens"]) == (6012, 1907)
    assert row["cost"] == pytest.approx(0.30 * 6012 / 1e6 + 2.50 * 1907 / 1e6)
    # spent() rounds for display; the cap compares the same rounded figure
    assert billing.spent(store)["cost"] == pytest.approx(row["cost"], abs=5e-5)


def test_generation_is_blocked_once_the_month_is_spent(store, monkeypatch):
    from aic_page import generation
    priced(store)
    store.set("monthly_budget_usd", 0.01)
    billing.record(store, None, "gemini-2.5-flash", "text", 1_000_000, 0)     # $0.30, well past the cap
    asked = []
    monkeypatch.setattr(generation, "get_secret", lambda _: "key")
    monkeypatch.setattr(generation.requests, "post", lambda *a, **k: asked.append(1) or gemini_reply())
    with pytest.raises(WorkflowError, match="budget_exhausted"):
        Gemini(store).generate({"body": "Provide clear instructions and context. " * 10}, "work")
    assert asked == [], "the tool called the API after the budget was gone"


def test_a_failed_call_is_not_charged(store, monkeypatch):
    from aic_page import generation
    priced(store)
    monkeypatch.setattr(generation, "get_secret", lambda _: "key")
    monkeypatch.setattr(generation, "sleep", lambda *_: None)
    monkeypatch.setattr(generation.requests, "post", lambda *a, **k: Reply({}, 503))
    with pytest.raises(WorkflowError, match="provider_unavailable"):
        Gemini(store).generate({"body": "Provide clear instructions and context. " * 10}, "work")
    assert store.rows("SELECT * FROM api_usage") == []
    assert billing.spent(store)["cost"] == 0


def test_the_voice_is_charged_too(store, tmp_path, monkeypatch):
    """Audio is the costliest call the tool makes, so it cannot be the one that goes uncounted."""
    from aic_page import gemini_tts, narration
    store.set("pricing", {gemini_tts.MODEL: {"input": 0.50, "output": 10.0}})
    recorded = []

    def fake_script(texts, voice, cache, on_usage=None):
        if on_usage:
            on_usage(gemini_tts.MODEL, 300, 48_000)
        recorded.append(texts)
        from test_voice_sync import quiet, speech
        pcm = quiet(.2)
        for index, text in enumerate(texts):
            pcm += speech(len(text.split()))[0] + quiet(.7 if index < len(texts) - 1 else .2)
        return pcm

    monkeypatch.setattr(narration.gemini_tts, "synthesize_script", fake_script)
    narration.prepare_narration(["một hai ba bốn năm.", "sáu bảy tám chín mười."], "gemini:Charon",
                                tmp_path, tmp_path / "cache", store=store)
    rows = store.rows("SELECT * FROM api_usage")
    assert len(rows) == 1 and rows[0]["kind"] == "tts"
    assert (rows[0]["prompt_tokens"], rows[0]["output_tokens"]) == (300, 48_000)
    assert rows[0]["cost"] == pytest.approx(0.50 * 300 / 1e6 + 10.0 * 48_000 / 1e6)


def test_without_a_store_the_voice_still_works_and_charges_nothing(tmp_path, monkeypatch):
    """prepare_narration is called from tests and scripts that have no store; it must not require one."""
    from aic_page import narration
    from test_voice_sync import quiet, speech

    def fake_script(texts, voice, cache, on_usage=None):
        assert on_usage is None, "a usage callback was passed without a store to record into"
        pcm = quiet(.2)
        for index, text in enumerate(texts):
            pcm += speech(len(text.split()))[0] + quiet(.7 if index < len(texts) - 1 else .2)
        return pcm

    monkeypatch.setattr(narration.gemini_tts, "synthesize_script", fake_script)
    timing = narration.prepare_narration(["một hai ba bốn năm.", "sáu bảy tám chín mười."], "gemini:Charon",
                                         tmp_path, tmp_path / "cache")
    assert timing["voice"] == "gemini:Charon"


def test_draft_quality_counts_both_sides_from_what_was_recorded(store):
    """Kept and rejected are both counted, never inferred: the whole point is to compare two models fairly."""
    from aic_page.billing import draft_quality
    store.set("gemini_model", "gemini-2.5-pro")
    for model, kept in (("gemini-2.5-flash", 5), ("gemini-2.5-pro", 7)):
        for index in range(kept):
            store.execute("""INSERT INTO posts(title,body,slides,evidence,topic,kind,scheduled,created,model)
              VALUES ('t','b','[]','[]','x','video',?,?,?)""", (f"{model}-{index}", now(), model))
    for reasons in (["content_length"], ["evidence_invalid"], ["content_length", "evidence_invalid"]):
        store.execute("INSERT INTO events(post_id,action,details,created) VALUES (NULL,?,?,?)",
                      ("draft_rejected", "gemini-2.5-flash: " + ",".join(reasons), now()))
    store.execute("INSERT INTO events(post_id,action,details,created) VALUES (NULL,?,?,?)",
                  ("draft_rejected", "gemini-2.5-pro: evidence_invalid", now()))
    by_model = {row["model"]: row for row in draft_quality(store)}
    assert by_model["gemini-2.5-flash"]["kept"] == 5 and by_model["gemini-2.5-flash"]["rejected"] == 3
    assert by_model["gemini-2.5-flash"]["reject_rate"] == round(3 / 8, 3)
    assert by_model["gemini-2.5-flash"]["reasons"] == {"content_length": 2, "evidence_invalid": 2}
    assert by_model["gemini-2.5-pro"]["kept"] == 7 and by_model["gemini-2.5-pro"]["rejected"] == 1
    assert by_model["gemini-2.5-pro"]["reject_rate"] == round(1 / 8, 3)


def test_a_week_records_which_model_wrote_each_post(store, tmp_path):
    """Without this the comparison would have to guess which model a kept post came from."""
    from datetime import date
    from aic_page.workflow import generate_week
    store.set("gemini_model", "gemini-2.5-pro")
    sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                        ("s", "https://ai.google.dev/x", "work"))
    store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                  (sid, "https://ai.google.dev/x", "D", "Provide clear instructions and context. " * 10, "d", now()))
    # lexically distinct topics and titles, or the duplicate guard rejects days two onwards
    subjects = iter(["setting clear goals", "reviewing generated code", "writing a system prompt",
                     "comparing two outputs", "handling a rate limit", "citing the original source",
                     "keeping a changelog"])

    class Model:
        def generate(self, document, angle, nonce=""):
            subject = next(subjects)
            return {**content(), "topic": subject, "title": f"Cách {subject}"}

    monday = date.today() + timedelta(days=(7 - date.today().weekday()) % 7 or 7)
    result = generate_week(store, monday, Model(), kind="video")
    assert result["created"] == 7
    assert {row["model"] for row in store.rows("SELECT model FROM posts")} == {"gemini-2.5-pro"}


def test_video_can_be_written_by_a_dearer_model_than_image_posts(store):
    """Paying more for video and less for image posts is the difference between fitting $5 and not."""
    from aic_page.generation import model_for
    store.set("gemini_model", "gemini-2.5-flash")
    assert model_for(store, "video") == "gemini-2.5-flash"       # unset: both use the same one
    assert model_for(store, "image") == "gemini-2.5-flash"
    store.set("gemini_model_video", "gemini-3.1-pro-preview")
    assert model_for(store, "video") == "gemini-3.1-pro-preview"
    assert model_for(store, "image") == "gemini-2.5-flash"
    store.set("gemini_model_video", "")                          # blank falls back rather than breaking
    assert model_for(store, "video") == "gemini-2.5-flash"


def test_each_kind_is_billed_and_recorded_against_the_model_that_wrote_it(store, monkeypatch):
    from datetime import date
    from aic_page import generation
    from aic_page.workflow import generate_week
    store.set("gemini_model", "gemini-2.5-flash")
    store.set("gemini_model_video", "gemini-3.1-pro-preview")
    store.set("pricing", {"gemini-2.5-flash": {"input": 0.30, "output": 2.50},
                          "gemini-3.1-pro-preview": {"input": 2.00, "output": 12.00}})
    store.set("monthly_budget_usd", 5.0)
    sid = store.execute("INSERT INTO sources(name,url,category,verified) VALUES (?,?,?,1)",
                        ("s", "https://ai.google.dev/y", "work"))
    store.execute("INSERT INTO documents(source_id,url,title,body,digest,fetched) VALUES (?,?,?,?,?,?)",
                  (sid, "https://ai.google.dev/y", "D", "Provide clear instructions and context. " * 10, "e", now()))
    asked = []
    monkeypatch.setattr(generation, "get_secret", lambda _: "key")
    monkeypatch.setattr(generation.requests, "post",
                        lambda url, **k: asked.append(url) or gemini_reply())
    subjects = iter(["setting clear goals", "reviewing generated code", "writing a system prompt",
                     "comparing two outputs", "handling a rate limit", "citing the original source",
                     "keeping a changelog", "onboarding a new teammate", "measuring token usage",
                     "naming conventions", "splitting a long document", "choosing an output format",
                     "verifying a quoted number", "drafting release notes"])

    class Model:
        def generate(self, document, angle, nonce=""):
            subject = next(subjects)
            return {**content(), "topic": subject, "title": f"Cách {subject}"}

    monday = date.today() + timedelta(days=(7 - date.today().weekday()) % 7 or 7)
    assert generate_week(store, monday, Model(), kind="video")["created"] == 7
    assert generate_week(store, monday, Model(), kind="image")["created"] == 7
    written = {row["kind"]: row["model"] for row in store.rows("SELECT kind,model FROM posts GROUP BY kind")}
    assert written == {"video": "gemini-3.1-pro-preview", "image": "gemini-2.5-flash"}

    # and the real client picks the same model, so the spend lands on the right rate
    generation.Gemini(store, "video").generate({"body": "Provide clear instructions and context. " * 10}, "work")
    generation.Gemini(store, "image").generate({"body": "Provide clear instructions and context. " * 10}, "image")
    billed = {row["model"] for row in store.rows("SELECT model FROM api_usage")}
    assert billed == {"gemini-3.1-pro-preview", "gemini-2.5-flash"}
