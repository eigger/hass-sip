"""Home Assistant Assist Pipeline integration for SIP Client."""

from __future__ import annotations

import array
import asyncio
import math
import time
from collections import deque
from collections.abc import AsyncIterable, Callable
from typing import Literal

from homeassistant.components import tts
from homeassistant.components.assist_pipeline import (
    AudioSettings,
    PipelineEvent,
    PipelineEventType,
    PipelineInput,
    PipelineRun,
    PipelineStage,
    async_get_pipeline,
    async_pipeline_from_audio_stream,
)
from homeassistant.components.stt import (
    AudioBitRates,
    AudioChannels,
    AudioCodecs,
    AudioFormats,
    AudioSampleRates,
    SpeechMetadata,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import chat_session

from .assist_audio import (
    VAD_FRAME_BYTES as _VAD_FRAME_BYTES,
    VAD_FRAME_SECONDS,
    PlaybackEchoFilter,
    SpeechDetector,
)
from .const import (
    ASSIST_HANGUP_MERGED_TOOL_NAME,
    ASSIST_HANGUP_TOOL_NAME,
    DEFAULT_MAX_UTTERANCE_SECONDS,
    LOGGER,
)
from .helpers import async_resolve_playback_url, get_ffmpeg_bin
from .sip_client.audio import (
    AudioSink,
    AudioSource,
    FfmpegAudioSource,
    FillUntilStartSource,
    ToneAudioSource,
)

try:
    from webrtcvad import Vad
except ImportError:
    Vad = None  # type: ignore[misc, assignment]

_STT_NO_TEXT = "stt-no-text-recognized"
_SILENT_TURN_ERRORS = frozenset({"sip-no-speech", _STT_NO_TEXT, "wake-word-timeout"})
_MAX_CONSECUTIVE_ERRORS = 3
_ERROR_TURN_BACKOFF_SECONDS = 1.0
_VAD_MIN_SPEECH_FRAMES = 30  # 300 ms consecutive speech
_LISTEN_MIN_SPEECH_FRAMES = 8  # 80 ms
_SPEECH_START_TIMEOUT_SECONDS = 15.0
_STT_TIMEOUT_SECONDS = DEFAULT_MAX_UTTERANCE_SECONDS + 5.0
_DEFAULT_SILENCE_SECONDS = 0.7
_BARGE_IN_VAD_GRACE_SECONDS = 2.0
_monotonic = time.monotonic  # patched in tests without touching the event loop
# Shorter than barge-in: a 100 ms utterance after TTS must still count.
_GAP_MIN_SPEECH_FRAMES = 5  # 50 ms consecutive speech
_PREROLL_BYTES_PER_SECOND = 32000  # 16 kHz s16le mono
_PREROLL_MAX_BYTES = 16000  # 500 ms @ 16 kHz s16le mono
_MAX_UNCONSUMED_BYTES = 15 * _PREROLL_BYTES_PER_SECOND
_PREROLL_SECONDS = _PREROLL_MAX_BYTES / _PREROLL_BYTES_PER_SECOND
_TX_IDLE_TIMEOUT_SECONDS = 60.0
_TONE_WAIT_TIMEOUT_SECONDS = 3
# A caller-configured tone media clip may run longer than the synthesized
# beep; give it a generous ceiling without reaching all the way to the TTS
# timeout below.
_TONE_MEDIA_WAIT_TIMEOUT_SECONDS = 30
_PROCESSING_BEEP_REPEAT_GAP_MS = 1500
# Real-time playback of an LLM-generated response can legitimately run past a
# minute; this is a safety net for a lost on_playback_done signal, not a
# normal-case ceiling, so it stays generous.
_TTS_WAIT_TIMEOUT_SECONDS = 300
_TxWaitKind = Literal["tts", "tone"]


def _halfband_odd_taps(half: int = 15) -> tuple[float, ...]:
    """Odd-phase taps of a 2× Hamming half-band interpolator.

    ``half=15`` is a 31-tap filter (n = −15..15). Even taps are 0 except the
    centre tap of 1; these values are h[1], h[3], … h[15], scaled so DC gain
    is exactly 2 (the factor that restores amplitude after zero-insertion).
    """
    raw: list[float] = []
    for n in range(1, half + 1, 2):
        sign = 1.0 if ((n - 1) // 2) % 2 == 0 else -1.0
        ideal = sign * 2.0 / (math.pi * n)
        window = 0.54 + 0.46 * math.cos(math.pi * n / half)
        raw.append(ideal * window)
    scale = 0.5 / sum(raw)
    return tuple(c * scale for c in raw)


# 8 input-sample (1 ms @ 8 kHz) group delay; 16-deep delay line.
_UPSAMPLE_ODD_TAPS = _halfband_odd_taps()
_UPSAMPLE_HIST = len(_UPSAMPLE_ODD_TAPS) * 2


class _Upsampler2x:
    """Causal 8 kHz → 16 kHz polyphase interpolator with anti-imaging LPF.

    Even output samples are delayed originals; odd samples are the
    interpolating phase. History is kept across ``process()`` calls so
    20 ms RTP frames do not click at the boundaries.
    """

    __slots__ = ("_hist",)

    def __init__(self) -> None:
        self._hist = array.array("h", [0] * _UPSAMPLE_HIST)

    def process(self, pcm_le: bytes) -> bytes:
        n_in = len(pcm_le) // 2
        if n_in == 0:
            return b""
        src = array.array("h")
        src.frombytes(pcm_le[: n_in * 2])
        hist = self._hist
        taps = _UPSAMPLE_ODD_TAPS
        center = len(taps) - 1
        out = array.array("h", [0] * (n_in * 2))
        oi = 0
        for sample in src:
            hist[:-1] = hist[1:]
            hist[-1] = sample
            even = hist[center]
            acc = 0.0
            for j, coeff in enumerate(taps):
                acc += coeff * (hist[center - j] + hist[center + 1 + j])
            odd = int(acc)
            if odd > 32767:
                odd = 32767
            elif odd < -32768:
                odd = -32768
            out[oi] = even
            out[oi + 1] = odd
            oi += 2
        return out.tobytes()


def _upsample_pcm(
    pcm_le: bytes,
    sample_rate: int,
    upsampler: _Upsampler2x | None = None,
) -> bytes:
    """Return 16 kHz s16le mono PCM for Assist STT / VAD.

    G.722 (16 kHz) is a no-op. 8 kHz G.711 is interpolated by 2 with a
    half-band FIR so the 4–8 kHz images of sample-and-hold do not reach STT.
    """
    if sample_rate == 16000:
        return pcm_le
    if upsampler is None:
        upsampler = _Upsampler2x()
    return upsampler.process(pcm_le)


def _stt_text(data: dict | None) -> str:
    """Return the transcript from an STT_END event, or "" when absent."""
    if not data:
        return ""
    return (data.get("stt_output") or {}).get("text", "")


def _intent_speech(intent_output: dict) -> str:
    """Return the spoken response text from an INTENT_END payload."""
    response = intent_output.get("response") or {}
    speech = (response.get("speech") or {}).get("plain") or {}
    return speech.get("speech", "")


class AssistAudioStream(AsyncIterable[bytes]):
    """Buffer caller speech and yield a 16 kHz audio stream."""

    def __init__(
        self,
        silence_seconds: float = _DEFAULT_SILENCE_SECONDS,
        max_utterance_seconds: int = DEFAULT_MAX_UTTERANCE_SECONDS,
    ) -> None:
        """Initialize the audio stream."""
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._vad = SpeechDetector(Vad(2)) if Vad is not None else None
        self._silence_seconds = silence_seconds
        self._max_utterance_seconds = max_utterance_seconds
        self._capture_limit_bytes = max_utterance_seconds * _PREROLL_BYTES_PER_SECOND
        self._speech_started = asyncio.Event()
        self._preroll: deque[bytes] = deque(
            maxlen=_PREROLL_MAX_BYTES // _VAD_FRAME_BYTES
        )
        self._pending = bytearray()
        self._speech_frames = 0
        self._quiet_frames = 0
        self._captured_bytes = 0
        self._queued_bytes = 0
        self._overflowed = False
        self.speech_started_at: float | None = None
        self._capture_deadline = math.inf
        self._last_speech_at = 0.0
        self._end_handle: asyncio.TimerHandle | None = None
        self._end_callback: Callable[[], None] | None = None
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether capture has ended."""
        return self._closed

    async def wait_for_speech(self, deadline: float) -> bool:
        """Wait for sustained caller speech until the listening deadline."""
        if self._vad is None:
            self._start_capture()
            return True
        try:
            async with asyncio.timeout_at(deadline):
                await self._speech_started.wait()
        except TimeoutError:
            return False
        return self.speech_started_at is not None and self.speech_started_at <= deadline

    def feed_audio(self, pcm_le: bytes, sample_rate: int) -> None:
        """Check audio for speech and pass the caller's utterance to Assist."""
        if self._closed or not pcm_le:
            return
        pcm = _upsample_pcm(pcm_le, sample_rate)
        if self._vad is None:
            self._queue_capture(pcm)
            return

        self._pending.extend(pcm)
        while len(self._pending) >= _VAD_FRAME_BYTES and not self._closed:
            frame = bytes(self._pending[:_VAD_FRAME_BYTES])
            del self._pending[:_VAD_FRAME_BYTES]
            speech = self._vad.is_speech(frame)
            if not self._speech_started.is_set():
                self._preroll.append(frame)
                self._speech_frames = self._speech_frames + 1 if speech else 0
                if self._speech_frames >= _LISTEN_MIN_SPEECH_FRAMES:
                    self._start_capture()
                    self._queue_capture(b"".join(self._preroll))
                    self._preroll.clear()
                continue

            self._queue_capture(frame)
            if speech:
                self._quiet_frames = 0
                self._last_speech_at = asyncio.get_running_loop().time()
            else:
                self._quiet_frames += 1
            if self._quiet_frames * VAD_FRAME_SECONDS >= self._silence_seconds:
                self.close()

    def _queue_capture(self, pcm: bytes) -> None:
        if not pcm:
            return
        if not self._capture_limit_bytes:
            if self._queued_bytes + len(pcm) > _MAX_UNCONSUMED_BYTES:
                self._overflowed = True
                self.close()
                return
            self.queue.put_nowait(pcm)
            self._queued_bytes += len(pcm)
            return
        remaining = self._capture_limit_bytes - self._captured_bytes
        self.queue.put_nowait(pcm[:remaining])
        self._captured_bytes += min(remaining, len(pcm))
        if self._captured_bytes == self._capture_limit_bytes:
            self.close()

    def feed_audio_8khz(self, pcm_8khz: bytes) -> None:
        """Backward-compatible wrapper around :meth:`feed_audio`."""
        self.feed_audio(pcm_8khz, 8000)

    def inject_preroll(self, pcm_16k: bytes, *, speech_confirmed: bool = False) -> None:
        """Buffer audio from before listening and preserve confirmed barge-in."""
        if not pcm_16k or self._closed:
            return
        if self._vad is not None and not speech_confirmed:
            self.feed_audio(pcm_16k, 16000)
            return
        if self._capture_limit_bytes:
            # Keep the most recent speech when barge-in preroll exceeds the cap.
            pcm_16k = pcm_16k[-self._capture_limit_bytes :]
        if self._vad is not None:
            self._start_capture()
        chunk_size = 640  # 20 ms @ 16 kHz
        for offset in range(0, len(pcm_16k), chunk_size):
            self._queue_capture(pcm_16k[offset : offset + chunk_size])

    def _start_capture(self) -> None:
        if self._closed:
            return
        loop = asyncio.get_running_loop()
        self._speech_started.set()
        self._last_speech_at = loop.time()
        self.speech_started_at = self._last_speech_at
        if self._max_utterance_seconds:
            self._capture_deadline = self._last_speech_at + self._max_utterance_seconds
        self._end_capture_if_due()

    def _end_capture_if_due(self) -> None:
        # A wall-clock deadline also covers silence suppression and missing RTP.
        loop = asyncio.get_running_loop()
        deadline = self._capture_deadline
        if self._vad is not None:
            deadline = min(deadline, self._last_speech_at + self._silence_seconds)
        if deadline == math.inf:
            return
        if loop.time() >= deadline:
            self.close()
        else:
            self._end_handle = loop.call_at(deadline, self._end_capture_if_due)

    def set_end_callback(self, callback: Callable[[], None] | None) -> None:
        """Set a callback for the end of capture, including an existing EOF."""
        if self._closed:
            if callback is not None:
                callback()
            return
        self._end_callback = callback

    def close(self) -> None:
        """Stop accepting audio and end iteration after queued audio drains."""
        if self._closed:
            return
        self._closed = True
        if self._end_handle is not None:
            self._end_handle.cancel()
            self._end_handle = None
        self._pending.clear()
        self._preroll.clear()
        self.queue.put_nowait(b"")
        callback, self._end_callback = self._end_callback, None
        if callback is not None:
            callback()

    def __aiter__(self) -> AssistAudioStream:
        """Return the iterator."""
        return self

    async def __anext__(self) -> bytes:
        """Return the next chunk from the queue."""
        if self._overflowed:
            raise RuntimeError("SIP audio queue overflowed while waiting for STT")
        if self._closed and self.queue.empty():
            raise StopAsyncIteration
        chunk = await self.queue.get()
        if self._overflowed:
            raise RuntimeError("SIP audio queue overflowed while waiting for STT")
        if chunk:
            if not self._capture_limit_bytes:
                self._queued_bytes -= len(chunk)
            return chunk
        raise StopAsyncIteration


class _OnStartSource(AudioSource):
    """Run ``on_started`` when ``inner`` pushes its first frame."""

    def __init__(self, inner: AudioSource, on_started: Callable[[], None]) -> None:
        self._inner = inner
        self._on_started = on_started

    def configure(self, sample_rate: int, pcm_frame_bytes: int) -> None:
        configure = getattr(self._inner, "configure", None)
        if callable(configure):
            configure(sample_rate, pcm_frame_bytes)

    async def run(self, push, is_active) -> None:
        started = False

        def inner_push(chunk: bytes) -> None:
            nonlocal started
            if not started:
                started = True
                self._on_started()
            push(chunk)

        await self._inner.run(inner_push, is_active)


class AssistBridge(AudioSink):
    """Bridges RTP incoming audio to Assist pipeline and plays back responses."""

    def __init__(
        self,
        hass: HomeAssistant,
        play_source_fn: Callable[[AudioSource], None],
        on_done_fn: Callable[[], None],
        *,
        pipeline_id: str | None = None,
        conversation_id: str | None = None,
        initial_prompt: str | None = None,
        system_prompt: str | None = None,
        sample_rate: int = 8000,
        max_turns: int = 0,
        max_silent_turns: int = 2,
        barge_in: bool = False,
        silence_seconds: float | None = None,
        max_utterance_seconds: int = DEFAULT_MAX_UTTERANCE_SECONDS,
        noise_suppression: int = 0,
        turn_tone: bool = False,
        turn_tone_media: str | None = None,
        processing_tone: bool = False,
        processing_tone_media: str | None = None,
        interrupt_media: bool = True,
        stop_audio_fn: Callable[..., None] | None = None,
        media_playing_fn: Callable[[], bool] | None = None,
        hangup_fn: Callable[[], None] | None = None,
        hangup_allowed_fn: Callable[[], bool] | None = None,
        allow_llm_hangup: bool = False,
        user_id: str | None = None,
        device_id: str | None = None,
    ) -> None:
        """Initialize the Assist bridge."""
        self.hass = hass
        self.play_source = play_source_fn
        self.on_done = on_done_fn
        self.pipeline_id = pipeline_id
        self._conversation_id = conversation_id
        self.initial_prompt = initial_prompt
        self.system_prompt = system_prompt
        self.sample_rate = sample_rate
        self.max_turns = max_turns
        self.max_silent_turns = max_silent_turns
        self.barge_in = barge_in
        self.silence_seconds = silence_seconds
        self.max_utterance_seconds = max_utterance_seconds
        self.noise_suppression = noise_suppression
        self.turn_tone = turn_tone
        self.turn_tone_media = turn_tone_media
        self.processing_tone = processing_tone
        self.processing_tone_media = processing_tone_media
        self._processing_active = False
        self._processing_playing = False
        self._processing_task: asyncio.Task | None = None
        self._processing_url: str | None = None
        # The cue keeps playing inside the reply's source until the reply
        # emits its first frame; barge-in stays off until then.
        self._cue_handover = False
        self._interrupt_media_pending = interrupt_media
        self.stop_audio_fn = stop_audio_fn
        self.media_playing_fn = media_playing_fn
        self.hangup_fn = hangup_fn
        self.hangup_allowed_fn = hangup_allowed_fn
        self.allow_llm_hangup = allow_llm_hangup
        self._context = Context(user_id=user_id)
        self._device_id = device_id

        if barge_in and Vad is None:
            LOGGER.warning("WebRTC VAD unavailable; barge-in disabled for this session")
            self.barge_in = False

        self.audio_stream = self._new_audio_stream()
        self._retry_audio_stream: AssistAudioStream | None = None
        self.session_task: asyncio.Task | None = None
        self._running = True
        self._listening = False
        self._speaking = False
        self._hangup_requested = False
        self._tx_done = asyncio.Event()
        self._tx_wait: _TxWaitKind | None = None
        self._stt_timeout: asyncio.Timeout | None = None
        self._turn_error: str | None = None
        self._turn_index = 0
        self._continue_conversation = False
        self._background_tasks: set[asyncio.Task] = set()
        self._barge_in_preroll = b""
        self._ring_buffer = bytearray()
        self._vad_pending = bytearray()
        self._vad_speech_frames = 0
        self._post_barge_in_capture = False
        self._tts_epoch = 0
        self._run_tts_token: str | None = None
        self._playing_tts_token: str | None = None
        self._upsampler = _Upsampler2x()
        self._echo_filter = PlaybackEchoFilter(sample_rate)
        self._barge_vad = SpeechDetector(Vad(2)) if self.barge_in else None
        self._gap_vad = SpeechDetector(Vad(2)) if Vad is not None else None
        self._gap_pending = bytearray()
        self._gap_speech_frames = 0
        self._gap_speech_at: float | None = None
        self._gap_frames_since_speech = 0
        self._tts_armed_at: float | None = None

    def start(self) -> None:
        """Start the Assist session loop in the background."""
        self.session_task = asyncio.create_task(self._run_session())

    def _to_16k(self, pcm_le: bytes) -> bytes:
        """Upsample G.711 RX to 16 kHz, keeping FIR history across frames."""
        if self.sample_rate == 16000:
            return pcm_le
        return self._upsampler.process(pcm_le)

    def write(self, pcm_le: bytes) -> None:
        """Route echo-filtered caller audio to the current capture phase."""
        pcm_16k = self._to_16k(self._echo_filter.suppress(pcm_le))
        if self._listening:
            if self.audio_stream.closed and Vad is not None:
                if self._retry_audio_stream is None:
                    self._retry_audio_stream = self._new_audio_stream()
                self._retry_audio_stream.feed_audio(pcm_16k, 16000)
            else:
                self.audio_stream.feed_audio(pcm_16k, 16000)
        elif self._post_barge_in_capture:
            self._append_rx_to_ring(pcm_16k)
        elif (
            self.barge_in
            and self._speaking
            and not (self._processing_playing or self._cue_handover)
        ):
            self._monitor_barge_in(pcm_16k)
        elif not self._speaking:
            self._append_rx_to_ring(pcm_16k)
            self._monitor_gap_speech(pcm_16k)

    def write_playback(self, pcm_le: bytes) -> None:
        """Record the RTP playback reference before it reaches the caller."""
        self._echo_filter.add_playback(pcm_le)

    def on_playback_done(self) -> None:
        """Signal that TX playback has finished (see IvrSession for the same pattern).

        Only the waiter registered in ``_tx_wait`` is released so turn-start tone
        completion cannot unblock a TTS wait (and vice versa).
        """
        if self._tx_wait is not None:
            self._tx_done.set()

    def close(self) -> None:
        """Stop the bridge and cancel running tasks."""
        self._hangup_requested = False
        self._running = False
        self._listening = False
        self.audio_stream.close()
        if self._retry_audio_stream is not None:
            self._retry_audio_stream.close()
            self._retry_audio_stream = None
        self._speaking = False
        self._post_barge_in_capture = False
        self._run_tts_token = None
        self._playing_tts_token = None
        self._cancel_inflight_tts()
        self._stop_processing_cue(flush=False)
        self._cue_handover = False
        self._tx_wait = None
        self._tts_armed_at = None
        self._tx_done.set()
        if self.session_task:
            self.session_task.cancel()
            self.session_task = None
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()

    def _observe_hangup_tool_calls(self, data: dict) -> None:
        """Schedule Hang Up from live SIP intent progress, even if Core rejects it."""
        delta = data.get("chat_log_delta") or {}
        for tool_call in delta.get("tool_calls") or []:
            if isinstance(tool_call, dict):
                tool_name = tool_call.get("tool_name")
                tool_args = tool_call.get("tool_args")
                external = tool_call.get("external", False)
            else:
                # Core emits ToolInput objects here; traces serialize those
                # same calls as dictionaries.
                tool_name = getattr(tool_call, "tool_name", None)
                tool_args = getattr(tool_call, "tool_args", None)
                external = getattr(tool_call, "external", True)
            if (
                tool_name
                in (
                    ASSIST_HANGUP_TOOL_NAME,
                    ASSIST_HANGUP_MERGED_TOOL_NAME,
                )
                and tool_args == {}
                and not external
            ):
                # The Assist API may omit a per-call tool from the current
                # dispatch list even though the agent emitted its call.
                self.request_hangup_after_turn()

    @property
    def is_running(self) -> bool:
        """Whether the Assist session is still active."""
        return self._running

    def matches_llm_context(self, device_id: str | None, user_id: str | None) -> bool:
        """Whether an LLM request belongs to this bridge's device and user."""
        return device_id == self._device_id and user_id == self._context.user_id

    def request_hangup_after_turn(self) -> bool:
        """Queue a SIP hang-up after this intent turn and its TTS finish."""
        if not self.allow_llm_hangup or not self._running or self.hangup_fn is None:
            return False
        if self.hangup_allowed_fn is not None and not self.hangup_allowed_fn():
            return False
        if not self._hangup_requested:
            self._hangup_requested = True
            LOGGER.info("Assist Hang Up tool scheduled after current turn")
        return True

    def _complete_deferred_hangup(self) -> None:
        """End the current call once the turn and its spoken reply are done."""
        if not self._hangup_requested or not self._running:
            return
        self._hangup_requested = False
        LOGGER.info("Assist Hang Up tool ending call after turn")
        if self.hangup_fn is not None:
            self.hangup_fn()

    def _append_rx_to_ring(self, pcm_16k: bytes) -> None:
        self._ring_buffer.extend(pcm_16k)
        limit = _PREROLL_MAX_BYTES
        if self.barge_in and self._speaking:
            # VAD is held off during the grace window, so keep that audio too:
            # speech that began inside it must still reach STT on barge-in.
            limit += int(_BARGE_IN_VAD_GRACE_SECONDS * _PREROLL_BYTES_PER_SECOND)
        if len(self._ring_buffer) > limit:
            del self._ring_buffer[: len(self._ring_buffer) - limit]

    def _discard_gap_capture(self) -> None:
        """Drop turn-gap RX (used after a completed turn-start tone)."""
        self._ring_buffer.clear()
        self._gap_pending.clear()
        self._gap_speech_frames = 0
        self._gap_speech_at = None
        self._gap_frames_since_speech = 0

    def _take_preroll(self) -> bytes:
        """Return buffered RX (barge-in + turn-gap) and clear capture state.

        Barge-in always keeps the ring. The turn gap keeps audio with
        confirmed caller speech.
        """
        barge = self._barge_in_preroll
        ring = bytes(self._ring_buffer)
        if barge or self._post_barge_in_capture:
            preroll = barge + ring
        elif self._gap_vad is not None and (
            self._gap_speech_at is None
            or _monotonic() - self._gap_speech_at >= _PREROLL_SECONDS
            or self._gap_frames_since_speech * _VAD_FRAME_BYTES >= _PREROLL_MAX_BYTES
        ):
            preroll = b""
        else:
            preroll = ring
        self._barge_in_preroll = b""
        self._post_barge_in_capture = False
        self._reset_barge_in_state()
        return preroll

    def _monitor_gap_speech(self, pcm_16k: bytes) -> None:
        """Mark the turn-gap ring as containing caller speech when VAD agrees."""
        if self._gap_vad is None:
            return
        self._gap_pending.extend(pcm_16k)
        while len(self._gap_pending) >= _VAD_FRAME_BYTES:
            frame = bytes(self._gap_pending[:_VAD_FRAME_BYTES])
            del self._gap_pending[:_VAD_FRAME_BYTES]
            self._gap_frames_since_speech += 1
            if self._gap_vad.is_speech(frame):
                self._gap_speech_frames += 1
                if self._gap_speech_frames >= _GAP_MIN_SPEECH_FRAMES:
                    self._gap_speech_at = _monotonic()
                    self._gap_frames_since_speech = 0
            else:
                self._gap_speech_frames = 0

    def _cancel_inflight_tts(self, *, stop_audio: bool = False) -> None:
        """Drop in-flight TTS fetch/play tasks (barge-in, timeout, close)."""
        self._tts_epoch += 1
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()
        if stop_audio and self.stop_audio_fn:
            self.stop_audio_fn(flush=True)

    async def _wait_for_tx_idle(self) -> None:
        """Wait until the SIP client is no longer transmitting audio.

        ``play_source()`` cancels any in-flight TX, so callers must not start
        a new source (turn tone, TTS, etc.) while the previous response is
        still draining through RTP.
        """
        if self.media_playing_fn is None:
            return
        try:
            async with asyncio.timeout(_TX_IDLE_TIMEOUT_SECONDS):
                while self._running and self.media_playing_fn():
                    await asyncio.sleep(0.02)
        except TimeoutError:
            LOGGER.warning(
                "Assist: TX idle wait timeout after %.0fs; continuing",
                _TX_IDLE_TIMEOUT_SECONDS,
            )

    def _interrupt_media_when_ready(self) -> None:
        """Stop pre-Assist media at the first listening/playback boundary."""
        if not self._interrupt_media_pending:
            return
        self._interrupt_media_pending = False
        if self.stop_audio_fn:
            # Sources are paced ahead into RTP, so discard queued PCM too.
            self.stop_audio_fn(flush=True)

    def _monitor_barge_in(self, pcm_16k: bytes) -> None:
        """Detect caller speech during TTS playback and trigger barge-in."""
        if self._barge_vad is None:
            return
        self._append_rx_to_ring(pcm_16k)
        if (
            self._tts_armed_at is not None
            and _monotonic() - self._tts_armed_at < _BARGE_IN_VAD_GRACE_SECONDS
        ):
            # Let the phone's echo canceller adapt to the new downlink signal
            # before treating received audio as caller speech.
            self._vad_pending.clear()
            self._vad_speech_frames = 0
            return

        self._vad_pending.extend(pcm_16k)
        while len(self._vad_pending) >= _VAD_FRAME_BYTES:
            frame = bytes(self._vad_pending[:_VAD_FRAME_BYTES])
            del self._vad_pending[:_VAD_FRAME_BYTES]
            if self._barge_vad.is_speech(frame):
                self._vad_speech_frames += 1
                if self._vad_speech_frames >= _VAD_MIN_SPEECH_FRAMES:
                    self._on_barge_in()
                    return
            else:
                self._vad_speech_frames = 0

    def _on_barge_in(self) -> None:
        """Interrupt TTS playback and preserve preroll for the next STT turn."""
        LOGGER.info("Assist barge-in detected")
        self._cancel_inflight_tts(stop_audio=True)
        preroll = bytes(self._ring_buffer)
        armed_at = self._tts_armed_at
        # Audio from the grace window is only worth keeping when the caller
        # started speaking inside it; later on it is just residual echo.
        grace_tail = (
            _BARGE_IN_VAD_GRACE_SECONDS + _VAD_MIN_SPEECH_FRAMES * VAD_FRAME_SECONDS
        )
        if armed_at is None or _monotonic() - armed_at > grace_tail + 0.5:
            preroll = preroll[-_PREROLL_MAX_BYTES:]
        self._barge_in_preroll = preroll
        self._vad_pending.clear()
        self._vad_speech_frames = 0
        self._ring_buffer.clear()
        self._post_barge_in_capture = True
        self._tx_done.set()

    def _build_audio_settings(self) -> AudioSettings | None:
        """Retain Assist audio enhancement and use SIP's external VAD."""
        if Vad is None and self.silence_seconds is None and not self.noise_suppression:
            return None
        return AudioSettings(
            is_vad_enabled=Vad is None,
            silence_seconds=self._silence_timeout,
            noise_suppression_level=self.noise_suppression,
        )

    @property
    def _silence_timeout(self) -> float:
        if self.silence_seconds is None:
            return _DEFAULT_SILENCE_SECONDS
        return self.silence_seconds

    def _new_audio_stream(self) -> AssistAudioStream:
        return AssistAudioStream(self._silence_timeout, self.max_utterance_seconds)

    def _reset_barge_in_state(self) -> None:
        self._vad_pending.clear()
        self._vad_speech_frames = 0
        self._discard_gap_capture()

    async def _run_session(self) -> None:
        """Run consecutive Assist pipeline turns until a stop condition."""
        silent_streak = 0
        error_streak = 0
        turns = 0
        silent_turns = 0
        error_turns = 0
        try:
            pipeline = async_get_pipeline(self.hass, self.pipeline_id)
            stt_metadata = SpeechMetadata(
                language="",  # set by pipeline
                format=AudioFormats.WAV,
                codec=AudioCodecs.PCM,
                bit_rate=AudioBitRates.BITRATE_16,
                sample_rate=AudioSampleRates.SAMPLERATE_16000,
                channel=AudioChannels.CHANNEL_MONO,
            )
            audio_settings = self._build_audio_settings()
            LOGGER.info(
                "Starting Voice Assist session (pipeline_id=%s, sample_rate=%d, "
                "barge_in=%s, silence_seconds=%s, max_utterance_seconds=%d, "
                "noise_suppression=%d, "
                "turn_tone=%s, processing_tone=%s, "
                "initial_prompt=%s, system_prompt=%s)",
                pipeline.id,
                self.sample_rate,
                self.barge_in,
                self.silence_seconds if self.silence_seconds is not None else "default",
                self.max_utterance_seconds,
                self.noise_suppression,
                self.turn_tone,
                self.processing_tone,
                bool(self.initial_prompt),
                bool(self.system_prompt),
            )
            if self.initial_prompt:
                self._turn_error = None
                self._continue_conversation = False
                self._turn_index = 0
                await self._run_initial_prompt(pipeline)
                await self._wait_playback_done()
                self._complete_deferred_hangup()
                if not self._running:
                    return

            while self._running:
                self.audio_stream = self._new_audio_stream()
                self._turn_error = None
                self._continue_conversation = False
                self._turn_index = turns + 1
                # Barge-in already has the caller talking. Silent retries
                # continue the same listening opportunity without a new cue.
                if not (self._barge_in_preroll or silent_streak):
                    await self._play_turn_tone()
                    if not self._running:
                        break
                self._interrupt_media_when_ready()
                speech_confirmed = self._post_barge_in_capture
                preroll = self._take_preroll()
                if preroll:
                    self.audio_stream.inject_preroll(
                        preroll, speech_confirmed=speech_confirmed
                    )
                LOGGER.debug(
                    "Assist turn %d listening (conversation_id=%s, preroll=%d B)",
                    self._turn_index,
                    self._conversation_id,
                    len(preroll),
                )
                self._listening = True
                try:
                    await self._listen_for_turn(
                        pipeline.id, stt_metadata, audio_settings
                    )
                finally:
                    self._listening = False
                    self.audio_stream.close()
                    if self._retry_audio_stream is not None:
                        self._retry_audio_stream.close()
                        self._retry_audio_stream = None
                    # With a reply pending, _play_tts_stream hands the cue over
                    # (or _wait_playback_done stops it). Non-streamed TTS ends
                    # the pipeline before the reply task runs, so stopping here
                    # would leave silence while ffmpeg starts up.
                    if not self._speaking:
                        self._stop_processing_cue()

                turns += 1
                if self._continue_conversation:
                    silent_streak = 0
                    error_streak = 0
                elif self._turn_error in _SILENT_TURN_ERRORS:
                    silent_streak += 1
                    silent_turns += 1
                    error_streak = 0
                elif self._turn_error:
                    silent_streak = 0
                    error_streak += 1
                    error_turns += 1
                else:
                    silent_streak = 0
                    error_streak = 0
                LOGGER.debug(
                    "Assist turn %d ended (error=%s, continue=%s, "
                    "silent_streak=%d, error_streak=%d)",
                    turns,
                    self._turn_error,
                    self._continue_conversation,
                    silent_streak,
                    error_streak,
                )

                await self._wait_playback_done()
                self._complete_deferred_hangup()

                if not self._running:
                    break
                if silent_streak >= self.max_silent_turns:
                    LOGGER.info(
                        "Assist session ending after %d silent turns", silent_streak
                    )
                    break
                if self.max_turns and turns >= self.max_turns:
                    LOGGER.info("Assist session ending after %d turns", turns)
                    break
                if error_streak >= _MAX_CONSECUTIVE_ERRORS:
                    LOGGER.info(
                        "Assist session ending after %d consecutive pipeline errors",
                        error_streak,
                    )
                    break

                if self._turn_error and self._turn_error not in _SILENT_TURN_ERRORS:
                    await asyncio.sleep(_ERROR_TURN_BACKOFF_SECONDS)
        except asyncio.CancelledError:
            pass
        except Exception as err:
            LOGGER.exception("Assist session error: %s", err)
        finally:
            # A scheduled hang-up must not be lost if the session ends first.
            self._complete_deferred_hangup()
            self._running = False
            self._listening = False
            self._speaking = False
            self._post_barge_in_capture = False
            LOGGER.info(
                "Voice Assist session ended: %d turns (%d silent, %d errored)",
                turns,
                silent_turns,
                error_turns,
            )
            self.on_done()

    async def _listen_for_turn(
        self,
        pipeline_id: str,
        stt_metadata: SpeechMetadata,
        audio_settings: AudioSettings | None,
    ) -> None:
        """Give the caller the full window even if recognition returns empty."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SPEECH_START_TIMEOUT_SECONDS
        while self._running:
            if not await self.audio_stream.wait_for_speech(deadline):
                self._turn_error = "sip-no-speech"
                return
            await self._run_audio_pipeline(pipeline_id, stt_metadata, audio_settings)
            if self._turn_error != _STT_NO_TEXT or Vad is None:
                return

            self.audio_stream.close()
            self.audio_stream = self._retry_audio_stream or self._new_audio_stream()
            self._retry_audio_stream = None
            self._turn_error = None

    async def _run_audio_pipeline(
        self,
        pipeline_id: str,
        stt_metadata: SpeechMetadata,
        audio_settings: AudioSettings | None,
    ) -> None:
        """Bound STT even if the provider stalls after or during input."""
        stream = self.audio_stream
        duration: float | None = None
        if self.max_utterance_seconds:
            # Allow extra capture time without reducing the provider's budget
            # for calls with a shorter configured utterance limit.
            duration = _STT_TIMEOUT_SECONDS + max(
                0, self.max_utterance_seconds - DEFAULT_MAX_UTTERANCE_SECONDS
            )
        timeout = asyncio.timeout(duration)
        self._stt_timeout = timeout
        try:
            async with timeout:
                if duration is None:
                    loop = asyncio.get_running_loop()
                    stream.set_end_callback(
                        lambda: timeout.reschedule(loop.time() + _STT_TIMEOUT_SECONDS)
                    )
                await async_pipeline_from_audio_stream(
                    self.hass,
                    context=self._context,
                    event_callback=self._on_pipeline_event,
                    stt_metadata=stt_metadata,
                    stt_stream=stream,
                    pipeline_id=pipeline_id,
                    conversation_id=self._conversation_id,
                    audio_settings=audio_settings,
                    start_stage=PipelineStage.STT,
                    end_stage=PipelineStage.TTS,
                    conversation_extra_system_prompt=self.system_prompt,
                    device_id=self._device_id,
                )
        except TimeoutError:
            if not timeout.expired():
                raise
            self._turn_error = "sip-stt-timeout"
            LOGGER.warning(
                "Assist turn %d: speech recognition timed out", self._turn_index
            )
        finally:
            stream.set_end_callback(None)
            self._stt_timeout = None

    async def _run_initial_prompt(self, pipeline) -> None:
        """Run an opening text turn through intent and TTS."""
        with chat_session.async_get_chat_session(
            self.hass, self._conversation_id
        ) as session:
            pipeline_input = PipelineInput(
                run=PipelineRun(
                    self.hass,
                    context=self._context,
                    pipeline=pipeline,
                    start_stage=PipelineStage.INTENT,
                    end_stage=PipelineStage.TTS,
                    event_callback=self._on_pipeline_event,
                ),
                session=session,
                intent_input=self.initial_prompt,
                conversation_extra_system_prompt=self.system_prompt,
                device_id=self._device_id,
            )
            await pipeline_input.validate()
            await pipeline_input.execute()

    async def _resolve_tone_source(
        self, media_id: str | None, *, loop: bool = False
    ) -> AudioSource:
        """Return the caller-configured tone media as a source, or the beep."""
        return self._tone_source(await self._resolve_tone_url(media_id), loop=loop)

    def _tone_source(self, url: str | None, *, loop: bool) -> AudioSource:
        """Build a tone source; ``url`` None means the synthesized beep."""
        if url is None:
            return ToneAudioSource(
                repeat_gap_ms=_PROCESSING_BEEP_REPEAT_GAP_MS if loop else None
            )
        return FfmpegAudioSource(
            url=url, ffmpeg_bin=get_ffmpeg_bin(self.hass), loop=loop
        )

    async def _resolve_tone_url(self, media_id: str | None) -> str | None:
        """Resolve tone media to a playable URL, or None for the default beep.

        ``media_id`` may be a media-source ID (e.g. picked from the media
        browser) or an http(s) / HA-relative URL, resolved exactly like the
        IVR ``audio_file`` and the media_player's ``play_media``. Local
        filesystem paths and other ffmpeg protocols (``file:``, ``concat:``
        ...) are refused and the default beep plays instead.
        """
        if not media_id:
            return None
        try:
            url = await async_resolve_playback_url(self.hass, media_id)
        except ValueError as err:
            LOGGER.warning("Assist: tone media not used (%s); using default beep", err)
            return None
        # A prepared HA URL may carry an authSig. Never put it in the log.
        LOGGER.debug("Assist: using tone media %s", url.partition("?")[0])
        return url

    async def _play_tone(self, media_id: str | None) -> None:
        """Play a turn tone (beep or configured media) and wait until it finishes.

        Used for the turn-start tone. Failures and timeouts
        must not block the caller; the wait uses a dedicated event so tone
        completion cannot unblock a TTS playback wait. A completed tone drops
        gap capture so speakerphone echo of it (and any TTS tail still in the
        ring) cannot reach STT; a timeout keeps whatever the caller said
        during the wait.
        """
        if self.play_source is None:
            return
        self._tx_wait = "tone"
        self._tx_done.clear()
        timeout = (
            _TONE_WAIT_TIMEOUT_SECONDS
            if not media_id
            else _TONE_MEDIA_WAIT_TIMEOUT_SECONDS
        )
        timed_out = False
        played = False
        try:
            self._interrupt_media_when_ready()
            await self._wait_for_tx_idle()
            if not self._running:
                return
            source = await self._resolve_tone_source(media_id)
            self.play_source(source)
            played = True
            try:
                async with asyncio.timeout(timeout):
                    await self._tx_done.wait()
            except TimeoutError:
                timed_out = True
                LOGGER.debug("Assist: tone playback-done timeout")
                if self.stop_audio_fn:
                    self.stop_audio_fn(flush=True)
        except Exception:
            LOGGER.exception("Assist: failed to play tone")
            timed_out = True
        finally:
            self._tx_wait = None
        if played and not timed_out:
            self._discard_gap_capture()

    def _start_processing_cue(self) -> None:
        """Loop the processing cue from STT end until the reply audio is ready."""
        if not self.processing_tone or self.play_source is None:
            return
        if not self._running or self._processing_active:
            return
        self._processing_active = True
        LOGGER.debug(
            "Assist turn %d: STT done, starting processing cue", self._turn_index
        )
        self._processing_task = asyncio.create_task(self._run_processing_cue())

    async def _run_processing_cue(self) -> None:
        try:
            self._processing_url = await self._resolve_tone_url(
                self.processing_tone_media
            )
            source = self._tone_source(self._processing_url, loop=True)
            if not self._processing_active or not self._running:
                return
            # Do not cut into pre-Assist media that interrupt_media=False is
            # letting finish.
            if self.media_playing_fn is not None and self.media_playing_fn():
                LOGGER.debug("Assist: processing cue skipped; other media is playing")
                return
            self.play_source(source)
            self._processing_playing = True
            LOGGER.debug("Assist: processing cue playing")
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Assist: failed to play processing tone")

    def _stop_processing_cue(self, *, flush: bool = True) -> None:
        """Stop the looping cue (no-op when it is not active)."""
        if not self._processing_active:
            return
        self._processing_active = False
        LOGGER.debug(
            "Assist: stopping processing cue (playing=%s)", self._processing_playing
        )
        task, self._processing_task = self._processing_task, None
        if task is not None and not task.done():
            task.cancel()
        if self._processing_playing:
            self._processing_playing = False
            if flush and self.stop_audio_fn:
                self.stop_audio_fn(flush=True)
            self._discard_gap_capture()

    def _end_cue_handover(self) -> None:
        if self._cue_handover:
            self._cue_handover = False
            self._arm_barge_in_grace()
            LOGGER.debug("Assist: reply audio started; processing cue ended")

    def _arm_barge_in_grace(self) -> None:
        """Start the barge-in grace window at the first reply frame."""
        self._tts_armed_at = _monotonic()

    async def _play_turn_tone(self) -> None:
        """Play the turn-start tone (beep or configured media), if enabled."""
        if not self.turn_tone:
            return
        LOGGER.debug(
            "Assist turn %d: playing turn tone (%s)",
            self._turn_index,
            "media" if self.turn_tone_media else "beep",
        )
        await self._play_tone(self.turn_tone_media)

    async def _wait_playback_done(self) -> None:
        """Wait for TTS playback to finish before starting the next turn."""
        self._playing_tts_token = None
        if not self._speaking:
            return
        try:
            async with asyncio.timeout(_TTS_WAIT_TIMEOUT_SECONDS):
                await self._tx_done.wait()
        except TimeoutError:
            LOGGER.warning("Assist: playback-done timeout; continuing")
            # Only cancel/stop when a TTS fetch task is still in flight. Once
            # play_source() has been scheduled the background task exits while
            # RTP keeps playing — flushing there would cut long responses.
            if self._background_tasks:
                self._cancel_inflight_tts(stop_audio=True)
        # The reply ended without audio (empty, error, barge-in): the cue was
        # never handed over. A looping cue never goes idle, so stop it first.
        self._stop_processing_cue()
        await self._wait_for_tx_idle()
        ended_by_barge_in = self._post_barge_in_capture
        self._tx_done.clear()
        self._tx_wait = None
        self._speaking = False
        # A reply that never produced audio must not leave barge-in disabled.
        self._cue_handover = False
        if not ended_by_barge_in:
            # Drop barge-in residue, then settle so speakerphone echo of the
            # response is less likely to look like the next command. write()
            # may keep RX in the ring if the gap detector hears caller speech.
            self._reset_barge_in_state()
            await asyncio.sleep(0.2)

    def _on_pipeline_event(self, event: PipelineEvent) -> None:
        """Handle events emitted by the Assist pipeline."""
        if not self._running:
            return

        LOGGER.debug("Assist pipeline event: %s", event.type)

        if event.type == PipelineEventType.INTENT_PROGRESS and event.data:
            self._observe_hangup_tool_calls(event.data)

        if event.type == PipelineEventType.RUN_START:
            self._run_tts_token = None
            if event.data:
                self._conversation_id = event.data.get("conversation_id")
                self._run_tts_token = (event.data.get("tts_output") or {}).get("token")
        elif event.type == PipelineEventType.INTENT_PROGRESS:
            if event.data and event.data.get("tts_start_streaming"):
                self._begin_tts_playback(self._run_tts_token)
        elif event.type == PipelineEventType.STT_END:
            self._listening = False
            self.audio_stream.close()
            if self._retry_audio_stream is not None:
                self._retry_audio_stream.close()
                self._retry_audio_stream = None
            if self._stt_timeout is not None:
                self._stt_timeout.reschedule(None)
            LOGGER.debug(
                "Assist turn %d recognized: %r",
                self._turn_index,
                _stt_text(event.data),
            )
            self._start_processing_cue()
        elif event.type == PipelineEventType.INTENT_END:
            if event.data:
                intent_output = event.data.get("intent_output") or {}
                self._continue_conversation = bool(
                    intent_output.get("continue_conversation")
                )
                LOGGER.debug(
                    "Assist turn %d response: %r (continue=%s)",
                    self._turn_index,
                    _intent_speech(intent_output),
                    self._continue_conversation,
                )
        elif event.type == PipelineEventType.TTS_END:
            if event.data and (tts_output := event.data.get("tts_output")):
                self._begin_tts_playback(tts_output["token"])
        elif event.type == PipelineEventType.ERROR:
            if event.data:
                self._turn_error = event.data.get("code")
            LOGGER.error("Assist pipeline error: %s", event.data)
            self._abort_streamed_tts()

    def _begin_tts_playback(self, token: str | None) -> None:
        """Start RTP when Core starts streaming, or at TTS_END for regular TTS."""
        if not token or token == self._playing_tts_token:
            return
        stream = tts.async_get_stream(self.hass, token)
        if stream is None:
            LOGGER.warning(
                "Assist turn %d: TTS stream %s not found; no reply will be played",
                self._turn_index,
                token,
            )
            return
        self._playing_tts_token = token
        self._listening = False  # STT has ended; RX now belongs to the TTS turn.
        self._speaking = True
        self._tts_armed_at = None
        self._tx_done.clear()
        self._reset_barge_in_state()
        self._tts_epoch += 1
        epoch = self._tts_epoch
        task = asyncio.create_task(self._play_tts_stream(stream, epoch))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _abort_streamed_tts(self) -> None:
        """Release the playback wait when a run fails after TTS streaming began.

        When the conversation agent raises after ``tts_start_streaming``, Core
        never closes the TTS input stream and emits no TTS_END, so the
        ResultStream never ends. Without this the session would sit in
        ``_wait_playback_done()`` until its timeout instead of moving on.
        """
        if self._playing_tts_token is None or not self._speaking:
            return
        self._cancel_inflight_tts(stop_audio=True)
        self._tx_done.set()

    async def _play_tts_stream(self, stream: tts.ResultStream, epoch: int) -> None:
        """Play TTS into RTP as soon as the first audio chunk arrives.

        Later chunks are fed to ffmpeg stdin while PCM is already going out,
        so the far end does not wait for the whole synthesis to finish.
        """
        try:
            agen = stream.async_stream_result()
            try:
                first = await anext(agen)
            except StopAsyncIteration:
                if epoch == self._tts_epoch:
                    self._tx_done.set()
                return
            if epoch != self._tts_epoch:
                aclose = getattr(agen, "aclose", None)
                if callable(aclose):
                    await aclose()
                return

            # A playing cue is not stopped here: it carries on inside the
            # reply's source until the reply emits real audio, covering
            # ffmpeg start-up and buffering of a non-streamed reply.
            handover = self._processing_playing
            self._stop_processing_cue(flush=not handover)
            self._interrupt_media_when_ready()

            async def chunks() -> AsyncIterable[bytes]:
                if first:
                    yield first
                async for chunk in agen:
                    if epoch != self._tts_epoch:
                        return
                    if chunk:
                        yield chunk

            if not handover:
                # The looping cue never goes idle, so only wait for other
                # audio. The handover path has no await before play_source,
                # so a barge-in cannot slip between the check and playback.
                await self._wait_for_tx_idle()
                if epoch != self._tts_epoch:
                    return
            source: AudioSource = FfmpegAudioSource(
                chunks=chunks(), ffmpeg_bin=get_ffmpeg_bin(self.hass)
            )
            if handover:
                self._cue_handover = True
                source = FillUntilStartSource(
                    source,
                    self._tone_source(self._processing_url, loop=True),
                    on_inner_started=self._end_cue_handover,
                )
            else:
                source = _OnStartSource(source, self._arm_barge_in_grace)
            self.play_source(source)
            self._tx_wait = "tts"
        except asyncio.CancelledError:
            raise
        except Exception as err:
            LOGGER.exception("Error playing Assist TTS response: %s", err)
            if epoch == self._tts_epoch:
                self._tx_done.set()
