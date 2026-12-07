"""Server-side MusicXML engraving and SVG preparation."""

import json
import re
import zlib
from pathlib import Path
from xml.etree import ElementTree as ET
from typing import TypedDict

import verovio

from defusedxml.ElementTree import fromstring

MAX_RENDERED_BYTES = 32 * 1024 * 1024
DEFAULT_PAGE_WIDTH = 2100
MIN_ZOOM = 50
MAX_ZOOM = 180
VEROVIO_RESOURCE_PATH = Path(verovio.__file__).resolve().parent / "data"
_ID_REFERENCE = re.compile(r"url\(#([^)]+)\)")
_CSS_ID_REFERENCE = re.compile(r"(?<![A-Za-z0-9_-])#([A-Za-z_][A-Za-z0-9_.-]*)")


class RenderedScore(TypedDict):
    """Cached pages and printed measure labels used by the reader."""

    pages: list[str]
    measure_labels: list[str]


def _remove_harmonies(root: ET.Element) -> None:
    for parent in root.iter():
        for child in list(parent):
            if child.tag.rsplit("}", maxsplit=1)[-1] == "harmony":
                parent.remove(child)


def _remove_instrument_labels(root: ET.Element) -> None:
    for parent in root.iter():
        for child in list(parent):
            if child.tag.rsplit("}", maxsplit=1)[-1] in {
                "part-name",
                "part-abbreviation",
                "instrument-name",
            }:
                parent.remove(child)


def _prefix_svg_ids(root: ET.Element, prefix: str) -> None:
    ids = {
        element.get("id"): f"{prefix}-{element.get('id')}"
        for element in root.iter()
        if element.get("id")
    }
    for element in root.iter():
        identity = element.get("id")
        if identity:
            element.set("id", ids[identity])
        for name, value in element.attrib.items():
            if value.startswith("#") and value[1:] in ids:
                element.set(name, f"#{ids[value[1:]]}")
            else:
                element.set(
                    name,
                    _ID_REFERENCE.sub(lambda match: f"url(#{ids.get(match.group(1), match.group(1))})", value),
                )
        if element.tag.rsplit("}", maxsplit=1)[-1] == "style" and element.text:
            element.text = _ID_REFERENCE.sub(
                lambda match: f"url(#{ids.get(match.group(1), match.group(1))})",
                element.text,
            )
            element.text = _CSS_ID_REFERENCE.sub(
                lambda match: f"#{ids.get(match.group(1), match.group(1))}",
                element.text,
            )


def _render_pages(root: ET.Element, zoom: int) -> bytes:
    parts = root.findall("part")
    measures = parts[0].findall("measure") if parts else []
    if not measures:
        raise ValueError("Die Partitur enthält keinen darstellbaren Takt.")
    measure_labels = [
        measure.get("number") or str(index + 1)
        for index, measure in enumerate(measures)
    ]
    source = ET.tostring(root, encoding="unicode")

    toolkit = verovio.toolkit()
    toolkit.setResourcePath(str(VEROVIO_RESOURCE_PATH))
    toolkit.setOptions({
        "pageWidth": round(DEFAULT_PAGE_WIDTH * 100 / zoom),
        "scale": zoom,
    })
    if not toolkit.loadData(source):
        raise ValueError("Die Partitur konnte nicht dargestellt werden.")
    pages: list[str] = []
    measure_index = 0
    for page_number in range(1, toolkit.getPageCount() + 1):
        svg_root = ET.fromstring(toolkit.renderToSVG(page_number))
        _prefix_svg_ids(svg_root, f"page-{page_number}")
        for element in svg_root.iter():
            if element.tag.rsplit("}", maxsplit=1)[-1] == "g" and "measure" in element.get("class", "").split():
                if measure_index >= len(measure_labels):
                    raise ValueError("Die Taktanzahl im Notenbild passt nicht zur Partitur.")
                element.set("data-measure-index", str(measure_index))
                measure_index += 1
        pages.append(ET.tostring(svg_root, encoding="unicode"))

    if measure_index != len(measure_labels):
        raise ValueError("Die Taktanzahl im Notenbild passt nicht zur Partitur.")
    rendered = json.dumps(
        RenderedScore(pages=pages, measure_labels=measure_labels),
        separators=(",", ":"),
    ).encode()
    if len(rendered) > MAX_RENDERED_BYTES:
        raise ValueError("Das gerenderte Notenbild ist zu groß.")
    return zlib.compress(rendered)


def render_score_at_zoom(xml: bytes, zoom: int) -> bytes:
    """Render score pages at ``zoom`` percent, reflowing measures within the page."""
    if not MIN_ZOOM <= zoom <= MAX_ZOOM:
        raise ValueError("Die Notengröße wird nicht unterstützt.")
    root = fromstring(xml)
    _remove_harmonies(root)
    _remove_instrument_labels(root)
    return _render_pages(root, zoom)


def render_score(xml: bytes) -> tuple[bytes, bytes]:
    """Render a full score and its first-measure preview as SVG."""
    root = fromstring(xml)
    _remove_harmonies(root)
    _remove_instrument_labels(root)
    rendered = _render_pages(root, 100)
    source = ET.tostring(root, encoding="unicode")
    preview_root = fromstring(source)
    for part in preview_root.findall("part"):
        for measure in part.findall("measure")[1:]:
            part.remove(measure)
    preview_toolkit = verovio.toolkit()
    preview_toolkit.setOptions({
        "adjustPageWidth": True,
        "adjustPageHeight": True,
        "breaks": "none",
        "header": "none",
        "footer": "none",
    })
    if not preview_toolkit.loadData(ET.tostring(preview_root, encoding="unicode")):
        raise ValueError("Die Taktvorschau konnte nicht dargestellt werden.")
    preview = ET.tostring(
        ET.fromstring(preview_toolkit.renderToSVG(1)),
        encoding="utf-8",
    )
    return preview, rendered


def decode_rendered_score(data: bytes) -> RenderedScore:
    """Decode a stored compressed render payload."""
    return RenderedScore(**json.loads(zlib.decompress(data)))
