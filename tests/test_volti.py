"""Pytest suite covering library persistence, live measure/tempo tracking, and repeats."""

from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from xml.etree import ElementTree as ET

import partitura
import pytest

from volti.library import Library
from volti.tracking import Tempo, Tracker, prepare_score


def study(repeat: bool = False, measure_count: int = 6) -> bytes:
    """Build a two-staff piano MusicXML score for testing."""
    measures = []
    patterns = ("CEGD", "FACF", "GBDG", "ACEA", "DFAD", "EGCE")
    for i in range(measure_count):
        pitches = patterns[i % len(patterns)]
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
        {
            "id": key,
            "title": "Kleine Klangstudie",
            "composer": "",
            "filename": "studie.xml",
            "has_preview": True,
            "has_rendering": True,
        },
        default,
    ]
    stored_xml = reopened.xml(key)
    assert stored_xml is not None
    assert b"<staves>2</staves>" in stored_xml
    preview = reopened.preview(key)
    assert preview is not None
    assert ET.fromstring(preview).tag.endswith("svg")
    rendered = reopened.rendered(key)
    assert rendered is not None
    assert rendered["measure_labels"] == ["1", "2", "3", "4", "5", "6"]
    pages = "".join(rendered["pages"])
    assert all(f'data-measure-index="{index}"' in pages for index in range(6))
    svg = ET.fromstring(rendered["pages"][0])
    svg_id = svg.get("id")
    style = next(node.text or "" for node in svg.iter() if node.tag.endswith("style"))
    assert svg_id and f"#{svg_id} ellipse, #{svg_id} path" in style
    assert reopened.backfill_renderings(force=True) == 2

    assert reopened.delete("bach-bwv846") is False
    assert reopened.delete("missing") is False
    assert reopened.delete(key) is True
    assert reopened.xml(key) is None
    assert reopened.list() == [{**default, "has_preview": True}]

    with pytest.raises(ValueError):
        reopened.add("other.xml", b"<test/>")
    assert len(reopened.list()) == 1


def test_library_migrates_existing_scores_table(tmp_path: Path) -> None:
    """Verify existing scores gain nullable render columns and can be backfilled."""
    path = tmp_path / "library.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE scores (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, composer TEXT NOT NULL,
            filename TEXT NOT NULL, xml BLOB NOT NULL)""")
        db.execute(
            "INSERT INTO scores VALUES (?,?,?,?,?)",
            ("legacy", "Legacy", "", "legacy.xml", study()),
        )

    library = Library(path)

    rows = library.list()
    assert rows[0]["id"] == "bach-bwv846"
    assert rows[0]["has_preview"] and rows[0]["has_rendering"]
    assert rows[1] == {
        "id": "legacy",
        "title": "Legacy",
        "composer": "",
        "filename": "legacy.xml",
        "has_preview": False,
        "has_rendering": False,
    }
    assert library.backfill_renderings() == 1
    assert library.preview("legacy") is not None
    assert library.rendered("legacy") is not None


def test_rendering_omits_instrument_labels_without_changing_stored_xml(tmp_path: Path) -> None:
    """Verify repeated Piano/Pno labels are omitted from SVG while source MusicXML stays intact."""
    xml = study().replace(
        b"<part-name>Klavier</part-name>",
        b"<part-name>Piano</part-name><part-abbreviation>Pno.</part-abbreviation>"
        b"<score-instrument id=\"I1\"><instrument-name>Piano</instrument-name></score-instrument>",
    )
    library = Library(tmp_path / "library.sqlite")
    score_id = library.add("piano.xml", xml)

    stored_xml = library.xml(score_id)
    preview = library.preview(score_id)
    rendered = library.rendered(score_id)
    assert stored_xml is not None and preview is not None and rendered is not None
    assert b"<part-name>Piano</part-name>" in stored_xml
    assert b"<part-abbreviation>Pno.</part-abbreviation>" in stored_xml
    assert b"<instrument-name>Piano</instrument-name>" in stored_xml
    assert "Piano" not in preview.decode()
    assert "Pno." not in preview.decode()
    pages = "".join(rendered["pages"])
    assert "Piano" not in pages
    assert "Pno." not in pages


def test_zoom_reflows_and_caches_score_pages(tmp_path: Path) -> None:
    """Verify a larger zoom reflows measures and stores the resulting page variant."""
    library = Library(tmp_path / "library.sqlite")
    score_id = library.add("long-study.xml", study(measure_count=30))

    default = library.rendered(score_id)
    with ThreadPoolExecutor(max_workers=1) as executor:
        zoomed = executor.submit(library.rendered, score_id, 150).result()

    assert default is not None and zoomed is not None
    assert len(zoomed["pages"]) > len(default["pages"])
    assert len(zoomed["measure_labels"]) == 30
    zoomed_markup = "".join(zoomed["pages"])
    assert all(f'data-measure-index="{index}"' in zoomed_markup for index in range(30))
    with sqlite3.connect(library.path) as db:
        assert db.execute(
            "SELECT count(*) FROM score_renderings WHERE score_id=? AND zoom=150",
            (score_id,),
        ).fetchone()[0] == 1
    assert library.rendered(score_id, 150) == zoomed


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


def test_tempo_handles_slow_staircase_jitter_and_changes() -> None:
    """Verify Tempo stays accurate on slow playing, OLTW plateaus/jitter, and tempo changes."""
    # Staircase progress (1.33 quarters every 1.33s = 60 BPM) must not stall out or oscillate.
    staircase = Tempo()
    q = 0.0
    staircase_vals: list[int] = []
    for step in range(300):
        sec = step / 30.0
        if step > 0 and step % 40 == 0:
            q += 40 / 30.0
        bpm = staircase.update(sec, q)
        if bpm is not None:
            staircase_vals.append(bpm)
    assert len(staircase_vals) > 200
    assert median(staircase_vals) == pytest.approx(60, abs=2)

    # Slow tempo (30 BPM) with minor backward OLTW jitter still produces a valid estimate.
    slow = Tempo()
    q = 0.0
    slow_vals: list[int] = []
    for step in range(360):
        sec = step / 30.0
        q += (30.0 / 60.0) / 30.0
        jittered = q - (0.08 if step % 25 == 0 else 0.0)
        bpm = slow.update(sec, jittered)
        if bpm is not None:
            slow_vals.append(bpm)
    assert len(slow_vals) > 200
    assert median(slow_vals) == pytest.approx(30, abs=2)

    # Tempo change from 60 BPM to 120 BPM converges cleanly to the new musical speed.
    changing = Tempo()
    q = 0.0
    early: list[int] = []
    late: list[int] = []
    for step in range(600):
        sec = step / 30.0
        q += ((60.0 if sec < 10.0 else 120.0) / 60.0) / 30.0
        bpm = changing.update(sec, q)
        if bpm is not None:
            if 4.0 <= sec < 10.0:
                early.append(bpm)
            elif 15.0 <= sec < 20.0:
                late.append(bpm)
    assert median(early) == pytest.approx(60, abs=2)
    assert median(late) == pytest.approx(120, abs=3)

