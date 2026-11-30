"""Voice calls: CLI options, push-to-talk, STT/TTS routing, radio FX, the HUD line and the AI-core gate.
OpenAI, ElevenLabs, audio devices and the game are all faked: no network, mic, speakers or keys."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import threading
import time
import wave
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from se_mcp import ai_core, voice
from se_mcp.bridge import Bridge
from se_mcp.runner import CommsBanner, Runner, Turn, build_parser, run_all

from .fake_bridge import TOKEN, FakeGame, default_handlers
from .test_runner import FakeBrain, chat, chats

RATE = 16000


def tone(freq: float, rate: int = RATE, seconds: float = 0.5, level: float = 0.5) -> np.ndarray:
    t = np.arange(int(rate * seconds)) / rate
    return (level * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x))))


# ------------------------------------------------------------------------------------------- CLI

def test_voice_options_default_off_and_keep_the_session_defaults():
    args = build_parser().parse_args([])
    assert (args.model, args.effort, args.radio, args.idle_reset_hours) == ("opus", "medium", False, 0)
    assert not args.voice and not args.require_ai_core and not args.list_audio_devices
    assert (args.ptt, args.stt_model, args.tts_provider, args.radio_fx) == ("v", "gpt-4o-mini-transcribe", "openai", True)
    assert args.ai_core_tag == "[AI-CORE]" and args.mic_device is None and args.output_device is None
    assert args.tts_voice is None and args.tts_instructions is None and not args.voice_echo_chat
    assert args.tts_speed is None


def test_voice_options_parse():
    args = build_parser().parse_args([
        "--voice", "--ptt", "mouse4", "--mic-device", "3", "--output-device", "Sonar - Aux", "--stt-model",
        "whisper-1", "--tts-provider", "elevenlabs", "--tts-voice", "abc", "--no-radio-fx", "--require-ai-core",
        "--ai-core-tag", "[HAB]", "--tts-instructions", "Sound like a toaster.", "--voice-echo-chat",
        "--tts-speed", "0.88"])
    assert args.voice and args.require_ai_core and not args.radio_fx
    assert args.tts_instructions == "Sound like a toaster." and args.voice_echo_chat
    assert (args.ptt, args.mic_device, args.output_device, args.stt_model) == ("mouse4", "3", "Sonar - Aux", "whisper-1")
    assert (args.tts_provider, args.tts_voice, args.ai_core_tag) == ("elevenlabs", "abc", "[HAB]")
    assert args.tts_speed == 0.88
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--tts-provider", "nope"])
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--tts-speed", "slow"])


# ------------------------------------------------------------------------------------------- devices

class FakeInputStream:
    def __init__(self, sd, callback, **kwargs):
        self.callback, self.active = callback, False
        sd.streams.append(self)

    def start(self):
        self.active = True

    def stop(self):
        self.active = False

    def close(self):
        pass


class FakeSD:
    """Enough of sounddevice for device listing, lookup, playback and input streams."""

    def __init__(self):
        self.devices = [
            {"name": "Microphone (Arctis)", "hostapi": 0, "max_input_channels": 1, "max_output_channels": 0,
             "default_samplerate": 44100.0},
            {"name": "Headphones (Arctis)", "hostapi": 0, "max_input_channels": 0, "max_output_channels": 2,
             "default_samplerate": 48000.0},
            {"name": "SteelSeries Sonar - Aux", "hostapi": 1, "max_input_channels": 0, "max_output_channels": 8,
             "default_samplerate": 48000.0},
        ]
        self.default = SimpleNamespace(device=[0, 1])
        self.played: list[tuple[np.ndarray, int, object]] = []
        self.streams: list[FakeInputStream] = []

    def InputStream(self, callback=None, **kwargs):  # noqa: N802 (sounddevice's name)
        return FakeInputStream(self, callback, **kwargs)

    def query_devices(self, device=None, kind=None):
        if device is None and kind is None:
            return self.devices
        if device is None:
            device = self.default.device[0 if kind == "input" else 1]
        return self.devices[device]

    def query_hostapis(self):
        return [{"name": "MME"}, {"name": "Windows WASAPI"}]

    def play(self, frames, rate, device=None, blocking=False):
        self.played.append((frames, rate, device))


def test_list_audio_devices_shows_inputs_and_outputs():
    text = voice.list_audio_devices(FakeSD())
    inputs, outputs = text.split("Output devices")
    assert "*  0  Microphone (Arctis)  [MME, 1 ch, 44100 Hz]" in inputs and "Headphones" not in inputs
    assert "*  1  Headphones (Arctis)" in outputs and "2  SteelSeries Sonar - Aux  [Windows WASAPI, 8 ch" in outputs
    assert "Microphone" not in outputs


def test_devices_resolve_by_number_or_name():
    sd = FakeSD()
    assert voice.resolve_device(None, "output", sd) is None
    assert voice.resolve_device("2", "output", sd) == 2
    assert voice.resolve_device("sonar - aux", "output", sd) == 2
    assert voice.resolve_device("wasapi", "output", sd) == 2
    assert voice.resolve_device("arctis", "input", sd) == 0
    with pytest.raises(voice.VoiceSetupError):
        voice.resolve_device("0", "output", sd)  # a mic is not an output
    with pytest.raises(voice.VoiceSetupError):
        voice.resolve_device("nothing like it", "input", sd)


def test_player_resamples_and_fills_the_device_channels():
    sd = FakeSD()
    voice.Player(2, sd).play_blocking(tone(1000, 24000, 1.0), 24000)
    frames, rate, device = sd.played[0]
    assert rate == 48000 and device == 2 and frames.shape == (48000, 2)


def test_recorder_keeps_only_the_held_audio():
    rec = voice.Recorder(sd=FakeSD())
    rec.rate = 1000
    for _ in range(10):  # 1 s of idle mic, 100 samples a block
        rec.feed(np.full((100, 1), 0.1, dtype=np.float32))
    rec.start()
    rec.feed(np.full((300, 2), 0.5, dtype=np.float32))  # stereo is mixed down
    clip = rec.stop()
    assert len(clip) == 300 and np.allclose(clip, 0.5)  # nothing from before the key went down
    rec.feed(np.ones((100, 1), dtype=np.float32))
    assert len(rec.stop()) == 0  # nothing kept once released


# ------------------------------------------------------------------------------------------- push-to-talk

def test_ptt_key_parsing_and_matching():
    assert voice.parse_ptt("V") == ("key", "v")
    assert voice.parse_ptt("mouse4") == ("mouse", "x1") and voice.parse_ptt("mouse5") == ("mouse", "x2")
    with pytest.raises(voice.VoiceSetupError):
        voice.parse_ptt(" ")
    ptt = voice.PushToTalk("v")
    assert ptt.matches(SimpleNamespace(char="v")) and ptt.matches(SimpleNamespace(char="V"))
    assert ptt.matches(SimpleNamespace(char="\x16", vk=ord("V")))  # ctrl+v still has the V key code
    assert not ptt.matches(SimpleNamespace(char="b", vk=ord("B"))) and not ptt.matches(None)
    f13 = voice.PushToTalk("f13")
    assert f13.matches(SimpleNamespace(name="f13")) and not f13.matches(SimpleNamespace(char="f"))
    f13.validate()
    with pytest.raises(voice.VoiceSetupError):
        voice.PushToTalk("not_a_key").validate()
    assert not voice.PushToTalk("mouse4").matches(SimpleNamespace(char="v"))


async def test_ptt_ignores_key_repeat_and_stale_presses():
    ptt = voice.PushToTalk("v")
    ptt._loop = asyncio.get_running_loop()

    def hook(*downs: bool) -> None:  # from the hook's own thread, like pynput
        thread = threading.Thread(target=lambda: [ptt.set_held(d) for d in downs])
        thread.start()
        thread.join()

    hook(True, False)  # pressed and released while the AI was busy
    await asyncio.sleep(0)
    waiting = asyncio.create_task(ptt.wait_press())
    await asyncio.sleep(0.05)
    assert not waiting.done()  # the stale press doesn't start a recording
    hook(True, True, True)  # key repeat
    await asyncio.wait_for(waiting, 1)
    assert ptt._queue.empty()
    released = asyncio.create_task(ptt.wait_release())
    hook(False)
    await asyncio.wait_for(released, 1)


# ------------------------------------------------------------------------------------------- radio FX

def test_default_openai_voice_is_onyx_with_ship_ai_instructions():
    assert voice.TTS_DEFAULTS["openai"] == ("gpt-4o-mini-tts", "onyx")
    assert voice.TTS_DEFAULTS["elevenlabs"] == ("eleven_multilingual_v2", "JBFqnCBsd6RMkjVDRZzb")
    text = voice.VOICE_INSTRUCTIONS.lower()
    assert "crisp" in text and "dry" in text and "urgent" in text
    assert "lively" not in text and "animated," not in text.replace("never chatty or animated,", "")


def test_band_pass_keeps_voice_frequencies_only():
    for freq, kept in ((1000, True), (2500, True), (4500, True), (5500, True), (25, False), (7000, False)):
        x = tone(freq)
        ratio = rms(voice.band_pass(x, RATE)) / rms(x)
        assert (ratio > 0.9) if kept else (ratio < 0.05), (freq, ratio)


def test_radio_fx_adds_chirps_and_limits_the_band():
    x = tone(1000, 24000) + tone(5000, 24000) + tone(8000, 24000)
    out = voice.radio_fx(x, 24000, seed=1)
    assert len(out) > len(x) and float(np.max(np.abs(out))) <= voice.RadioFX.LEVEL + 1e-6
    chirp = voice.comms_chirp(24000, rising=True, seed=1)
    assert np.allclose(out[:len(chirp)], chirp)  # opens with the chirp
    spectrum = np.abs(np.fft.rfft(out))
    freqs = np.fft.rfftfreq(len(out), 1 / 24000)

    def band(f: float) -> float:
        return float(spectrum[(freqs > f - 50) & (freqs < f + 50)].max())

    assert band(5000) > 0.7 * band(1000)  # crisp up to ~5-6 kHz, not squashed at 3.4 kHz
    assert band(8000) < 0.05 * band(1000)


def test_comms_chirp_is_short_clean_and_quiet_not_a_static_burst():
    rate = 24000
    for rising in (True, False):
        chirp = voice.comms_chirp(rate, rising=rising, seed=5)
        assert len(chirp) < rate * 0.1  # short
        assert float(np.max(np.abs(chirp))) <= 0.15  # quiet next to the voice (LEVEL 0.8)
        assert abs(float(chirp[0])) < 0.01 and abs(float(chirp[-1])) < 0.01  # fades in and out: no click
        # tonal, not noise: most of the energy sits in the chirp's 1.3-2.1 kHz glide
        spectrum = np.abs(np.fft.rfft(chirp)) ** 2
        freqs = np.fft.rfftfreq(len(chirp), 1 / rate)
        assert spectrum[(freqs > 1100) & (freqs < 2300)].sum() > 0.6 * spectrum.sum()
    fx = voice.RadioFX(rate, seed=5)
    assert float(np.max(np.abs(fx.start()))) <= 0.15
    assert float(np.max(np.abs(fx.finish()[-len(chirp):]))) <= 0.15
    assert float(np.max(np.abs(voice.squelch_click(rate, seed=5)))) <= 0.06  # the keying tick stays faint


def test_dead_channel_static_is_quiet_band_limited_noise():
    noise = voice.dead_channel_static(24000, 1.5, seed=3)
    assert len(noise) > 24000 and float(np.max(np.abs(noise))) <= 0.9 and rms(noise) > 0.01
    assert abs(noise[-1]) < 0.01  # dies out, no pop


def test_wav_and_pcm_round_trip():
    x = tone(440, RATE, 0.25)
    with wave.open(io.BytesIO(voice.wav_bytes(x, RATE))) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()) == (RATE, 1, 2, len(x))
        back = voice.pcm16_to_float(w.readframes(w.getnframes()))
    assert np.allclose(back, x, atol=1e-3)
    assert len(voice.resample(x, RATE, 48000)) == 3 * len(x)


# ------------------------------------------------------------------------------------------- STT / TTS

class FakeOpenAI:
    def __init__(self, text: str = "open the hangar doors", pcm: bytes = b"\x00\x10" * 2400):
        self.calls: list[tuple[str, dict]] = []

        async def transcribe(**params):
            self.calls.append(("stt", params))
            return SimpleNamespace(text=f"  {text} ")

        async def speak(**params):
            self.calls.append(("tts", params))
            return SimpleNamespace(content=pcm)

        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=transcribe),
                                     speech=SimpleNamespace(create=speak))


@pytest.mark.parametrize("model", ["gpt-4o-mini-transcribe", "whisper-1"])
async def test_transcription_uploads_the_clip(model):
    client = FakeOpenAI()
    wav = voice.wav_bytes(tone(300), RATE)
    assert await voice.OpenAITranscriber(client, model).transcribe(wav) == "open the hangar doors"
    (_, params), = client.calls
    assert params["model"] == model and params["file"] == ("ptt.wav", wav, "audio/wav") and "Space Engineers" in params["prompt"]


async def test_openai_tts_acts_the_part_and_returns_pcm():
    client = FakeOpenAI()
    audio = await voice.OpenAISpeaker(client).synthesize("Hangar doors open.")
    (_, params), = client.calls
    assert params["model"] == "gpt-4o-mini-tts" and params["voice"] == "onyx" and params["response_format"] == "pcm"
    assert params["input"] == "Hangar doors open."
    assert "onboard AI" in params["instructions"] and "never flat or a cartoon robot" in params["instructions"]
    assert "measured" not in params["instructions"]
    assert len(audio) == 2400 and np.allclose(audio, 0x1000 / 32768)
    client.calls.clear()
    await voice.OpenAISpeaker(client, "tts-1", "onyx").synthesize("x")
    assert "instructions" not in client.calls[0][1] and "speed" not in client.calls[0][1]
    assert "speed" not in voice.OpenAISpeaker(client)._params("x")
    assert voice.OpenAISpeaker(client, speed=0.88)._params("x")["speed"] == 0.88


async def test_elevenlabs_hook_posts_to_the_tts_api():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"\x00\x20" * 10)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    audio = await voice.ElevenLabsSpeaker("test-key", http=http).synthesize("Copy that.")
    await voice.ElevenLabsSpeaker("test-key", http=http, speed=0.88).synthesize("Copy that.")
    await http.aclose()
    request, slower = seen
    assert request.url.path == "/v1/text-to-speech/JBFqnCBsd6RMkjVDRZzb"
    assert request.url.params["output_format"] == "pcm_24000" and request.headers["xi-api-key"] == "test-key"
    body = json.loads(request.content)
    assert body["text"] == "Copy that." and body["model_id"] == "eleven_multilingual_v2"
    assert body["voice_settings"] == {"stability": 0.6, "similarity_boost": 0.8, "style": 0.15}
    assert len(audio) == 10
    assert json.loads(slower.content)["voice_settings"] == {"stability": 0.6, "similarity_boost": 0.8, "style": 0.15,
                                                             "speed": 0.88}


def runner_for(bridge=None, brain=None) -> Runner:
    return Runner(bridge, brain or FakeBrain(), log=lambda _: None, soul=lambda: "Name: Hab AI\n", radio=True)


def test_build_call_routes_providers_and_needs_keys():
    parse = build_parser().parse_args
    banner = CommsBanner(None)
    with pytest.raises(voice.VoiceSetupError, match="OPENAI_API_KEY"):
        voice.build_call(parse(["--voice"]), runner_for(), banner, env={}, sd=FakeSD())
    call = voice.build_call(parse(["--voice", "--output-device", "sonar", "--mic-device", "0"]), runner_for(), banner,
                            env={"OPENAI_API_KEY": "sk-test"}, sd=FakeSD())
    assert isinstance(call.tts, voice.OpenAISpeaker) and call.tts.model == "gpt-4o-mini-tts"
    assert call.stt.model == "gpt-4o-mini-transcribe" and call.radio_effect
    assert call.player.device == 2 and call.recorder.device == 0 and call.ptt.target == "v"
    assert "gpt-4o-mini-tts/onyx" in call.describe() and "no chat echo" in call.describe()
    assert "speed" not in call.describe() and call.tts.speed is None
    assert call.tts.voice == "onyx" and call.tts.instructions == voice.VOICE_INSTRUCTIONS and not call.echo_chat
    call = voice.build_call(parse(["--voice", "--tts-voice", "ash", "--tts-instructions", "Deadpan robot.",
                                   "--voice-echo-chat", "--no-radio-fx"]), runner_for(), banner,
                            env={"OPENAI_API_KEY": "sk-test"}, sd=FakeSD())
    assert (call.tts.voice, call.tts.instructions, call.echo_chat) == ("ash", "Deadpan robot.", True)
    assert not call.radio_effect
    assert "replies also in chat" in call.describe()
    with pytest.raises(voice.VoiceSetupError, match="ELEVENLABS_API_KEY"):
        voice.build_call(parse(["--voice", "--tts-provider", "elevenlabs"]), runner_for(), banner,
                         env={"OPENAI_API_KEY": "sk-test"}, sd=FakeSD())
    call = voice.build_call(parse(["--voice", "--tts-provider", "elevenlabs", "--stt-model", "whisper-1",
                                   "--no-radio-fx", "--tts-voice", "v1"]), runner_for(), banner,
                            env={"OPENAI_API_KEY": "sk-test", "ELEVENLABS_API_KEY": "el-test"}, sd=FakeSD())
    assert isinstance(call.tts, voice.ElevenLabsSpeaker) and call.tts.voice == "v1"
    assert call.stt.model == "whisper-1" and not call.radio_effect
    call = voice.build_call(parse(["--voice", "--tts-provider", "elevenlabs", "--tts-voice", "v1", "--no-radio-fx",
                                   "--tts-speed", "0.88"]), runner_for(), banner,
                            env={"OPENAI_API_KEY": "sk-test", "ELEVENLABS_API_KEY": "el-test"}, sd=FakeSD())
    assert call.tts.speed == 0.88
    assert "voice eleven_multilingual_v2/v1, speed 0.88, no radio FX" in call.describe()
    call = voice.build_call(parse(["--voice", "--tts-speed", "0.88"]), runner_for(), banner,
                            env={"OPENAI_API_KEY": "sk-test"}, sd=FakeSD())
    assert isinstance(call.tts, voice.OpenAISpeaker) and call.tts.speed == 0.88 and "speed 0.88" in call.describe()
    for provider, speed in (("elevenlabs", "1.5"), ("elevenlabs", "0"), ("openai", "5"), ("openai", "0")):
        with pytest.raises(voice.VoiceSetupError, match="--tts-speed"):
            voice.build_call(parse(["--voice", "--tts-provider", provider, "--tts-speed", speed]), runner_for(),
                             banner, env={"OPENAI_API_KEY": "sk-test", "ELEVENLABS_API_KEY": "el-test"}, sd=FakeSD())
    with pytest.raises(voice.VoiceSetupError, match="--ptt"):
        voice.build_call(parse(["--voice", "--ptt", "bogus_key"]), runner_for(), banner,
                         env={"OPENAI_API_KEY": "sk-test"}, sd=FakeSD())


# ------------------------------------------------------------------------------------------- HUD line

def test_banner_texts():
    b = CommsBanner(None)
    assert b.text() == ""
    for state, text in (("listening", "Listening"), ("thinking", "Thinking"), ("answering", "Answering")):
        b.state = state
        assert b.text() == text
    b.state = "lost"
    assert b.text() == "COMMS LOST — NO LINK TO [AI-CORE]" and b.color() == "#EF5350"
    assert CommsBanner(None, "[HAB]").LABELS["lost"][0].format(tag="[HAB]").endswith("[HAB]")


# ------------------------------------------------------------------------------------------- the call

def handlers() -> dict:
    h = default_handlers(controlling=False)
    h["overlay.set"] = lambda p: {"set": [e["id"] for e in p["elements"]], "total": 1}
    h["overlay.remove"] = lambda p: {"removed": len(p["ids"]), "total": 0}
    return h


def banners(game: FakeGame) -> list[str]:
    """Each HUD line drawn, and '-' each time it was removed."""
    out = []
    for method, params in game.calls:
        if method == "overlay.set":
            out += [e["text"] for e in params["elements"] if e["id"] == CommsBanner.ID]
        elif method == "overlay.remove" and CommsBanner.ID in params["ids"]:
            out.append("-")
    return out


class FakePtt:
    def __init__(self, hold: float = 0):
        self.started = self.stopped = False
        self.presses = asyncio.Queue()
        self.hold = hold

    def start(self, loop):
        self.started = True

    def stop(self, until=None):
        self.stopped = True

    async def wait_press(self):
        await self.presses.get()

    async def wait_release(self):
        await asyncio.sleep(self.hold)


class FakeRecorder:
    def __init__(self, seconds: float = 1.0):
        self.rate, self.seconds = RATE, seconds
        self.opened = self.closed = False
        self.recording = False

    def open(self):
        self.opened = True

    def close(self):
        self.closed = True

    def prepare(self):
        pass

    def start(self, since=None, prepare=True):
        self.recording = True

    def stop(self, until=None):
        self.recording = False
        return tone(300, RATE, self.seconds)


class FakePlayer:
    def __init__(self):
        self.played: list[tuple[int, int]] = []

    async def play(self, samples, rate):
        self.played.append((len(samples), rate))


class FakeSpeaker:
    rate = voice.TTS_RATE
    model, voice = "gpt-4o-mini-tts", "fable"

    def __init__(self):
        self.said: list[str] = []

    async def synthesize(self, text):
        self.said.append(text)
        return tone(1000, self.rate, 0.5)


class FakeTranscriber:
    model = "gpt-4o-mini-transcribe"

    def __init__(self, text: str = "status of the hab?"):
        self.text, self.clips = text, []

    async def transcribe(self, wav):
        self.clips.append(wav)
        return self.text


def make_call(game: FakeGame, brain=None, stt=None, recorder=None, fx: bool = True, gate=None, echo: bool = False):
    bridge = Bridge(port=game.port, token=TOKEN)
    runner = runner_for(bridge, brain)
    banner = runner.hud  # one overlay, shared by the runner, the call and the gate
    call = voice.VoiceCall(runner, FakePtt(), recorder or FakeRecorder(), FakePlayer(), stt or FakeTranscriber(),
                           FakeSpeaker(), banner, radio_effect=fx, log=lambda _: None, echo_chat=echo)
    if gate:
        runner.gate = gate(bridge, banner, call)
    return call


async def test_a_voice_turn_joins_the_conversation_and_is_spoken_over_the_radio():
    brain = FakeBrain("**Hab** is at 92% power.")
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain)
        await call.on_press()

    asked, = brain.asked
    assert asked.startswith("[Context: Engineer is on foot in their suit. Sent from push-to-talk radio")
    assert asked.endswith("\nstatus of the hab?")
    assert call.tts.said == ["Hab is at 92% power."]  # spoken text, no markdown
    assert chats(game) == []  # voice only: nothing dumped in the chat box
    (samples, rate), = call.player.played
    assert rate == voice.TTS_RATE and samples > voice.TTS_RATE * 0.5  # squelch clicks added
    # One line, no tool names: Thinking until the reply plays, Answering all through it, then Listening again.
    assert banners(game) == ["Listening", "Thinking", "Answering", "Listening"]
    assert {e["id"] for m, p in game.calls if m == "overlay.set" for e in p["elements"]} == {CommsBanner.ID}


async def test_voice_while_seated_says_so():
    brain = FakeBrain("Aye.")
    h = handlers()
    h["player.context"] = lambda p: {"player": "Engineer", "controlled": {"kind": "Cockpit", "gridId": "7",
                                                                         "gridName": "Rover"}}
    async with FakeGame(h) as game:
        await make_call(game, brain).on_press()
    assert "seated in the ship 'Rover' (id 7)" in brain.asked[0]


async def test_without_radio_fx_the_reply_plays_clean():
    async with FakeGame(handlers()) as game:
        call = make_call(game, fx=False)
        await call.on_press()
    assert call.player.played == [(int(voice.TTS_RATE * 0.5), voice.TTS_RATE)]


async def test_a_tap_of_the_key_is_not_a_message():
    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, recorder=FakeRecorder(seconds=0.1))
        await call.on_press()
    assert brain.asked == [] and call.stt.clips == [] and call.player.played == []
    assert banners(game) == ["Listening"]


async def test_silence_is_not_sent_to_claude():
    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        await make_call(game, brain, stt=FakeTranscriber("")).on_press()
    assert brain.asked == []


async def test_voice_echo_chat_also_posts_the_spoken_reply():
    brain = FakeBrain("**Hab** is at 92% power.")
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, echo=True)
        await call.on_press()
    assert call.tts.said == ["Hab is at 92% power."]
    assert chats(game) == [("Hab AI", "Hab is at 92% power.")]


async def test_a_failed_turn_goes_back_to_listening_with_details_in_the_terminal():
    brain = FakeBrain(fail=RuntimeError("it took longer than 600s"))
    logged = []
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain)
        call.log = logged.append
        await call.on_press()
    assert chats(game) == [] and call.player.played == []
    assert banners(game) == ["Listening", "Thinking", "Listening"]  # no error line on the HUD
    assert "! it took longer than 600s" in logged


async def test_a_failed_turn_with_voice_echo_chat_is_reported_in_chat():
    brain = FakeBrain(fail=RuntimeError("it took longer than 600s"))
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, echo=True)
        await call.on_press()
    assert chats(game) == [("Hab AI", "I couldn't answer that: it took longer than 600s")]
    assert call.player.played == [] and banners(game)[-1] == "Listening"


def lost_gate(bridge, banner, call):
    async def no_link(bridge, tag):
        return ai_core.Link(False, "out of antenna range of Mars Hab")

    return ai_core.AiCoreGate(bridge, banner=banner, static=call.play_static, check=no_link)


def linked_gate(bridge, banner, call):
    async def link(bridge, tag):
        return ai_core.Link(True, "antenna link to Mars Hab", via="antenna")

    return ai_core.AiCoreGate(bridge, banner=banner, static=call.play_static, check=link)


async def test_no_link_to_the_core_means_static_and_no_claude():
    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, gate=lost_gate)
        call.ptt.hold, call.min_seconds = 0.1, 0.05
        await call.on_press()
    assert brain.asked == [] and call.stt.clips == [] and call.tts.said == []
    assert banners(game) == ["COMMS LOST — NO LINK TO [AI-CORE]"]  # fades on its own (short ttl)
    lost = next(e for m, p in game.calls if m == "overlay.set" for e in p["elements"] if e["id"] == CommsBanner.ID)
    assert lost["color"] == "#EF5350" and lost["ttl"] == CommsBanner.LOST_TTL
    (samples, rate), = call.player.played  # the dead-channel static
    assert rate == voice.TTS_RATE and samples > voice.TTS_RATE
    assert not call.recorder.recording


async def test_with_a_link_to_the_core_the_call_goes_through():
    brain = FakeBrain("Copy.")
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, gate=linked_gate)
        await call.on_press()
    assert len(brain.asked) == 1 and call.tts.said == ["Copy."]


async def test_chat_without_a_link_to_the_core_gets_no_claude_either():
    brain = FakeBrain()
    played = []

    async def static():
        played.append(True)

    async def no_link(bridge, tag):
        return ai_core.Link(False, "[AI-CORE] on Mars Hab is unpowered or damaged")

    async with FakeGame(handlers()) as game:
        bridge = Bridge(port=game.port, token=TOKEN)
        runner = runner_for(bridge, brain)
        runner.gate = ai_core.AiCoreGate(bridge, banner=runner.hud, static=static, check=no_link)
        await runner.handle(chat("status?"))
        await runner.handle({"id": 2, "type": "watch", "text": "Suit oxygen low", "context": {}, "data": {}})
    assert brain.asked == [] and played == [True]
    assert chats(game) == [("Hab AI", "[No signal: [AI-CORE] on Mars Hab is unpowered or damaged]")]
    # the chat gets the lost-comms signal; the watch is dropped quietly and COMMS LOST stays up
    assert banners(game) == ["Thinking", "COMMS LOST — NO LINK TO [AI-CORE]"]


async def test_a_skipped_watch_leaves_comms_lost_up_until_it_fades():
    now = [100.0]

    async def no_link(bridge, tag):
        return ai_core.Link(False, "out of antenna range of Mars Hab")

    async with FakeGame(handlers()) as game:
        bridge = Bridge(port=game.port, token=TOKEN)
        runner = runner_for(bridge, FakeBrain())
        runner.hud.clock = lambda: now[0]
        runner.gate = ai_core.AiCoreGate(bridge, banner=runner.hud, check=no_link, log=lambda _: None)
        await runner.handle(chat("status?"))
        now[0] = 101
        await runner.handle({"id": 2, "type": "watch", "text": "Suit oxygen low", "context": {}, "data": {}})
        assert runner.hud.state == "lost"
        now[0] = 105.5
        await runner.hud.tick()
        assert runner.hud.state == "lost"
        now[0] = 106
        await runner.hud.tick()
    assert banners(game) == ["Thinking", "COMMS LOST — NO LINK TO [AI-CORE]", "Listening"]
    lost = next(e for m, p in game.calls if m == "overlay.set" for e in p["elements"] if e["text"].startswith("COMMS"))
    assert lost["ttl"] == CommsBanner.LOST_TTL


async def test_a_chat_turn_during_the_spoken_reply_keeps_answering_up_and_the_radio_busy():
    playing, finish = asyncio.Event(), asyncio.Event()

    class SlowPlayer(FakePlayer):
        async def play(self, samples, rate):
            playing.set()
            await finish.wait()
            await super().play(samples, rate)

    async with FakeGame(handlers()) as game:
        call = make_call(game, FakeBrain("Copy."))
        call.player, call.ptt.held = SlowPlayer(), False
        reply = asyncio.create_task(call.on_press())
        await asyncio.wait_for(playing.wait(), 5)
        await call.runner.handle(chat("typed while it talks"))  # a whole chat turn, mid-reply
        await call.runner.handle({"id": 2, "type": "watch", "text": "Suit oxygen low", "context": {}, "data": {}})
        assert call.banner.state == "answering" and banners(game)[-1] == "Answering"
        assert not call.runner.turn_lock.locked() and call.channel_idle() is False  # no worker news over it
        finish.set()
        await reply
    assert banners(game) == ["Listening", "Thinking", "Answering", "Listening"]
    assert call.channel_idle()


async def test_voice_waits_for_a_chat_turn_in_progress():
    order = []

    class SlowBrain(FakeBrain):
        async def ask(self, text, progress=None):
            order.append(("start", text.rsplit("\n", 1)[1]))
            await asyncio.sleep(0.2)
            order.append(("end", text.rsplit("\n", 1)[1]))
            return Turn("ok")

    brain = SlowBrain()
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain)
        chat_turn = asyncio.create_task(call.runner.handle(chat("typed")))
        await asyncio.sleep(0.05)
        await call.on_press()
        await chat_turn
    assert order == [("start", "typed"), ("end", "typed"), ("start", "status of the hab?"), ("end", "status of the hab?")]


async def test_the_call_loop_survives_errors_and_cleans_up():
    class BrokenSpeaker(FakeSpeaker):
        async def synthesize(self, text):
            raise RuntimeError("TTS down")

    logged = []
    async with FakeGame(handlers()) as game:
        call = make_call(game, FakeBrain("Hello."))
        call.tts, call.log = BrokenSpeaker(), logged.append
        task = asyncio.create_task(call.run())
        await call.ptt.presses.put(True)
        await call.ptt.presses.put(True)
        for _ in range(100):
            if logged.count("! Voice: TTS down") >= 2:
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert logged.count("! Voice: TTS down") == 2 and chats(game) == []
    assert "Answering" not in banners(game) and banners(game)[-2] == "Listening"
    assert call.ptt.started and call.ptt.stopped and call.recorder.opened and call.recorder.closed
    assert banners(game)[-1] == "-"  # removed when the call loop ends


async def test_a_tap_of_the_key_with_no_link_plays_no_static():
    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, gate=lost_gate)
        await call.on_press()  # released at once: typing a 'v' somewhere
    assert call.player.played == [] and banners(game) == [] and brain.asked == []
    assert not call.recorder.recording


async def test_the_clip_ends_at_key_up_even_while_the_link_check_is_pending():
    class HeldPtt(FakePtt):
        def __init__(self):
            super().__init__()
            self.released = asyncio.Event()

        async def wait_release(self):
            await self.released.wait()

    checking = asyncio.Event()
    answer: asyncio.Future = asyncio.get_running_loop().create_future()

    def slow_gate(bridge, banner, call):
        async def slow(bridge, tag):
            checking.set()
            return await answer

        return ai_core.AiCoreGate(bridge, banner=banner, static=call.play_static, check=slow)

    brain = FakeBrain("Copy.")
    async with FakeGame(handlers()) as game:
        rec = voice.Recorder(sd=FakeSD())
        rec.rate = 1000
        call = make_call(game, brain, recorder=rec, gate=slow_gate)
        call.ptt = HeldPtt()
        rec.feed(np.full((500, 1), 0.9, dtype=np.float32))  # before the key went down
        task = asyncio.create_task(call.on_press())
        await checking.wait()
        rec.feed(np.full((500, 1), 0.5, dtype=np.float32), at=time.monotonic())  # while held
        call.ptt.released.set()
        await asyncio.sleep(0.05)
        rec.feed(np.full((500, 1), 0.1, dtype=np.float32))  # after key-up, the check still pending
        answer.set_result(ai_core.Link(True, "antenna link to Mars Hab", via="antenna"))
        await task
    clip, = call.stt.clips
    with wave.open(io.BytesIO(clip)) as w:
        samples = voice.pcm16_to_float(w.readframes(w.getnframes()))
    assert len(samples) == 500 and np.allclose(samples, 0.5, atol=1e-3)


async def test_a_link_lost_during_transcription_never_reaches_claude():
    links = iter([True, False])

    def dropping_gate(bridge, banner, call):
        async def check(bridge, tag):
            if next(links):
                return ai_core.Link(True, "antenna link", via="antenna")
            return ai_core.Link(False, "out of antenna range of Mars Hab")

        return ai_core.AiCoreGate(bridge, banner=banner, static=call.play_static, check=check)

    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, gate=dropping_gate)
        await call.on_press()
    assert brain.asked == [] and call.tts.said == [] and len(call.stt.clips) == 1
    assert banners(game)[-1] == "COMMS LOST — NO LINK TO [AI-CORE]"
    (samples, rate), = call.player.played  # the dead-channel static
    assert samples > voice.TTS_RATE


async def test_a_failed_transcription_is_reported_in_game_without_details():
    class BrokenTranscriber(FakeTranscriber):
        async def transcribe(self, wav):
            raise RuntimeError("Incorrect API key provided: sk-ab***cd")

    logged = []
    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, stt=BrokenTranscriber())
        call.log = logged.append
        await call.on_press()
        quiet = chats(game)
        call.echo_chat = True
        await call.on_press()
    assert brain.asked == [] and banners(game)[-1] == "Listening"
    assert quiet == []  # HUD and terminal only by default
    assert chats(game) == [("Hab AI", "[Voice: couldn't transcribe, check the terminal]")]  # --voice-echo-chat
    assert any("Incorrect API key" in line for line in logged)


async def test_a_microphone_that_will_not_open_leaves_chat_running():
    class DeadMic(FakeRecorder):
        def open(self):
            raise OSError("Error opening InputStream: Invalid device")

    logged = []
    brain = FakeBrain("Hydrogen is at 80%.")
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, recorder=DeadMic())
        call.runner.log = logged.append
        task = asyncio.create_task(run_all(call.runner, call))
        call.runner.queue.put_nowait(chat("fuel?"))
        for _ in range(100):
            if chats(game):
                break
            await asyncio.sleep(0.02)
        assert not task.done()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert chats(game) == [("Hab AI", "Hydrogen is at 80%.")]
    assert call.ptt.started and call.ptt.stopped
    assert any(line.startswith("! Voice calls stopped: Error opening InputStream") for line in logged)


async def test_chat_without_a_link_still_answers_when_the_speaker_is_gone():
    async def unplugged():
        raise OSError("Device unavailable")

    async def no_link(bridge, tag):
        return ai_core.Link(False, "out of antenna range of Mars Hab")

    async with FakeGame(handlers()) as game:
        bridge = Bridge(port=game.port, token=TOKEN)
        runner = runner_for(bridge)
        runner.gate = ai_core.AiCoreGate(bridge, banner=runner.hud, static=unplugged, check=no_link,
                                         log=lambda _: None)
        await runner.handle(chat("status?"))
    assert chats(game) == [("Hab AI", "[No signal: out of antenna range of Mars Hab]")]
    assert banners(game) == ["Thinking", "COMMS LOST — NO LINK TO [AI-CORE]"]


async def test_core_gating_without_voice_plays_static_on_the_output_device():
    sd = FakeSD()
    play = voice.static_player("sonar", sd)
    await play()
    (frames, rate, device), = sd.played
    assert device == 2 and rate == 48000 and len(frames) > 48000


async def test_audio_captured_after_the_physical_key_up_is_trimmed():
    now = [100.0]
    rec = voice.Recorder(sd=FakeSD(), clock=lambda: now[0])
    rec.rate = 1000
    ptt = voice.PushToTalk("v", clock=lambda: now[0])
    ptt._loop = asyncio.get_running_loop()
    ptt.held = True
    call = voice.VoiceCall(runner_for(), ptt, rec, FakePlayer(), FakeTranscriber(), FakeSpeaker(), CommsBanner(None),
                           log=lambda _: None)
    rec.start()
    release = asyncio.ensure_future(call._record_until_release())
    await asyncio.sleep(0)
    rec.feed(np.full((500, 1), 0.5, dtype=np.float32), at=100.0)  # spoken while held: 100.0 .. 100.5
    now[0] = 100.4
    hook = threading.Thread(target=ptt.set_held, args=(False,))  # key-up at 100.4, from the hook's thread
    hook.start()
    hook.join()
    # the mic callback runs after the key-up, before asyncio has handled it
    rec.feed(np.full((100, 1), 0.1, dtype=np.float32), at=100.5)
    assert not release.done()
    samples, released = await asyncio.wait_for(release, 1)
    assert released == 100.4
    assert len(samples) == 400 and np.allclose(samples, 0.5)


async def test_a_brief_tap_is_not_a_call_even_when_the_failed_link_check_is_slow():
    class TapPtt(FakePtt):
        async def wait_release(self):
            return self.pressed + 0.05  # the key went up 50 ms after it went down

    def slow_lost_gate(bridge, banner, call):
        async def slow(bridge, tag):
            await asyncio.sleep(0.4)
            return ai_core.Link(False, "out of antenna range of Mars Hab")

        return ai_core.AiCoreGate(bridge, banner=banner, static=call.play_static, check=slow)

    async with FakeGame(handlers()) as game:
        call = make_call(game, gate=slow_lost_gate)
        call.ptt = TapPtt()
        call.ptt.pressed = time.monotonic()
        await call.on_press(call.ptt.pressed)
    assert call.player.played == [] and "COMMS LOST — NO LINK TO [AI-CORE]" not in banners(game)


async def test_a_link_lost_during_the_hud_update_never_reaches_claude():
    def dropping_gate(bridge, banner, call):
        async def check(bridge, tag):
            # The world unloads while the Thinking line is drawn: the check after it must see that.
            hud_drawn = "Thinking" in banners(game)
            if not hud_drawn:
                return ai_core.Link(True, "antenna link", via="antenna")
            return ai_core.Link(False, "no link to the game (No world is loaded)")

        return ai_core.AiCoreGate(bridge, banner=banner, static=call.play_static, check=check)

    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, gate=dropping_gate)
        await call.on_press()
    assert brain.asked == [] and call.tts.said == []
    assert banners(game)[-1] == "COMMS LOST — NO LINK TO [AI-CORE]"


async def test_audio_captured_before_the_physical_key_down_is_trimmed():
    now = [100.0]
    rec = voice.Recorder(sd=FakeSD(), clock=lambda: now[0])
    rec.rate = 1000
    stamp = SimpleNamespace(currentTime=5.5, inputBufferAdcTime=5.0)  # captured 0.5 s before delivery
    rec.start(since=100.1)  # the key went down at 100.1
    now[0] = 100.5
    # one callback straddles key-down: 100 frames from before it, 400 while held
    rec._callback(np.full((500, 1), 0.5, dtype=np.float32), 500, stamp, None)
    clip = rec.stop()
    assert len(clip) == 400


async def test_mme_zero_timestamps_keep_every_buffer_of_a_held_clip():
    now = [100.0]
    rec = voice.Recorder(sd=FakeSD(), clock=lambda: now[0])
    rec.rate = 1000
    zero = SimpleNamespace(currentTime=0.0, inputBufferAdcTime=0.0)  # input-only MME
    rec.start(since=100.0)
    for i in range(4):  # a 400 ms hold, four 100-frame buffers delivered as each one fills
        now[0] = 100.0 + 0.1 * (i + 1)
        rec._callback(np.full((100, 1), 0.5, dtype=np.float32), 100, zero, None)
    now[0] = 100.41
    clip = rec.stop(until=100.4)  # key-up after the last buffer filled
    assert len(clip) == 400


async def test_a_tap_whose_key_up_is_still_queued_plays_no_static():
    ptt = voice.PushToTalk("v")
    ptt._loop = asyncio.get_running_loop()
    ptt.held = True

    def slow_lost_gate(bridge, banner, call):
        async def slow(bridge, tag):
            # the key goes up at once (a tap), from the hook's thread, while the check is running
            hook = threading.Thread(target=ptt.set_held, args=(False,))
            hook.start()
            hook.join()
            time.sleep(0.15)  # the loop is stalled past the minimum hold before the queued key-up is handled
            return ai_core.Link(False, "out of antenna range of Mars Hab")

        return ai_core.AiCoreGate(bridge, banner=banner, static=call.play_static, check=slow)

    async with FakeGame(handlers()) as game:
        call = make_call(game, gate=slow_lost_gate)
        call.ptt, call.min_seconds = ptt, 0.1
        await call.on_press(time.monotonic())
    assert call.player.played == [] and "COMMS LOST — NO LINK TO [AI-CORE]" not in banners(game)


async def test_chat_that_loses_its_link_during_the_hud_update_gets_the_lost_comms_signal():
    brain = FakeBrain()
    played = []

    async def static():
        played.append(True)

    async def check(bridge, tag):
        hud_drawn = "Thinking" in banners(game)
        if not hud_drawn:
            return ai_core.Link(True, "antenna link", via="antenna")
        return ai_core.Link(False, "out of antenna range of Mars Hab")

    async with FakeGame(handlers()) as game:
        bridge = Bridge(port=game.port, token=TOKEN)
        runner = runner_for(bridge, brain)
        runner.gate = ai_core.AiCoreGate(bridge, banner=runner.hud, static=static, check=check)
        await runner.handle(chat("status?"))
    assert brain.asked == [] and played == [True]
    assert chats(game) == [("Hab AI", "[No signal: out of antenna range of Mars Hab]")]
    assert banners(game)[-1] == "COMMS LOST — NO LINK TO [AI-CORE]"


async def untimed_call_clip(lag: float) -> np.ndarray:
    """The transcribed clip of a press at 101.05 on an input-only MME mic (zero timestamps) whose 50 ms buffers
    all reach the callback `lag` late. Pre-press audio is 0.1, held audio 0.5."""
    now = [100.0]
    sd = FakeSD()
    rec = voice.Recorder(sd=sd, clock=lambda: now[0])
    sd.devices[0]["default_samplerate"] = 1000.0
    zero = SimpleNamespace(currentTime=0.0, inputBufferAdcTime=0.0)

    def deliver(at, value, stream=None):
        now[0] = at
        (stream or sd.streams[-1]).callback(np.full((50, 1), value, dtype=np.float32), 50, zero, None)

    rec.open()
    for i in range(21):  # the mic has been open a second; buffer i holds 100.00+0.05i .. 100.05+0.05i
        deliver(100.05 + 0.05 * i + lag, 0.1)
    first = sd.streams[-1]

    class HeldPtt(FakePtt):
        async def wait_release(self):
            assert len(sd.streams) == 2 and not first.active  # key-down reopened the untimed stream
            deliver(101.06 + lag, 0.1, first)  # a stray callback from the closed stream is ignored
            for i in range(10):  # 500 ms of held audio from the fresh stream
                deliver(101.1 + 0.05 * i + lag, 0.5)

    stt = FakeTranscriber()
    async with FakeGame(handlers()) as game:
        call = make_call(game, stt=stt, recorder=rec)
        call.ptt = HeldPtt()
        await call.on_press(101.05)
    wav, = stt.clips
    with wave.open(io.BytesIO(wav)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16) / 32767


@pytest.mark.parametrize("lag", [0.0, 0.04])
async def test_untimed_buffers_from_before_key_down_stay_out_of_the_transcription(lag):
    samples = await untimed_call_clip(lag)
    assert len(samples) == 500 and np.allclose(samples, 0.5, atol=1e-3)


async def test_a_press_before_the_first_mic_callback_sends_no_pre_press_audio():
    """The mic opened 30 ms before key-down and its first 50 ms buffer (zero timestamps) arrives 40 ms late:
    timestamp support is still unknown at the press, so the stream is reopened then."""
    now = [100.0]
    sd = FakeSD()
    rec = voice.Recorder(sd=sd, clock=lambda: now[0])
    sd.devices[0]["default_samplerate"] = 1000.0
    zero = SimpleNamespace(currentTime=0.0, inputBufferAdcTime=0.0)

    def deliver(at, value, stream):
        now[0] = at
        stream.callback(np.full((50, 1), value, dtype=np.float32), 50, zero, None)

    rec.open()
    first = sd.streams[-1]

    class HeldPtt(FakePtt):
        async def wait_release(self):
            assert len(sd.streams) == 2 and not first.active  # key-down reopened the unproven stream
            deliver(100.09, 0.1, first)  # the old stream's first buffer, 30 ms of it from before the press
            for i in range(10):  # 500 ms of held audio from the fresh stream
                deliver(100.08 + 0.05 * i + 0.04, 0.5, sd.streams[-1])

    stt = FakeTranscriber()
    async with FakeGame(handlers()) as game:
        call = make_call(game, stt=stt, recorder=rec)
        call.ptt = HeldPtt()
        await call.on_press(100.03)
    wav, = stt.clips
    with wave.open(io.BytesIO(wav)) as w:
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16) / 32767
    assert len(samples) == 500 and np.allclose(samples, 0.5, atol=1e-3)


async def test_a_timed_stream_is_kept_open_at_key_down():
    sd = FakeSD()
    rec = voice.Recorder(sd=sd, clock=lambda: 100.0)
    rec.open()
    sd.streams[-1].callback(np.zeros((50, 1), dtype=np.float32), 50,
                            SimpleNamespace(currentTime=5.5, inputBufferAdcTime=5.4), None)
    rec.start(since=100.0)
    assert len(sd.streams) == 1 and sd.streams[0].active


async def test_key_down_reopens_the_stream_off_the_event_loop():
    loop_thread = threading.get_ident()
    sd = FakeSD()
    rec = voice.Recorder(sd=sd)
    rec.untimed = True
    rec.open()
    threads = []
    real_open = rec.open

    def open_():
        threads.append(threading.get_ident())
        real_open()

    rec.open = open_
    async with FakeGame(handlers()) as game:
        call = make_call(game, recorder=rec)
        await call.on_press()
    assert threads and loop_thread not in threads


def test_a_failed_key_down_reopen_is_retried_at_the_next_press():
    sd = FakeSD()
    rec = voice.Recorder(sd=sd, clock=lambda: 100.0)
    rec.open()  # no callback yet: timestamp support unknown, so key-down reopens
    real = sd.InputStream
    sd.InputStream = lambda **kw: (_ for _ in ()).throw(OSError("device busy"))
    with pytest.raises(OSError):
        rec.start(since=100.0)
    rec.stop()
    assert rec.stream is None
    sd.InputStream = real  # the device is back
    rec.start(since=99.0)
    assert len(sd.streams) == 2 and sd.streams[-1].active
    sd.streams[-1].callback(np.full((50, 1), 0.5, dtype=np.float32), 50,
                            SimpleNamespace(currentTime=5.5, inputBufferAdcTime=5.45), None)
    assert len(rec.stop()) == 50


async def test_shutdown_waits_for_a_key_down_reopen_in_progress():
    sd = FakeSD()
    rec = voice.Recorder(sd=sd)
    rec.untimed = True
    entered, resume = threading.Event(), threading.Event()
    real = sd.InputStream

    def slow_stream(**kw):
        if len(sd.streams) == 1:  # the key-down reopen: the driver is slow
            entered.set()
            resume.wait(5)
        return real(**kw)

    sd.InputStream = slow_stream
    async with FakeGame(handlers()) as game:
        call = make_call(game, recorder=rec)
        call.ptt = FakePtt()
        task = asyncio.create_task(call.run())
        while not sd.streams:
            await asyncio.sleep(0.01)
        await call.ptt.presses.put(True)
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()  # shutdown waits for the worker instead of closing under it
        resume.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert len(sd.streams) == 2 and not any(s.active for s in sd.streams) and rec.stream is None


async def test_two_queued_taps_are_each_judged_by_their_own_key_up():
    ptt = voice.PushToTalk("v")
    ptt._loop = asyncio.get_running_loop()
    ptt.held = True

    def taps():
        ptt.set_held(False)  # the first tap ends at once
        time.sleep(0.4)
        ptt.set_held(True)  # a second tap, 400 ms later
        time.sleep(0.05)
        ptt.set_held(False)

    def slow_lost_gate(bridge, banner, call):
        async def slow(bridge, tag):
            hook = threading.Thread(target=taps)  # the event loop is stalled while the hook sees both taps
            hook.start()
            hook.join()
            return ai_core.Link(False, "out of antenna range of Mars Hab")

        return ai_core.AiCoreGate(bridge, banner=banner, static=call.play_static, check=slow)

    async with FakeGame(handlers()) as game:
        call = make_call(game, gate=slow_lost_gate)
        call.ptt, call.min_seconds = ptt, 0.3
        await call.on_press(time.monotonic())
    assert call.player.played == [] and "COMMS LOST — NO LINK TO [AI-CORE]" not in banners(game)


# ------------------------------------------------------------------------------------------- latency polish

def test_trim_silence_keeps_the_speech_with_padding():
    speech = tone(300, RATE, 0.5)
    clip = np.concatenate([np.zeros(RATE), speech, np.zeros(RATE)]) + np.float32(0.001)  # quiet mic hiss
    trimmed = voice.trim_silence(clip, RATE)
    pad = int(RATE * voice.SILENCE_PAD_SECONDS)
    assert len(speech) + 2 * pad - 2 * RATE // 100 <= len(trimmed) <= len(speech) + 2 * pad + RATE // 100
    assert len(voice.trim_silence(np.full(RATE, 0.001, np.float32), RATE)) == 0  # only silence: nothing
    assert len(voice.trim_silence(speech, RATE)) == len(speech)  # nothing to trim


class PaddedRecorder(FakeRecorder):
    def __init__(self, speech_seconds: float = 0.5, silence_seconds: float = 1.0):
        super().__init__()
        self.speech, self.silence = speech_seconds, silence_seconds

    def stop(self, until=None):
        self.recording = False
        quiet = np.zeros(int(RATE * self.silence), np.float32)
        speech = tone(300, RATE, self.speech) if self.speech else np.zeros(0, np.float32)
        return np.concatenate([quiet, speech, quiet])


async def test_silence_is_trimmed_before_transcription():
    async with FakeGame(handlers()) as game:
        call = make_call(game, recorder=PaddedRecorder())
        await call.on_press()
    wav, = call.stt.clips
    with wave.open(io.BytesIO(wav)) as w:
        seconds = w.getnframes() / w.getframerate()
    assert 0.5 <= seconds <= 0.5 + 2 * voice.SILENCE_PAD_SECONDS + 0.02  # not the 2.5 s that was recorded


async def test_a_silent_hold_is_a_stray_tap():
    brain = FakeBrain()
    async with FakeGame(handlers()) as game:
        call = make_call(game, brain, recorder=PaddedRecorder(speech_seconds=0))
        await call.on_press()
    assert call.stt.clips == [] and brain.asked == [] and call.player.played == []
    assert banners(game) == ["Listening"]


def test_radio_fx_streams_chunk_by_chunk_like_the_whole_buffer():
    x = tone(700, 24000, 0.6) + tone(1800, 24000, 0.6, 0.2)
    whole = voice.radio_fx(x, 24000, seed=4)
    fx = voice.RadioFX(24000, seed=4)
    pieces = [fx.start()]
    for size in (1, 37, 2400, 191, 5000, 200):  # odd sizes, smaller and bigger than the comb delay and filter
        pieces.append(fx.process(x[:size]))
        x = x[size:]
    pieces += [fx.process(x), fx.finish()]
    streamed = np.concatenate(pieces)
    assert len(streamed) == len(whole) and np.allclose(streamed, whole, atol=1e-5)


def test_radio_fx_stream_stays_finite_and_under_the_level_cap():
    rate = 24000
    rng = np.random.default_rng(7)
    loud = np.concatenate([tone(300, rate, 0.4, 1.0), tone(4000, rate, 0.4, 1.0) * 3,
                           rng.uniform(-2, 2, rate // 2).astype(np.float32)])
    fx = voice.RadioFX(rate, seed=7)
    pieces, rest = [fx.start()], loud
    for size in (5, 1200, 333, 4800, 17):
        pieces.append(fx.process(rest[:size]))
        rest = rest[size:]
    pieces += [fx.process(rest), fx.finish()]
    out = np.concatenate(pieces)
    assert np.all(np.isfinite(out)) and float(np.max(np.abs(out))) <= voice.RadioFX.LEVEL + 1e-6
    # no seams: a steady tone cut into chunks has no jump bigger than the tone's own slope
    fx = voice.RadioFX(rate)
    x = tone(440, rate, 1.0, 0.4)
    smooth = np.concatenate([fx.process(x[i:i + 777]) for i in range(0, len(x), 777)])[rate // 10:]
    whole = voice.RadioFX(rate).process(x)[rate // 10:]
    assert np.allclose(smooth, whole, atol=1e-5)


def test_radio_fx_has_a_robotic_sheen_but_keeps_the_voice():
    rate = 24000
    x = tone(1000, rate, 1.0, 0.4)
    fx = voice.RadioFX(rate, seed=2)
    out = fx.process(x)[rate // 4:]  # past the filters' start-up
    spectrum = np.abs(np.fft.rfft(out))
    freqs = np.fft.rfftfreq(len(out), 1 / rate)

    def peak(f: float) -> float:
        return float(spectrum[(freqs > f - 5) & (freqs < f + 5)].max())

    main = peak(1000)
    sidebands = max(peak(1000 - voice.RadioFX.SHIMMER_HZ), peak(1000 + voice.RadioFX.SHIMMER_HZ))
    assert 0.02 * main < sidebands < 0.2 * main  # a subtle ring-mod shimmer, the tone still dominates
    assert float(np.max(np.abs(out))) <= voice.RadioFX.LEVEL + 1e-6
    # the comb's metallic resonance: an impulse rings again one comb delay later
    impulse = np.zeros(rate // 10, np.float32)
    impulse[0] = 1.0
    ring = voice.RadioFX(rate)._comb_filter(impulse)
    delay = int(round(rate * voice.RadioFX.COMB_SECONDS))
    assert ring[delay] > 0.1 and ring[delay - 1] == 0


def test_stream_resampler_matches_a_whole_buffer_resample():
    x = tone(440, 24000, 0.3)
    resampler = voice.StreamResampler(24000, 48000)
    pieces, rest = [], x
    for size in (100, 1, 999, 3000):
        pieces.append(resampler(rest[:size]))
        rest = rest[size:]
    pieces.append(resampler(rest))
    streamed = np.concatenate(pieces)
    expected = np.interp(np.arange(len(streamed)) * 0.5, np.arange(len(x)), x)
    assert abs(len(streamed) - 2 * len(x)) <= 2 and np.allclose(streamed, expected, atol=1e-6)


class FakeOutputStream:
    """A callback-mode output device: a thread pulls BLOCK frames every 10 ms (10x real time) while started.
    Like WDM-KS it refuses blocking streams; like PortAudio, stop/abort return only once the callback is done."""

    BLOCK = 4800

    def __init__(self, sd, callback=None, **kwargs):
        if callback is None:
            raise RuntimeError("Blocking API not supported yet")  # what WDM-KS says to a blocking stream
        self.callback, self.kwargs, self.events, self.blocks = callback, kwargs, [], []
        self.closed, self.misuse = False, []
        self.stall_after: int | None = sd.stall_after.pop(0) if sd.stall_after else None  # blocks, then hang
        self.first_callback_delay = sd.first_callback_delay
        self.stall_inactive = sd.stall_inactive  # when stalled, report active=False (else stay "active", silent)
        self._running = threading.Event()
        self._thread: threading.Thread | None = None
        sd.outputs.append(self)

    def _device(self):
        time.sleep(self.first_callback_delay)
        while self._running.is_set():
            if self.closed:
                self.misuse.append("callback after close")
            if self.stall_after is not None and len(self.blocks) >= self.stall_after:
                time.sleep(0.01)  # the device stopped asking for audio
                continue
            buf = np.full((self.BLOCK, self.kwargs["channels"]), np.nan, dtype=np.float32)
            self.callback(buf, self.BLOCK, None, None)
            self.blocks.append(buf.copy())
            time.sleep(0.01)

    def start(self):
        self.events.append("start")
        self._running.set()
        self._thread = threading.Thread(target=self._device, daemon=True)
        self._thread.start()

    def _halt(self, event):
        self._running.clear()
        if self._thread is not None:
            self._thread.join()
        self.events.append(event)

    @property
    def active(self):
        stalled = self.stall_after is not None and len(self.blocks) >= self.stall_after
        return self._running.is_set() and not (stalled and self.stall_inactive)

    def stop(self):
        self._halt("stop")

    def abort(self):
        self._halt("abort")

    def close(self):
        if self._running.is_set():
            self.misuse.append("closed while running")
        self.closed = True
        self.events.append("close")

    def played(self) -> np.ndarray:
        blocks = list(self.blocks)
        return np.concatenate(blocks) if blocks else np.zeros((0, self.kwargs["channels"]), np.float32)

    def voiced(self) -> int:
        """Frames of sound so far (not the silence the callback fills gaps with)."""
        return int(np.count_nonzero(np.abs(self.played()[:, 0]) > 1e-4))


class StreamingSD(FakeSD):
    def __init__(self):
        super().__init__()
        self.outputs: list[FakeOutputStream] = []
        self.stall_after: list[int | None] = []  # per stream opened, in order
        self.stall_inactive = False
        self.first_callback_delay = 0.0

    def OutputStream(self, **kwargs):  # noqa: N802
        return FakeOutputStream(self, **kwargs)


class StreamingOpenAI(FakeOpenAI):
    """speech.with_streaming_response.create, yielding PCM in uneven (odd-length) pieces; with `gate`, everything
    after the first piece waits for it (still being generated). `fail` raises after the last piece."""

    def __init__(self, pieces: list[bytes], gate: asyncio.Event | None = None, fail: Exception | None = None):
        super().__init__()
        self.pieces, self.gate, self.fail, self.sent = pieces, gate, fail, 0
        client = self

        class Response:
            async def iter_bytes(self, chunk_size=None):
                client.calls.append(("chunk_size", chunk_size))
                for i, piece in enumerate(client.pieces):
                    if i == 1 and client.gate is not None:
                        await client.gate.wait()
                    client.sent += 1
                    yield piece
                if client.fail is not None:
                    raise client.fail

        @contextlib.asynccontextmanager
        async def create(**params):
            self.calls.append(("tts-stream", params))
            yield Response()

        self.audio.speech.with_streaming_response = SimpleNamespace(create=create)


async def test_openai_tts_streams_pcm_chunks():
    pcm = (np.arange(1000, dtype="<i2") * 7).tobytes()
    client = StreamingOpenAI([pcm[:333], pcm[333:1001], pcm[1001:]])
    chunks = [c async for c in voice.OpenAISpeaker(client).stream("Copy.")]
    assert all(len(c) for c in chunks) and np.allclose(np.concatenate(chunks), voice.pcm16_to_float(pcm))
    (_, params), (_, size) = client.calls
    assert params["response_format"] == "pcm" and params["voice"] == "onyx" and params["input"] == "Copy."
    assert size == voice.STREAM_CHUNK_BYTES


def streaming_call(game, sd, client, fx=True, echo=False):
    bridge = Bridge(port=game.port, token=TOKEN)
    runner = runner_for(bridge, FakeBrain("Copy that."))
    return voice.VoiceCall(runner, FakePtt(), FakeRecorder(),
                           voice.Player(1, sd), FakeTranscriber(), voice.OpenAISpeaker(client), runner.hud,
                           radio_effect=fx, log=lambda _: None, echo_chat=echo)




async def wait_for(condition, tries: int = 300) -> None:
    for _ in range(tries):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never came true")


# The opening click and gap at 48 kHz: anything voiced beyond this is the reply itself.
CLICK_FRAMES = int(48000 * 0.07)


async def test_streamed_reply_starts_playing_before_the_tts_finishes():
    sd = StreamingSD()
    pcm = (tone(500, 24000, 0.3) * 32767).astype("<i2").tobytes()
    gate = asyncio.Event()
    client = StreamingOpenAI([pcm[:4801], pcm[4801:]], gate)
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, client)
        task = asyncio.create_task(call.on_press())
        await wait_for(lambda: sd.outputs and sd.outputs[0].voiced() > CLICK_FRAMES + 2000)
        out, = sd.outputs
        assert client.sent == 1  # the first chunk is already playing while the rest is generated
        await wait_for(lambda: banners(game)[-1:] == ["Answering"])  # up for the whole reply
        gate.set()
        await task
    assert out.kwargs["samplerate"] == 48000 and out.kwargs["channels"] == 2 and out.kwargs["device"] == 1
    assert out.events == ["start", "stop", "close"] and out.misuse == []  # drained, then closed
    frames = out.played()
    assert not np.isnan(frames).any()  # every callback buffer filled, silence where audio hadn't arrived
    assert out.voiced() > len(pcm)  # the voice at 48 kHz (2 x samples) plus the squelch clicks
    assert frames.shape[1] == 2 and float(np.max(np.abs(frames))) <= 0.81
    assert sd.played == [] and chats(game) == [] and banners(game)[-1] == "Listening"


async def test_streamed_reply_without_radio_fx_plays_the_clean_audio():
    sd = StreamingSD()
    pcm = (tone(500, 24000, 0.1, 0.25) * 32767).astype("<i2").tobytes()
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, StreamingOpenAI([pcm]), fx=False, echo=True)
        await call.on_press()
    played = np.trim_zeros(sd.outputs[0].played()[:, 0])
    assert abs(len(played) - len(pcm)) <= 4  # just the voice, resampled to 48 kHz: no clicks
    assert float(np.max(np.abs(played))) == pytest.approx(0.25, abs=0.01)
    assert chats(game) == [("Hab AI", "Copy that.")]  # --voice-echo-chat


async def test_a_slow_hud_update_does_not_hold_back_the_first_audio():
    sd = StreamingSD()
    pcm = (tone(500, 24000, 0.3) * 32767).astype("<i2").tobytes()
    gate, hud = asyncio.Event(), asyncio.Event()
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, StreamingOpenAI([pcm[:4801], pcm[4801:]], gate))
        real_draw = call.banner.draw

        async def draw():
            if call.banner.state == "answering":
                await hud.wait()  # the game is busy: the overlay RPC hangs
            await real_draw()

        call.banner.draw = draw
        task = asyncio.create_task(call.on_press())
        await wait_for(lambda: sd.outputs and sd.outputs[0].voiced() > CLICK_FRAMES + 2000)
        assert "Answering" not in banners(game)  # audio is out while the HUD update is pending
        hud.set()
        gate.set()
        await task
    assert banners(game)[-2:] == ["Answering", "Listening"]  # shown, then back to Listening: never left up


async def test_cancelling_playback_stops_the_device_before_closing_it():
    sd = StreamingSD()
    pcm = (tone(500, 24000, 0.3) * 32767).astype("<i2").tobytes()
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, StreamingOpenAI([pcm[:4801], pcm[4801:]], asyncio.Event()))  # never ends
        task = asyncio.create_task(call.speak("Copy that."))
        await wait_for(lambda: sd.outputs and sd.outputs[0].voiced() > CLICK_FRAMES)
        task.cancel()  # Ctrl+C mid-reply
        with contextlib.suppress(asyncio.CancelledError):
            await task
    out, = sd.outputs
    assert out.events == ["start", "abort", "close"] and out.misuse == []
    assert banners(game)[-1] == "Listening"


async def test_cancelling_while_the_device_opens_still_closes_it():
    sd = StreamingSD()
    entered, resume = threading.Event(), threading.Event()
    real = sd.OutputStream

    def slow_open(**kwargs):
        entered.set()
        resume.wait(5)  # the driver takes its time
        return real(**kwargs)

    sd.OutputStream = slow_open
    pcm = (tone(500, 24000, 0.3) * 32767).astype("<i2").tobytes()
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, StreamingOpenAI([pcm]))
        task = asyncio.create_task(call.speak("Copy that."))
        await asyncio.to_thread(entered.wait, 5)
        await asyncio.sleep(0.05)  # the first chunk is in, waiting for the device
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()  # cleanup waits for the stream that's still opening
        resume.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    out, = sd.outputs
    assert out.events == ["start", "abort", "close"] and out.misuse == []


async def test_a_tts_stream_that_fails_midway_aborts_playback():
    sd = StreamingSD()
    logged = []
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, StreamingOpenAI([bytes([0, 16]) * 1200], fail=RuntimeError("stream reset")))
        call.log = logged.append
        call.ptt.presses.put_nowait(True)
        task = asyncio.create_task(call.run())
        await wait_for(lambda: "! Voice: stream reset" in logged)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert logged.count("! Voice: stream reset") == 1 and chats(game) == []
    assert sd.outputs[0].events == ["start", "abort", "close"] and sd.outputs[0].misuse == []


async def test_shutdown_during_a_device_open_after_the_tts_failed_still_ends_the_call():
    sd = StreamingSD()
    entered, resume = threading.Event(), threading.Event()
    real = sd.OutputStream

    def slow_open(**kwargs):
        entered.set()
        resume.wait(5)
        return real(**kwargs)

    sd.OutputStream = slow_open
    logged = []
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, StreamingOpenAI([], fail=RuntimeError("tts down")))  # fails before audio
        call.log = logged.append
        call.ptt.presses.put_nowait(True)
        task = asyncio.create_task(call.run())
        await asyncio.to_thread(entered.wait, 5)
        await asyncio.sleep(0.05)  # the TTS error is in; cleanup waits for the device
        task.cancel()  # Ctrl+C
        await asyncio.sleep(0.05)
        resume.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)  # the call loop ends instead of waiting for another press
        assert task.done()
    out, = sd.outputs
    assert out.events == ["start", "abort", "close"] and out.misuse == []
    assert "! Voice: tts down" not in logged  # shutdown, not a voice error


@pytest.mark.parametrize("inactive", [False, True])
async def test_a_device_that_stops_mid_reply_is_reported_and_the_next_press_works(monkeypatch, inactive):
    monkeypatch.setattr(voice.PlaybackStream, "STALL_SECONDS", 0.2)
    monkeypatch.setattr(voice.PlaybackStream, "MAX_QUEUED_SECONDS", 0.2)  # the writer hits the queue limit
    sd = StreamingSD()
    sd.stall_after, sd.stall_inactive = [2, None], inactive  # the first stream hangs after 2 blocks
    pcm = (tone(500, 24000, 1.0) * 32767).astype("<i2").tobytes()
    pieces = [pcm[i:i + 4800] for i in range(0, len(pcm), 4800)]
    logged = []
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, StreamingOpenAI(pieces))
        call.log = logged.append
        call.ptt.presses.put_nowait(True)
        task = asyncio.create_task(call.run())
        await wait_for(lambda: any(line.startswith("! Voice: the output device stopped") for line in logged))
        await wait_for(lambda: banners(game)[-2:] == ["Answering", "Listening"])
        call.ptt.presses.put_nowait(True)  # the next turn plays
        await wait_for(lambda: len(sd.outputs) == 2 and sd.outputs[1].events[-1:] == ["close"])
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    first, second = sd.outputs
    assert first.events == ["start", "abort", "close"] and first.misuse == []
    assert second.events == ["start", "stop", "close"] and second.voiced() > len(pcm)


async def test_a_device_that_stops_while_draining_is_an_error_not_silence(monkeypatch):
    monkeypatch.setattr(voice.PlaybackStream, "STALL_SECONDS", 0.2)
    sd = StreamingSD()
    sd.stall_after = [1]
    pcm = (tone(500, 24000, 0.5) * 32767).astype("<i2").tobytes()  # all queued at once, then the drain waits
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, StreamingOpenAI([pcm]))
        with pytest.raises(voice.PlaybackError):
            await asyncio.wait_for(call.speak("Copy that."), 3)
    assert sd.outputs[0].events == ["start", "abort", "close"]


async def test_a_slow_device_open_is_not_a_stall(monkeypatch):
    monkeypatch.setattr(voice.PlaybackStream, "STALL_SECONDS", 0.2)
    sd = StreamingSD()
    sd.first_callback_delay = 0.03  # the first buffer is asked for 30 ms after start()
    real = sd.OutputStream

    def slow_open(**kwargs):
        time.sleep(0.3)  # longer than the stall interval
        return real(**kwargs)

    sd.OutputStream = slow_open
    pcm = (tone(500, 24000, 0.2) * 32767).astype("<i2").tobytes()  # short: queued at once, then the drain
    async with FakeGame(handlers()) as game:
        call = streaming_call(game, sd, StreamingOpenAI([pcm]))
        await asyncio.wait_for(call.speak("Copy that."), 3)
    out, = sd.outputs
    assert out.events == ["start", "stop", "close"] and out.voiced() > len(pcm)


async def test_a_link_that_drops_during_the_recovery_redraw_never_reaches_claude():
    brain = FakeBrain()
    link = {"down": True, "lost_drawn": False, "checks": 0}

    async def check(bridge, tag):
        link["checks"] += 1
        if link["down"]:
            return ai_core.Link(False, "out of antenna range of Mars Hab")
        return ai_core.Link(True, "antenna link", via="antenna")

    def overlay_set(p):
        for e in p["elements"]:
            if e["text"].startswith("COMMS LOST"):
                link["lost_drawn"] = True
            elif e["text"] == "Thinking" and link["lost_drawn"]:
                link["down"] = True  # the link drops while Thinking is drawn over COMMS LOST
        return {"set": [e["id"] for e in p["elements"]], "total": 1}

    h = handlers()
    h["overlay.set"] = overlay_set
    async with FakeGame(h) as game:
        bridge = Bridge(port=game.port, token=TOKEN)
        runner = runner_for(bridge, brain)
        runner.gate = ai_core.AiCoreGate(bridge, banner=runner.hud, check=check, log=lambda _: None)
        await runner.handle(chat("status?"))  # lost: COMMS LOST
        link["down"] = False  # back in range while COMMS LOST is still up
        await runner.handle(chat("status?"))  # linked, Thinking drawn (the link drops), checked again: lost
    assert brain.asked == [] and link["checks"] == 3
    assert banners(game) == ["Thinking", "COMMS LOST — NO LINK TO [AI-CORE]", "Thinking",
                             "COMMS LOST — NO LINK TO [AI-CORE]"]


async def test_comms_lost_during_a_long_reply_shows_its_full_fade_after_the_reply():
    now = [100.0]
    async with FakeGame(handlers()) as game:
        bridge = Bridge(port=game.port, token=TOKEN)
        hud = CommsBanner(bridge, clock=lambda: now[0])
        await hud.show("listening")
        hud.enter("answering")
        await hud.refresh()
        await hud.show("lost")  # a chat lost the link mid-reply
        now[0] = 110  # the reply plays on for 10 s
        await hud.tick()
        assert hud.state == "answering"
        hud.leave("answering")
        await hud.refresh()
        assert hud.state == "lost"
        now[0] = 115.9
        await hud.tick()
        assert hud.state == "lost"
        now[0] = 116
        await hud.tick()
    assert banners(game) == ["Listening", "Answering", "COMMS LOST — NO LINK TO [AI-CORE]", "Listening"]
    lost = next(e for m, p in game.calls if m == "overlay.set" for e in p["elements"] if e["text"].startswith("COMMS"))
    assert lost["ttl"] == CommsBanner.LOST_TTL


# ------------------------------------------------------------------------------------------- stuck PTT key


def stuck_ptt(**kw) -> tuple[voice.PushToTalk, list[float], list[str]]:
    now = [0.0]
    logs: list[str] = []
    ptt = voice.PushToTalk("v", clock=lambda: now[0], log=logs.append, **kw)
    return ptt, now, logs


async def test_a_missed_key_up_ends_the_hold_after_the_cap_and_frees_the_radio():
    ptt, now, logs = stuck_ptt(max_hold=60)
    ptt._loop = asyncio.get_running_loop()
    ptt.set_held(True)  # pressed at 0; the key-up never reaches the hook
    now[0] = 59.0
    assert ptt.held and not logs
    now[0] = 61.0
    assert ptt.held is False  # what channel_idle reads: worker news can go out again
    assert any("held for over 60 s" in line for line in logs)
    await asyncio.sleep(0)
    released = await asyncio.wait_for(ptt.wait_release(), 1)
    assert released == 60.0  # the clip ends at the cap, not whenever someone looked
    now[0] = 100.0
    ptt.set_held(True)  # a fresh press later still works
    assert ptt.held


async def test_after_the_cap_the_keys_own_auto_repeat_starts_no_new_hold():
    ptt, now, _ = stuck_ptt(max_hold=60)
    ptt._loop = asyncio.get_running_loop()
    ptt.set_held(True)
    for t in range(1, 61):  # really held down: the OS repeats key-down
        now[0] = float(t)
        ptt.set_held(True)
    now[0] = 60.5
    assert ptt.held is False  # capped
    now[0] = 60.53
    ptt.set_held(True)  # auto-repeat of the same hold
    assert ptt.held is False
    now[0] = 61.0
    ptt.set_held(False)  # finally let go
    now[0] = 62.0
    ptt.set_held(True)  # and pressed again: a new hold
    assert ptt.held


async def test_the_os_key_state_ends_a_hold_whose_key_up_was_missed():
    down = [True]
    ptt, now, logs = stuck_ptt(max_hold=60, key_state=lambda: down[0], poll=0.01)
    ptt._loop = asyncio.get_running_loop()
    ptt.set_held(True)
    waiting = asyncio.create_task(ptt.wait_release())
    await asyncio.sleep(0.05)
    assert not waiting.done()  # the key really is down
    down[0] = False  # up, but the hook never said so
    now[0] = 3.0
    assert await asyncio.wait_for(waiting, 1) == 3.0
    assert ptt.held is False and any("missed the 'v' key-up" in line for line in logs)


async def test_wait_release_returns_at_the_cap_on_its_own():
    ptt = voice.PushToTalk("v", max_hold=0.2, poll=0.02, log=lambda _: None)
    ptt._loop = asyncio.get_running_loop()
    ptt.set_held(True)
    pressed = ptt._pressed_at
    released = await asyncio.wait_for(ptt.wait_release(), 2)
    assert released == pytest.approx(pressed + 0.2)
    assert ptt.held is False


def test_a_normal_hold_is_untouched_by_the_guard():
    ptt, now, logs = stuck_ptt(max_hold=60, key_state=lambda: True)
    ptt.set_held(True)
    now[0] = 30.0
    assert ptt.held and ptt.check_stuck() is False
    ptt.set_held(False)
    assert ptt.held is False and not logs
