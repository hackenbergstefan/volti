from bisect import bisect_right
from collections import deque
from queue import SimpleQueue
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree as ET

import numpy as np
from matchmaker import Matchmaker
from partitura.score import Measure


class Tempo:
    """Estimate quarter notes per minute using audio sample time, not packet arrival time."""

    def __init__(self):
        self.points: deque[tuple[float, float]] = deque()
        self.last_advance = 0.0

    def update(self, seconds: float, quarter: float) -> int | None:
        if self.points:
            t, q = self.points[-1]
            delta = quarter - q
            if seconds <= t or seconds - t > 1 or delta < -0.05 or delta > max(1, 5 * (seconds - t)):
                self.points.clear()
            elif delta > 0.001:
                self.last_advance = seconds
        if not self.points:
            self.last_advance = seconds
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
    # Matchmaker accepts an external stream. We drive its follower one frame at
    # a time so disconnects and audio backpressure need no background listener.
    def __init__(self):
        self.queue = SimpleQueue()


class Tracker:
    def __init__(self, xml: bytes, rate: int):
        self.rate = rate
        self.hop = round(rate / 30)
        self.frames = 0
        self.tempo = Tempo()
        self.previous = np.zeros(self.hop, dtype=np.float32)
        root = ET.fromstring(xml)
        # Partitura preserves measure.name when unfolding repeats. Use stable
        # ordinals in its private copy, even for pickups and duplicate labels.
        for part in root.findall("part"):
            for index, measure in enumerate(part.findall("measure")):
                measure.set("number", str(index + 1))
        with NamedTemporaryFile(suffix=".musicxml") as score:
            score.write(ET.tostring(root, encoding="utf-8"))
            score.flush()
            self.mm = Matchmaker(score_file=score.name, input_type="audio", method="arzt",
                                 stream=BrowserInput(), kwargs={"sample_rate": rate, "hop_length": self.hop})
        part = self.mm.score_part
        self.to_quarter = part.quarter_map
        self.to_tick = part.inv_beat_map
        measures = list(part.iter_all(Measure))
        self.starts = [m.start.t for m in measures]
        self.indices = [int(m.name) - 1 for m in measures]
        self.index = self.indices[0]
        self.bpm: int | None = None
        self.last_sound = -float("inf")

    def push(self, data: bytes) -> dict:
        if len(data) != self.hop * 4:
            raise ValueError("Unerwartete Länge des Audioframes.")
        frame = np.frombuffer(data, dtype="<f4")
        if not np.isfinite(frame).all():
            raise ValueError("Ungültige Audiodaten.")
        seconds = self.frames * self.hop / self.rate
        self.frames += 1
        window = np.concatenate((self.previous, frame))
        self.previous = frame
        if np.max(np.abs(window)) < 0.001:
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
