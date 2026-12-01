"""Royalty-free background music and transition effects synthesized locally (no downloads, no licences)."""
import array
import math
import random
import wave
from pathlib import Path

SAMPLE_RATE = 24000
# Soft A-minor loop: Am - F - C - G, one chord per bar.
CHORDS = [(220.00, 261.63, 329.63), (174.61, 220.00, 261.63), (261.63, 329.63, 392.00), (196.00, 246.94, 293.66)]
BPM = 84
MUSIC_LEVEL = 0.055
SFX_LEVEL = 0.16
DUCK_GAIN = 0.45


def _pad(freq: float, length: int, offset: int, buffer: array.array, level: float):
    """Slow-attack sine pad with a slightly detuned partner and a quiet octave."""
    for index in range(length):
        position = offset + index
        if position >= len(buffer):
            break
        t = index / SAMPLE_RATE
        seconds = length / SAMPLE_RATE
        envelope = min(1.0, t / .35) * min(1.0, (seconds - t) / .5)
        wave_value = (math.sin(2 * math.pi * freq * t) + .6 * math.sin(2 * math.pi * freq * 1.004 * t)
                      + .25 * math.sin(2 * math.pi * freq * 2 * t))
        buffer[position] += level * envelope * wave_value


def _pluck(freq: float, offset: int, buffer: array.array, level: float):
    length = int(.5 * SAMPLE_RATE)
    for index in range(length):
        position = offset + index
        if position >= len(buffer):
            break
        t = index / SAMPLE_RATE
        buffer[position] += level * math.exp(-7 * t) * math.sin(2 * math.pi * freq * 2 * t) * min(1.0, t / .004)


def music(seconds: float) -> array.array:
    total = int(seconds * SAMPLE_RATE)
    buffer = array.array("d", bytes(8 * total))
    bar = int(4 * 60 / BPM * SAMPLE_RATE)
    beat = bar // 4
    for index in range(math.ceil(total / bar)):
        chord = CHORDS[index % len(CHORDS)]
        for note in chord:
            _pad(note, bar + int(.3 * SAMPLE_RATE), index * bar, buffer, MUSIC_LEVEL * .5)
        for step in range(8):
            _pluck(chord[step % 3] * (2 if step % 2 else 1), index * bar + step * beat // 2, buffer, MUSIC_LEVEL * .7)
    fade = int(min(1.5, seconds / 4) * SAMPLE_RATE)
    for index in range(min(fade, total)):
        gain = index / fade
        buffer[index] *= gain
        buffer[total - 1 - index] *= gain
    return buffer


def _whoosh(offset: int, buffer: array.array, level: float, seed: int):
    """Short filtered-noise swoosh centred on a slide change."""
    rng = random.Random(seed)
    length = int(.42 * SAMPLE_RATE)
    smoothed = 0.0
    for index in range(length):
        position = offset + index
        if position < 0 or position >= len(buffer):
            continue
        t = index / length
        smoothing = .04 + .5 * t  # low-pass opens as the swoosh rises
        smoothed += smoothing * (rng.uniform(-1, 1) - smoothed)
        buffer[position] += level * math.sin(math.pi * t) ** 2 * smoothed * 2.2


def _chime(offset: int, buffer: array.array, level: float):
    for frequency, delay in ((880.0, 0.0), (1318.5, .09)):
        start = offset + int(delay * SAMPLE_RATE)
        for index in range(int(.7 * SAMPLE_RATE)):
            position = start + index
            if position >= len(buffer):
                break
            t = index / SAMPLE_RATE
            buffer[position] += level * .5 * math.exp(-5 * t) * math.sin(2 * math.pi * frequency * t)


def _voice_envelope(voice: array.array, block: int) -> list[float]:
    envelope = []
    for start in range(0, len(voice), block):
        chunk = voice[start:start + block]
        envelope.append(math.sqrt(sum(x * x for x in chunk) / max(1, len(chunk))))
    return envelope


def mix_soundtrack(narration: Path, transitions: list[float], destination: Path) -> Path:
    """Mix narration with ducked music and a whoosh at each slide change; write a mono 16-bit WAV."""
    with wave.open(str(narration), "rb") as source:
        if source.getframerate() != SAMPLE_RATE or source.getnchannels() != 1 or source.getsampwidth() != 2:
            raise ValueError("narration_format")
        voice = array.array("d", (x / 32768 for x in array.array("h", source.readframes(source.getnframes()))))
    bed = music(len(voice) / SAMPLE_RATE)
    block = SAMPLE_RATE // 50
    envelope = _voice_envelope(voice, block)
    gain, ducked = 1.0, array.array("d", bytes(8 * len(voice)))
    for index, level in enumerate(envelope):
        target = DUCK_GAIN if level > .015 else 1.0
        for position in range(index * block, min(len(voice), (index + 1) * block)):
            gain += (target - gain) * (.0015 if target < gain else .0004)
            ducked[position] = bed[position] * gain
    for number, moment in enumerate(transitions):
        _whoosh(int(moment * SAMPLE_RATE) - int(.2 * SAMPLE_RATE), ducked, SFX_LEVEL, number)
    if transitions:
        _chime(int(transitions[0] * SAMPLE_RATE) - int(.05 * SAMPLE_RATE), ducked, SFX_LEVEL * .6)
    pcm = array.array("h", (max(-32767, min(32767, int((v + d) * 32767))) for v, d in zip(voice, ducked)))
    with wave.open(str(destination), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(SAMPLE_RATE)
        output.writeframes(pcm.tobytes())
    return destination
