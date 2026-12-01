"""Vietnamese narration and frame-aligned slide timing."""
import array
import asyncio
import hashlib
import json
import math
import re
import subprocess
import uuid
import wave
from pathlib import Path

import imageio_ffmpeg
from . import align, gemini_tts
from .generation import WorkflowError
from .soundtrack import mix_soundtrack

EDGE_VOICES = {"vi-VN-HoaiMyNeural": "voice_female", "vi-VN-NamMinhNeural": "voice_male"}
# Gemini voices (one request per video, free-tier limited); descriptors come from Google's voice catalogue.
GEMINI_VOICES = {"gemini:Charon": "voice_gemini_charon", "gemini:Iapetus": "voice_gemini_iapetus",
                 "gemini:Erinome": "voice_gemini_erinome", "gemini:Sadaltager": "voice_gemini_sadaltager",
                 "gemini:Achird": "voice_gemini_achird"}
VOICES = {**GEMINI_VOICES, **EDGE_VOICES}
DEFAULT_VOICE = "vi-VN-HoaiMyNeural"  # always-available fallback
RECOMMENDED_VOICE = "gemini:Charon"
GEMINI_SPEED = 1.25  # Gemini reads a little slowly for captions; default playback tempo
SAMPLE_RATE = 24000
FPS = 24
PAUSE_SECONDS = 0.35
RATE = "+8%"
PRONUNCIATION = json.loads((Path(__file__).resolve().parents[1] / "config/pronunciation.json").read_text(encoding="utf-8"))


def pronounce(text: str) -> str:
    """Spell out product names the Vietnamese voice would otherwise mangle (e.g. 'AI' read as the word 'ai')."""
    for word in sorted(PRONUNCIATION, key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)", PRONUNCIATION[word], text)
    return text


def ffmpeg(arguments: list[str], cwd: Path | None = None):
    try:
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", *arguments],
                       cwd=cwd, check=True, timeout=300, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (subprocess.SubprocessError, OSError):
        raise WorkflowError("render_failed") from None


def synthesize(text: str, voice: str, cache: Path) -> Path:
    """Microsoft voice for one text; also stores per-word timestamps next to the audio (see word_events)."""
    if voice not in EDGE_VOICES:
        raise WorkflowError("voice_invalid")
    cache.mkdir(parents=True, exist_ok=True)
    text = pronounce(text)
    digest = hashlib.sha256(json.dumps(["edge-tts-v3", text, voice, RATE], ensure_ascii=False).encode()).hexdigest()
    destination = cache / f"{digest}.mp3"
    if destination.is_file() and destination.stat().st_size > 0:
        return destination
    try:
        import edge_tts
    except ImportError:
        raise WorkflowError("tts_missing") from None
    temporary = cache / f"{digest}-{uuid.uuid4().hex}.part"

    async def save():
        events = []
        with temporary.open("wb") as audio:
            async for chunk in edge_tts.Communicate(text, voice, rate=RATE, boundary="WordBoundary").stream():
                if chunk["type"] == "audio":
                    audio.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    events.append({"start": chunk["offset"] / 1e7, "end": (chunk["offset"] + chunk["duration"]) / 1e7,
                                   "text": chunk["text"]})
        return events

    try:
        events = asyncio.run(asyncio.wait_for(save(), timeout=75))
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise ValueError()
        destination.with_suffix(".json").write_text(json.dumps(events, ensure_ascii=False), encoding="utf-8")
        temporary.replace(destination)
    except Exception:
        # Service exceptions may contain URLs or source text; do not expose them.
        temporary.unlink(missing_ok=True)
        raise WorkflowError("tts_failed") from None
    return destination


def word_events(speech: Path, text: str) -> list[tuple[float, float]] | None:
    """Real (start, end) seconds for each displayed word, from the service's timestamps; None when unavailable."""
    try:
        events = json.loads(speech.with_suffix(".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    counts = [len(pronounce(word).split()) for word in text.split()]
    if not events or sum(counts) != len(events):
        return None  # a token was merged or dropped: better to estimate than to misplace words
    windows, cursor = [], 0
    for count in counts:
        windows.append((events[cursor]["start"], events[cursor + count - 1]["end"]))
        cursor += count
    # Let each word stay highlighted until the next one begins, so the highlight never flickers off in a gap.
    return [(start, windows[i + 1][0] if i + 1 < len(windows) else end) for i, (start, end) in enumerate(windows)]


def edge_clips(slides: list[str], voice: str, directory: Path, cache: Path) -> list[tuple[bytes, list | None]]:
    clips = []
    for index, text in enumerate(slides):
        speech = synthesize(text, voice, cache)
        decoded = directory / f"voice-{index:02d}.wav"
        ffmpeg(["-i", str(speech.resolve()), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
                "-c:a", "pcm_s16le", str(decoded.resolve())])
        with wave.open(str(decoded), "rb") as audio:
            if audio.getnframes() == 0:
                raise WorkflowError("tts_failed")
            clips.append((audio.readframes(audio.getnframes()), word_events(speech, text)))
    return clips


def stretch(clip, speed: float, directory: Path):
    """Change tempo without changing pitch (ffmpeg atempo); returns int16 samples."""
    if abs(speed - 1) < .01:
        return clip
    source, target = directory / "tempo-in.wav", directory / "tempo-out.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(SAMPLE_RATE)
        audio.writeframes(clip.tobytes())
    ffmpeg(["-i", str(source), "-filter:a", f"atempo={speed:.4f}", "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-c:a", "pcm_s16le", str(target)])
    with wave.open(str(target), "rb") as audio:
        faster = array.array("h")
        faster.frombytes(audio.readframes(audio.getnframes()))
    return faster


def gemini_clips(slides: list[str], voice: str, cache: Path, directory: Path,
                 speed: float = GEMINI_SPEED, store=None) -> list[tuple[bytes, list | None]]:
    """One Gemini request for the whole script, cut into scenes at the pauses, words placed inside each scene,
    then sped up per scene (alignment is done on the untouched recording, where pauses are still long)."""
    speed = min(1.6, max(.8, speed))
    def counted(model, prompt_tokens, output_tokens):
        from .billing import record
        record(store, None, model, "tts", prompt_tokens, output_tokens)

    recording = gemini_tts.synthesize_script(slides, voice.split(":", 1)[1], cache,
                                             counted if store is not None else None)
    cut = align.cut_scenes(recording, slides)
    # A whole-recording length check cannot see a misplaced boundary, because it only moves time between two
    # scenes. When no reading of the pauses paces the scenes evenly, the captions cannot be trusted against
    # this audio at all, so hand over to the Microsoft voice, which returns real per-word timestamps.
    if align.cut_error(cut, slides) > align.MAX_CUT_ERROR:
        raise WorkflowError("tts_failed")
    clips = []
    for text, clip in zip(slides, cut):
        clip = align.trim(clip)
        if len(clip) < SAMPLE_RATE * .4:
            raise WorkflowError("tts_failed")
        windows = [(start / speed, end / speed) for start, end in align.word_windows(clip, text)]
        clips.append((stretch(clip, speed, directory).tobytes(), windows))
    spoken = sum(len(c) for c, _ in clips) / 2 / SAMPLE_RATE
    expected = sum(align.word_weight(w) for text in slides for w in text.split()) * .3 / speed
    if not .4 < spoken / expected < 3:  # far too short or long: the model skipped or added speech
        raise WorkflowError("tts_failed")
    return clips


def prepare_narration(slides: list[str], voice: str, directory: Path, cache: Path,
                      speed: float = GEMINI_SPEED, store=None) -> dict:
    """Pad each voice clip to a whole video frame, preventing cumulative drift. A Gemini voice that is
    unavailable (quota, network, odd output) falls back to the Microsoft voice; the timeline says which one."""
    used, clips = voice, None
    if voice not in VOICES:
        raise WorkflowError("voice_invalid")
    if voice.startswith("gemini:"):
        try:
            clips = gemini_clips(slides, voice, cache, directory, speed, store)
        except WorkflowError:
            used = DEFAULT_VOICE
    if clips is None:
        clips = edge_clips(slides, used, directory, cache)
    timeline = []
    sample_cursor = 0
    with wave.open(str(directory / "narration.wav"), "wb") as combined:
        combined.setnchannels(1)
        combined.setsampwidth(2)
        combined.setframerate(SAMPLE_RATE)
        for index, (text, (pcm, words)) in enumerate(zip(slides, clips)):
            speech_samples = len(pcm) // 2
            speech_duration = speech_samples / SAMPLE_RATE
            frame_count = math.ceil(max(2.0, speech_duration + PAUSE_SECONDS) * FPS - 1e-9)
            slide_samples = frame_count * (SAMPLE_RATE // FPS)
            combined.writeframes(pcm)
            combined.writeframes(bytes(2 * (slide_samples - speech_samples)))
            timeline.append({"slide": index + 1, "text": text, "start": sample_cursor / SAMPLE_RATE,
                             "speech_duration": speech_duration, "duration": slide_samples / SAMPLE_RATE,
                             "words": words})
            sample_cursor += slide_samples
    result = {"voice": used, "requested_voice": voice, "speed": speed if used.startswith("gemini:") else 1.0, "fps": FPS, "duration": sample_cursor / SAMPLE_RATE,
              "slides": timeline}
    (directory / "timeline.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
