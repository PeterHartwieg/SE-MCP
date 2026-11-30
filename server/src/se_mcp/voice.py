"""Voice calls for se-mcp-runner (`--voice`): push-to-talk into the same Claude conversation as `/ai` chat.

Hold the PTT key -> the mic is captured -> OpenAI transcribes it -> the transcript is one more turn in the runner's
persistent session (all the game tools) -> the reply is spoken with OpenAI (or ElevenLabs) TTS through a radio
band-pass and squelch click, on the output device of your choice. A HUD line says what's happening. OpenAI speech
is streamed: playback starts on its first chunk, through a radio effect that works chunk by chunk.

Audio devices (sounddevice), the key hook (pynput) and the API clients are imported when a call is built, so the
pure parts here (effects, HUD, routing) need none of them.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import math
import os
import threading
import time
import wave
from collections import deque
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol

import numpy as np

from . import ai_core
from .bridge import BridgeError
from .runner import SILENT, CommsBanner, Runner, context_line, spoken_text

TTS_RATE = 24000  # both providers' raw PCM output: 16-bit mono at 24 kHz
DEFAULT_STT_MODEL = "gpt-4o-mini-transcribe"
TTS_DEFAULTS = {
    # provider: (model, voice)
    "openai": ("gpt-4o-mini-tts", "onyx"),
    "elevenlabs": ("eleven_multilingual_v2", "JBFqnCBsd6RMkjVDRZzb"),  # "George", a premade British voice
}
# --tts-speed: the speaking rates each provider accepts (1.0 is normal pace).
TTS_SPEED_RANGES = {"openai": (0.25, 4.0), "elevenlabs": (0.7, 1.2)}
ELEVENLABS_URL = "https://api.elevenlabs.io"

# How the reply is acted (gpt-4o-mini-tts `instructions`; --tts-instructions replaces it).
VOICE_INSTRUCTIONS = (
    "Voice: the ship's onboard AI, speaking to its engineer through the suit comms: a poised, articulate synthetic "
    "intelligence, calm and precise, with a dry wit kept just under the surface. "
    "Delivery: clean, crisp diction, every consonant placed; poised and exact, with controlled pitch movement "
    "that lifts on questions and leans slightly on the key figure or word. Composed and quietly confident, never casual, "
    "never chatty or animated, but never flat or a cartoon robot either. "
    "Tone: dry, understated, faintly amused; humour delivered deadpan, with a beat of timing before it. "
    "Pacing: steady and deliberate, short clean pauses between ideas; clipped and urgent only when something "
    "is actually wrong."
)
# Helps transcription with the game's vocabulary.
STT_PROMPT = ("A Space Engineers player talking to their habitat AI over radio: grids, thrusters, hydrogen, oxygen, "
              "refinery, assembler, antenna, connector, rover, drill, ice, uranium, [AI-CORE].")
# Clips shorter than this are a stray tap of the key, not speech.
MIN_CLIP_SECONDS = 0.35
# Push-to-talk stuck-key guard: the longest one hold may last, how often the key's real state is checked while
# it's held, and how close key-downs must follow each other to count as the key's own auto-repeat.
MAX_HOLD_SECONDS = 60.0
KEY_POLL_SECONDS = 0.25
REPEAT_GAP_SECONDS = 1.0
# Silence trimming before transcription: 10 ms frames quieter than this (RMS, and 8% of the loudest frame) are
# silence; the speech keeps this much padding on each side so the first and last syllable aren't clipped.
SILENCE_FLOOR = 0.008
SILENCE_RELATIVE = 0.08
SILENCE_PAD_SECONDS = 0.2
# Streamed TTS is read in pieces this big (50 ms of 24 kHz 16-bit PCM).
STREAM_CHUNK_BYTES = 2400
# How far back the mic's frame clock looks for a promptly delivered block (inputs without timestamps).
FRAME_CLOCK_WINDOW = 5.0


# A last check before proactive audio (workers.py): True to go ahead.
Ready = Callable[[], Awaitable[bool]]


class VoiceSetupError(Exception):
    """Something the player has to fix before voice works (API key, device, PTT key)."""


# ---------------------------------------------------------------------------------------------------- audio maths

def pcm16_to_float(data: bytes) -> np.ndarray:
    return np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0


def float_to_pcm16(samples: np.ndarray) -> bytes:
    return (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()


def wav_bytes(samples: np.ndarray, rate: int) -> bytes:
    """A mono 16-bit WAV file, for the transcription upload."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(rate))
        w.writeframes(float_to_pcm16(samples))
    return buffer.getvalue()


def resample(samples: np.ndarray, source: int, target: int) -> np.ndarray:
    if source == target or len(samples) == 0:
        return samples.astype(np.float32)
    count = max(1, int(round(len(samples) * target / source)))
    positions = np.linspace(0, len(samples) - 1, count)
    return np.interp(positions, np.arange(len(samples)), samples).astype(np.float32)


# The AI voice's band: full-bodied speech up to ~6 kHz for crisp consonants, without the 3.4 kHz radio squash.
VOICE_LOW = 150.0
VOICE_HIGH = 6000.0


def band_pass(samples: np.ndarray, rate: int, low: float = VOICE_LOW, high: float = VOICE_HIGH,
              edge: float = 120.0) -> np.ndarray:
    """Keeps `low`..`high` Hz with soft (raised-cosine) edges `edge` Hz wide. FFT-based: cheap for a few seconds."""
    if len(samples) == 0:
        return samples.astype(np.float32)
    spectrum = np.fft.rfft(samples)
    freqs = np.fft.rfftfreq(len(samples), 1.0 / rate)
    gain = np.zeros_like(freqs)
    gain[(freqs >= low) & (freqs <= high)] = 1.0
    rise = (freqs > low - edge) & (freqs < low)
    gain[rise] = 0.5 - 0.5 * np.cos(np.pi * (freqs[rise] - (low - edge)) / edge)
    fall = (freqs > high) & (freqs < high + edge)
    gain[fall] = 0.5 + 0.5 * np.cos(np.pi * (freqs[fall] - high) / edge)
    return np.fft.irfft(spectrum * gain, n=len(samples)).astype(np.float32)


def squelch_click(rate: int, seconds: float = 0.012, level: float = 0.05, seed: int | None = None) -> np.ndarray:
    """A tiny, quiet, crisp tick of band-limited noise with a fast decay: a channel keying, under the chirp."""
    rng = np.random.default_rng(seed)
    n = max(1, int(rate * seconds))
    burst = rng.uniform(-1, 1, n).astype(np.float32) * np.exp(-np.linspace(0, 8, n)).astype(np.float32)
    burst = band_pass(burst, rate, 1500, min(VOICE_HIGH, rate / 2 - 200), 200)
    peak = float(np.max(np.abs(burst))) or 1.0
    return burst / peak * level


def comms_chirp(rate: int, rising: bool = True, seconds: float = 0.07, level: float = 0.14,
                seed: int | None = None) -> np.ndarray:
    """The sci-fi comms chirp at a transmission's open (rising) or close (falling): a short, clean sine glide
    with a soft upper harmonic and a smooth envelope, over a tiny keying tick."""
    n = max(2, int(rate * seconds))
    low, high = 1300.0, 2100.0
    freq = np.linspace(low, high, n) if rising else np.linspace(high, low, n)
    phase = 2 * np.pi * np.cumsum(freq) / rate
    tone = np.sin(phase) + 0.25 * np.sin(2 * phase)
    envelope = np.sin(np.pi * np.arange(n) / (n - 1)) ** 2  # raised cosine: no click at either end
    chirp = (tone * envelope / 1.25 * level).astype(np.float32)
    tick = squelch_click(rate, seed=seed)[:n // 2]
    lead = min(int(rate * 0.004), n // 4)  # inside the envelope, so the chirp itself starts and ends at zero
    at = lead if rising else max(0, n - lead - len(tick))
    chirp[at:at + len(tick)] += tick
    return np.clip(chirp, -level, level).astype(np.float32)


def band_pass_taps(rate: int, low: float = VOICE_LOW, high: float = VOICE_HIGH, count: int = 257) -> np.ndarray:
    """A linear-phase (Blackman-windowed sinc) FIR band-pass, for filtering a stream chunk by chunk."""
    n = np.arange(count) - (count - 1) / 2
    lowpass = lambda cut: 2 * cut / rate * np.sinc(2 * cut / rate * n)  # noqa: E731
    return ((lowpass(high) - lowpass(low)) * np.blackman(count)).astype(np.float32)


class StreamFilter:
    """An FIR filter that keeps its history between chunks: the output is the same however the input is cut."""

    def __init__(self, taps: np.ndarray):
        self.taps = taps
        self._history = np.zeros(len(taps) - 1, dtype=np.float32)

    def __call__(self, chunk: np.ndarray) -> np.ndarray:
        if len(chunk) == 0:
            return chunk.astype(np.float32)
        data = np.concatenate([self._history, chunk.astype(np.float32)])
        self._history = data[len(data) - len(self._history):]
        return np.convolve(data, self.taps, mode="valid").astype(np.float32)

    @property
    def tail(self) -> int:
        """Samples still inside the filter once the input ends."""
        return len(self._history)


class RadioFX:
    """The ship-AI voice, streamable: feed TTS chunks to process() as they arrive and play each result at once.
    A short resonant metallic comb blended under the dry voice and a faint ring-mod shimmer give it the synthetic
    sheen; a wide 150-6000 Hz band with a gentle presence lift (2-5 kHz) keeps it crisp, and light soft drive
    holds the level. start() and finish() are the clean comms chirps. All state (filter history, comb delay line,
    shimmer phase) carries across chunks, so however the stream is cut the output is the same, with no seams."""

    COMB_SECONDS = 0.0045  # metallic resonance (~220 Hz comb)
    COMB_FEEDBACK = 0.45
    COMB_WET = 0.35  # the comb blended under the dry voice: a sheen, not a tunnel
    SHIMMER_HZ = 110.0  # ring-mod carrier
    SHIMMER_WET = 0.09
    PRESENCE = 0.3  # extra gain on 2-5 kHz (about +2 dB): clarity, not harshness
    DRIVE = 1.3
    LEVEL = 0.8

    def __init__(self, rate: int, seed: int | None = None):
        self.rate, self.seed = rate, seed
        high = min(VOICE_HIGH, rate / 2 - 300)
        taps = band_pass_taps(rate, VOICE_LOW, high) + self.PRESENCE * band_pass_taps(rate, 2000, min(5000, high))
        self._voice = StreamFilter(taps.astype(np.float32))
        self._delay = max(1, int(round(rate * self.COMB_SECONDS)))
        self._comb = np.zeros(self._delay, dtype=np.float32)  # the comb's last `delay` outputs
        self._phase = 0  # samples since the start, for the shimmer carrier

    def start(self) -> np.ndarray:
        """The opening chirp and a breath of open channel."""
        chirp = comms_chirp(self.rate, rising=True, seed=self.seed)
        return np.concatenate([chirp, np.zeros(int(self.rate * 0.03), np.float32)])

    def _comb_filter(self, x: np.ndarray) -> np.ndarray:
        """y[n] = x[n] + g * y[n - delay], a segment of at most `delay` samples at a time (vectorised)."""
        out = np.empty_like(x)
        for i in range(0, len(x), self._delay):
            segment = x[i:i + self._delay]
            y = segment + self.COMB_FEEDBACK * self._comb[:len(segment)]
            self._comb = np.concatenate([self._comb[len(segment):], y])
            out[i:i + len(segment)] = y
        return out * (1 - self.COMB_FEEDBACK)  # unity gain at the resonant peaks

    def process(self, chunk: np.ndarray) -> np.ndarray:
        x = np.asarray(chunk, dtype=np.float32)
        if len(x) == 0:
            return x
        metallic = (1 - self.COMB_WET) * x + self.COMB_WET * self._comb_filter(x)
        t = (self._phase + np.arange(len(x))) / self.rate
        self._phase += len(x)
        carrier = np.sin(2 * np.pi * self.SHIMMER_HZ * t).astype(np.float32)
        shimmered = (1 - self.SHIMMER_WET) * metallic + self.SHIMMER_WET * metallic * carrier
        voice = self._voice(shimmered)
        voice = self.LEVEL * np.tanh(voice * self.DRIVE)
        voice = np.nan_to_num(voice, nan=0.0, posinf=self.LEVEL, neginf=-self.LEVEL)
        return np.clip(voice, -self.LEVEL, self.LEVEL).astype(np.float32)

    def finish(self) -> np.ndarray:
        """What's left in the filters, then the closing chirp."""
        tail = self.process(np.zeros(self._voice.tail, dtype=np.float32))
        chirp = comms_chirp(self.rate, rising=False, seed=None if self.seed is None else self.seed + 1)
        return np.concatenate([tail, np.zeros(int(self.rate * 0.03), np.float32), chirp])


def radio_fx(samples: np.ndarray, rate: int, seed: int | None = None) -> np.ndarray:
    """The whole RadioFX chain on a finished buffer (the non-streamed providers)."""
    fx = RadioFX(rate, seed)
    return np.concatenate([fx.start(), fx.process(samples), fx.finish()])


def trim_silence(samples: np.ndarray, rate: int, pad: float = SILENCE_PAD_SECONDS,
                 floor: float = SILENCE_FLOOR, relative: float = SILENCE_RELATIVE) -> np.ndarray:
    """The clip without its leading and trailing silence, keeping `pad` seconds around the speech. Empty when the
    whole clip is silence."""
    if len(samples) == 0:
        return samples
    frame = max(1, int(rate * 0.01))
    count = len(samples) // frame + (1 if len(samples) % frame else 0)
    padded = np.zeros(count * frame, dtype=np.float32)
    padded[:len(samples)] = samples
    levels = np.sqrt(np.mean(np.square(padded.reshape(count, frame)), axis=1))
    loud = np.flatnonzero(levels >= max(floor, relative * float(levels.max())))
    if len(loud) == 0:
        return np.zeros(0, dtype=np.float32)
    keep = int(rate * pad)
    start = max(0, int(loud[0]) * frame - keep)
    end = min(len(samples), (int(loud[-1]) + 1) * frame + keep)
    return samples[start:end]


class StreamResampler:
    """Linear-interpolation resampling that carries its position across chunks (no seams between them)."""

    def __init__(self, source: int, target: int):
        self.step = source / target
        self._pos = 0.0  # where the next output sample falls, in samples of the buffer below
        self._last: np.ndarray | None = None  # the previous chunk's last sample, index 0 of the next buffer

    def __call__(self, chunk: np.ndarray) -> np.ndarray:
        chunk = np.asarray(chunk, dtype=np.float32)
        if self.step == 1.0 or len(chunk) == 0:
            return chunk
        data = chunk if self._last is None else np.concatenate([self._last, chunk])
        end = len(data) - 1
        positions = np.arange(self._pos, end + 1e-9, self.step) if end >= self._pos else np.zeros(0)
        out = np.interp(positions, np.arange(len(data)), data).astype(np.float32)
        self._pos = (positions[-1] + self.step if len(positions) else self._pos) - end
        self._last = data[-1:]
        return out


def dead_channel_static(rate: int, seconds: float = 1.8, seed: int | None = None) -> np.ndarray:
    """An open channel with nobody on it: band-limited hiss with crackle, swelling in and dying out."""
    rng = np.random.default_rng(seed)
    n = int(rate * seconds)
    noise = band_pass(rng.normal(0, 1, n).astype(np.float32), rate, 300, 3400)
    noise /= float(np.max(np.abs(noise))) or 1.0
    # Slow flutter, plus sparse crackles.
    t = np.arange(n) / rate
    flutter = 0.55 + 0.25 * np.sin(2 * np.pi * 3.1 * t) + 0.2 * np.sin(2 * np.pi * 7.3 * t + 1.0)
    crackle = (rng.random(n) < 0.0015).astype(np.float32) * rng.uniform(0.5, 1.0, n).astype(np.float32)
    signal = noise * flutter * 0.3 + band_pass(crackle, rate, 500, 3400) * 0.6
    fade = min(n // 4, int(rate * 0.15))
    if fade:
        envelope = np.ones(n, dtype=np.float32)
        envelope[:fade] = np.linspace(0, 1, fade)
        envelope[-fade:] = np.linspace(1, 0, fade)
        signal *= envelope
    signal = np.clip(signal, -0.9, 0.9)
    return np.concatenate([squelch_click(rate, seed=seed), signal.astype(np.float32)])


# ---------------------------------------------------------------------------------------------------- devices

def _sounddevice() -> Any:
    try:
        import sounddevice
    except (ImportError, OSError) as e:  # OSError: PortAudio missing
        raise VoiceSetupError(f"Audio isn't available: {e}") from e
    return sounddevice


def list_audio_devices(sd: Any = None) -> str:
    """Input and output devices with the numbers --mic-device / --output-device accept."""
    sd = sd or _sounddevice()
    devices = list(sd.query_devices())
    apis = [api["name"] for api in sd.query_hostapis()]
    default_in, default_out = (list(sd.default.device) + [None, None])[:2]

    def rows(kind: str, default: Any) -> list[str]:
        lines = []
        for i, d in enumerate(devices):
            channels = d[f"max_{kind}_channels"]
            if channels <= 0:
                continue
            mark = "*" if i == default else " "
            api = apis[d["hostapi"]] if 0 <= d["hostapi"] < len(apis) else "?"
            lines.append(f" {mark}{i:>3}  {d['name']}  [{api}, {channels} ch, {d['default_samplerate']:g} Hz]")
        return lines or ["   (none)"]

    return "\n".join([
        "Input devices (--mic-device):", *rows("input", default_in), "",
        "Output devices (--output-device):", *rows("output", default_out), "",
        "* = system default. Pass the number, or part of the name (e.g. --output-device \"Sonar - Aux\").",
        "Shared-mode APIs (MME, DirectSound, WASAPI) resample for you; prefer them over WDM-KS.",
    ])


def resolve_device(spec: str | int | None, kind: str, sd: Any) -> int | None:
    """A device index from a number or a case-insensitive part of '<name>, <host API>'; None = system default."""
    if spec is None or spec == "":
        return None
    devices = list(sd.query_devices())
    if isinstance(spec, int) or str(spec).strip().isdigit():
        index = int(spec)
        if not 0 <= index < len(devices) or devices[index][f"max_{kind}_channels"] <= 0:
            raise VoiceSetupError(f"No {kind} device number {index}; see --list-audio-devices.")
        return index
    apis = [api["name"] for api in sd.query_hostapis()]
    wanted = str(spec).strip().lower()
    for i, d in enumerate(devices):
        label = f"{d['name']}, {apis[d['hostapi']] if 0 <= d['hostapi'] < len(apis) else ''}".lower()
        if d[f"max_{kind}_channels"] > 0 and wanted in label:
            return i
    raise VoiceSetupError(f"No {kind} device matching '{spec}'; see --list-audio-devices.")


class Recorder:
    """The microphone, kept open so the first syllable isn't lost; keeps audio only between start() and stop().
    Each block is stamped with when it was captured (time.monotonic, the PTT hook's clock), so the clip is cut to
    the physical press-to-release window: start(since=key-down) drops what a block straddling the press heard
    before it, and stop(until=key-up) what the mic heard after the key went up but before asyncio stopped it.
    Inputs without timestamps can't show how late a buffer arrives, so prepare() reopens their stream instead (as
    it does one that hasn't shown timestamps yet): a stream opened after the press holds nothing from before it."""

    def __init__(self, device: int | None = None, sd: Any = None, clock: Callable[[], float] = time.monotonic):
        self.device, self.sd, self.clock = device, sd, clock
        self.rate = 16000
        self.stream: Any = None
        self.recording = False
        self._lock = threading.Lock()
        self._chunks: list[tuple[float, np.ndarray]] = []  # (capture time of the first sample, samples)
        self._since: float | None = None
        self._frames = 0  # samples delivered since the stream opened, for inputs without timestamps
        self._anchors: deque[tuple[int, float]] = deque()  # (frames so far, latest possible stream start)
        self.untimed = False  # the input gave no capture timestamps
        self.timed = False  # the input gave capture timestamps
        self._generation = 0  # callbacks from a stream closed since are ignored
        self._reopen = False  # a key-down reopen hasn't got a fresh stream running yet: retry at the next press


    def open(self) -> None:
        sd = self.sd or _sounddevice()
        info = sd.query_devices(self.device, "input")
        self.rate = int(info["default_samplerate"])
        self._generation += 1
        generation = self._generation
        self._frames = 0
        self._anchors.clear()

        def callback(indata: np.ndarray, frames: int, stream_time: Any, status: Any) -> None:
            if generation == self._generation:
                self._callback(indata, frames, stream_time, status)

        try:
            self.stream = sd.InputStream(device=self.device, samplerate=self.rate, channels=1, dtype="float32",
                                         callback=callback)
        except Exception:  # some drivers want their own channel count; mix down instead
            self.stream = sd.InputStream(device=self.device, samplerate=self.rate,
                                         channels=int(info["max_input_channels"]), dtype="float32",
                                         callback=callback)
        self.stream.start()

    def _callback(self, indata: np.ndarray, frames: int, stream_time: Any, status: Any) -> None:
        # PortAudio says how long ago the block was captured (input latency); map that onto our clock. Some host
        # APIs (input-only MME) give zero for both times: then count frames instead (see _frame_clock).
        delivered = self.clock()
        try:
            now, adc = float(stream_time.currentTime), float(stream_time.inputBufferAdcTime)
            if adc > 0 and now >= adc:
                self.timed = True
                self.feed(indata, at=delivered - (now - adc))
                return
        except (AttributeError, TypeError, ValueError):
            pass
        self.untimed = True
        if getattr(status, "input_overflow", False):
            self._anchors.clear()  # frames were lost: the count no longer matches the clock
        self.feed(indata, at=self._frame_clock(len(indata), delivered))

    def _frame_clock(self, frames: int, delivered: float) -> float:
        """When a block without timestamps began, from the mic's own sample count: the n-th sample since the
        stream started was captured at start + n/rate. A block ends no later than its delivery, so each
        callback bounds `start` from above; the lowest bound of the last few seconds (the callbacks that came
        promptly) holds however late this one is, and the short window follows clock drift."""
        start = self._frames / self.rate
        self._frames += frames
        anchor = delivered - self._frames / self.rate
        anchors = self._anchors
        while anchors and anchors[-1][1] >= anchor:
            anchors.pop()
        anchors.append((self._frames, anchor))
        while anchors[0][0] < self._frames - FRAME_CLOCK_WINDOW * self.rate:
            anchors.popleft()
        return anchors[0][1] + start

    def feed(self, indata: np.ndarray, at: float | None = None) -> None:
        """A block from the mic; `at` is when its first sample was captured (default: the block just ended)."""
        mono = (indata.mean(axis=1) if indata.ndim > 1 else indata).astype(np.float32).copy()
        if at is None:
            at = self.clock() - len(mono) / self.rate
        with self._lock:
            if self.recording:
                self._chunks.append((at, mono))

    def prepare(self) -> None:
        """Run at key-down, before start(). The frame clock only bounds capture times from above: with every
        buffer delivered late, one that filled before the press would pass for one after it. So an untimed
        stream, or one that hasn't delivered a timestamped buffer yet, is reopened: a fresh stream can't hold
        pre-press audio. Blocks for the stream stop/start, so the call loop runs it in a worker thread. A reopen
        that fails stays pending, so the next press tries the device again."""
        if self._reopen or self.untimed or (self.stream is not None and not self.timed):
            self._reopen = True
            self.close()
            self.open()
            self._reopen = False

    def start(self, since: float | None = None, prepare: bool = True) -> None:
        """Starts keeping audio; `since` (the physical key-down) drops anything captured before it.
        `prepare=False` when prepare() has already run for this press."""
        if prepare:
            self.prepare()
        with self._lock:
            self._chunks = []
            self._since = since
            self.recording = True

    def stop(self, until: float | None = None) -> np.ndarray:
        """The recording, without anything captured at or after `until` (the physical key-up)."""
        with self._lock:
            self.recording = False
            chunks, self._chunks = self._chunks, []
            since = self._since
        kept = []
        for at, mono in chunks:
            if until is not None:
                mono = mono[:max(0, min(len(mono), int(round((until - at) * self.rate))))]
            if since is not None and at < since:
                mono = mono[min(len(mono), int(round((since - at) * self.rate))):]
            if len(mono):
                kept.append(mono)
        return np.concatenate(kept) if kept else np.zeros(0, dtype=np.float32)

    def close(self) -> None:
        self._generation += 1
        if self.stream is not None:
            self.stream.stop()
            self.stream.close()
            self.stream = None


class Player:
    """Plays audio on one output device, resampled and spread to the channels it wants."""

    def __init__(self, device: int | None = None, sd: Any = None):
        self.device, self.sd = device, sd

    def play_blocking(self, samples: np.ndarray, rate: int) -> None:
        sd = self.sd or _sounddevice()
        info = sd.query_devices(self.device, "output")
        out_rate = int(info["default_samplerate"])
        data = resample(samples, rate, out_rate)
        channels = max(1, min(2, int(info["max_output_channels"])))
        frames = np.repeat(data[:, None], channels, axis=1)
        sd.play(frames, out_rate, device=self.device, blocking=True)

    async def play(self, samples: np.ndarray, rate: int) -> None:
        await asyncio.to_thread(self.play_blocking, samples, rate)

    def open_stream(self, rate: int) -> PlaybackStream:
        """An output stream that plays chunks as they're written (streamed TTS). Blocks while the device opens."""
        sd = self.sd or _sounddevice()
        info = sd.query_devices(self.device, "output")
        out_rate = int(info["default_samplerate"])
        channels = max(1, min(2, int(info["max_output_channels"])))
        playback = PlaybackStream(StreamResampler(rate, out_rate), channels, out_rate)
        # Callback mode, like sounddevice.play(): WDM-KS and some other host APIs refuse blocking writes.
        playback.stream = sd.OutputStream(device=self.device, samplerate=out_rate, channels=channels,
                                          dtype="float32", callback=playback.callback)
        playback.stream.start()
        playback._last_pull = time.monotonic()  # a slow open isn't a stall: the clock starts once it's running
        return playback


class PlaybackError(Exception):
    """The output device stopped playing a streamed reply."""


class PlaybackStream:
    """One reply playing on an open callback-mode sounddevice.OutputStream. write() queues audio as it arrives
    (no native call, so nothing to race at shutdown); the device's callback plays it out; close() drains or aborts.
    Writers wait while more than MAX_QUEUED_SECONDS are queued. A device that stops asking for audio (inactive,
    or no callback for STALL_SECONDS) raises PlaybackError from write() or close() instead of hanging the call."""

    MAX_QUEUED_SECONDS = 5.0
    STALL_SECONDS = 2.0

    def __init__(self, resampler: StreamResampler, channels: int, rate: int):
        self.resampler, self.channels, self.rate = resampler, channels, rate
        self.stream: Any = None
        self._lock = threading.Lock()
        self._queue: deque[np.ndarray] = deque()
        self._queued = 0  # frames waiting in _queue
        self._ended = False
        self._played_out = threading.Event()  # set by the callback once the ended queue has run dry
        self._last_pull = time.monotonic()  # when the callback last ran (or the stream started)

    def callback(self, outdata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        """PortAudio's thread: the next `frames` of queued audio, silence where there's none (yet)."""
        filled = 0
        self._last_pull = time.monotonic()
        with self._lock:
            while filled < frames and self._queue:
                head = self._queue[0]
                take = min(len(head), frames - filled)
                outdata[filled:filled + take] = head[:take, None]
                if take == len(head):
                    self._queue.popleft()
                else:
                    self._queue[0] = head[take:]
                filled += take
                self._queued -= take
            if self._ended and not self._queue:
                self._played_out.set()
        outdata[filled:] = 0

    def write_now(self, samples: np.ndarray) -> None:
        data = self.resampler(samples)
        if len(data):
            with self._lock:
                self._queue.append(data)
                self._queued += len(data)

    def check(self) -> None:
        """Raises PlaybackError when the device has stopped playing what's queued."""
        if self.stream is not None and getattr(self.stream, "active", True) is False:
            raise PlaybackError("the output device stopped")
        if time.monotonic() - self._last_pull > self.STALL_SECONDS:
            raise PlaybackError(f"the output device stopped playing (no audio pulled for {self.STALL_SECONDS:g}s)")

    async def write(self, samples: np.ndarray) -> None:
        while self._queued > self.MAX_QUEUED_SECONDS * self.rate:
            self.check()
            await asyncio.sleep(0.02)
        self.write_now(samples)

    def close_blocking(self, drain: bool = True) -> None:
        try:
            if drain:
                self.stream.stop()  # lets the last callback buffer play out
            else:
                self.stream.abort()
        finally:
            self.stream.close()

    async def close(self, drain: bool = True) -> None:
        """drain=True: waits for the queued audio to play, then stops; False: cuts it off. Either way the stream is
        closed in a worker thread that's waited for even if this is cancelled, so it's never left half-closed.
        A device that stops playing while draining is aborted and raises PlaybackError (the audio didn't play)."""
        try:
            if drain:
                with self._lock:
                    self._ended = True
                    if not self._queue:
                        self._played_out.set()
                while not self._played_out.is_set():
                    self.check()
                    await asyncio.sleep(0.01)
        except BaseException:  # cancelled, or the device stalled: cut it off
            drain = False
            raise
        finally:
            await _finish_in_thread(lambda: self.close_blocking(drain))


def static_player(output_device: str | int | None = None, sd: Any = None) -> Callable[[], Awaitable[None]]:
    """Dead-channel static on the --output-device, for --require-ai-core without --voice (no mic, PTT or API)."""
    sd = sd or _sounddevice()
    player = Player(resolve_device(output_device, "output", sd), sd)

    async def play() -> None:
        await player.play(dead_channel_static(TTS_RATE), TTS_RATE)

    return play


# ---------------------------------------------------------------------------------------------------- push-to-talk

MOUSE_BUTTONS = {"mouse3": "middle", "middle": "middle", "mouse4": "x1", "x1": "x1", "mouse5": "x2", "x2": "x2"}


def parse_ptt(spec: str) -> tuple[str, str]:
    """('key', 'v' | 'f13' | 'ctrl_r') or ('mouse', 'x1')."""
    name = (spec or "").strip().lower()
    if not name:
        raise VoiceSetupError("--ptt needs a key")
    if name in MOUSE_BUTTONS:
        return "mouse", MOUSE_BUTTONS[name]
    return "key", name


def _windows_key_state(kind: str, target: str) -> Callable[[], bool] | None:
    """Whether the PTT key is physically down right now, from Windows (GetAsyncKeyState), or None where that
    can't be asked (other systems, a key without a known virtual-key code)."""
    import sys

    if sys.platform != "win32":
        return None
    vk: int | None = None
    if kind == "mouse":
        vk = {"middle": 0x04, "x1": 0x05, "x2": 0x06}.get(target)
    elif len(target) == 1 and target.isalnum():
        vk = ord(target.upper())
    else:
        try:
            from pynput import keyboard
            vk = getattr(getattr(getattr(keyboard.Key, target), "value", None), "vk", None)
        except Exception:
            vk = None
    if vk is None:
        return None
    try:
        import ctypes
        user32 = ctypes.WinDLL("user32")  # type: ignore[attr-defined]
    except (OSError, AttributeError):
        return None
    return lambda: bool(user32.GetAsyncKeyState(vk) & 0x8000)


class PushToTalk:
    """A global key (or mouse button) hook: works while the game has focus. Press and release reach asyncio as
    an ordered stream, each stamped (time.monotonic) when the hook saw it; the OS key repeat is ignored.

    A key-up the hook misses (focus changes, a UAC prompt, a dropped hook event) must not leave the mic open: that
    would record without end and keep the radio busy, so worker news (channel_idle) never goes out. So while the
    key counts as held, its real state is polled where the OS can say (Windows), and one hold is capped at
    `max_hold` seconds; either way the hold ends as a release, with a warning. After the cap, the key's own
    auto-repeat doesn't start a new hold: only a fresh press does."""

    def __init__(self, spec: str = "v", clock: Callable[[], float] = time.monotonic,
                 max_hold: float = MAX_HOLD_SECONDS, key_state: Callable[[], bool | None] | None = None,
                 log: Callable[[str], None] = print, poll: float = KEY_POLL_SECONDS):
        self.spec = spec
        self.kind, self.target = parse_ptt(spec)
        self.clock = clock
        self.max_hold = max_hold
        # None: ask the OS (Windows) once the hook starts; tests pass their own.
        self.key_state = key_state
        self.log = log
        self.poll = poll
        self._held = False
        self._pressed_at = 0.0
        # A hold ended by the cap: auto-repeat of the same key mustn't start another.
        self._latched = False
        self._last_down = -math.inf
        self._up_reads = 0
        # When the hook saw the key go up lately, kept on its thread: readable before asyncio gets the releases.
        self._releases: deque[float] = deque(maxlen=32)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[tuple[bool, float]] = asyncio.Queue()
        self._listener: Any = None

    @property
    def held(self) -> bool:
        """The key is down (as far as we can tell: a missed key-up is caught here, see check_stuck)."""
        if self._held:
            self.check_stuck()
        return self._held

    @held.setter
    def held(self, down: bool) -> None:
        self._held = bool(down)
        if down:
            self._pressed_at = self.clock()
            self._up_reads = 0

    def validate(self) -> None:
        if self.kind == "mouse" or len(self.target) == 1:
            return
        try:
            from pynput import keyboard
        except ImportError as e:
            raise VoiceSetupError(f"Push-to-talk needs pynput: {e}") from e
        if not hasattr(keyboard.Key, self.target):
            raise VoiceSetupError(f"Unknown --ptt key '{self.spec}'. Use a letter, f1..f20, ctrl_r, alt_r, "
                                  "caps_lock, ... or mouse4/mouse5.")

    def matches(self, key: Any) -> bool:
        """Whether a pynput key is the PTT key (case-, shift- and ctrl-proof for letters and digits)."""
        if self.kind != "key" or key is None:
            return False
        if len(self.target) == 1:
            char = getattr(key, "char", None)
            if isinstance(char, str) and char.lower() == self.target:
                return True
            vk = getattr(key, "vk", None)
            return vk is not None and self.target.isalnum() and vk == ord(self.target.upper())
        return getattr(key, "name", None) == self.target

    def set_held(self, down: bool) -> None:
        """Called from the hook's thread."""
        at = self.clock()
        if down:
            last, self._last_down = self._last_down, at
            if self._latched:
                if at - last < REPEAT_GAP_SECONDS:
                    return  # the capped key's own auto-repeat: not a new press
                self._latched = False
        else:
            self._latched = False
        if down == self._held:
            return  # key repeat
        self._release_or_press(down, at)

    def _release_or_press(self, down: bool, at: float) -> None:
        self._held = down
        if down:
            self._pressed_at, self._up_reads = at, 0
        else:
            self._releases.append(at)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, (down, at))

    def check_stuck(self) -> bool:
        """Ends a hold whose key-up was missed: the OS says the key is up (twice in a row), or it has been held
        longer than max_hold. True when it ended one."""
        if not self._held:
            return False
        state = self.key_state() if self.key_state is not None else None
        if state is False:
            self._up_reads += 1
            if self._up_reads >= 2:
                self.log(f"! Push-to-talk: missed the '{self.spec}' key-up (the key is up); recording stopped.")
                self._release_or_press(False, self.clock())
                return True
        elif state:
            self._up_reads = 0
        if self.max_hold and self.clock() - self._pressed_at >= self.max_hold:
            self.log(f"! Push-to-talk: '{self.spec}' held for over {self.max_hold:g} s; treating it as released. "
                     "Let go and press again to talk.")
            self._latched = True
            self._release_or_press(False, self._pressed_at + self.max_hold)
            return True
        return False

    def release_after(self, pressed: float) -> float | None:
        """The hook's first key-up at or after `pressed` (a later tap's key-up mustn't stand in for it)."""
        return next((at for at in list(self._releases) if at >= pressed), None)

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.validate()
        if self.key_state is None:
            self.key_state = _windows_key_state(self.kind, self.target)
        if self.kind == "mouse":
            from pynput import mouse

            def on_click(x: int, y: int, button: Any, pressed: bool) -> None:
                if getattr(button, "name", None) == self.target:
                    self.set_held(pressed)

            self._listener = mouse.Listener(on_click=on_click)
        else:
            from pynput import keyboard
            self._listener = keyboard.Listener(
                on_press=lambda key, *_: self.set_held(True) if self.matches(key) else None,
                on_release=lambda key, *_: self.set_held(False) if self.matches(key) else None)
        self._listener.start()

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None

    async def wait_press(self) -> float:
        """When the next fresh press happened; presses and releases from while the AI was busy are dropped."""
        while not self._queue.empty():
            self._queue.get_nowait()
        while True:
            down, at = await self._queue.get()
            if down:
                return at

    async def wait_release(self) -> float:
        """When the key physically went up (not when asyncio got round to it). While it's held, the stuck-key
        guard (check_stuck) runs every `poll` seconds, so a missed key-up still ends the recording."""
        while True:
            try:
                down, at = await asyncio.wait_for(self._queue.get(), self.poll if self._held else None)
            except asyncio.TimeoutError:
                self.check_stuck()  # queues the release it decides on
                continue
            if not down:
                return at


# ---------------------------------------------------------------------------------------------------- speech services

class Transcriber(Protocol):
    async def transcribe(self, wav: bytes) -> str: ...


class Speaker(Protocol):
    """Speech for the replies. A speaker may also have `stream(text)`, an async iterator of audio chunks; the call
    then plays each chunk as it arrives instead of waiting for synthesize()."""
    rate: int

    async def synthesize(self, text: str) -> np.ndarray: ...


class OpenAITranscriber:
    def __init__(self, client: Any, model: str = DEFAULT_STT_MODEL, prompt: str | None = STT_PROMPT):
        self.client, self.model, self.prompt = client, model, prompt

    async def transcribe(self, wav: bytes) -> str:
        params: dict[str, Any] = {"model": self.model, "file": ("ptt.wav", wav, "audio/wav")}
        if self.prompt:
            params["prompt"] = self.prompt
        result = await self.client.audio.transcriptions.create(**params)
        text = result if isinstance(result, str) else getattr(result, "text", "")
        return str(text or "").strip()


class OpenAISpeaker:
    rate = TTS_RATE

    def __init__(self, client: Any, model: str = TTS_DEFAULTS["openai"][0], voice: str = TTS_DEFAULTS["openai"][1],
                 instructions: str = VOICE_INSTRUCTIONS, speed: float | None = None):
        self.client, self.model, self.voice, self.instructions = client, model, voice, instructions
        self.speed = speed  # None: OpenAI's normal pace, and no speed in the request

    def _params(self, text: str) -> dict[str, Any]:
        params: dict[str, Any] = {"model": self.model, "voice": self.voice, "input": text, "response_format": "pcm"}
        if self.instructions and not self.model.startswith("tts-1"):  # the older tts-1 models take no acting notes
            params["instructions"] = self.instructions
        if self.speed is not None:
            params["speed"] = self.speed
        return params

    async def synthesize(self, text: str) -> np.ndarray:
        response = await self.client.audio.speech.create(**self._params(text))
        data = response.content if hasattr(response, "content") else await response.aread()
        return pcm16_to_float(data)

    async def stream(self, text: str) -> AsyncIterator[np.ndarray]:
        """The reply's audio in pieces as OpenAI generates it, so playback starts on the first one."""
        carry = b""  # an odd byte left over: half a 16-bit sample
        async with self.client.audio.speech.with_streaming_response.create(**self._params(text)) as response:
            async for data in response.iter_bytes(STREAM_CHUNK_BYTES):
                data = carry + data
                cut = len(data) - len(data) % 2
                carry = data[cut:]
                if cut:
                    yield pcm16_to_float(data[:cut])


class ElevenLabsSpeaker:
    rate = TTS_RATE

    def __init__(self, api_key: str, model: str = TTS_DEFAULTS["elevenlabs"][0],
                 voice: str = TTS_DEFAULTS["elevenlabs"][1], http: Any = None, base_url: str = ELEVENLABS_URL,
                 speed: float | None = None):
        import httpx
        self.api_key, self.model, self.voice, self.base_url = api_key, model, voice, base_url
        # None: the voice's normal pace. Set, it goes in voice_settings, which overrides a dashboard default.
        self.speed = speed
        self.http = http or httpx.AsyncClient(timeout=60)

    async def synthesize(self, text: str) -> np.ndarray:
        # Steady and level, a little character: the same calm shipboard AI.
        settings: dict[str, Any] = {"stability": 0.6, "similarity_boost": 0.8, "style": 0.15}
        if self.speed is not None:
            settings["speed"] = self.speed
        response = await self.http.post(
            f"{self.base_url}/v1/text-to-speech/{self.voice}", params={"output_format": f"pcm_{self.rate}"},
            headers={"xi-api-key": self.api_key, "accept": "audio/pcm"},
            json={"text": text, "model_id": self.model, "voice_settings": settings})
        response.raise_for_status()
        return pcm16_to_float(response.content)


# ---------------------------------------------------------------------------------------------------- the call

async def _finish_in_thread(fn: Callable[[], Any]) -> Any:
    """fn() in a worker thread. If we're cancelled meanwhile, waits for the worker before re-raising, so the
    caller's cleanup (closing the recorder at shutdown) doesn't race a stream the worker is still opening."""
    work = asyncio.ensure_future(asyncio.to_thread(fn))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({work})
        if not work.cancelled():
            work.exception()  # retrieved: the cancellation is what propagates
        raise


class VoiceCall:
    """PTT -> record -> (link check) -> transcribe -> one turn of the runner's conversation -> speak the reply."""

    def __init__(self, runner: Runner, ptt: PushToTalk, recorder: Recorder, player: Player,
                 stt: Transcriber, tts: Speaker, banner: CommsBanner | None = None, radio_effect: bool = True,
                 log: Callable[[str], None] = print, min_seconds: float = MIN_CLIP_SECONDS,
                 echo_chat: bool = False):
        self.runner, self.ptt, self.recorder, self.player = runner, ptt, recorder, player
        self.stt, self.tts = stt, tts
        # The runner's HUD line: one overlay for chat, voice and the lost-comms signal.
        self.banner = banner or runner.hud
        # A voice turn holds the line on Thinking from transcription until its reply starts playing (or the turn
        # ends), so a chat turn finishing in between can't make the radio look free. Playbacks in progress: each
        # holds Answering until its audio is done.
        self._holding = False
        self._answering = 0
        self.radio_effect, self.log, self.min_seconds = radio_effect, log, min_seconds
        # --voice-echo-chat: spoken replies and voice errors also go to the in-game chat. Off: voice and HUD only.
        self.echo_chat = echo_chat

    def describe(self) -> str:
        stt = getattr(self.stt, "model", "?")
        tts = f"{getattr(self.tts, 'model', '?')}/{getattr(self.tts, 'voice', '?')}"
        speed = getattr(self.tts, "speed", None)
        if speed is not None:
            tts += f", speed {speed:g}"
        fx = "radio FX" if self.radio_effect else "no radio FX"
        chat = "replies also in chat" if self.echo_chat else "no chat echo"
        return f"speech-to-text {stt}, voice {tts}, {fx}, {chat}"

    async def play_static(self) -> None:
        await self.player.play(dead_channel_static(TTS_RATE), TTS_RATE)

    async def run(self) -> None:
        try:
            self.ptt.start(asyncio.get_running_loop())
            self.recorder.open()
            while True:
                pressed = await self.ptt.wait_press()
                try:
                    await self.on_press(pressed)
                except BridgeError as e:
                    self.log(f"! Voice: couldn't reach the game: {e}")
                except Exception as e:  # a bad clip or a TTS hiccup must not end the call loop
                    self.log(f"! Voice: {e}")
                    await self._failed(None, "[Voice error: check the terminal]")
        finally:
            self.ptt.stop()
            self.recorder.close()
            await self.banner.clear()

    async def _record_until_release(self) -> tuple[np.ndarray, float]:
        """Stops the recording at key-up, whatever else (link check, HUD) is still running. The clip ends at the
        physical key-up time from the hook, so audio from before asyncio handled the release is trimmed off."""
        released: float | None = None
        try:
            released = await self.ptt.wait_release()
        finally:
            samples = self.recorder.stop(until=released)
        return samples, (time.monotonic() if released is None else released)

    async def on_press(self, pressed: float | None = None) -> None:
        """`pressed`: when the key physically went down (time.monotonic), from the PTT hook."""
        if pressed is None:
            pressed = time.monotonic()
        # Reopening an untimed stream waits on the driver (~0.1-0.3 s on MME): keep it off the event loop.
        await _finish_in_thread(self.recorder.prepare)
        self.recorder.start(since=pressed, prepare=False)
        release = asyncio.ensure_future(self._record_until_release())
        try:
            gate = self.runner.gate
            if gate is not None:
                link = await gate.check()
                if not link.ok:
                    self.recorder.stop()
                    # A tap of the key (or typing it elsewhere) isn't a call: no static for that. Judged by how
                    # long the key was held, however long the link check took.
                    remaining = self.min_seconds - (time.monotonic() - pressed)
                    released = self._released_at(release, pressed)
                    if released is None and remaining > 0:
                        await asyncio.wait({release}, timeout=remaining)
                        released = self._released_at(release, pressed)
                    if released is not None and released - pressed < self.min_seconds:
                        return
                    self.log(f"! Comms lost: {link.reason}")
                    await gate.lost(until=release)
                    return
            await self.banner.show("listening")
            samples, _ = await release
        finally:
            if not release.done():
                release.cancel()
                await asyncio.gather(release, return_exceptions=True)
        if len(samples) >= self.recorder.rate * self.min_seconds:
            # Leading and trailing silence only slow the upload and the transcription down.
            samples = trim_silence(samples, self.recorder.rate)
        if len(samples) < self.recorder.rate * self.min_seconds:  # a stray tap, or nothing said
            await self.banner.refresh()
            return
        await self.converse(samples, self.recorder.rate)

    def _released_at(self, release: asyncio.Future[Any], pressed: float) -> float | None:
        """When the key went up after `pressed`, if it has: from the release task, or else straight from the hook
        (its key-up may still be queued behind a stalled event loop)."""
        if release.done() and not release.cancelled() and release.exception() is None:
            return release.result()[1]
        release_after = getattr(self.ptt, "release_after", None)
        return release_after(pressed) if release_after is not None else None

    async def voice_event(self) -> dict[str, Any]:
        """A chat-like event for the transcript, with where the player is (seated or on foot)."""
        context: dict[str, Any] = {"player": None, "persona": "suit", "ship": None, "shipId": None}
        try:
            player = await self.runner.bridge.call("player.context", {}) or {}
            controlled = player.get("controlled") or {}
            context["player"] = player.get("player")
            if controlled.get("gridId"):
                context.update(persona="ship", ship=controlled.get("gridName"), shipId=controlled.get("gridId"))
        except BridgeError:
            pass
        return {"type": "chat", "source": "voice", "context": context, "data": {}}

    async def converse(self, samples: np.ndarray, rate: int) -> None:
        self.banner.enter("thinking")
        self._holding = True
        try:
            await self.banner.refresh()
            await self._converse(samples, rate)
        finally:
            self._release_hold()
            await self.banner.refresh()

    def _release_hold(self) -> None:
        if self._holding:
            self._holding = False
            self.banner.leave("thinking")

    async def _converse(self, samples: np.ndarray, rate: int) -> None:
        try:
            text = await self.stt.transcribe(wav_bytes(samples, rate))
        except Exception as e:  # bad key, no quota, network: say so in game, details (not the key) in the terminal
            self.log(f"! Voice: couldn't transcribe: {e}")
            await self._failed(None, "[Voice: couldn't transcribe, check the terminal]")
            return
        if not text:
            self.log("(voice: heard nothing)")
            return
        event = await self.voice_event()
        event["text"] = text
        self.log(f"> {event['context'].get('player')} (voice): {text}")
        try:
            async with self.runner.turn_lock:
                # think() rechecks the link right before dispatch: it may have dropped while recording,
                # transcribing, waiting for a chat turn or updating the HUD.
                turn = await self.runner.think(event, f"{context_line(event)}\n{text}")
        except ai_core.CommsLost as e:
            assert self.runner.gate is not None
            self.log(f"! Comms lost: {e.link.reason}")
            self._release_hold()  # COMMS LOST, not Thinking
            await self.runner.gate.lost()
            return
        except Exception as e:
            self.log(f"! {e}")
            await self._failed(event, f"I couldn't answer that: {e}")
            return
        reply = spoken_text(turn.reply) or turn.reply.strip()
        if not reply or reply.strip(" .").upper() == SILENT:
            return
        self.log(f"< {reply}")
        await self.deliver(event, reply)

    def channel_idle(self) -> bool:
        """Nobody is on the radio: the PTT key isn't held, no turn is thinking and no reply is playing (whatever
        the line shows: a fading COMMS LOST counts as idle). Background announcements (workers.py) wait for this
        so they never talk over anyone."""
        return not self.ptt.held and not self.banner.on_air()

    async def announce(self, event: dict[str, Any], text: str, ready: Ready | None = None,
                       linked: Ready | None = None) -> bool:
        """A message the AI starts itself (a worker's callback): spoken like a reply, with the chat echo only when
        --voice-echo-chat is on. `ready` (the core link, then the radio) is awaited after the speech is generated
        and the device is open, right before the first audio: when it says no, nothing plays or posts and this
        returns False, to try again later. Once the audio has played this returns True whatever happens to the
        echo, which is posted only if `linked` still says the link is up (it is never retried, so nothing
        repeats)."""
        reply = spoken_text(text) or text.strip()
        if not reply:
            return True
        if not await self.speak(reply, ready):
            return False
        if self.echo_chat and (linked is None or await linked()):
            await self._post(event, reply)
        return True

    async def deliver(self, event: dict[str, Any], reply: str) -> None:
        """Speaks a reply; with --voice-echo-chat, also posts it in chat."""
        if not self.echo_chat:
            await self.speak(reply)
            return
        # The transcript goes to chat alongside the audio, not ahead of it.
        post = asyncio.ensure_future(self._post(event, reply))
        try:
            await self.speak(reply)
        finally:
            await post

    async def _post(self, event: dict[str, Any], text: str) -> None:
        """With --voice-echo-chat, the text also goes to chat, to read back later."""
        if not self.echo_chat:
            return
        try:
            await self.runner.reply(event, text)
        except BridgeError:
            pass

    async def _failed(self, event: dict[str, Any] | None, text: str) -> None:
        """A voice turn that went wrong: no error on the HUD (the details are in the terminal), and the notice in
        chat with --voice-echo-chat."""
        await self.banner.refresh()
        if self.echo_chat:
            await self._post(event or await self.voice_event(), text)

    async def speak(self, text: str, ready: Ready | None = None) -> bool:
        """Speaks `text`. With `ready` (proactive messages), it's awaited right before the first audio, after the
        speech and the output device are ready; when it says no, nothing plays, the banner is left alone and
        this returns False. Answering stays up from the first audio until the playback is over."""
        before = self._answering
        try:
            if getattr(self.tts, "stream", None) is not None and getattr(self.player, "open_stream", None) is not None:
                return await self._speak_streamed(text, ready)
            audio = await self.tts.synthesize(text)
            if self.radio_effect:
                audio = radio_fx(audio, self.tts.rate)
            if ready is not None and getattr(self.player, "open_stream", None) is not None:
                # A proactive message: open the device first, so the last check comes after its setup.
                return await self._play_guarded(audio, self.tts.rate, ready)
            if ready is not None and not await ready():
                return False
            # Straight from the check to the audio: the HUD update runs alongside, as on the streamed path.
            show = self._start_answering()
            try:
                await self.player.play(audio, self.tts.rate)
            finally:
                await asyncio.gather(show, return_exceptions=True)
            return True
        finally:
            if self._answering > before:  # it played: an aborted announcement leaves the HUD alone
                self._answering -= 1
                self.banner.leave("answering")
                await self.banner.refresh()

    def _start_answering(self) -> asyncio.Future[None]:
        """The first audio is going out: Answering (taking over from the turn's Thinking), drawn alongside."""
        self._answering += 1
        self.banner.enter("answering")
        self._release_hold()
        return asyncio.ensure_future(self.banner.refresh())

    async def _play_guarded(self, audio: np.ndarray, rate: int, ready: Ready) -> bool:
        """Buffered audio through an output stream that's opened before `ready` is asked, so the check is the last
        thing before the samples are queued. Declined: the device closes undrained and the banner is left alone."""
        opening = asyncio.ensure_future(asyncio.to_thread(self.player.open_stream, rate))
        out: PlaybackStream | None = None
        show: asyncio.Future[None] | None = None
        played = False
        try:
            out = await asyncio.shield(opening)
            if not await ready():
                return False
            show = self._start_answering()
            await out.write(audio)
            played = True
            return True
        finally:
            if out is None:  # cancelled while the device opened: close it once it's open
                def close_opened(f: asyncio.Future[Any]) -> None:
                    if not f.cancelled() and f.exception() is None:
                        asyncio.ensure_future(_finish_in_thread(lambda: f.result().close_blocking(False)))
                opening.add_done_callback(close_opened)
            else:
                try:
                    await out.close(drain=played)
                finally:
                    if show is not None:
                        await asyncio.gather(show, return_exceptions=True)

    async def _speak_streamed(self, text: str, ready: Ready | None = None) -> bool:
        """Plays the reply while it's still being generated: each TTS chunk goes through the (stateful) radio FX
        and straight to the output stream, which opens while the request is in flight."""
        rate = self.tts.rate
        fx = RadioFX(rate) if self.radio_effect else None
        # The device opens while the request is in flight. Shielded: a cancellation mustn't lose a stream that
        # opened anyway, so cleanup always gets it to close.
        opening = asyncio.ensure_future(asyncio.to_thread(self.player.open_stream, rate))
        out: PlaybackStream | None = None
        banner: asyncio.Future[None] | None = None
        drained = False
        try:
            async with contextlib.aclosing(self.tts.stream(text)) as chunks:  # ends the HTTP stream on errors
                async for chunk in chunks:
                    if out is None:
                        out = await asyncio.shield(opening)
                        # Checked with the device open and audio in hand, right before it plays: the link may
                        # have dropped or the mic been keyed while either was on its way. The device closes below.
                        if ready is not None and not await ready():
                            return False
                        # The HUD update runs alongside: a slow game mustn't hold back the first audio.
                        banner = self._start_answering()
                        if fx is not None:
                            await out.write(fx.start())
                    await out.write(fx.process(chunk) if fx is not None else chunk)
            if out is not None and fx is not None:
                await out.write(fx.finish())
            drained = True
            return True
        finally:
            cancelled = False  # a cancellation (shutdown) that arrived while waiting for the device to open
            if out is None:  # no audio came, it failed first, or we were cancelled: close the device once open
                while not opening.done():
                    try:
                        await asyncio.wait({opening})
                    except asyncio.CancelledError:
                        cancelled = True
                if not opening.cancelled() and opening.exception() is None:
                    out = opening.result()
            try:
                if out is not None:
                    await out.close(drain=drained and not cancelled)
            finally:
                if banner is not None:  # finish the show before speak() goes back to Listening
                    await asyncio.gather(banner, return_exceptions=True)
                if cancelled:  # the stream is closed: now let the shutdown through
                    raise asyncio.CancelledError


def build_call(args: argparse.Namespace, runner: Runner, banner: CommsBanner,
               log: Callable[[str], None] = print, env: dict[str, str] | None = None,
               openai_client: Any = None, sd: Any = None) -> VoiceCall:
    """A VoiceCall from the runner's command-line options. Raises VoiceSetupError for anything to fix first."""
    env = os.environ if env is None else env
    key = env.get("OPENAI_API_KEY")
    if not key and openai_client is None:
        raise VoiceSetupError("--voice needs OPENAI_API_KEY set in the environment (for speech-to-text"
                              f"{' and replies' if args.tts_provider == 'openai' else ''}).")
    if openai_client is None:
        from openai import AsyncOpenAI
        openai_client = AsyncOpenAI(api_key=key)
    sd = sd or _sounddevice()
    ptt = PushToTalk(args.ptt, log=log)
    ptt.validate()
    mic = resolve_device(args.mic_device, "input", sd)
    out = resolve_device(args.output_device, "output", sd)
    model, voice = TTS_DEFAULTS[args.tts_provider]
    model, voice = args.tts_model or model, args.tts_voice or voice
    speed = getattr(args, "tts_speed", None)
    if speed is not None:
        low, high = TTS_SPEED_RANGES[args.tts_provider]
        if not low <= speed <= high:
            raise VoiceSetupError(f"--tts-speed {speed:g} is outside {args.tts_provider}'s range "
                                  f"of {low:g} to {high:g}.")
    tts: Speaker
    if args.tts_provider == "elevenlabs":
        eleven = env.get("ELEVENLABS_API_KEY")
        if not eleven:
            raise VoiceSetupError("--tts-provider elevenlabs needs ELEVENLABS_API_KEY set in the environment.")
        tts = ElevenLabsSpeaker(eleven, model, voice, speed=speed)
    else:
        tts = OpenAISpeaker(openai_client, model, voice, args.tts_instructions or VOICE_INSTRUCTIONS, speed=speed)
    stt = OpenAITranscriber(openai_client, args.stt_model)
    return VoiceCall(runner, ptt, Recorder(mic, sd), Player(out, sd), stt, tts, banner,
                     radio_effect=args.radio_fx, log=log, echo_chat=args.voice_echo_chat)
