import tempfile
import unittest
from pathlib import Path
from statistics import median
from xml.etree import ElementTree as ET

import numpy as np
import partitura

from volti.library import Library
from volti.tracking import Tracker


def study(repeat=False):
    measures = []
    for i, pitches in enumerate(("CEGD", "FACF", "GBDG", "ACEA", "DFAD", "EGCE")):
        def note(pitch, octave, staff, duration):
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


class VoltiTests(unittest.TestCase):
    def test_persistent_library(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "library.sqlite"
            library = Library(path)
            default, = library.list()
            self.assertEqual(default["title"], "Praeludium in C-Dur, BWV 846")
            self.assertEqual(default["composer"], "Johann Sebastian Bach")
            score = ET.fromstring(library.xml(default["id"]))
            self.assertEqual(len(score.findall("part/measure")), 35)
            key = library.add("studie.xml", study())
            reopened = Library(path)
            self.assertEqual(reopened.list(), [{"id": key, "title": "Kleine Klangstudie",
                                                "composer": "", "filename": "studie.xml"}, default])
            self.assertIn(b"<staves>2</staves>", reopened.xml(key))
            with self.assertRaises(ValueError):
                reopened.add("other.xml", b"<test/>")
            self.assertEqual(len(reopened.list()), 2)

    def test_live_quarter_bpm_and_bars(self):
        rate = 44100
        tracker = Tracker(study(), rate)
        # Independent performance tempo, not the reference used by Matchmaker.
        audio = partitura.save_wav_fluidsynth(tracker.mm.score_part, bpm=90, samplerate=rate)
        states, estimates = [], []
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
        self.assertEqual(sorted(set(states)), list(range(6)))
        self.assertGreater(correct / hops, 0.9)
        self.assertAlmostEqual(median(estimates), 90, delta=5)
        for _ in range(48):
            paused = tracker.push(bytes(tracker.hop * 4))
        self.assertIsNone(paused["bpm"])
        self.assertEqual(paused["measure"], 5)

    def test_unfolded_measures_point_to_printed_bars(self):
        tracker = Tracker(study(repeat=True), 44100)
        self.assertEqual(tracker.indices, [0, 1, 0, 1, 2, 3, 4, 5])


if __name__ == "__main__":
    unittest.main()
