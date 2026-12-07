"""Live audio-to-score tracking and sample-time tempo estimation.

Wraps pymatchmaker's online score follower so browser microphone frames can be
processed synchronously without recording audio or spawning device listeners.
"""

from bisect import bisect_right
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
from queue import SimpleQueue
from tempfile import NamedTemporaryFile
import threading
from typing import Any, TypedDict
from xml.etree import ElementTree as ET

import numpy as np
from matchmaker import Matchmaker
from matchmaker.dp import OnlineTimeWarpingArztFrame
from matchmaker.features.audio import ChromagramProcessor
from matchmaker.matchmaker import get_ppq
from partitura.score import Measure

MAX_PREPARED_SCORES = 16


class TrackingState(TypedDict):
    """Current 0-based printed measure index and estimated quarter-note BPM."""

    measure: int
    bpm: int | None


class _FastMatchmaker(Matchmaker):
    """Matchmaker subclass with vectorized frame-to-beat conversion.

    pymatchmaker's default implementation calls ``get_ppq`` and ``beat_map``
    inside a Python loop over thousands of reference frames (~3s on Bach BWV 846).
    Evaluating ``beat_map`` once on the frame vector produces identical results
    in ~1 ms.
    """

    def _build_ref_frame_to_beat(self) -> np.ndarray:
        n_ref = self.reference_features.shape[0]
        tick = get_ppq(self.score_part)
        timeline_times = (np.arange(n_ref, dtype=np.float64) / self.frame_rate) * tick * (self.tempo / 60)
        return np.asarray(self.score_part.beat_map(timeline_times), dtype=np.float64)


@dataclass(frozen=True)
class PreparedScore:
    """Immutable precomputed score reference shared safely across tracking sessions."""

    score_part: Any
    frame_rate: float
    hop: int
    reference_features: np.ndarray
    score_positions: np.ndarray
    ref_frame_to_beat: np.ndarray
    starts: tuple[float, ...]
    indices: tuple[int, ...]
    to_beat: Callable[[Any], Any]
    to_quarter: Callable[[Any], Any]
    to_tick: Callable[[Any], Any]


@dataclass
class _FollowerSession:
    """Per-connection view exposing Matchmaker-compatible attributes for a Tracker."""

    score_part: Any
    processor: ChromagramProcessor
    score_follower: OnlineTimeWarpingArztFrame


_cache_lock = threading.Lock()
_prepared_cache: OrderedDict[tuple[bytes, int], PreparedScore] = OrderedDict()
_inflight_locks: dict[tuple[bytes, int], threading.Lock] = {}


def warmup_tracker() -> None:
    """Trigger one-time librosa/Numba JIT compilation in the background at startup."""
    hop = round(44100 / 30)
    processor = ChromagramProcessor(sample_rate=44100, hop_length=hop)
    processor((np.zeros(hop * 2, dtype=np.float32), 0.0))


def _build_prepared_score(xml: bytes, rate: int) -> PreparedScore:
    """Parse MusicXML, synthesize reference audio, and extract immutable tracking features."""
    hop = round(rate / 30)
    root = ET.fromstring(xml)
    # Partitura preserves measure.name when unfolding repeats. Use stable
    # 1-based ordinals in its private copy so pickups and duplicate bar numbers
    # still map back to OSMD's 0-based printed measure list.
    for part in root.findall("part"):
        for index, measure in enumerate(part.findall("measure")):
            measure.set("number", str(index + 1))
    with NamedTemporaryFile(suffix=".musicxml") as score:
        score.write(ET.tostring(root, encoding="utf-8"))
        score.flush()
        mm = _FastMatchmaker(
            score_file=score.name,
            input_type="audio",
            method="arzt",
            stream=BrowserInput(),
            kwargs={"sample_rate": rate, "hop_length": hop},
        )
    part = mm.score_part
    measures = list(part.iter_all(Measure))
    features = np.ascontiguousarray(mm.reference_features, dtype=np.float32)
    score_positions = np.asarray(mm.score_positions)
    ref_frame_to_beat = np.asarray(mm.ref_frame_to_beat())
    # Leave ``features`` writable because Matchmaker's Cython ``vdist`` takes a non-const memoryview.
    score_positions.flags.writeable = False
    ref_frame_to_beat.flags.writeable = False
    return PreparedScore(
        score_part=part,
        frame_rate=mm.frame_rate,
        hop=hop,
        reference_features=features,
        score_positions=score_positions,
        ref_frame_to_beat=ref_frame_to_beat,
        starts=tuple(m.start.t for m in measures),
        indices=tuple(int(m.name) - 1 for m in measures),
        to_beat=part.beat_map,
        to_quarter=part.quarter_map,
        to_tick=part.inv_beat_map,
    )


def prepare_score(xml: bytes, rate: int) -> PreparedScore:
    """Return a cached ``PreparedScore`` for ``(xml, rate)``, deduplicating concurrent builds."""
    key = (hashlib.sha256(xml).digest(), rate)
    with _cache_lock:
        cached = _prepared_cache.get(key)
        if cached is not None:
            _prepared_cache.move_to_end(key)
            return cached
        build_lock = _inflight_locks.setdefault(key, threading.Lock())

    with build_lock:
        with _cache_lock:
            cached = _prepared_cache.get(key)
            if cached is not None:
                _prepared_cache.move_to_end(key)
                return cached
        try:
            prepared = _build_prepared_score(xml, rate)
        except Exception:
            with _cache_lock:
                _inflight_locks.pop(key, None)
            raise
        with _cache_lock:
            _prepared_cache[key] = prepared
            _prepared_cache.move_to_end(key)
            while len(_prepared_cache) > MAX_PREPARED_SCORES:
                _prepared_cache.popitem(last=False)
            _inflight_locks.pop(key, None)
        return prepared


class Tempo:
    """Estimate quarter notes per minute using audio sample time, not packet arrival time."""

    WINDOW_SECONDS = 4.0
    MAX_WINDOW_SECONDS = 6.0
    MIN_SPAN_SECONDS = 1.2
    MIN_SPAN_QUARTERS = 1.0
    STALL_SECONDS = 2.5
    MIN_BPM = 15.0
    MAX_BPM = 300.0
    SMOOTHING_TAU = 0.6

    def __init__(self) -> None:
        # Store strictly advancing (sample_seconds, quarter_position) anchor points
        # so flat OLTW plateaus between note onsets do not skew the slope estimate.
        self.points: deque[tuple[float, float]] = deque()
        self.last_seconds = 0.0
        self.last_advance = 0.0
        self._smoothed: float | None = None

    def reset(self) -> None:
        """Clear accumulated tempo history and smoothed BPM state."""
        self.points.clear()
        self._smoothed = None

    def _estimate_raw_bpm(self) -> float | None:
        """Estimate instantaneous quarter-note BPM via median of well-separated secant slopes."""
        pts = np.asarray(self.points, dtype=np.float64)
        ts = pts[:, 0]
        qs = pts[:, 1]
        span_t = ts[-1] - ts[0]
        span_q = qs[-1] - qs[0]
        if span_t < self.MIN_SPAN_SECONDS or span_q < self.MIN_SPAN_QUARTERS:
            return None
        min_dt = max(0.75, span_t * 0.45)
        slopes: list[float] = []
        j = 1
        n = len(ts)
        for i in range(n - 1):
            while j < n and ts[j] - ts[i] < min_dt:
                j += 1
            if j >= n:
                break
            dt = ts[j] - ts[i]
            dq = qs[j] - qs[i]
            if dt > 0 and dq > 0:
                slopes.append(60.0 * dq / dt)
        if not slopes:
            return 60.0 * span_q / span_t
        return float(np.median(slopes))

    def update(self, seconds: float, quarter: float) -> int | None:
        """Record a ``(sample_seconds, quarter_position)`` observation and estimate BPM.

        Computes a robust quarter-notes-per-minute slope over recent advancing
        anchor points with exponential smoothing, returning None during pauses,
        large jumps, or insufficient musical span.
        """
        if not self.points or seconds <= self.last_seconds or seconds - self.last_seconds > self.STALL_SECONDS:
            self.reset()
            self.points.append((seconds, quarter))
            self.last_seconds = seconds
            self.last_advance = seconds
            return None

        dt = seconds - self.last_seconds
        self.last_seconds = seconds
        prev_q = self.points[-1][1]
        delta = quarter - prev_q

        # Reset on genuine large backward jumps (e.g. re-sync or repeat jump).
        if delta < -0.5:
            self.reset()
            self.points.append((seconds, quarter))
            self.last_advance = seconds
            return None

        # Ignore flat plateaus and tiny backward OLTW jitter without wiping history.
        if delta <= 1e-4:
            if seconds - self.last_advance > self.STALL_SECONDS:
                self.reset()
                return None
            return round(self._smoothed) if self._smoothed is not None else None

        self.last_advance = seconds
        self.points.append((seconds, quarter))

        # Keep at least WINDOW_SECONDS, extending up to MAX_WINDOW_SECONDS for slow tempos.
        while len(self.points) > 2:
            age = seconds - self.points[0][0]
            next_quarters = quarter - self.points[1][1]
            if age > self.MAX_WINDOW_SECONDS or (age > self.WINDOW_SECONDS and next_quarters >= 2.0):
                self.points.popleft()
            else:
                break

        raw_bpm = self._estimate_raw_bpm()
        if raw_bpm is None or not (self.MIN_BPM <= raw_bpm <= self.MAX_BPM):
            return round(self._smoothed) if self._smoothed is not None else None

        if self._smoothed is None:
            self._smoothed = raw_bpm
        else:
            alpha = 1.0 - float(np.exp(-dt / self.SMOOTHING_TAU))
            self._smoothed += alpha * (raw_bpm - self._smoothed)
        return round(self._smoothed)


class BrowserInput:
    """Minimal stream stub accepted by Matchmaker for externally driven frames.

    Driving Matchmaker one hop at a time avoids background audio threads and
    gives the WebSocket loop direct control over disconnects and backpressure.
    """

    def __init__(self):
        self.queue: SimpleQueue[bytes] = SimpleQueue()


class Tracker:
    """Online score follower mapping incoming PCM audio hops to printed measures and BPM."""

    def __init__(self, xml: bytes, rate: int, start: int = 0):
        """Prepare a Matchmaker follower for ``xml`` at ``rate``, optionally starting at ``start``."""
        self.rate = rate
        prepared = prepare_score(xml, rate)
        self._prepared = prepared
        self.hop = prepared.hop
        self.frames = 0
        self.tempo = Tempo()
        self.previous = np.zeros(self.hop, dtype=np.float32)
        self.to_beat = prepared.to_beat
        self.to_quarter = prepared.to_quarter
        self.to_tick = prepared.to_tick
        self.starts = list(prepared.starts)
        self.indices = list(prepared.indices)
        self.mm = _FollowerSession(
            score_part=prepared.score_part,
            processor=ChromagramProcessor(sample_rate=rate, hop_length=self.hop),
            score_follower=self._build_follower(0, 0),
        )
        self.index = self.indices[0]
        self.bpm: int | None = None
        self.last_sound = -float("inf")
        if start != 0:
            self.seek(start)

    def _build_follower(self, start_frame: int, pos_idx: int) -> OnlineTimeWarpingArztFrame:
        """Instantiate a lightweight OLTW follower sliced from the cached reference arrays."""
        return OnlineTimeWarpingArztFrame(
            reference_features=self._prepared.reference_features[start_frame:],
            score_positions=self._prepared.score_positions[pos_idx:],
            frame_rate=self._prepared.frame_rate,
            ref_frame_to_beat=self._prepared.ref_frame_to_beat[start_frame:],
            queue=BrowserInput().queue,
        )

    def seek(self, measure_index: int) -> TrackingState:
        """Reposition the score follower to the beginning of a 0-based printed measure."""
        if measure_index not in self.indices:
            raise ValueError("Der ausgewählte Takt existiert nicht in der Partitur.")
        unfolded_idx = self.indices.index(measure_index)
        start_beat = float(self.to_beat(self.starts[unfolded_idx]))
        max_frame = len(self._prepared.ref_frame_to_beat) - 1
        start_frame = min(
            int(np.searchsorted(self._prepared.ref_frame_to_beat, start_beat, side="left")),
            max_frame,
        )
        max_pos = len(self._prepared.score_positions) - 1
        pos_idx = min(
            int(np.searchsorted(self._prepared.score_positions, start_beat, side="left")),
            max_pos,
        )
        self.mm.score_follower = self._build_follower(start_frame, pos_idx)
        self.tempo = Tempo()
        self.previous = np.zeros(self.hop, dtype=np.float32)
        self.index = measure_index
        self.bpm = None
        self.last_sound = -float("inf")
        return {"measure": self.index, "bpm": self.bpm}

    def push(self, data: bytes) -> TrackingState:
        """Advance tracking by one mono little-endian Float32 hop frame.

        Returns the active 0-based printed measure index and current quarter-note
        BPM estimate (or None while silent or still warming up).
        """
        if len(data) != self.hop * 4:
            raise ValueError("Unerwartete Länge des Audioframes.")
        frame = np.frombuffer(data, dtype="<f4")
        if not np.isfinite(frame).all():
            raise ValueError("Ungültige Audiodaten.")
        # Derive elapsed time strictly from counted audio samples, not wall clock arrival.
        seconds = self.frames * self.hop / self.rate
        self.frames += 1
        window = np.concatenate((self.previous, frame))
        self.previous = frame
        rms = float(np.sqrt(np.mean(window * window)))
        if rms < 0.003:
            # Drop the BPM readout after 1.2s of silence while keeping the measure marker in place.
            if seconds - self.last_sound > 1.2:
                self.bpm = None
                self.tempo.reset()
        elif self.mm.score_follower.is_still_following():
            self.last_sound = seconds
            features, timestamp = self.mm.processor((window, seconds))
            beat = self.mm.score_follower(features, timestamp)
            tick = float(self.to_tick(beat))
            self.index = self.indices[max(0, bisect_right(self.starts, tick) - 1)]
            self.bpm = self.tempo.update(seconds, float(self.to_quarter(tick)))
        else:
            self.bpm = None
        return {"measure": self.index, "bpm": self.bpm}
