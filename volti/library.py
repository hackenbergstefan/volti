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

from .rendering import (
    MAX_ZOOM,
    MIN_ZOOM,
    RenderedScore,
    decode_rendered_score,
    render_score,
    render_score_at_zoom,
)

DEFAULT_SCORE = Path(__file__).resolve().parents[1] / "examples" / "JohannSebastianBach_PraeludiumInCDur_BWV846_1.xml"


class ScoreSummary(TypedDict):
    """Public metadata returned for each score in the library listing."""

    id: str
    title: str
    composer: str
    filename: str
    has_preview: bool
    has_rendering: bool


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
                filename TEXT NOT NULL, xml BLOB NOT NULL, preview BLOB, rendered BLOB)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(scores)")}
            if "preview" not in columns:
                db.execute("ALTER TABLE scores ADD COLUMN preview BLOB")
            if "rendered" not in columns:
                db.execute("ALTER TABLE scores ADD COLUMN rendered BLOB")
            db.execute("""CREATE TABLE IF NOT EXISTS score_renderings (
                score_id TEXT NOT NULL, zoom INTEGER NOT NULL, rendered BLOB NOT NULL,
                PRIMARY KEY (score_id, zoom))""")
            if db.execute("SELECT 1 FROM scores WHERE id='bach-bwv846'").fetchone() is None:
                row = _score_row("bach-bwv846", DEFAULT_SCORE.name, DEFAULT_SCORE.read_bytes())
                preview, rendered = render_score(row[4])
                db.execute(
                    """INSERT INTO scores (id,title,composer,filename,xml,preview,rendered)
                       VALUES (?,?,?,?,?,?,?)""",
                    (*row, preview, rendered),
                )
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
                has_preview=bool(row["has_preview"]),
                has_rendering=bool(row["has_rendering"]),
            ) for row in db.execute(
                """SELECT id,title,composer,filename,
                          preview IS NOT NULL AS has_preview,
                          rendered IS NOT NULL AS has_rendering
                   FROM scores ORDER BY rowid DESC"""
            )]

    def xml(self, score_id: str) -> bytes | None:
        """Return the stored UTF-8 MusicXML bytes for ``score_id``, or None if missing."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT xml FROM scores WHERE id=?", (score_id,)).fetchone()
            return row[0] if row else None

    def add(self, filename: str, raw: bytes) -> str:
        """Validate, render, and persist an uploaded MusicXML score."""
        score_id = uuid4().hex
        row = _score_row(score_id, filename, raw)
        preview, rendered = render_score(row[4])
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(
                """INSERT INTO scores (id,title,composer,filename,xml,preview,rendered)
                   VALUES (?,?,?,?,?,?,?)""",
                (*row, preview, rendered),
            )
            db.commit()
        return score_id

    def preview(self, score_id: str) -> bytes | None:
        """Return the SVG first-measure preview for ``score_id``, or None if absent."""
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT preview FROM scores WHERE id=?", (score_id,)).fetchone()
            return row[0] if row and row[0] else None

    def rendered(self, score_id: str, zoom: int = 100) -> RenderedScore | None:
        """Return SVG pages at ``zoom``, creating and caching alternate layouts as needed."""
        if not MIN_ZOOM <= zoom <= MAX_ZOOM:
            raise ValueError("Die Notengröße wird nicht unterstützt.")
        with closing(sqlite3.connect(self.path)) as db:
            if zoom == 100:
                row = db.execute("SELECT rendered FROM scores WHERE id=?", (score_id,)).fetchone()
            else:
                row = db.execute(
                    "SELECT rendered FROM score_renderings WHERE score_id=? AND zoom=?",
                    (score_id, zoom),
                ).fetchone()
            if row and row[0]:
                return decode_rendered_score(row[0])

        if zoom == 100:
            return None
        xml = self.xml(score_id)
        if xml is None:
            return None
        rendered = render_score_at_zoom(xml, zoom)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(
                """INSERT OR IGNORE INTO score_renderings (score_id,zoom,rendered)
                   SELECT id,?,? FROM scores WHERE id=?""",
                (zoom, rendered, score_id),
            )
            db.commit()
            row = db.execute(
                "SELECT rendered FROM score_renderings WHERE score_id=? AND zoom=?",
                (score_id, zoom),
            ).fetchone()
            return decode_rendered_score(row[0]) if row and row[0] else None

    def backfill_renderings(self, force: bool = False) -> int:
        """Render scores missing cached assets, or regenerate all assets when forced."""
        with closing(sqlite3.connect(self.path)) as db:
            query = (
                "SELECT id,xml FROM scores"
                if force
                else "SELECT id,xml FROM scores WHERE preview IS NULL OR rendered IS NULL"
            )
            missing = list(db.execute(query))
        for score_id, xml in missing:
            preview, rendered = render_score(xml)
            with closing(sqlite3.connect(self.path)) as db:
                if force:
                    db.execute(
                        "UPDATE scores SET preview=?, rendered=? WHERE id=?",
                        (preview, rendered, score_id),
                    )
                    db.execute("DELETE FROM score_renderings WHERE score_id=?", (score_id,))
                else:
                    db.execute(
                        """UPDATE scores
                           SET preview=COALESCE(preview,?), rendered=COALESCE(rendered,?)
                           WHERE id=?""",
                        (preview, rendered, score_id),
                    )
                db.commit()
        return len(missing)

    def delete(self, score_id: str) -> bool:
        """Delete an uploaded score, preserving the bundled default score."""
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DELETE FROM score_renderings WHERE score_id=?", (score_id,))
            cursor = db.execute(
                "DELETE FROM scores WHERE id=? AND id != ?",
                (score_id, "bach-bwv846"),
            )
            db.commit()
        return cursor.rowcount > 0
