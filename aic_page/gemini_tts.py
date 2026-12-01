"""Gemini text-to-speech for the whole script in ONE request (the free tier allows only a few requests a minute)."""
import array
import base64
import hashlib
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from .credentials import get_secret
from .generation import WorkflowError

MODEL = "gemini-2.5-flash-preview-tts"
STYLE = ("Say in clear, articulate, confident Vietnamese, like a friendly expert explaining AI to everyday people. "
         "Steady medium pace, natural stress, a short pause between sentences. Read the following exactly, "
         "without adding or skipping words: ")
COOLDOWN_FILE = "gemini-tts-cooldown.txt"
# Only the few spellings a Vietnamese reading gets wrong; brand names stay as written so the model can say them.
PRONUNCIATION = {"AI": "ây ai", "CLAUDE.md": "Claude em đi", "MCP": "em xi pi", "API": "ây pi ai"}


def spoken(text: str) -> str:
    import re
    for word, replacement in PRONUNCIATION.items():
        text = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)", replacement, text)
    return text


def _cooldown(cache: Path) -> datetime | None:
    try:
        until = datetime.fromisoformat((cache / COOLDOWN_FILE).read_text().strip())
        return until if until > datetime.now(timezone.utc) else None
    except (OSError, ValueError):
        return None


def _request(secret: str, voice: str, prompt: str) -> requests.Response:
    return requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        headers={"x-goog-api-key": secret}, timeout=(10, 180),
        json={"contents": [{"parts": [{"text": prompt}]}],
              "generationConfig": {"responseModalities": ["AUDIO"],
                                   "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}})


def synthesize_script(texts: list[str], voice: str, cache: Path, on_usage=None) -> array.array:
    """One mono 24 kHz int16 recording of all scenes, cached by content. Raises WorkflowError on any failure.

    `on_usage(model, prompt_tokens, output_tokens)` is called once for a request that really happened, so the
    audio - by far the costliest call the tool makes - is counted against the month's budget. A cache hit
    costs nothing and reports nothing.
    """
    cache.mkdir(parents=True, exist_ok=True)
    body = "\n\n".join(spoken(t).strip() if spoken(t).strip()[-1:] in ".!?…" else spoken(t).strip() + "." for t in texts)
    key = hashlib.sha256(f"{MODEL}|{voice}|{STYLE}|{body}".encode()).hexdigest()
    stored = cache / f"gemini-{key}.pcm"
    if stored.is_file() and stored.stat().st_size > 0:
        pcm = array.array("h")
        pcm.frombytes(stored.read_bytes())
        return pcm
    if _cooldown(cache):
        raise WorkflowError("tts_quota")
    secret = get_secret("gemini")
    if not secret:
        raise WorkflowError("gemini_missing")
    waited = False
    for attempt in range(4):
        try:
            response = _request(secret, voice, STYLE + body)
        except requests.RequestException:
            raise WorkflowError("tts_failed") from None
        if response.status_code == 429:
            if waited:  # still limited after a minute: stop asking for an hour and let the caller fall back
                (cache / COOLDOWN_FILE).write_text((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
                raise WorkflowError("tts_quota")
            waited = True
            time.sleep(65)
            continue
        if response.status_code >= 500:
            time.sleep(3)
            continue
        if response.status_code != 200:
            raise WorkflowError("tts_failed")
        try:
            answer = response.json()
            part = answer["candidates"][0]["content"]["parts"][0]["inlineData"]
            raw = base64.b64decode(part["data"])
        except (KeyError, IndexError, ValueError, TypeError):
            time.sleep(2)  # the model occasionally answers with no audio; asking again usually works
            continue
        if len(raw) < 2 * 24000:
            continue
        if on_usage:
            from .billing import usage_of
            on_usage(MODEL, *usage_of(answer))
        stored.write_bytes(raw)
        pcm = array.array("h")
        pcm.frombytes(raw[:len(raw) // 2 * 2])
        return pcm
    raise WorkflowError("tts_failed")
