import array
import json
import math
import wave
from pathlib import Path

import pytest

from aic_page import align
from aic_page.generation import WorkflowError
from aic_page.narration import DEFAULT_VOICE, SAMPLE_RATE, prepare_narration, word_events
from test_narration import tone

RATE = SAMPLE_RATE


def burst(seconds: float) -> array.array:
    return array.array("h", (int(6000 * math.sin(2 * math.pi * 300 * i / RATE)) for i in range(int(seconds * RATE))))


def quiet(seconds: float) -> array.array:
    return array.array("h", bytes(2 * int(seconds * RATE)))


def speech(words: int, gap=.06) -> tuple[array.array, list[float]]:
    pcm, starts = array.array("h"), []
    for _ in range(words):
        starts.append(len(pcm) / RATE)
        pcm += burst(.24) + quiet(gap)
    return pcm, starts


def test_scenes_are_cut_inside_the_pause_and_words_land_near_their_true_start():
    first, first_starts = speech(5)
    second, _ = speech(3)
    pcm = quiet(.2) + first + quiet(.6) + second + quiet(.2)
    texts = ["một hai ba bốn năm.", "sáu bảy tám."]
    clips = align.cut_scenes(pcm, texts)
    assert len(clips) == 2 and abs(len(clips[0]) / RATE - (.2 + len(first) / RATE + .3)) < .25
    trimmed = align.trim(clips[0])
    windows = align.word_windows(trimmed, texts[0])
    offset = align.speech_span(align.envelope(trimmed))[0] / 100
    assert len(windows) == 5
    for (start, _), truth in zip(windows, first_starts):
        assert abs(start - offset - truth) < .09
    assert all(a[1] <= b[0] + 1e-9 for a, b in zip(windows, windows[1:]))


def test_edge_word_events_follow_pronounced_tokens(tmp_path):
    speech_file = tmp_path / "x.mp3"
    events = [{"start": 0.0, "end": .2, "text": "ây"}, {"start": .2, "end": .4, "text": "ai"},
              {"start": .5, "end": .8, "text": "rất"}, {"start": .8, "end": 1.1, "text": "hay"}]
    speech_file.with_suffix(".json").write_text(json.dumps(events), encoding="utf-8")
    windows = word_events(speech_file, "AI rất hay")  # 'AI' is spoken as two tokens
    assert windows == [(0.0, .5), (.5, .8), (.8, 1.1)]
    assert word_events(speech_file, "AI rất hay nữa") is None  # count mismatch: estimate instead of misplacing
    assert word_events(tmp_path / "missing.mp3", "AI") is None


def test_real_word_timestamps_reach_the_timeline(tmp_path, monkeypatch):
    clip = tone(tmp_path / "c.wav", 1.2)
    clip.with_suffix(".json").write_text(json.dumps([{"start": .1, "end": .5, "text": "a"}, {"start": .6, "end": 1.0, "text": "b"}]))
    monkeypatch.setattr("aic_page.narration.synthesize", lambda text, voice, cache: clip)
    timing = prepare_narration(["a b"], DEFAULT_VOICE, tmp_path, tmp_path / "cache")
    assert timing["slides"][0]["words"] == [(.1, .6), (.6, 1.0)] or timing["slides"][0]["words"] == [[.1, .6], [.6, 1.0]]


def test_gemini_voice_is_cut_per_scene_and_falls_back_when_unavailable(tmp_path, monkeypatch):
    first, _ = speech(4)
    second, _ = speech(3)
    recording = quiet(.2) + first + quiet(.6) + second + quiet(.2)
    monkeypatch.setattr("aic_page.narration.gemini_tts.synthesize_script", lambda texts, voice, cache, on_usage=None: recording)
    texts = ["một hai ba bốn.", "năm sáu bảy."]
    timing = prepare_narration(texts, "gemini:Iapetus", tmp_path, tmp_path / "cache")
    assert timing["voice"] == "gemini:Iapetus"
    assert [len(s["words"]) for s in timing["slides"]] == [4, 3]
    assert timing["slides"][1]["start"] >= timing["slides"][0]["duration"]

    def unavailable(texts, voice, cache, on_usage=None):
        raise WorkflowError("tts_quota")
    monkeypatch.setattr("aic_page.narration.gemini_tts.synthesize_script", unavailable)
    monkeypatch.setattr("aic_page.narration.synthesize", lambda text, voice, cache: tone(tmp_path / "fallback.wav", 1.0))
    fallback = prepare_narration(texts, "gemini:Iapetus", tmp_path, tmp_path / "cache")
    assert fallback["voice"] == DEFAULT_VOICE and fallback["requested_voice"] == "gemini:Iapetus"


def test_unknown_voice_is_rejected(tmp_path):
    with pytest.raises(WorkflowError, match="voice_invalid"):
        prepare_narration(["a"], "gemini:Nobody", tmp_path, tmp_path / "cache")


def test_scene_with_two_sentences_still_gets_the_right_cut():
    one, _ = speech(3)
    two, _ = speech(3)
    three, _ = speech(4)
    four, _ = speech(3)
    # scene 1 = two sentences (a long pause inside), scene 2 = one sentence, scene 3 = one sentence
    pcm = quiet(.2) + one + quiet(.75) + two + quiet(.75) + three + quiet(.75) + four + quiet(.2)
    texts = ["a b c. d e f.", "g h i k.", "l m n."]
    clips = align.cut_scenes(pcm, texts)
    lengths = [len(c) / RATE for c in clips]
    inside = (.2 + len(one) / RATE + .75 + len(two) / RATE + .38)
    assert abs(lengths[0] - inside) < .1 and abs(lengths[1] - (.75 + len(three) / RATE)) < .5
    assert [align.sentence_count(t) for t in texts] == [2, 1, 1]


def test_gemini_voice_is_sped_up_and_word_times_follow(tmp_path, monkeypatch):
    first, _ = speech(4)
    second, _ = speech(3)
    recording = quiet(.2) + first + quiet(.75) + second + quiet(.2)
    monkeypatch.setattr("aic_page.narration.gemini_tts.synthesize_script", lambda texts, voice, cache, on_usage=None: recording)
    texts = ["một hai ba bốn.", "năm sáu bảy."]
    natural = prepare_narration(texts, "gemini:Charon", tmp_path, tmp_path / "cache", speed=1.0)
    fast = prepare_narration(texts, "gemini:Charon", tmp_path, tmp_path / "cache", speed=1.25)
    for slow, quick in zip(natural["slides"], fast["slides"]):
        assert abs(quick["speech_duration"] - slow["speech_duration"] / 1.25) < .06
        assert abs(quick["words"][-1][1] - slow["words"][-1][1] / 1.25) < 1e-6
    assert fast["speed"] == 1.25 and natural["speed"] == 1.0


def test_charon_is_the_recommended_voice_and_speed_is_1_25():
    from aic_page.narration import GEMINI_SPEED, RECOMMENDED_VOICE, VOICES
    assert RECOMMENDED_VOICE == "gemini:Charon" and next(iter(VOICES)) == "gemini:Charon" and GEMINI_SPEED == 1.25


def test_cut_error_measures_how_evenly_the_scenes_were_paced():
    """The number that catches a misplaced boundary, which no check on the total length can see."""
    texts = ["một hai ba bốn năm.", "sáu bảy tám chín mười."]
    even = [speech(5)[0], speech(5)[0]]
    assert align.cut_error(even, texts) < 1.2
    lopsided = [speech(1)[0], speech(9)[0]]
    assert align.cut_error(lopsided, texts) > 2.5
    assert align.cut_error([speech(5)[0], quiet(1.0)], texts) == math.inf   # a scene with no speech at all


def misread_pauses() -> tuple[array.array, list[str]]:
    """The exact shape of the real failure: the pause count matches the sentence count, yet the pauses are
    the wrong ones - a comma is read with a long breath, and two scenes elsewhere run together without one.

    Scene 1 therefore keeps only its first two words while the rest of its speech lands in scene 2.
    """
    texts = ["một hai ba bốn năm.", "sáu bảy, tám chín mười.",
             "mười một mười hai mười ba sáu.", "mười bốn mười lăm mười sáu bảy."]
    pcm = quiet(.2) + speech(5)[0] + quiet(.7)          # real boundary, correctly found
    pcm += speech(2)[0] + quiet(.62) + speech(3)[0]     # comma inside scene 1, long enough to look like an end
    pcm += quiet(.25) + speech(6)[0] + quiet(.7)        # boundary into scene 2 missed; boundary into 3 found
    pcm += speech(6)[0] + quiet(.2)
    return pcm, texts


def test_the_misread_pause_case_is_really_a_trap():
    """Guard for the test below: the counts must match, or the branch it targets never runs."""
    pcm, texts = misread_pauses()
    levels = align.envelope(pcm)
    first, last = align.speech_span(levels)
    long_pauses = [g for g in align.silences(levels, align.LONG_PAUSE) if g[0] > first and g[1] <= last + 1]
    assert len(long_pauses) == sum(align.sentence_count(t) for t in texts) - 1 == 3
    by_sentence = align._sentence_bounds([(a + b) / 2 for a, b in long_pauses],
                                         [align.sentence_count(t) for t in texts])
    edges = [0] + [b * align.FRAME for b in by_sentence] + [len(pcm)]
    old = [pcm[edges[i]:edges[i + 1]] for i in range(4)]
    assert align.cut_error(old, texts) > align.MAX_CUT_ERROR, "the trap no longer traps the old reading"


def test_a_comma_read_as_a_sentence_end_no_longer_shifts_every_later_scene():
    """The real failure: scene 2 ran at 14 syllables a second while its speech sat in the scene after it."""
    pcm, texts = misread_pauses()
    clips = align.cut_scenes(pcm, texts)
    assert len(clips) == 4
    assert align.cut_error(clips, texts) <= align.MAX_CUT_ERROR
    words = [len(t.split()) for t in texts]
    pace = [n / (len(align.trim(c)) / RATE) for c, n in zip(clips, words)]
    assert max(pace) / min(pace) < 1.8, f"scenes are still paced very differently: {pace}"


def test_an_untrustworthy_cut_hands_over_to_the_timestamped_voice(tmp_path, monkeypatch):
    """When no reading of the pauses holds together the captions cannot match, so use the voice that knows."""
    from aic_page import narration
    texts = ["một hai ba bốn năm.", "sáu bảy tám chín mười.", "mười một mười hai mười ba."]
    # the model skipped the middle scene, so no division of this recording can put speech under its words
    pcm = quiet(.2) + speech(5)[0] + quiet(3.0) + speech(5)[0] + quiet(.2)
    monkeypatch.setattr(narration.gemini_tts, "synthesize_script", lambda *a, **k: pcm)
    with pytest.raises(WorkflowError, match="tts_failed"):
        narration.gemini_clips(texts, "gemini:Charon", tmp_path / "cache", tmp_path)
    used = []
    monkeypatch.setattr(narration, "edge_clips", lambda s, v, d, c: used.append(v) or [(b"\0" * 24000, None)] * len(s))
    timing = prepare_narration(texts, "gemini:Charon", tmp_path, tmp_path / "cache")
    assert timing["voice"] == DEFAULT_VOICE and used == [DEFAULT_VOICE]
    assert timing["requested_voice"] == "gemini:Charon"


def test_every_caption_word_lands_on_its_own_scene_speech(tmp_path, monkeypatch):
    """End to end: build a script, cut it, and check each scene's words sit inside that scene's audio."""
    from aic_page import narration
    texts = ["một hai ba bốn năm.", "sáu bảy tám chín mười, mười một.",
             "mười hai mười ba mười bốn.", "mười lăm mười sáu mười bảy mười tám."]
    pieces, pcm = [len(text.split()) for text in texts], quiet(.2)
    for count in pieces:
        pcm += speech(count)[0] + quiet(.7)
    monkeypatch.setattr(narration.gemini_tts, "synthesize_script", lambda *a, **k: pcm)
    clips = narration.gemini_clips(texts, "gemini:Charon", tmp_path / "cache", tmp_path, speed=1.0)
    assert len(clips) == 4
    for (audio, windows), text, count in zip(clips, texts, pieces):
        seconds = len(audio) / 2 / RATE
        assert windows and len(windows) == len(text.split()) == count
        assert windows[0][0] >= -1e-9 and windows[-1][1] <= seconds + .12, f"{text}: {windows[-1]} vs {seconds}"
        assert all(a[1] <= b[0] + 1e-9 for a, b in zip(windows, windows[1:])), "word windows overlap"
        pace = count / seconds
        assert 1.5 < pace < 6.5, f"{text} runs at {pace:.1f} words per second"


def test_a_boundary_is_nudged_out_of_a_word_into_the_gap_beside_it():
    pcm = speech(4)[0]                      # 240 ms of tone, 60 ms of gap, four times over
    levels = align.envelope(pcm)
    inside = 12                             # squarely inside the second word
    assert levels[inside] >= align.SILENCE_FLOOR
    snapped = align._snap_quiet([inside], levels)[0]
    assert levels[snapped] < align.SILENCE_FLOOR
    assert abs(snapped - inside) <= align.SNAP_WINDOW
    assert align.cuts_in_speech([inside], levels) == 1
    assert align.cuts_in_speech([snapped], levels) == 0


def test_no_scene_boundary_is_left_inside_a_word():
    """A cut through a word truncates it and leaves its tail on the next scene: heard as a doubled word."""
    texts = ["một hai ba bốn năm.", "sáu bảy tám chín mười mười một mười hai.",
             "mười ba mười bốn.", "mười lăm mười sáu mười bảy."]
    pcm = quiet(.2)
    for count in (5, 7, 2, 3):
        pcm += speech(count)[0] + quiet(.7)
    pcm += quiet(.2)
    levels = align.envelope(pcm)
    first, last = align.speech_span(levels)
    # the plain proportional reading pays no attention to where the speech is
    raw = align._proportional_bounds(texts, first, last)
    assert align.cuts_in_speech(raw, levels) > 0, "this sample no longer exercises a mid-word cut"
    clips = align.cut_scenes(pcm, texts)
    edges, position = [], 0
    for clip in clips[:-1]:
        position += len(clip)
        edges.append(position // align.FRAME)
    assert align.cuts_in_speech(edges, levels) == 0, f"a cut still lands inside speech: {edges}"


def test_a_clean_cut_is_preferred_over_a_slightly_better_pace():
    """The real regression: the evenest split cut through five words out of seven boundaries."""
    texts = ["một hai ba bốn năm.", "sáu bảy tám chín mười.", "mười một mười hai mười ba."]
    pcm = quiet(.2) + speech(5)[0] + quiet(.7) + speech(5)[0] + quiet(.7) + speech(6)[0] + quiet(.2)
    levels = align.envelope(pcm)
    clean = align._snap_quiet(align._weight_bounds(texts, [], *align.speech_span(levels)), levels)
    assert align.cuts_in_speech(clean, levels) == 0
    clips = align.cut_scenes(pcm, texts)
    position, edges = 0, []
    for clip in clips[:-1]:
        position += len(clip)
        edges.append(position // align.FRAME)
    assert align.cuts_in_speech(edges, levels) == 0
    assert align.cut_error(clips, texts) <= align.MAX_CUT_ERROR
