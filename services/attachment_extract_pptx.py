"""Extract slide text, speaker notes, picture alt text, and saved chart data from PPTX files.

Read slide and chart XML without rendering visuals or refreshing workbook data.
"""

import json
from collections.abc import Generator
from io import BytesIO

from pptx import Presentation
from pptx.exc import InvalidXmlError
from pptx.oxml.ns import qn

from services.local_work import check_local_cancelled


_CHART_EX_URI = "http://schemas.microsoft.com/office/drawing/2014/chartex"
_DECORATIVE_TAG = "{http://schemas.microsoft.com/office/drawing/2017/decorative}decorative"
_MISSING_CHART_DATA = "Some charts have missing or unsupported saved data."
_MAX_GROUP_DEPTH = 32
_SERIES_FIELDS = (
    ("c:cat", "Categories"),
    ("c:val", "Values"),
    ("c:xVal", "X values"),
    ("c:yVal", "Y values"),
    ("c:bubbleSize", "Bubble sizes"),
)
_DATA_TAGS = {
    qn(name) for name in ("c:strCache", "c:numCache", "c:multiLvlStrCache", "c:strLit", "c:numLit")
}


def _path(*tags: str) -> str:
    """Build an XML child path from the PowerPoint namespace prefixes."""
    return "/".join(map(qn, tags))


def _warn_missing_chart_data(notes: list[str]) -> None:
    """Report partial or unavailable chart data once per attachment."""
    if _MISSING_CHART_DATA not in notes:
        notes.append(_MISSING_CHART_DATA)


def _saved_data(element):
    """Locate literal data or a reference's local cache without reading its source."""
    for child in element:
        if child.tag in _DATA_TAGS:
            return child
        if child.tag in {qn("c:strRef"), qn("c:numRef"), qn("c:multiLvlStrRef")}:
            return next((node for node in child if node.tag in _DATA_TAGS), None)
    return None


def _chart_label(text_element) -> str:
    """Read chart and series text stored literally, in rich text, or in a cache."""
    if text_element is None:
        return ""
    rich = text_element.find(qn("c:rich"))
    if rich is not None:
        return " ".join(
            "".join(run.text or "" for run in paragraph.iter(qn("a:t")))
            for paragraph in rich.iterchildren(qn("a:p"))
        ).strip()
    literal = text_element.find(qn("c:v"))
    if literal is not None:
        return (literal.text or "").strip()
    data = _saved_data(text_element)
    return (data.findtext(_path("c:pt", "c:v")) or "").strip() if data is not None else ""


def _point_lines(points, notes: list[str]) -> Generator[str, None, None]:
    """Read only stored points and keep their zero-based indices."""
    for point in points.iterchildren(qn("c:pt")):
        check_local_cancelled()
        index = point.get("idx", "")
        value = point.findtext(qn("c:v"))
        if not (index.isascii() and index.isdecimal() and len(index) <= 10) or value is None:
            _warn_missing_chart_data(notes)
            continue
        yield f"    {int(index)}={json.dumps(value, ensure_ascii=False)}"


def _series_data(element, label: str, notes: list[str]) -> Generator[str, None, None]:
    """Emit indexed values with their role, format, and any saved category levels."""
    data = _saved_data(element)
    emitted = False
    if data is not None:
        fmt = data.findtext(qn("c:formatCode"))
        suffix = f" (format: {fmt})" if fmt and fmt != "General" else ""
        if data.tag == qn("c:multiLvlStrCache"):
            groups = (
                (f"{label}, level {number}", level)
                for number, level in enumerate(data.iterchildren(qn("c:lvl")), 1)
            )
        else:
            groups = ((f"{label}{suffix}", data),)
        for heading, points in groups:
            check_local_cancelled()
            lines = _point_lines(points, notes)
            first = next(lines, None)
            if first is not None:
                emitted = True
                yield f"  {heading}:"
                yield first
                yield from lines
    if not emitted:
        _warn_missing_chart_data(notes)


def _series_sections(series, notes: list[str]) -> Generator[str, None, None]:
    """Keep category, numeric, scatter, and bubble fields in their series."""
    if all(series.find(qn(tag)) is None for tag in ("c:val", "c:yVal")):
        _warn_missing_chart_data(notes)
    for tag, label in _SERIES_FIELDS:
        element = series.find(qn(tag))
        if element is not None:
            yield from _series_data(element, label, notes)


def _chart_sections(shape, notes: list[str]) -> Generator[str, None, None]:
    """Read a classic chart's saved titles and series, including combination charts."""
    try:
        chart = shape.chart._element.find(qn("c:chart"))
    except (AttributeError, InvalidXmlError, KeyError, ValueError):
        _warn_missing_chart_data(notes)
        return
    if chart is None:
        _warn_missing_chart_data(notes)
        return

    title = _chart_label(chart.find(_path("c:title", "c:tx")))
    plot_area = chart.find(qn("c:plotArea"))
    started = bool(title)
    if title:
        yield f"Chart: {title}"
    series_number = 0
    if plot_area is not None:
        for plot in plot_area:
            check_local_cancelled()
            for series in plot.iterchildren(qn("c:ser")):
                check_local_cancelled()
                series_number += 1
                name = _chart_label(series.find(qn("c:tx")))
                values = _series_sections(series, notes)
                first = next(values, None)
                if not name and first is None:
                    continue
                if not started:
                    yield "Chart"
                    started = True
                yield f"Series {series_number}: {name}" if name else f"Series {series_number}"
                if first is not None:
                    yield first
                    yield from values
    if not series_number:
        _warn_missing_chart_data(notes)


def _picture_alt(element) -> str:
    """Read saved alternate text from pictures, including picture placeholders."""
    properties = element.find(_path("p:nvPicPr", "p:cNvPr"))
    if properties is None:
        return ""
    decorative = properties.find(f"{_path('a:extLst', 'a:ext')}/{_DECORATIVE_TAG}")
    if decorative is not None and decorative.get("val") in {"1", "true"}:
        return ""
    title = properties.get("title", "").strip()
    description = properties.get("descr", "").strip()
    if title and description and title != description:
        return f"{title}\n{description}"
    return description or title


def _shape_sections(shapes, notes: list[str], *, depth: int = 0) -> Generator[str, None, None]:
    """Visit existing slide content and grouped shapes in saved order."""
    if depth > _MAX_GROUP_DEPTH:
        raise ValueError("Presentation group nesting exceeds the local parser limit.")
    for shape in shapes:
        check_local_cancelled()
        if hasattr(shape, "shapes"):
            yield from _shape_sections(shape.shapes, notes, depth=depth + 1)
        elif shape.has_chart:
            yield from _chart_sections(shape, notes)
        elif shape._element.tag == qn("p:graphicFrame"):
            graphic = shape._element.find(_path("a:graphic", "a:graphicData"))
            if graphic is not None and graphic.get("uri") == _CHART_EX_URI:
                _warn_missing_chart_data(notes)
            elif shape.has_table:
                for row in shape.table.rows:
                    check_local_cancelled()
                    text = "\t".join(cell.text for cell in row.cells)
                    if text.strip():
                        yield text
        elif shape._element.tag == qn("p:pic"):
            alt = _picture_alt(shape._element)
            if alt:
                yield f"Picture alt text: {alt}"
        elif shape.has_text_frame:
            text = shape.text_frame.text
            if text.strip():
                yield text


def presentation_sections(data: bytes, notes: list[str]) -> Generator[str, None, None]:
    """Emit nonempty slides and existing speaker notes with their original numbering."""
    presentation = Presentation(BytesIO(data))
    for number, slide in enumerate(presentation.slides, 1):
        check_local_cancelled()
        sections = _shape_sections(slide.shapes, notes)
        first = next(sections, None)
        if first is not None:
            yield f"Slide: {number}"
            yield first
            yield from sections
        notes_frame = slide.notes_slide.notes_text_frame if slide.has_notes_slide else None
        if notes_frame is not None:
            text = notes_frame.text
            if text.strip():
                if first is None:
                    yield f"Slide: {number}"
                yield f"Notes: {text}"
