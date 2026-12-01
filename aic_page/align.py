"""Lightweight alignment of known text to speech audio, from pauses only (no ML, no network).

Used for voices that return audio without word timestamps: one continuous recording is cut into scenes at the
pauses nearest to where each scene should end, and words inside a scene are placed by syllable weight and then
snapped to the tiny gaps between words.
"""
import array
import math
import re

SAMPLE_RATE = 24000
FRAME = SAMPLE_RATE // 100  # 10 ms
SILENCE_FLOOR = 120.0  # RMS below this is silence however quiet the rest of the recording is
PUNCTUATION_PAUSE = {",": .6, ";": .9, ":": .8, ".": 1.4, "!": 1.4, "?": 1.4, "…": 1.2}


def word_weight(word: str) -> float:
    """Vietnamese words are single syllables, so speaking time is close to one unit per word, plus the pause a
    closing punctuation mark causes."""
    tail = word[-1:] if word else ""
    return 1.0 + PUNCTUATION_PAUSE.get(tail, 0.0) + .06 * max(0, len(re.sub(r"\W", "", word)) - 5)


def envelope(pcm: array.array) -> list[float]:
    values = []
    for start in range(0, len(pcm), FRAME):
        block = pcm[start:start + FRAME]
        values.append(math.sqrt(sum(x * x for x in block) / max(1, len(block))))
    return values


def silences(levels: list[float], minimum_frames: int) -> list[tuple[int, int]]:
    """(start, end) frame runs that are quiet relative to the speech, at least `minimum_frames` long."""
    ordered = sorted(levels)
    loud = ordered[int(len(ordered) * .9)] if ordered else 0
    threshold = max(SILENCE_FLOOR, loud * .07)
    runs, start = [], None
    for index, level in enumerate(levels + [threshold * 10]):
        if level < threshold:
            start = index if start is None else start
        elif start is not None:
            if index - start >= minimum_frames:
                runs.append((start, index))
            start = None
    return runs


def speech_span(levels: list[float]) -> tuple[int, int]:
    """First and last frame that carry speech."""
    ordered = sorted(levels)
    loud = ordered[int(len(ordered) * .9)] if ordered else 0
    threshold = max(SILENCE_FLOOR, loud * .07)
    active = [i for i, v in enumerate(levels) if v >= threshold]
    return (active[0], active[-1] + 1) if active else (0, len(levels))


SENTENCE_END = (".", "!", "?", "…")
LONG_PAUSE = 55  # frames (550 ms): the pause a voice leaves after a sentence, longer than any comma pause


def sentence_count(text: str) -> int:
    words = text.split()
    return sum(w.endswith(SENTENCE_END) for w in words) + (0 if words and words[-1].endswith(SENTENCE_END) else 1)


MAX_CUT_ERROR = 1.9  # above this the split is not trustworthy and the caller should use a timestamped voice
SNAP_WINDOW = 25     # frames (250 ms): wide enough to reach the gap around a boundary, too narrow to reach another


def _snap_quiet(bounds: list[int], levels: list[float]) -> list[int]:
    """Nudge each boundary to the quietest frame beside it.

    Where a boundary lands matters as much as which scene gets the time: a cut inside a word truncates it and
    leaves its tail at the head of the next scene, which is heard as a stutter across the change of scene.
    """
    snapped = []
    for bound in bounds:
        if 0 <= bound < len(levels) and levels[bound] < SILENCE_FLOOR:
            snapped.append(bound)      # already in a gap; moving it would only shift the scene for nothing
            continue
        low, high = max(0, bound - SNAP_WINDOW), min(len(levels), bound + SNAP_WINDOW + 1)
        # quietest first, nearest to break a tie: flat silence should keep the boundary where it was
        snapped.append(min(range(low, high), key=lambda i: (levels[i], abs(i - bound))) if low < high else bound)
    return snapped


def cuts_in_speech(bounds: list[int], levels: list[float]) -> int:
    """How many boundaries still fall inside speech instead of in a gap between words."""
    return sum(1 for b in bounds if 0 <= b < len(levels) and levels[b] >= SILENCE_FLOOR)


def cut_error(clips: list[array.array], texts: list[str]) -> float:
    """How unevenly a recording was divided, as the worst scene's pace against the median pace.

    One voice at one speed takes about the same time per syllable all the way through a recording, so a scene
    far off the median has been handed the wrong slice of audio. That is what makes captions race ahead of the
    voice in the middle of a video while every other scene looks fine, and it is invisible to any check on the
    total length, because a bad boundary only moves time from one scene to its neighbour.
    """
    rates = []
    for clip, text in zip(clips, texts):
        weight = sum(word_weight(w) for w in text.split())
        levels = envelope(clip)
        # speech_span returns the whole clip when it finds nothing, so silence has to be ruled out first:
        # a scene with no speech in it is not a pacing problem, it is captions with nothing underneath.
        if weight <= 0 or not levels or max(levels) < SILENCE_FLOOR:
            return math.inf
        spoken = len(trim(clip)) / SAMPLE_RATE
        if spoken <= 0:
            return math.inf
        rates.append(spoken / weight)
    middle = sorted(rates)[len(rates) // 2]
    return max(max(rate / middle, middle / rate) for rate in rates)


def _sentence_bounds(long_pauses: list[float], sentences: list[int]) -> list[int]:
    """One pause closes each scene, assuming every long pause really is a sentence end."""
    bounds, seen = [], 0
    for count in sentences[:-1]:
        seen += count
        bounds.append(int(long_pauses[seen - 1]))
    return bounds


def _weight_bounds(texts: list[str], long_pauses: list[float], first: int, last: int) -> list[int]:
    """The long pause nearest to where each scene should end by speaking time."""
    weights = [sum(word_weight(w) for w in text.split()) for text in texts]
    total, cumulative, previous, bounds = sum(weights), 0.0, first, []
    for weight in weights[:-1]:
        cumulative += weight
        expected = first + (last - first) * cumulative / total
        near = [g for g in long_pauses if g > previous + 30 and abs(g - expected) < 150]
        pick = min(near, key=lambda g: abs(g - expected)) if near else expected
        bounds.append(int(pick))
        previous = pick
    return bounds


def _proportional_bounds(texts: list[str], first: int, last: int) -> list[int]:
    """Share the speech out by text weight alone, ignoring where the pauses are.

    The last resort, and the only reading that cannot be led astray: when a comma is read like a full stop,
    both snapped readings move the boundary to it, because it is a real pause near a plausible place. The
    text itself still says roughly how the time should be divided.
    """
    weights = [sum(word_weight(w) for w in text.split()) for text in texts]
    total, cumulative, bounds = sum(weights), 0.0, []
    for weight in weights[:-1]:
        cumulative += weight
        bounds.append(int(first + (last - first) * cumulative / total))
    return bounds


def cut_scenes(pcm: array.array, texts: list[str]) -> list[array.array]:
    """Split one recording into len(texts) clips, by whichever reading of the pauses holds together.

    Counting sentence ends looks exact - one long pause per sentence - but it is not: a comma read with a
    long breath registers as a sentence end, and if a real one is missed elsewhere the totals still match
    while every boundary after it is wrong. So both readings are scored by how evenly they pace the scenes
    and the better one wins.
    """
    if len(texts) == 1:
        return [pcm]
    levels = envelope(pcm)
    first, last = speech_span(levels)
    long_pauses = [(a + b) / 2 for a, b in silences(levels, LONG_PAUSE) if a > first and b <= last + 1]
    sentences = [sentence_count(t) for t in texts]
    candidates = [_weight_bounds(texts, long_pauses, first, last),
                  _proportional_bounds(texts, first, last)]
    if len(long_pauses) == sum(sentences) - 1:
        candidates.append(_sentence_bounds(long_pauses, sentences))

    def sliced(bounds):
        edges = [0] + [b * FRAME for b in bounds] + [len(pcm)]
        return [pcm[edges[i]:edges[i + 1]] for i in range(len(texts))]

    # A clean cut first, then an even pace: a scene given slightly the wrong length is a caption a little out
    # of step, while a cut through a word is audible as a chopped or doubled word at every scene change.
    candidates = [_snap_quiet(b, levels) for b in candidates]
    best = min(candidates, key=lambda b: (cuts_in_speech(b, levels), cut_error(sliced(b), texts)))
    return sliced(best)


def trim(clip: array.array, keep_seconds: float = .06) -> array.array:
    """Drop leading and trailing silence, keeping a small margin."""
    levels = envelope(clip)
    first, last = speech_span(levels)
    margin = int(keep_seconds * 100)
    return clip[max(0, first - margin) * FRAME:min(len(levels), last + margin) * FRAME]


def word_windows(clip: array.array, text: str) -> list[tuple[float, float]]:
    """(start, end) seconds for each word of `text` inside `clip` (already trimmed)."""
    words = text.split()
    if not words:
        return []
    levels = envelope(clip)
    first, last = speech_span(levels)
    weights = [word_weight(w) for w in words]
    weights[-1] -= PUNCTUATION_PAUSE.get(words[-1][-1:], 0.0)  # that pause lies after the trimmed clip
    total = sum(weights)
    dips = [(a + b) / 2 for a, b in silences(levels, 3)]  # gaps of 30 ms or more
    starts, cumulative = [float(first)], 0.0
    for weight in weights[:-1]:
        cumulative += weight
        expected = first + (last - first) * cumulative / total
        near = [d for d in dips if abs(d - expected) <= 8 and d > starts[-1] + 6]
        starts.append(min(near, key=lambda d: abs(d - expected)) if near else expected)
    starts.append(float(last))
    windows = []
    for i in range(len(words)):
        begin, end = starts[i] / 100, max(starts[i] / 100 + .08, starts[i + 1] / 100)
        windows.append((begin, end))
    return windows
