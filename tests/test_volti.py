"""Pytest suite covering library persistence, live measure/tempo tracking, and repeats."""

from pathlib import Path
from statistics import median
from xml.etree import ElementTree as ET

import partitura
import pytest

from volti.library import Library
from volti.tracking import Tracker, prepare_score


def study(repeat: bool = False) -> bytes:
    """Build a minimal 6-measure two-staff piano MusicXML score for testing."""
    measures = []
    for i, pitches in enumerate(("CEGD", "FACF", "GBDG", "ACEA", "DFAD", "EGCE")):
        def note(pitch: str, octave: int, staff: int, duration: int) -> str:
            return (f"<note><pitch><step>{pitch}</step><octave>{octave}</octave></pitch>"
                    f"<duration>{duration}</duration><voice>{staff}</voice>"
                    f"<type>{'whole' if duration == 4 else 'quarter'}</type><staff>{staff}</staff></note>")
        attrs = """<attributes><divisions>1</divisions><key><fifths>0</fifths></key>
          <time><beats>4</beats><beat-type>4</beat-type></time><staves>2</staves>
          <clef number="1"><sign>G</sign><line>2</line></clef>
          <clef number="2"><sign>F</sign><line>4</line></clef></attributes>""" if i == 0 else ""
        right = "".join(note(p, 4 if j != 2 else 5, 1, 1) for j, p in enumerate(pitches))
        left = "<backup><duration>4</duration></backup>" + note(pitches[0], 3, 2, 4)
        bar = '<barline location="right"><repeat direction="backward"/></barline>' if repeat and i == 1 else ""
        measures.append(f'<measure number="{i+1}">{attrs}{right}{left}{bar}</measure>')
    return ("""<score-partwise version="4.0"><work><work-title>Kleine Klangstudie</work-title></work>
      <part-list><score-part id="P1"><part-name>Klavier</part-name></score-part></part-list>
      <part id="P1">""" + "".join(measures) + "</part></score-partwise>").encode()


def test_persistent_library(tmp_path: Path) -> None:
    """Verify default Bach seeding, score persistence across restarts, and validation."""
    path = tmp_path / "library.sqlite"
    library = Library(path)
    (default,) = library.list()
    assert default["title"] == "Praeludium in C-Dur, BWV 846"
    assert default["composer"] == "Johann Sebastian Bach"

    default_xml = library.xml(default["id"])
    assert default_xml is not None
    score = ET.fromstring(default_xml)
    assert len(score.findall("part/measure")) == 35

    key = library.add("studie.xml", study())
    reopened = Library(path)
    assert reopened.list() == [
        {"id": key, "title": "Kleine Klangstudie", "composer": "", "filename": "studie.xml"},
        default,
    ]
    stored_xml = reopened.xml(key)
    assert stored_xml is not None
    assert b"<staves>2</staves>" in stored_xml

    with pytest.raises(ValueError):
        reopened.add("other.xml", b"<test/>")
    assert len(reopened.list()) == 2


def test_live_quarter_bpm_and_bars() -> None:
    """Verify live measure detection, quarter-note BPM estimation, and silence reset."""
    rate = 44100
    tracker = Tracker(study(), rate)
    # Synthesize at an independent performance tempo, not Matchmaker's reference tempo.
    audio = partitura.save_wav_fluidsynth(tracker.mm.score_part, bpm=90, samplerate=rate)
    states: list[int] = []
    estimates: list[int] = []
    correct = 0
    hops = 0

    for i in range(0, len(audio) - tracker.hop, tracker.hop):
        segment = audio[i:i + tracker.hop].astype("<f4").tobytes()
        state = tracker.push(segment)
        states.append(state["measure"])
        expected = min(5, int(i / rate * 90 / 60 / 4))
        correct += state["measure"] == expected
        hops += 1
        if state["bpm"] is not None:
            estimates.append(state["bpm"])

    assert sorted(set(states)) == list(range(6))
    assert correct / hops > 0.9
    assert median(estimates) == pytest.approx(90, abs=5)

    # Sustained silence (> 1.2s) clears BPM while preserving the last tracked measure.
    paused = tracker.push(bytes(tracker.hop * 4))
    for _ in range(47):
        paused = tracker.push(bytes(tracker.hop * 4))
    assert paused["bpm"] is None
    assert paused["measure"] == 5


def test_unfolded_measures_point_to_printed_bars() -> None:
    """Verify unfolded repeat measures map back to their 0-based printed bar indices."""
    tracker = Tracker(study(repeat=True), 44100)
    assert tracker.indices == [0, 1, 0, 1, 2, 3, 4, 5]


def test_seek_tracks_from_arbitrary_measure() -> None:
    """Verify seeking repositions the follower and tracks accurately from a mid-score bar."""
    rate = 44100
    tracker = Tracker(study(), rate, start=3)
    assert tracker.index == 3

    # Synthesize the full piece at 90 BPM, then feed only from measure 4 (0-based index 3) onward.
    audio = partitura.save_wav_fluidsynth(tracker.mm.score_part, bpm=90, samplerate=rate)
    start_sample = int(3 * 4 * 60 / 90 * rate)
    tail = audio[start_sample:]
    states: list[int] = []
    for i in range(0, len(tail) - tracker.hop, tracker.hop):
        state = tracker.push(tail[i:i + tracker.hop].astype("<f4").tobytes())
        states.append(state["measure"])

    assert sorted(set(states)) == [3, 4, 5]

    # Seeking mid-session resets BPM and moves cleanly to another measure.
    reset_state = tracker.seek(1)
    assert reset_state == {"measure": 1, "bpm": None}
    with pytest.raises(ValueError):
        tracker.seek(99)


def test_prepared_score_cache_and_isolation() -> None:
    """Verify prepare_score caches prepared features while trackers remain isolated."""
    xml = study()
    first = prepare_score(xml, 44100)
    second = prepare_score(xml, 44100)
    assert first is second
    assert not first.ref_frame_to_beat.flags.writeable

    t1 = Tracker(xml, 44100, start=0)
    t2 = Tracker(xml, 44100, start=2)
    assert t1.index == 0
    assert t2.index == 2
    assert t1.mm.score_follower is not t2.mm.score_follower
