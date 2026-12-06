"""Live audio-to-score tracking and sample-time tempo estimation.

Wraps pymatchmaker's online score follower so browser microphone frames can be
processed synchronously without recording audio or spawning device listeners.
"""

from bisect import bisect_right
from collections import deque
from queue import SimpleQueue
from tempfile import NamedTemporaryFile
from typing import TypedDict
from xml.etree import ElementTree as ET

import numpy as np
from matchmaker import Matchmaker
from matchmaker.dp import OnlineTimeWarpingArztFrame
from partitura.score import Measure


class TrackingState(TypedDict):
    """Current 0-based printed measure index and estimated quarter-note BPM."""

    measure: int
    bpm: int | None


class Tempo:
    """Estimate quarter notes per minute using audio sample time, not packet arrival time."""

    def __init__(self):
        self.points: deque[tuple[float, float]] = deque()
        self.last_advance = 0.0

    def update(self, seconds: float, quarter: float) -> int | None:
        """Record a ``(sample_seconds, quarter_position)`` observation and estimate BPM.

        Fits an ordinary least-squares slope over the last 3 seconds of steady
        forward progress, returning None during pauses, jumps, or insufficient span.
        """
        if self.points:
            t, q = self.points[-1]
            delta = quarter - q
            # Reset the regression window on time gaps, backwards jumps, or implausible leaps.
            if seconds <= t or seconds - t > 1 or delta < -0.05 or delta > max(1, 5 * (seconds - t)):
                self.points.clear()
            elif delta > 0.001:
                self.last_advance = seconds
        if not self.points:
            self.last_advance = seconds
        # Clear stale tempo history if the score position has stalled for more than 1.2s.
        if seconds - self.last_advance > 1.2:
            self.points.clear()
        self.points.append((seconds, quarter))
        while self.points[0][0] < seconds - 3:
            self.points.popleft()
        t0, q0 = self.points[0]
        if seconds - t0 < 1.5 or quarter - q0 < 1.5:
            return None
        ts, qs = np.array(self.points).T
        offsets = ts - ts.mean()
        bpm = round(float(60 * offsets.dot(qs - qs.mean()) / offsets.dot(offsets)))
        return bpm if 15 <= bpm <= 300 else None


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
        # Process ~30 hops per second (~33 ms latency) with a 2-hop overlapping window.
        self.hop = round(rate / 30)
        self.frames = 0
        self.tempo = Tempo()
        self.previous = np.zeros(self.hop, dtype=np.float32)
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
            self.mm = Matchmaker(score_file=score.name, input_type="audio", method="arzt",
                                 stream=BrowserInput(), kwargs={"sample_rate": rate, "hop_length": self.hop})
        part = self.mm.score_part
        self.to_beat = part.beat_map
        self.to_quarter = part.quarter_map
        self.to_tick = part.inv_beat_map
        measures = list(part.iter_all(Measure))
        self.starts = [m.start.t for m in measures]
        self.indices = [int(m.name) - 1 for m in measures]
        # Keep the full reference feature arrays so seek() can slice and rebuild
        # only the lightweight OLTW follower without re-synthesizing the score.
        self._full_features = self.mm.reference_features
        self._full_score_positions = self.mm.score_positions
        self._full_ref_frame_to_beat = self.mm.ref_frame_to_beat()
        self.index = self.indices[0]
        self.bpm: int | None = None
        self.last_sound = -float("inf")
        if start != 0:
            self.seek(start)

    def seek(self, measure_index: int) -> TrackingState:
        """Reposition the score follower to the beginning of a 0-based printed measure."""
        if measure_index not in self.indices:
            raise ValueError("Der ausgewählte Takt existiert nicht in der Partitur.")
        unfolded_idx = self.indices.index(measure_index)
        start_beat = float(self.to_beat(self.starts[unfolded_idx]))
        max_frame = len(self._full_ref_frame_to_beat) - 1
        start_frame = min(
            int(np.searchsorted(self._full_ref_frame_to_beat, start_beat, side="left")),
            max_frame,
        )
        max_pos = len(self._full_score_positions) - 1
        pos_idx = min(
            int(np.searchsorted(self._full_score_positions, start_beat, side="left")),
            max_pos,
        )
        self.mm.score_follower = OnlineTimeWarpingArztFrame(
            reference_features=self._full_features[start_frame:],
            score_positions=self._full_score_positions[pos_idx:],
            frame_rate=self.mm.frame_rate,
            ref_frame_to_beat=self._full_ref_frame_to_beat[start_frame:],
            queue=self.mm.stream.queue,
        )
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
        if np.max(np.abs(window)) < 0.001:
            # Drop the BPM readout after 1.2s of silence while keeping the measure marker in place.
            if seconds - self.last_sound > 1.2:
                self.bpm = None
                self.tempo.points.clear()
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
