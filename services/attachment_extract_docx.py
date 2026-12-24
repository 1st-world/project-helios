"""Extract DOCX paragraphs, lists, tables, headers, and footers as structured text."""

from collections.abc import Generator, Iterable
from io import BytesIO, StringIO

from docx import Document
from docx.document import Document as WordDocument
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml.ns import nsmap, qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

from services.local_work import check_local_cancelled


_MAX_TABLE_DEPTH = 32


def _value(element, path: str) -> str | None:
    """Read an optional WordprocessingML value without creating missing elements."""
    child = element.find(path, nsmap) if element is not None else None
    return child.get(qn("w:val")) if child is not None else None


def _level(value: str | None) -> int | None:
    """Accept the ten valid outline values, including the no-outline value."""
    try:
        number = int(value) if value is not None else -1
    except ValueError:
        return None
    return number if 0 <= number <= 9 else None


def _related_xml(document: WordDocument, relationship: str):
    """Read a related part only when it was saved with the document."""
    try:
        return document.part.part_related_by(relationship).element
    except KeyError:
        return None


class _WordStructure:
    """Resolve paragraph structure and serialize it in document order."""

    def __init__(self, document: WordDocument) -> None:
        """Index saved styles and list definitions for reuse across paragraphs."""
        styles = _related_xml(document, RELATIONSHIP_TYPE.STYLES)
        numbering = _related_xml(document, RELATIONSHIP_TYPE.NUMBERING)
        self._styles = self._index(styles, "w:style", "w:styleId")
        self._abstract_lists = self._index(numbering, "w:abstractNum", "w:abstractNumId")
        self._lists = self._index(numbering, "w:num", "w:numId")
        self._levels: dict[str, dict] = {}
        self._default_style = next(
            (
                style_id for style_id, style in self._styles.items()
                if style.get(qn("w:default")) in {"1", "true", "on"}
                and style.get(qn("w:type")) == "paragraph"
            ),
            None,
        )

    @staticmethod
    def _index(root, tag: str, key: str) -> dict:
        """Index direct XML children without copying their contents."""
        if root is None:
            return {}
        result = {}
        for child in root.iterchildren(qn(tag)):
            check_local_cancelled()
            identifier = child.get(qn(key))
            if identifier is not None:
                result[identifier] = child
        return result

    def _style_chain(self, style_id: str | None) -> Generator:
        """Visit the selected style and its bases once, including malformed cycles."""
        seen = set()
        while style_id in self._styles and style_id not in seen:
            check_local_cancelled()
            seen.add(style_id)
            style = self._styles[style_id]
            yield style_id, style
            style_id = _value(style, "w:basedOn")

    def _list_levels(self, number_id: str) -> dict:
        """Combine an abstract list and the levels replaced on its concrete instance."""
        if number_id in self._levels:
            return self._levels[number_id]
        numbering = self._lists.get(number_id)
        abstract = self._abstract_lists.get(_value(numbering, "w:abstractNumId"))
        seen = {number_id}
        # A numbering style can delegate to the concrete instance with its actual levels.
        overrides = []
        while numbering is not None:
            check_local_cancelled()
            overrides.append(numbering)
            linked_style = self._styles.get(_value(abstract, "w:numStyleLink"))
            linked_id = _value(linked_style, "w:pPr/w:numPr/w:numId")
            if linked_id not in self._lists or linked_id in seen:
                break
            seen.add(linked_id)
            numbering = self._lists[linked_id]
            abstract = self._abstract_lists.get(_value(numbering, "w:abstractNumId"))
        levels = self._index(abstract, "w:lvl", "w:ilvl")
        for instance in reversed(overrides):
            for key, override in self._index(instance, "w:lvlOverride", "w:ilvl").items():
                replacement = override.find(qn("w:lvl"))
                if replacement is not None:
                    levels[key] = replacement
        self._levels[number_id] = levels
        return levels

    def _prefix(self, paragraph: Paragraph) -> str:
        """Label the effective heading or list level of a nonempty paragraph."""
        direct = paragraph._p.pPr
        style_id = _value(direct, "w:pStyle") or self._default_style
        styles = list(self._style_chain(style_id))
        properties = [direct, *(style.find(qn("w:pPr")) for _, style in styles)]
        for prop in properties:
            outline = _level(_value(prop, "w:outlineLvl"))
            if outline is not None:
                if outline == 9:
                    break
                heading = outline + 1
                return f"{'#' * heading} " if heading <= 6 else f"[Heading {heading}] "

        number_id = next(
            (value for prop in properties if (value := _value(prop, "w:numPr/w:numId")) is not None),
            None,
        )
        if number_id is None or number_id == "0":
            return ""
        levels = self._list_levels(number_id)
        level = _level(_value(direct, "w:numPr/w:ilvl"))
        if level is None:
            level = next(
                (
                    _level(key) for inherited_id, _ in styles for key, definition in levels.items()
                    if _value(definition, "w:pStyle") == inherited_id
                    and key in {"0", "1", "2", "3", "4", "5", "6", "7", "8"}
                ),
                0,
            )
        level = min(level, 8)
        number_format = _value(levels.get(str(level)), "w:numFmt")
        marker = {
            None: "[List item] ",
            "none": "[List item] ",
            "bullet": "- ",
        }.get(number_format, "1. ")
        return f"{'    ' * level}{marker}"

    def blocks(
        self, blocks: Iterable[Paragraph | Table], indent: str = "", *, depth: int = 0,
    ) -> Generator[str, None, None]:
        """Emit readable paragraphs and tables while preserving their relative order."""
        for block in blocks:
            check_local_cancelled()
            if isinstance(block, Table):
                yield from self._table(block, indent, depth=depth + 1)
                continue
            content = block.text
            if not content or content.isspace():
                continue
            prefix = self._prefix(block)
            if "\n" not in content:
                yield f"{indent}{prefix}{content}"
                continue
            continuation = indent + " " * len(prefix)
            # Emit wrapped text one line at a time so repeated indent stays bounded.
            with StringIO(content) as lines:
                first = lines.readline().removesuffix("\n")
                yield f"{indent}{prefix}{first}"
                for line in lines:
                    yield continuation + line.removesuffix("\n")

    def _table(self, table: Table, indent: str, *, depth: int = 1) -> Generator[str, None, None]:
        """Keep a compact, explicit cell position without expanding merged cells."""
        if depth > _MAX_TABLE_DEPTH:
            raise ValueError("Word document table nesting exceeds the local parser limit.")
        started = False
        inner = indent + "  "
        for row_index, row in enumerate(table.rows, 1):
            column = row.grid_cols_before + 1
            for tc in row._tr.tc_lst:
                check_local_cancelled()
                span = tc.grid_span
                if tc.vMerge != "continue":
                    cell = _Cell(tc, table)
                    contents = self.blocks(cell.iter_inner_content(), inner + "  ", depth=depth)
                    first = next(contents, None)
                    if first is not None:
                        if not started:
                            yield f"{indent}[Table]"
                            started = True
                        merge = []
                        if span > 1:
                            merge.append(f"{span} columns")
                        if tc.vMerge == "restart":
                            merge.append("vertical merge")
                        label = f"R{row_index}C{column}" + (f" ({', '.join(merge)})" if merge else "")
                        yield f"{inner}{label}:"
                        yield first
                        yield from contents
                column += span
        if started:
            yield f"{indent}[End table]"


def word_sections(data: bytes) -> Generator[str, None, None]:
    """Extract body blocks and distinct saved headers and footers."""
    document = Document(BytesIO(data))
    structure = _WordStructure(document)
    yield from structure.blocks(document.iter_inner_content())
    seen = set()
    for index, section in enumerate(document.sections, 1):
        for label, region in (
            ("Header", section.header), ("First-page header", section.first_page_header),
            ("Even-page header", section.even_page_header),
            ("Footer", section.footer), ("First-page footer", section.first_page_footer),
            ("Even-page footer", section.even_page_footer),
        ):
            check_local_cancelled()
            if region.is_linked_to_previous:
                continue
            partname = region.part.partname
            if partname in seen:
                continue
            seen.add(partname)
            contents = structure.blocks(region.iter_inner_content())
            first = next(contents, None)
            if first is not None:
                yield f"[{label}, section {index}]"
                yield first
                yield from contents
