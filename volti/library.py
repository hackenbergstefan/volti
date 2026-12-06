import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException

DEFAULT_SCORE = Path(__file__).resolve().parents[1] / "examples" / "JohannSebastianBach_PraeludiumInCDur_BWV846_1.xml"


def _score_row(score_id: str, filename: str, raw: bytes) -> tuple[str, str, str, str, bytes]:
    try:
        root = fromstring(raw)
    except (ET.ParseError, DefusedXmlException, LookupError, ValueError) as exc:
        raise ValueError("Die Datei ist kein lesbares MusicXML.") from exc
    if root.tag != "score-partwise" or not root.findall("part/measure") or root.find(".//note/pitch") is None:
        raise ValueError("Erwartet wird eine unkomprimierte MusicXML-Partitur mit spielbaren Noten (score-partwise).")
    title = (root.findtext("work/work-title") or root.findtext("movement-title") or "").strip()
    composer = (root.findtext("identification/creator[@type='composer']") or "").strip()
    return score_id, title or Path(filename).stem, composer, filename, ET.tostring(root, encoding="utf-8")


class Library:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS scores (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, composer TEXT NOT NULL,
                filename TEXT NOT NULL, xml BLOB NOT NULL)""")
            db.execute("INSERT INTO scores VALUES (?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                       _score_row("bach-bwv846", DEFAULT_SCORE.name, DEFAULT_SCORE.read_bytes()))
            db.commit()

    def list(self) -> list[dict]:
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT id,title,composer,filename FROM scores ORDER BY rowid DESC"
            )]

    def xml(self, score_id: str) -> bytes | None:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT xml FROM scores WHERE id=?", (score_id,)).fetchone()
            return row[0] if row else None

    def add(self, filename: str, raw: bytes) -> str:
        score_id = uuid4().hex
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("INSERT INTO scores VALUES (?,?,?,?,?)", _score_row(score_id, filename, raw))
            db.commit()
        return score_id
