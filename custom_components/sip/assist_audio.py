"""Speech detection and playback echo filtering for SIP Assist."""

from __future__ import annotations

import audioop
import time
from typing import Protocol

VAD_FRAME_SECONDS = 0.01
VAD_FRAME_BYTES = 320  # 10 ms of 16 kHz s16le mono
_MIN_SPEECH_RMS = 48
_SPEECH_TO_NOISE_RATIO = 2
_ECHO_HISTORY_SECONDS = 0.75
_ECHO_SEARCH_RATE = 8000
_MAX_TX_GAP_SECONDS = 0.06
_MAX_ECHO_RESIDUAL_RATIO = 0.55
# Suppress low-level codec distortion while preserving stronger near-end audio.
_MIN_CALLER_RESIDUAL_RMS = 400
_MIN_CALLER_RESIDUAL_RATIO = 0.15


class Vad(Protocol):
    """The WebRTC VAD interface used by SIP."""

    def is_speech(self, frame: bytes, sample_rate: int) -> bool: ...


class SpeechDetector:
    """Combine WebRTC VAD with a minimum level above line noise."""

    def __init__(self, vad: Vad) -> None:
        self._vad = vad
        self._noise_rms = 0.0

    def is_speech(self, frame: bytes) -> bool:
        """Detect speech in a 10 ms frame, learning the floor from quiet frames."""
        level = audioop.rms(frame, 2)
        if not self._vad.is_speech(frame, 16000):
            self._noise_rms += 0.05 * (level - self._noise_rms)
            return False
        return level >= max(_MIN_SPEECH_RMS, self._noise_rms * _SPEECH_TO_NOISE_RATIO)


class PlaybackEchoFilter:
    """Suppress received frames dominated by a delayed copy of our playback."""

    def __init__(self, sample_rate: int) -> None:
        self._sample_rate = sample_rate
        self._stride = sample_rate // _ECHO_SEARCH_RATE
        self._max_bytes = int(sample_rate * 2 * _ECHO_HISTORY_SECONDS)
        self._history = bytearray()
        self._search_history = bytearray() if self._stride > 1 else self._history
        self._last_tx: float | None = None
        self._last_sound: float | None = None

    def add_playback(self, pcm: bytes) -> None:
        """Remember audio at RTP send time, including gaps filled with silence."""
        now = time.monotonic()
        if self._last_tx is None or now - self._last_tx > _MAX_TX_GAP_SECONDS:
            self._history.clear()
            self._search_history.clear()
            self._last_sound = None
        self._last_tx = now
        if audioop.rms(pcm, 2) >= _MIN_SPEECH_RMS:
            self._last_sound = now
        if self._last_sound is None or now - self._last_sound > _ECHO_HISTORY_SECONDS:
            self._history.clear()
            self._search_history.clear()
            return
        self._history.extend(pcm)
        del self._history[: max(0, len(self._history) - self._max_bytes)]
        if self._stride > 1:
            self._search_history.extend(self._for_search(pcm))
            del self._search_history[
                : max(0, len(self._search_history) - self._max_bytes // self._stride)
            ]

    def _for_search(self, pcm: bytes) -> bytes:
        if self._stride == 1:
            return pcm
        return audioop.ratecv(pcm, 2, 1, self._sample_rate, _ECHO_SEARCH_RATE, None)[0]

    def suppress(self, pcm: bytes) -> bytes:
        """Suppress playback echo while retaining meaningful caller audio."""
        if (
            not pcm
            or len(self._history) < len(pcm)
            or self._last_sound is None
            or time.monotonic() - self._last_sound > _ECHO_HISTORY_SECONDS
        ):
            return pcm
        level = audioop.rms(pcm, 2)
        if level < _MIN_SPEECH_RMS:
            return pcm
        first = self._best_residual(pcm)
        if first is None:
            return pcm
        residual, first_match = first
        residual_rms = audioop.rms(residual, 2)

        # A second reflected playback path can remain after the direct echo.
        # Check both paths before classifying the frame: either path alone
        # can leave too much energy for the frame to qualify as echo.
        caller_threshold = max(
            _MIN_CALLER_RESIDUAL_RMS, level * _MIN_CALLER_RESIDUAL_RATIO
        )
        if residual_rms >= caller_threshold:
            second = self._best_residual(residual)
            if second is not None:
                second_residual, second_match = second
                second_rms = audioop.rms(second_residual, 2)
                if second_rms <= residual_rms * _MAX_ECHO_RESIDUAL_RATIO:
                    # Fit both references together so correlated playback in
                    # one path does not bias the gain of the other.
                    first_to_second = audioop.findfactor(first_match, second_match)
                    second_to_first = audioop.findfactor(second_match, first_match)
                    denominator = 1 - first_to_second * second_to_first
                    if denominator > 0.01:
                        pcm_to_first = audioop.findfactor(pcm, first_match)
                        pcm_to_second = audioop.findfactor(pcm, second_match)
                        first_gain = (
                            pcm_to_first - pcm_to_second * second_to_first
                        ) / denominator
                        second_gain = (
                            pcm_to_second - pcm_to_first * first_to_second
                        ) / denominator
                        residual = audioop.add(
                            audioop.add(
                                pcm, audioop.mul(first_match, 2, -first_gain), 2
                            ),
                            audioop.mul(second_match, 2, -second_gain),
                            2,
                        )
                        residual_rms = audioop.rms(residual, 2)
                    else:
                        residual = second_residual
                        residual_rms = second_rms

        if residual_rms > level * _MAX_ECHO_RESIDUAL_RATIO:
            return pcm
        if residual_rms >= caller_threshold:
            return residual
        return bytes(len(pcm))

    def _best_residual(self, pcm: bytes) -> tuple[bytes, bytes] | None:
        """Find the playback alignment producing the lowest residual energy."""
        history = memoryview(self._search_history)
        best_residual = None
        best_rms = float("inf")
        # Search at 8 kHz, checking both sample alignments on G.722.
        for phase in range(0, 2 * self._stride, 2):
            sample = self._for_search(pcm[phase:])
            if not sample or not audioop.rms(sample, 2):
                continue
            offset = self._find_echo(history, sample)
            if offset is None:
                continue
            position = offset * self._stride - phase
            if position < 0:
                continue
            match = self._history[position : position + len(pcm)]
            if len(match) != len(pcm) or audioop.rms(match, 2) < _MIN_SPEECH_RMS:
                continue
            gain = audioop.findfactor(pcm, match)
            residual = audioop.add(pcm, audioop.mul(match, 2, -gain), 2)
            residual_rms = audioop.rms(residual, 2)
            if residual_rms == 0:
                return residual, match
            if residual_rms < best_rms:
                best_residual = (residual, match)
                best_rms = residual_rms
        return best_residual

    @staticmethod
    def _find_echo(history: memoryview, sample: bytes) -> int | None:
        """Find the best matching reference and return its byte offset."""
        # findfit needs nonzero energy in the first reference window.
        for start in range(0, len(history) - len(sample) + 1, len(sample)):
            if audioop.rms(history[start : start + len(sample)], 2):
                offset, _ = audioop.findfit(history[start:], sample)
                return start + 2 * offset
        return None
