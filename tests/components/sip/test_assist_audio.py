"""SIP Assist speech boundaries and RTP playback echo regressions."""

import asyncio
import audioop
import random
import struct
from unittest.mock import MagicMock

import pytest
from webrtcvad import Vad

from .common import _assist_ctx, codecs, sip_client, wait_for


class _OvereagerVad:
    """Report speech in every frame so tests can exercise the SIP guards."""

    def __init__(self, mode):
        pass

    def is_speech(self, frame, sample_rate):
        return True


def _noise(random_source: random.Random, samples: int, amplitude: int) -> bytes:
    return struct.pack(
        f"<{samples}h",
        *(random_source.randint(-amplitude, amplitude) for _ in range(samples)),
    )


@pytest.mark.parametrize("send_audio", ["no_rtp", "silence", "line_noise"])
async def test_assist_silent_turns_skip_recognition(monkeypatch, send_audio):
    assist, pipeline, _, _ = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", Vad)
    monkeypatch.setattr(assist, "_SPEECH_START_TIMEOUT_SECONDS", 0.04)
    done = MagicMock()
    play_source = MagicMock()
    bridge = assist.AssistBridge(
        MagicMock(),
        play_source,
        done,
        sample_rate=16000,
        max_silent_turns=2,
        turn_tone=True,
    )
    play_source.side_effect = lambda _: bridge.on_playback_done()
    bridge.start()
    random_source = random.Random(0)
    for turn in (1, 2):
        await wait_for(lambda: bridge._turn_index == turn and bridge._listening)
        if send_audio == "silence":
            bridge.write(bytes(16000 * 2))
        elif send_audio == "line_noise":
            bridge.write(_noise(random_source, 16000, 700))

    await asyncio.wait_for(bridge.session_task, 1)
    pipeline.async_pipeline_from_audio_stream.assert_not_awaited()
    assert bridge._turn_index == 2
    play_source.assert_called_once()
    done.assert_called_once()


@pytest.mark.parametrize("playback_tail", [False, True])
async def test_assist_greeting_leaves_time_for_a_first_question(
    monkeypatch, playback_tail
):
    assist, pipeline, _, _ = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    done = MagicMock()
    bridge = assist.AssistBridge(
        MagicMock(),
        MagicMock(),
        done,
        sample_rate=16000,
        initial_prompt="Greet the caller.",
        max_turns=1,
    )

    greeting_played = asyncio.Event()

    async def play_greeting(pipeline):
        bridge._speaking = True
        bridge._tx_wait = "tts"
        bridge.on_playback_done()
        greeting_played.set()

    monkeypatch.setattr(bridge, "_run_initial_prompt", play_greeting)
    bridge.start()
    try:
        await greeting_played.wait()
        await wait_for(lambda: not bridge._speaking)
        if playback_tail:
            bridge.write(b"\x00\x10" * 160 * 5)
            bridge.write(bytes(320 * 5))
        await wait_for(lambda: bridge._listening)

        elapsed += 6
        await asyncio.sleep(0.01)
        pipeline.async_pipeline_from_audio_stream.assert_not_awaited()
        done.assert_not_called()

        bridge.write(b"\x00\x12" * 160 * 10)
        await asyncio.wait_for(bridge.session_task, 1)
        pipeline.async_pipeline_from_audio_stream.assert_awaited_once()
        done.assert_called_once()
    finally:
        bridge.close()


@pytest.mark.parametrize("caller_responds", [True, False])
async def test_assist_keeps_listening_after_empty_followup(
    monkeypatch, caller_responds
):
    assist, pipeline, events, event = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    captured = []

    async def tts_chunks():
        yield b"RIFF"

    assist.tts.async_get_stream.return_value = MagicMock(async_stream_result=tts_chunks)

    async def recognize(hass, *, stt_stream, event_callback, **kwargs):
        captured.append(b"".join([chunk async for chunk in stt_stream]))
        if len(captured) == 2:
            event_callback(event(events.ERROR, {"code": "stt-no-text-recognized"}))
            return
        event_callback(event(events.STT_END, {"stt_output": {"text": "Hello"}}))
        if len(captured) == 1:
            event_callback(event(events.TTS_END, {"tts_output": {"token": "reply"}}))

    pipeline.async_pipeline_from_audio_stream.side_effect = recognize
    play_source = MagicMock()
    done = MagicMock()
    bridge = assist.AssistBridge(
        MagicMock(),
        play_source,
        done,
        sample_rate=16000,
        max_turns=2,
        max_silent_turns=1,
        silence_seconds=0.1,
        turn_tone=True,
    )
    play_source.side_effect = lambda _: loop.call_soon(bridge.on_playback_done)
    speech = b"\x00\x12" * 160 * 12
    residual_echo = b"\x00\x10" * 160 * 8
    pause = bytes(320 * 10)

    bridge.start()
    try:
        await wait_for(lambda: bridge._turn_index == 1 and bridge._listening)
        bridge.write(speech + pause)
        await wait_for(lambda: bridge._turn_index == 2 and bridge._listening)
        assert play_source.call_count == 3  # First cue, spoken reply, follow-up cue.

        initial_stream = bridge.audio_stream
        elapsed += 8
        bridge.write(residual_echo + pause)
        await wait_for(lambda: bridge.audio_stream is not initial_stream or done.called)
        done.assert_not_called()
        assert bridge._listening
        assert bridge._turn_index == 2
        assert captured == [speech + pause, residual_echo + pause]
        assert play_source.call_count == 3

        if caller_responds:
            elapsed += 4
            bridge.write(speech + pause)
        else:
            elapsed += 8
        await asyncio.wait_for(bridge.session_task, 1)

        if caller_responds:
            assert captured[-1] == speech + pause
            assert len(captured) == 3
            assert bridge._turn_error is None
        else:
            assert len(captured) == 2
            assert bridge._turn_error == "sip-no-speech"
        assert play_source.call_count == 3
        done.assert_called_once()
    finally:
        bridge.close()


@pytest.mark.parametrize(
    "end", ["silence", "no_rtp", "long_speech", "continuous_noise"]
)
async def test_assist_ends_stt_audio(monkeypatch, end):
    assist, pipeline, _, _ = _assist_ctx()

    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    chunks = []

    async def consume_stream(hass, *, stt_stream, audio_settings, **kwargs):
        assert audio_settings.is_vad_enabled is False
        async for chunk in stt_stream:
            chunks.append(chunk)

    pipeline.async_pipeline_from_audio_stream.side_effect = consume_stream
    bridge = assist.AssistBridge(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        sample_rate=16000,
        max_turns=1,
        silence_seconds=0.1,
    )
    bridge.start()
    await wait_for(lambda: bridge._listening)
    onset = b"\x00\x10" * 160 * 8
    bridge.write(onset)
    speech = onset
    if end == "long_speech":
        packet = b"\x00\x12" * 320
        for _ in range(25 * 50):
            bridge.write(packet)
        speech += packet * (25 * 50)
    elif end == "continuous_noise":
        noise = _noise(random.Random(0), 320, 10000)
        for _ in range(61 * 50):
            bridge.write(noise)
    if end in ("silence", "long_speech"):
        bridge.write(bytes(160 * 2 * 100))

    await asyncio.wait_for(bridge.session_task, 1)
    pipeline.async_pipeline_from_audio_stream.assert_awaited_once()
    captured = b"".join(chunks)
    if end == "continuous_noise":
        assert captured.startswith(onset)
        assert len(captured) == 60 * 16000 * 2
    elif end == "no_rtp":
        assert captured == speech
    else:
        assert captured == speech + bytes(16000 * 2 // 10)


@pytest.mark.parametrize("max_utterance_seconds", [0, 2, 90])
async def test_assist_configured_utterance_limit(monkeypatch, max_utterance_seconds):
    assist, pipeline, _, _ = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0
    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    captured = []

    async def recognize(hass, *, stt_stream, **kwargs):
        captured.extend([chunk async for chunk in stt_stream])

    pipeline.async_pipeline_from_audio_stream.side_effect = recognize
    bridge = assist.AssistBridge(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        sample_rate=16000,
        max_turns=1,
        silence_seconds=0.1,
        max_utterance_seconds=max_utterance_seconds,
    )
    bridge.start()
    try:
        await wait_for(lambda: bridge._listening)
        speech = b"\x00\x10" * 16000
        for elapsed in range(70):
            bridge.write(speech)
            await asyncio.sleep(0)
            if bridge.session_task.done():
                break

        if max_utterance_seconds == 2:
            expected = speech * 2
        else:
            assert not bridge.session_task.done()
            pause = bytes(3200)
            bridge.write(pause)
            expected = speech * 70 + pause

        await asyncio.wait_for(bridge.session_task, 1)
        assert b"".join(captured) == expected
        assert bridge._turn_error is None
    finally:
        bridge.close()


@pytest.mark.parametrize("close_before_stt", [False, True])
async def test_assist_without_capture_limit_times_out_stalled_stt_after_audio(
    monkeypatch, close_before_stt
):
    assist, pipeline, _, _ = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    monkeypatch.setattr(assist, "_STT_TIMEOUT_SECONDS", 0.02)
    started = asyncio.Event()

    async def stall(hass, **kwargs):
        started.set()
        await asyncio.Event().wait()

    pipeline.async_pipeline_from_audio_stream.side_effect = stall
    bridge = assist.AssistBridge(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        sample_rate=16000,
        max_turns=1,
        silence_seconds=0.1,
        max_utterance_seconds=0,
    )
    bridge.start()
    try:
        await wait_for(lambda: bridge._listening)
        bridge.write(b"\x00\x10" * 160 * 10)
        if not close_before_stt:
            await started.wait()
        bridge.write(bytes(3200))
        await asyncio.wait_for(bridge.session_task, 1)
        assert started.is_set()
        assert bridge._turn_error == "sip-stt-timeout"
    finally:
        bridge.close()


async def test_assist_stt_deadline_excludes_the_intent_stage(monkeypatch):
    assist, pipeline, events, event = _assist_ctx()
    monkeypatch.setattr(assist, "_STT_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(assist, "_ERROR_TURN_BACKOFF_SECONDS", 0)
    turns = 0

    async def recognize(hass, *, event_callback, **kwargs):
        nonlocal turns
        turns += 1
        if turns == 1:
            await asyncio.Event().wait()
        else:
            event_callback(event(events.STT_END, {"stt_output": {"text": "hello"}}))
            await asyncio.sleep(0.04)
            event_callback(event(events.INTENT_END, {"intent_output": {}}))

    pipeline.async_pipeline_from_audio_stream.side_effect = recognize
    done = MagicMock()
    bridge = assist.AssistBridge(MagicMock(), MagicMock(), done, max_turns=2)
    bridge.start()
    await asyncio.wait_for(bridge.session_task, 1)
    assert bridge._turn_error is None
    assert turns == 2
    done.assert_called_once()


@pytest.mark.parametrize("end", ["quiet_packets", "no_rtp"])
def test_assist_discards_stale_turn_gap_speech(monkeypatch, end):
    assist, _, _, _ = _assist_ctx()

    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    clock = MagicMock(return_value=100.0)
    monkeypatch.setattr(assist, "_monotonic", clock)
    bridge = assist.AssistBridge(
        MagicMock(), MagicMock(), MagicMock(), sample_rate=16000
    )
    bridge.write(b"\x00\x10" * 160 * 8)
    if end == "quiet_packets":
        bridge.write(bytes(16000))
    else:
        clock.return_value += 1

    assert bridge._take_preroll() == b""


@pytest.mark.parametrize("codec", [codecs.DEFAULT, codecs.G722])
@pytest.mark.parametrize("caller_amplitude", [1800, 9000])
async def test_assist_barge_in_rejects_playback_echo_and_accepts_caller(
    monkeypatch, codec, caller_amplitude
):
    assist, _, _, _ = _assist_ctx()

    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    random_source = random.Random(41)
    stop_audio = MagicMock()
    bridge = assist.AssistBridge(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        sample_rate=codec.sample_rate,
        barge_in=True,
        stop_audio_fn=stop_audio,
    )
    client = sip_client.SipClient(sip_client.SipConfig(server="pbx.example"))
    client.add_sink(bridge)
    client.rtp.set_codec(codec)
    client.rtp.set_remote("127.0.0.1", 1234)
    client.rtp._transport = MagicMock()
    bridge._speaking = True
    bridge._tts_armed_at = assist._monotonic() - 3

    frame_bytes = codec.pcm_frame_bytes
    frames = [_noise(random_source, frame_bytes // 2, 12000) for _ in range(55)]
    encode = codec.new_encoder()
    decode = codec.new_decoder()
    for frame_index, frame in enumerate(frames):
        client.rtp._send_audio_packet(frame)
        if frame_index < 5:
            continue
        # Add a sub-frame, odd-sample delay, with attenuation at the speaker.
        previous, current = frames[frame_index - 5 : frame_index - 3]
        echo = audioop.mul((previous + current)[6 : frame_bytes + 6], 2, 0.35)
        if frame_index <= 30:
            incoming = echo
        else:
            incoming = audioop.add(
                echo, _noise(random_source, frame_bytes // 2, caller_amplitude), 2
            )
        if codec is codecs.DEFAULT:
            incoming = decode(encode(incoming))
        client._on_rx_audio(incoming)
        if frame_index == 30:
            stop_audio.assert_not_called()
            assert not any(bridge._ring_buffer)

    stop_audio.assert_called_once_with(flush=True)
    assert bridge._barge_in_preroll


@pytest.mark.parametrize("finish_before_retry", [True, False])
async def test_speech_during_empty_stt_finalization(monkeypatch, finish_before_retry):
    assist, pipeline, events, event = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    finalizing = asyncio.Event()
    release = asyncio.Event()
    captures = []

    async def recognize(hass, *, stt_stream, event_callback, **kwargs):
        captures.append(b"".join([chunk async for chunk in stt_stream]))
        if len(captures) == 1:
            finalizing.set()
            await release.wait()
            event_callback(event(events.ERROR, {"code": "stt-no-text-recognized"}))
        else:
            event_callback(event(events.STT_END, {"stt_output": {"text": "hello"}}))

    pipeline.async_pipeline_from_audio_stream.side_effect = recognize
    bridge = assist.AssistBridge(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        sample_rate=16000,
        max_turns=1,
        silence_seconds=0.1,
    )
    speech = b"\x00\x10" * 160 * 10
    question = b"\x00\x20" * 160 * 12
    pause = bytes(320 * 10)
    bridge.start()
    try:
        await wait_for(lambda: bridge._listening)
        bridge.write(speech + pause)
        await asyncio.wait_for(finalizing.wait(), 1)
        bridge.write(question + (pause if finish_before_retry else b""))
        release.set()
        if not finish_before_retry:
            await wait_for(
                lambda: pipeline.async_pipeline_from_audio_stream.await_count == 2
            )
            bridge.write(pause)
        await asyncio.wait_for(bridge.session_task, 1)
        assert captures == [speech + pause, question + pause]
    finally:
        bridge.close()


async def test_unlimited_capture_bounds_stalled_stt(monkeypatch):
    assist, pipeline, _, _ = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    monkeypatch.setattr(assist, "_STT_TIMEOUT_SECONDS", 0.05)
    entered = asyncio.Event()

    async def stalled(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    pipeline.async_pipeline_from_audio_stream.side_effect = stalled
    bridge = assist.AssistBridge(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        sample_rate=16000,
        max_turns=1,
        max_utterance_seconds=0,
    )
    bridge.start()
    try:
        await wait_for(lambda: bridge._listening)
        speech = b"\x00\x10" * 16000
        bridge.write(speech)
        await entered.wait()
        stream = bridge.audio_stream
        for _ in range(20):
            bridge.write(speech)
        assert stream._queued_bytes <= assist._MAX_UNCONSUMED_BYTES
        await asyncio.wait_for(bridge.session_task, 1)
        assert bridge._turn_error == "sip-stt-timeout"
    finally:
        bridge.close()


async def test_speech_started_before_deadline_finishes_after_empty_result(monkeypatch):
    assist, pipeline, events, event = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    monkeypatch.setattr(assist, "_SPEECH_START_TIMEOUT_SECONDS", 0.12)
    finalizing = asyncio.Event()
    release = asyncio.Event()
    captures = []

    async def recognize(hass, *, stt_stream, event_callback, **kwargs):
        captures.append(b"".join([chunk async for chunk in stt_stream]))
        if len(captures) == 1:
            finalizing.set()
            await release.wait()
            event_callback(event(events.ERROR, {"code": "stt-no-text-recognized"}))
        else:
            event_callback(event(events.STT_END, {"stt_output": {"text": "hello"}}))

    pipeline.async_pipeline_from_audio_stream.side_effect = recognize
    bridge = assist.AssistBridge(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        sample_rate=16000,
        max_turns=1,
        silence_seconds=0.1,
    )
    first = b"\x00\x10" * 160 * 10
    question = b"\x00\x20" * 160 * 12
    pause = bytes(320 * 10)
    bridge.start()
    try:
        await wait_for(lambda: bridge._listening)
        bridge.write(first + pause)
        await finalizing.wait()
        bridge.write(question + pause)
        await asyncio.sleep(0.15)
        release.set()
        await asyncio.wait_for(bridge.session_task, 1)
        assert captures == [first + pause, question + pause]
    finally:
        bridge.close()


async def test_unlimited_capture_overflow_fails_stream(monkeypatch):
    assist, _, _, _ = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    monkeypatch.setattr(assist, "_MAX_UNCONSUMED_BYTES", 3200)
    stream = assist.AssistAudioStream(max_utterance_seconds=0)
    stream.feed_audio(b"\x00\x10" * 160 * 20, 16000)
    with pytest.raises(RuntimeError, match="overflowed"):
        await anext(stream)


async def test_unlimited_capture_overflow_wakes_waiting_consumer(monkeypatch):
    assist, _, _, _ = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", None)
    monkeypatch.setattr(assist, "_MAX_UNCONSUMED_BYTES", 320)
    stream = assist.AssistAudioStream(max_utterance_seconds=0)
    consumer = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    stream.feed_audio(bytes(640), 16000)
    with pytest.raises(RuntimeError, match="overflowed"):
        await consumer


def test_echo_filter_preserves_quieter_caller():
    """A caller talking over playback must survive echo suppression."""
    from custom_components.sip.assist_audio import PlaybackEchoFilter

    random_source = random.Random(41)
    echo_filter = PlaybackEchoFilter(8000)
    frames = [_noise(random_source, 160, 12000) for _ in range(37)]
    for frame in frames:
        echo_filter.add_playback(frame)
    echo = audioop.mul(frames[-6], 2, 0.5)
    caller = _noise(random_source, 160, 2500)
    result = echo_filter.suppress(audioop.add(echo, caller, 2))
    assert audioop.rms(result, 2) > 0
    assert audioop.rms(audioop.add(result, audioop.mul(caller, 2, -1), 2), 2) < 100


@pytest.mark.parametrize("codec", [codecs.DEFAULT, codecs.G722])
@pytest.mark.parametrize("reflection_gain", [0.24, 0.6])
@pytest.mark.parametrize("with_caller", [False, True])
async def test_multiple_echo_paths_keep_caller_and_reject_echo(
    monkeypatch, codec, reflection_gain, with_caller
):
    """Two delayed playback copies should not cause barge-in by themselves."""
    assist, _, _, _ = _assist_ctx()
    monkeypatch.setattr(assist, "Vad", _OvereagerVad)
    random_source = random.Random(175)
    stop_audio = MagicMock()
    bridge = assist.AssistBridge(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        sample_rate=codec.sample_rate,
        barge_in=True,
        stop_audio_fn=stop_audio,
    )
    bridge._speaking = True
    bridge._tts_armed_at = assist._monotonic() - 3
    frame_bytes = codec.pcm_frame_bytes
    frames = [_noise(random_source, frame_bytes // 2, 12000) for _ in range(70)]
    encode, decode = codec.new_encoder(), codec.new_decoder()
    for index, frame in enumerate(frames):
        bridge.write_playback(frame)
        if index < 7:
            continue
        direct = audioop.mul(frames[index - 5], 2, 0.7)
        reflection = audioop.mul(frames[index - 7], 2, reflection_gain)
        received = audioop.add(direct, reflection, 2)
        if with_caller:
            received = audioop.add(
                received, _noise(random_source, frame_bytes // 2, 2500), 2
            )
        if codec is codecs.DEFAULT:
            received = decode(encode(received))
        bridge.write(received)
    if with_caller:
        stop_audio.assert_called_once_with(flush=True)
    else:
        stop_audio.assert_not_called()


def test_g722_odd_sample_alignment_uses_best_match():
    """A poor even alignment must not mask the exact odd alignment."""
    from custom_components.sip.assist_audio import PlaybackEchoFilter

    random_source = random.Random(193)
    echo_filter = PlaybackEchoFilter(16000)
    samples = []
    level = 0.0
    for _ in range(6400):
        level = 0.1 * random_source.randint(-22000, 22000) + 0.9 * level
        samples.append(int(level))
    playback = struct.pack("<6400h", *samples)
    for offset in range(0, len(playback), 640):
        echo_filter.add_playback(playback[offset : offset + 640])
    echo = audioop.mul(playback[6402:7042], 2, 0.5)
    assert echo_filter.suppress(echo) == bytes(len(echo))
