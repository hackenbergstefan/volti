"""SQLite-backed MusicXML score library for volti.

Scores are validated with defusedxml before storage, and the bundled Bach
Prelude in C major (BWV 846) is seeded automatically on first startup.
"""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TypedDict
from uuid import uuid4
from xml.etree import ElementTree as ET

from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException

DEFAULT_SCORE = Path(__file__).resolve().parents[1] / "examples" / "JohannSebastianBach_PraeludiumInCDur_BWV846_1.xml"


class ScoreSummary(TypedDict):
    """Public metadata returned for each score in the library listing."""

    id: str
    title: str
    composer: str
    filename: str


def _score_row(score_id: str, filename: str, raw: bytes) -> tuple[str, str, str, str, bytes]:
    """Validate an uncompressed score-partwise MusicXML payload and build a DB row.

    Raises ValueError with a user-facing German message if the XML cannot be
    parsed safely or contains no playable pitched notes.
    """
    try:
        root = fromstring(raw)
    except (ET.ParseError, DefusedXmlException, LookupError, ValueError) as exc:
        raise ValueError("Die Datei ist kein lesbares MusicXML.") from exc
    if root.tag != "score-partwise" or not root.findall("part/measure") or root.find(".//note/pitch") is None:
        raise ValueError("Erwartet wird eine unkomprimierte MusicXML-Partitur mit spielbaren Noten (score-partwise).")
    title = (root.findtext("work/work-title") or root.findtext("movement-title") or "").strip()
    composer = (root.findtext("identification/creator[@type='composer']") or "").strip()
    # Re-serialize from the parsed ElementTree so stored XML is normalized UTF-8 without DTDs.
    return score_id, title or Path(filename).stem, composer, filename, ET.tostring(root, encoding="utf-8")


class Library:
    """Thread-safe SQLite repository for MusicXML scores.

    Each method opens and closes its own short-lived connection so FastAPI can
    offload blocking disk I/O via ``asyncio.to_thread`` safely.
    """

    def __init__(self, path: Path):
        """Initialize the SQLite schema and ensure the built-in Bach score exists."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS scores (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, composer TEXT NOT NULL,
                filename TEXT NOT NULL, xml BLOB NOT NULL)""")
            # Seed the bundled default score idempotently across restarts and existing volumes.
            db.execute("INSERT INTO scores VALUES (?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                       _score_row("bach-bwv846", DEFAULT_SCORE.name, DEFAULT_SCORE.read_bytes()))
            db.commit()

    def list(self) -> list[ScoreSummary]:
        """Return metadata for all scores ordered from newest to oldest."""
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [ScoreSummary(
                id=row["id"],
                title=row["title"],
                composer=row["composer"],
                filename=row["filename"],
            ) for row in db.execute(
                "SELECT id,title,composer,filename FROM scores ORDER BY rowid DESC"
            )]

    def xml(self, score_id: str) -> bytes | None:
        """Return the stored UTF-8 MusicXML bytes for ``score_id``, or None if missing."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT xml FROM scores WHERE id=?", (score_id,)).fetchone()
            return row[0] if row else None

    def add(self, filename: str, raw: bytes) -> str:
        """Validate and persist an uploaded MusicXML score, returning its generated ID."""
        score_id = uuid4().hex
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("INSERT INTO scores VALUES (?,?,?,?,?)", _score_row(score_id, filename, raw))
            db.commit()
        return score_id

    def delete(self, score_id: str) -> bool:
        """Delete an uploaded score, preserving the bundled default score."""
        with closing(sqlite3.connect(self.path)) as db:
            cursor = db.execute(
                "DELETE FROM scores WHERE id=? AND id != ?",
                (score_id, "bach-bwv846"),
            )
            db.commit()
        return cursor.rowcount > 0
