"""Render a RenderCV model as a Word `.docx` laid out like the PDF.

Built from the same Markdown-processed model as `templates/html/Full.html`,
with each field's Markdown turned into HTML by `render.py` and then into Word runs,
so links, emphasis, en dashes, and nested sub-bullets match the HTML.

It uses the PDF's XCharter, embedded by `docx_fonts.py`,
so Word lays it out like the PDF, with the same line breaks and page breaks.
"""

import copy
import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from itertools import groupby
from pathlib import Path
from typing import cast

import typst
from docx import Document
from docx.document import Document as DocumentObject
from docx.enum.section import WD_SECTION_START
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING, WD_TAB_ALIGNMENT
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.oxml.xmlchemy import BaseOxmlElement
from docx.shared import Emu, Length, Pt, RGBColor
from docx.styles.style import ParagraphStyle
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from pydantic_extra_types.color import Color as PydanticColor
from rendercv.schema.models.rendercv_model import RenderCVModel

from docx_fonts import FAMILY, advance_em, cap_height_em, embed_fonts, text_width

ROOT = Path(__file__).parent
FONT = FAMILY
# Typst sets lines from cap height to baseline, so a line's pitch is the cap height plus the leading.
CAP_HEIGHT_EM = cap_height_em()
# RenderCV's `Preamble.j2.typ` draws a `●` bullet as `text(13pt, [•], baseline: -0.6pt)`.
BIG_BULLET_SIZE = Pt(13)
BIG_BULLET_RAISE = Pt(0.6)
# The PDF's top-level bullet is 13pt, so its line stands this much taller than plain text, measured off the PDF.
BULLET_LINE_EXTRA = Pt(2.0)
# How much higher Word must start a page for its first baseline to land where the PDF's does, measured off the PDF.
TOP_MARGIN_SHIFT = Pt(3.5)
# Spacing around section titles, measured so their baselines land as in the PDF.
SECTION_TITLE_SPACE_ABOVE = Pt(8.6)
FIRST_SECTION_TITLE_SPACE_ABOVE = Pt(5.9)
SECTION_TITLE_SPACE_BELOW = Pt(5.8)
# Spacing above the header's two lines of links, measured the same way.
HEADER_CONTACT_SPACE_ABOVE = Pt(2.8)
HEADER_WEB_SPACE_ABOVE = Pt(4.1)
# The name's exact line height, measured so its baseline lands as in the PDF.
NAME_LINE_HEIGHT_EM = 0.99
# The logo box in the left margin, as in `ExperienceEntry.j2.typ`.
LOGO_WIDTH = Length(int(0.39 * 914400))
LOGO_HEIGHT = Length(int(0.24 * 914400))
# The `w:pPr` children that the schema puts after `w:pBdr`.
PPR_AFTER_PBDR = (
    "w:shd",
    "w:tabs",
    "w:suppressAutoHyphens",
    "w:kinsoku",
    "w:wordWrap",
    "w:overflowPunct",
    "w:topLinePunct",
    "w:autoSpaceDE",
    "w:autoSpaceDN",
    "w:bidi",
    "w:adjustRightInd",
    "w:snapToGrid",
    "w:spacing",
    "w:ind",
    "w:contextualSpacing",
    "w:mirrorIndents",
    "w:suppressOverlap",
    "w:jc",
    "w:textDirection",
    "w:textAlignment",
    "w:textboxTightWrap",
    "w:outlineLvl",
    "w:divId",
    "w:cnfStyle",
    "w:rPr",
    "w:sectPr",
    "w:pPrChange",
)

# The `w:rPr` children that the schema puts after `w:kern`.
RPR_AFTER_KERN = (
    "w:position",
    "w:sz",
    "w:szCs",
    "w:highlight",
    "w:u",
    "w:effect",
    "w:bdr",
    "w:shd",
    "w:fitText",
    "w:vertAlign",
    "w:rtl",
    "w:cs",
    "w:em",
    "w:lang",
    "w:eastAsianLayout",
    "w:specVanish",
    "w:oMath",
)


@dataclass
class Span:
    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False
    href: str | None = None


@dataclass
class Block:
    """A paragraph, or a list item at some nesting level (0 is top-level)."""

    level: int | None
    runs: list[Span] = field(default_factory=list)


def smart_quotes(text: str) -> str:
    """Curl straight quotes, as Typst does in the PDF."""
    text = re.sub(r"(?<![\w.,!?])\"", "“", text).replace('"', "”")
    return re.sub(r"(?<![\w.,!?])'", "‘", text).replace("'", "’")


class HtmlToBlocks(HTMLParser):
    """Flatten the HTML from `render.markdown_to_html` into paragraphs and list items."""

    def __init__(self) -> None:
        super().__init__()
        self.blocks: list[Block] = []
        self.current: Block | None = None
        self.list_depth = 0
        self.bold = 0
        self.italic = 0
        self.code = 0
        self.href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        match tag:
            case "p":
                if self.list_depth == 0:
                    self.current = Block(None)
                    self.blocks.append(self.current)
            case "ul" | "ol":
                self.list_depth += 1
                self.current = None
            case "li":
                self.current = Block(self.list_depth - 1)
                self.blocks.append(self.current)
            case "strong" | "b":
                self.bold += 1
            case "em" | "i":
                self.italic += 1
            case "code":
                self.code += 1
            case "a":
                self.href = dict(attrs).get("href")
            case "br":
                self.handle_data(" ")

    def handle_endtag(self, tag: str) -> None:
        match tag:
            case "p" if self.list_depth == 0:
                self.current = None
            case "ul" | "ol":
                self.list_depth -= 1
                self.current = None
            case "li":
                self.current = None
            case "strong" | "b":
                self.bold -= 1
            case "em" | "i":
                self.italic -= 1
            case "code":
                self.code -= 1
            case "a":
                self.href = None

    def handle_data(self, data: str) -> None:
        # Curl quotes knowing the character before, which may end an earlier run.
        previous = self.current.runs[-1].text[-1:] if self.current and self.current.runs else ""
        text = smart_quotes(previous + data.replace("\n", " "))[len(previous) :]
        if self.current is None:
            if not text.strip():
                return
            # Inline HTML has no `<p>`.
            self.current = Block(None)
            self.blocks.append(self.current)
        if not self.current.runs:
            text = text.lstrip()
        if text:
            self.current.runs.append(Span(text, self.bold > 0, self.italic > 0, self.code > 0, self.href))

    def close(self) -> None:
        super().close()
        for block in self.blocks:
            if block.runs:
                block.runs[-1].text = block.runs[-1].text.rstrip()


def html_to_blocks(html: str) -> list[Block]:
    parser = HtmlToBlocks()
    parser.feed(html)
    parser.close()
    return [b for b in parser.blocks if any(r.text for r in b.runs)]


def split_spans(spans: list[Span], index: int) -> tuple[list[Span], list[Span]]:
    """Split `spans` at a character index into their joined text."""
    left: list[Span] = []
    right: list[Span] = []
    start = 0
    for span in spans:
        end = start + len(span.text)
        if end <= index:
            left.append(span)
        elif start >= index:
            right.append(span)
        else:
            left.append(replace(span, text=span.text[: index - start]))
            right.append(replace(span, text=span.text[index - start :]))
        start = end
    return left, right


def spans_width(spans: list[Span], size: float) -> float:
    # Word kerns across runs in the same font, like a link and the text after it, so measure those together.
    return sum(
        text_width("".join(s.text for s in group), bold, italic, size)
        for (bold, italic), group in groupby(spans, lambda s: (s.bold, s.italic))
    )


def break_line(spans: list[Span], width: float, size: float) -> tuple[list[Span], list[Span]]:
    """Split `spans` into the first line and the rest where Word would wrap them at `width`, both in points.

    Like Word, break after the last space or hyphen whose text before it fits, letting spaces hang past the end.
    """
    text = "".join(s.text for s in spans)
    if spans_width(spans, size) <= width:
        return spans, []
    best = None
    for end in (i + 1 for i, c in enumerate(text) if c in " -"):
        if spans_width(split_spans(spans, len(text[:end].rstrip(" ")))[0], size) > width:
            break
        best = end
    if best is None:
        return spans, []
    first, rest = split_spans(spans, best)
    first[-1] = replace(first[-1], text=first[-1].text.rstrip(" "))
    return first, rest


def length(value: str, em: float) -> Length:
    """Convert a Typst length like `0.5in`, `0.4cm`, `10pt`, or `1.2em` to a Word length."""
    m = re.fullmatch(r"\s*([\d.]+)\s*(in|cm|mm|pt|em)\s*", value)
    if not m:
        raise ValueError(f"unsupported length: {value!r}")
    number = float(m[1])
    points = {"in": 72, "cm": 72 / 2.54, "mm": 72 / 25.4, "pt": 1, "em": em}[m[2]] * number
    return Pt(points)


def rgb(color: PydanticColor) -> RGBColor:
    r, g, b = color.as_rgb_tuple()[:3]
    return RGBColor(r, g, b)


def add_child(element: BaseOxmlElement, tag: str, **attrs: str) -> BaseOxmlElement:
    child = OxmlElement(tag)
    for name, value in attrs.items():
        child.set(qn(f"w:{name}"), value)
    element.append(child)
    return child


class ResumeDocx:
    def __init__(self, model: RenderCVModel, markdown_to_html: Callable[[str], str]) -> None:
        self.model = model
        self.markdown_to_html = markdown_to_html
        design = model.design
        self.design = design
        self.body_pt = length(design.typography.font_size.body, 10).pt
        self.em = self.body_pt
        self.pitch = Pt(self.body_pt * CAP_HEIGHT_EM + length(design.typography.line_spacing, self.em).pt)
        self.link_color = rgb(design.colors.links)
        self.body_color = rgb(design.colors.body)
        self.doc: DocumentObject = Document()
        section = self.doc.sections[0]
        section.start_type = WD_SECTION_START.NEW_PAGE
        page_width = Pt(8.5 * 72)
        self.left_margin = length(design.page.left_margin, self.em)
        right_margin = length(design.page.right_margin, self.em)
        section.page_width = page_width
        section.page_height = Pt(11 * 72)
        # Typst puts a page's first cap height at the margin, but Word puts its exact line's top there.
        section.top_margin = Pt(length(design.page.top_margin, self.em).pt - TOP_MARGIN_SHIFT.pt)
        section.bottom_margin = length(design.page.bottom_margin, self.em)
        section.left_margin = self.left_margin
        section.right_margin = right_margin
        self.text_width = Emu(page_width - self.left_margin - right_margin)
        self.setup_styles()
        self.bullets_num_id = self.add_bullet_numbering()
        self.logo_id = 1000

    def setup_styles(self) -> None:
        normal = cast(ParagraphStyle, self.doc.styles["Normal"])
        normal.font.name = FONT
        normal.font.size = Pt(self.body_pt)
        normal.font.color.rgb = self.body_color
        r_pr = normal.element.get_or_add_rPr()
        r_fonts = r_pr.get_or_add_rFonts()
        for attr in ("ascii", "hAnsi", "cs", "eastAsia"):
            r_fonts.set(qn(f"w:{attr}"), FONT)
        # Kern and make ligatures like Typst does, so lines are as wide as the PDF's.
        kern = OxmlElement("w:kern")
        kern.set(qn("w:val"), "2")
        r_pr.insert_element_before(kern, *RPR_AFTER_KERN)
        ligatures = OxmlElement("w14:ligatures")
        ligatures.set(qn("w14:val"), "standard")
        r_pr.append(ligatures)
        fmt = normal.paragraph_format
        fmt.space_before = 0
        fmt.space_after = 0
        fmt.line_spacing_rule = WD_LINE_SPACING.EXACTLY
        fmt.line_spacing = self.pitch
        self.doc.core_properties.title = self.model.settings.pdf_title
        self.doc.core_properties.author = self.model.cv.name or ""

    def add_bullet_numbering(self) -> int:
        """Add a two-level bullet list like the PDF's, returning its `numId`."""
        highlights = self.design.entries.highlights
        numbering = self.doc.part.numbering_part.element
        abstract_ids = [int(a.get(qn("w:abstractNumId"))) for a in numbering.findall(qn("w:abstractNum"))]
        abstract_id = max(abstract_ids, default=0) + 1
        abstract = OxmlElement("w:abstractNum")
        abstract.set(qn("w:abstractNumId"), str(abstract_id))
        add_child(abstract, "w:multiLevelType", val="multilevel")
        gap = length(highlights.space_between_bullet_and_text, self.em).pt
        # Each level's bullet starts where the level above's text does, like Typst's nested lists.
        bullet_in = 0.0
        for ilvl, marker in enumerate((highlights.bullet, highlights.nested_bullet)):
            bullet, size, raise_pt = self.bullet_glyph(marker)
            text_in = bullet_in + advance_em(bullet) * size + gap
            lvl = add_child(abstract, "w:lvl", ilvl=str(ilvl))
            add_child(lvl, "w:start", val="1")
            add_child(lvl, "w:numFmt", val="bullet")
            add_child(lvl, "w:lvlText", val=bullet)
            add_child(lvl, "w:lvlJc", val="left")
            ppr = add_child(lvl, "w:pPr")
            tabs = add_child(ppr, "w:tabs")
            add_child(tabs, "w:tab", val="num", pos=str(round(text_in * 20)))
            add_child(ppr, "w:ind", left=str(round(text_in * 20)), hanging=str(round((text_in - bullet_in) * 20)))
            rpr = add_child(lvl, "w:rPr")
            add_child(rpr, "w:rFonts", ascii=FONT, hAnsi=FONT, cs=FONT, hint="default")
            # In half-points.
            add_child(rpr, "w:position", val=str(round(raise_pt * 2)))
            add_child(rpr, "w:sz", val=str(round(size * 2)))
            bullet_in = text_in
        # `w:abstractNum`s must all come before the `w:num`s.
        first_num = numbering.find(qn("w:num"))
        if first_num is not None:
            first_num.addprevious(abstract)
        else:
            numbering.append(abstract)
        num_ids = [int(n.get(qn("w:numId"))) for n in numbering.findall(qn("w:num"))]
        num_id = max(num_ids, default=0) + 1
        num = add_child(numbering, "w:num", numId=str(num_id))
        add_child(num, "w:abstractNumId", val=str(abstract_id))
        return num_id

    def bullet_glyph(self, marker: str) -> tuple[str, float, float]:
        """The bullet, its size, and how far to raise it, in points, as RenderCV's `Preamble.j2.typ` draws `marker`."""
        if marker == "●":
            return "•", BIG_BULLET_SIZE.pt, BIG_BULLET_RAISE.pt
        return marker, self.body_pt, 0.0

    def add_runs(
        self,
        paragraph: Paragraph,
        runs: list[Span],
        plain_links: bool = False,
        size: Length | None = None,
        color: RGBColor | None = None,
    ) -> None:
        for r in runs:
            if r.href:
                self.add_hyperlink(paragraph, r, plain_links, size, color)
            else:
                self.style_run(paragraph.add_run(r.text), r, size, color)

    def style_run(self, run: Run, r: Span, size: Length | None, color: RGBColor | None) -> None:
        font = run.font
        if r.bold:
            font.bold = True
        if r.italic:
            font.italic = True
        if r.code:
            font.name = "Consolas"
        if size is not None:
            font.size = size
        if color is not None:
            font.color.rgb = color

    def add_hyperlink(
        self, paragraph: Paragraph, r: Span, plain: bool, size: Length | None, color: RGBColor | None
    ) -> None:
        assert r.href is not None
        rel_id = paragraph.part.relate_to(r.href, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
        hyperlink = OxmlElement("w:hyperlink")
        hyperlink.set(qn("r:id"), rel_id)
        # Build the run with python-docx, then move it into the hyperlink.
        run = paragraph.add_run(r.text)
        if not plain:
            color = self.link_color
            run.font.underline = True
        self.style_run(run, r, size, color)
        hyperlink.append(run._r)
        paragraph._p.append(hyperlink)

    def paragraph(self, space_before: Length | int = 0) -> Paragraph:
        p = self.doc.add_paragraph()
        p.paragraph_format.space_before = space_before
        return p

    def inline(self, markdown: str) -> list[Span]:
        blocks = html_to_blocks(self.markdown_to_html(markdown))
        runs: list[Span] = []
        for i, b in enumerate(blocks):
            if i:
                runs.append(Span(" "))
            runs.extend(b.runs)
        return runs

    def add_blocks(self, markdown: str, first_space: Length | int, item_space: Length) -> list[Paragraph]:
        """Add paragraphs and list items, the first `first_space` below what's above, the rest `item_space` apart.

        Sub-bullets are always the PDF's space between highlights apart.
        """
        paragraphs = []
        for i, block in enumerate(html_to_blocks(self.markdown_to_html(markdown))):
            space = first_space if i == 0 else self.nested_item_space if block.level else item_space
            if block.level == 0:
                space = Pt(Length(space).pt + BULLET_LINE_EXTRA.pt)
            p = self.paragraph(space)
            if block.level is not None:
                p_pr = p._p.get_or_add_pPr()
                num_pr = p_pr.get_or_add_numPr()
                num_pr.get_or_add_ilvl().val = min(block.level, 1)
                num_pr.get_or_add_numId().val = self.bullets_num_id
            self.add_runs(p, block.runs)
            paragraphs.append(p)
        return paragraphs

    def header(self) -> None:
        cv = self.model.cv
        design = self.design
        name_size = length(design.typography.font_size.name, self.em)
        p = self.paragraph()
        # Exactly spaced, to put the name's baseline where the PDF has it.
        p.paragraph_format.line_spacing = Pt(NAME_LINE_HEIGHT_EM * name_size.pt)
        # The name centered, with the top note right-aligned on the same baseline.
        tabs = p.paragraph_format.tab_stops
        tabs.add_tab_stop(Emu(self.text_width // 2), WD_TAB_ALIGNMENT.CENTER)
        tabs.add_tab_stop(self.text_width, WD_TAB_ALIGNMENT.RIGHT)
        p.add_run("\t")
        name = p.add_run(cv.name or "")
        name.font.size = name_size
        name.font.bold = design.typography.bold.name
        if cv._top_note:
            p.add_run("\t")
            self.add_runs(
                p,
                self.inline(cv._top_note),
                size=Pt(0.9 * self.body_pt),
                color=rgb(design.colors.top_note),
            )
        web = [c for c in cv._connections if "](https://" in c]
        contact = [c for c in cv._connections if c not in web]
        for line, plain in ((contact, True), (web, False)):
            if not line:
                continue
            # The PDF spaces its two lines of links a bit apart.
            p = self.paragraph(HEADER_WEB_SPACE_ABOVE if line is web else HEADER_CONTACT_SPACE_ABOVE)
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            for i, connection in enumerate(line):
                if i:
                    p.add_run(f"   {design.header.connections.separator}   ")
                self.add_runs(p, self.inline(connection), plain_links=plain)

    def section_title(self, title: str, first: bool) -> None:
        design = self.design
        p = self.paragraph(FIRST_SECTION_TITLE_SPACE_ABOVE if first else SECTION_TITLE_SPACE_ABOVE)
        fmt = p.paragraph_format
        fmt.keep_with_next = True
        size = length(design.typography.font_size.section_titles, self.em)
        fmt.line_spacing = Pt(size.pt * 1.15)
        run = p.add_run(title)
        run.font.size = size
        run.font.bold = design.typography.bold.section_titles
        # A rule under the title, like the PDF's `with_full_line`.
        p_pr = p._p.get_or_add_pPr()
        border = OxmlElement("w:pBdr")
        p_pr.insert_element_before(border, *PPR_AFTER_PBDR)
        thickness = length(design.section_titles.line_thickness, self.em).pt
        add_child(border, "w:bottom", val="single", sz=str(max(2, round(thickness * 8))), space="1", color="auto")
        self.next_space = SECTION_TITLE_SPACE_BELOW

    def logo(self, paragraph: Paragraph, name: str) -> None:
        """Float the logo in the left margin, centered on the title line, like the PDF."""
        path = ROOT / "logos" / name
        if path.suffix == ".svg":
            image = io.BytesIO(
                typst.compile(
                    f'#set page(width: auto, height: auto, margin: 0pt, fill: none)\n#image("{name}", height: 1in)'.encode(),
                    # The stub ties `root`'s type to `input`'s, but it takes a path either way.
                    root=str(ROOT / "logos"),  # pyright: ignore[reportArgumentType]
                    format="png",
                    ppi=400,
                )
            )
        else:
            image = io.BytesIO(path.read_bytes())
        run = paragraph.add_run()
        inline_shape = run.add_picture(image)
        scale = min(LOGO_WIDTH / inline_shape.width, LOGO_HEIGHT / inline_shape.height)
        width = int(inline_shape.width * scale)
        height = int(inline_shape.height * scale)
        inline = inline_shape._inline
        anchor = OxmlElement("wp:anchor")
        for attr, value in {
            "distT": "0",
            "distB": "0",
            "distL": "0",
            "distR": "0",
            "simplePos": "0",
            "relativeHeight": str(self.logo_id),
            "behindDoc": "0",
            "locked": "0",
            "layoutInCell": "1",
            "allowOverlap": "1",
        }.items():
            anchor.set(attr, value)
        simple_pos = OxmlElement("wp:simplePos")
        simple_pos.set("x", "0")
        simple_pos.set("y", "0")
        anchor.append(simple_pos)
        # Centered horizontally in the box `ExperienceEntry.j2.typ` puts in the margin.
        box_left = -(self.left_margin + LOGO_WIDTH) // 2
        x = box_left + (LOGO_WIDTH - width) // 2
        # Centered vertically on the title's capitals, which in Word, measured off its PDF export,
        # are centered about 0.9em below the top of an exactly spaced line, not counting space before.
        y = Pt(0.9 * self.body_pt) - height // 2
        for tag, relative_from, offset in (("wp:positionH", "column", x), ("wp:positionV", "paragraph", y)):
            position = OxmlElement(tag)
            position.set("relativeFrom", relative_from)
            pos_offset = OxmlElement("wp:posOffset")
            pos_offset.text = str(int(offset))
            position.append(pos_offset)
            anchor.append(position)
        extent = copy.deepcopy(inline.find(qn("wp:extent")))
        extent.set("cx", str(width))
        extent.set("cy", str(height))
        anchor.append(extent)
        anchor.append(OxmlElement("wp:effectExtent"))
        for attr in ("l", "t", "r", "b"):
            anchor[-1].set(attr, "0")
        anchor.append(OxmlElement("wp:wrapNone"))
        doc_pr = inline.find(qn("wp:docPr"))
        doc_pr.set("id", str(self.logo_id))
        doc_pr.set("descr", "")
        self.logo_id += 1
        for tag in ("wp:docPr", "wp:cNvGraphicFramePr", "a:graphic"):
            anchor.append(inline.find(qn(tag)))
        for ext in anchor.iter(qn("a:ext")):
            ext.set("cx", str(width))
            ext.set("cy", str(height))
        inline.getparent().replace(inline, anchor)

    def entry_title(self, section_type: str, entry: object) -> Paragraph:
        design = self.design
        lines = entry.main_column.splitlines()  # pyright: ignore[reportAttributeAccessIssue]
        date = ", ".join(getattr(entry, "date_and_location_column", "").splitlines())
        p = self.paragraph(self.next_space)
        tabs = p.paragraph_format.tab_stops
        date_width = length(design.entries.date_and_location_width, self.em)
        gap = length(design.entries.space_between_columns, self.em)
        column_width = Emu(self.text_width - date_width - gap)
        location = getattr(entry, "location", None)
        if section_type == "EducationEntry":
            school = f"**{entry.institution}**"  # pyright: ignore[reportAttributeAccessIssue]
            details = lines[0].removeprefix(school).removeprefix(",").strip()
            if location and details.endswith(location):
                details = details[: -len(location)].rstrip()
            else:
                location = None
            title = self.inline(school + (f", {details}" if details else ""))
        else:
            location = None
            title = self.inline(lines[0])
        rest: list[Span] = []
        if date:
            # Wrap the title short of the date column, with the date in the right indent, like the PDF's two columns.
            p.paragraph_format.right_indent = Emu(date_width + gap)
            tabs.add_tab_stop(self.text_width, WD_TAB_ALIGNMENT.RIGHT)
            if not location:
                # Break a long title where Word would wrap it, so the date goes on its first line, like the PDF.
                title, rest = break_line(title, column_width.pt, self.body_pt)
        self.add_runs(p, title)
        if location:
            # Push the location (e.g. a gap year) right, next to the dates, like `EducationEntry.j2.typ`.
            tabs.add_tab_stop(column_width, WD_TAB_ALIGNMENT.RIGHT)
            p.add_run("\t")
            self.add_runs(p, self.inline(location))
        if date:
            p.add_run("\t")
            self.add_runs(p, self.inline(date))
        if rest:
            p.add_run().add_break()
            self.add_runs(p, rest)
        if logo := getattr(entry, "logo", None):
            self.logo(p, logo)
        return p

    def sections(self) -> None:
        design = self.design
        between_text = length(design.sections.space_between_text_based_entries, self.em)
        between_regular = length(design.sections.space_between_regular_entries, self.em)
        item_space = length(design.entries.highlights.space_between_items, self.em)
        self.nested_item_space = item_space
        above_highlights = length(design.entries.highlights.space_above, self.em)
        for s_i, section in enumerate(self.model.cv.rendercv_sections):
            self.section_title(section.title, s_i == 0)
            previous_education = False
            for e_i, entry in enumerate(section.entries):
                match section.entry_type:
                    case "TextEntry":
                        self.add_blocks(entry, self.next_space, between_text)
                        self.next_space = between_text
                    case "BulletEntry":
                        self.add_blocks(f"- {entry.bullet}", self.next_space if e_i == 0 else between_text, between_text)
                    case "OneLineEntry":
                        self.add_blocks(entry.main_column, self.next_space, between_text)
                        self.next_space = between_text
                    case _:
                        # Education entries stack without the usual gap, like `EducationEntry.j2.typ`.
                        if previous_education:
                            self.next_space = 0
                        title = self.entry_title(section.entry_type, entry)
                        previous_education = section.entry_type == "EducationEntry"
                        rest = "\n".join(entry.main_column.splitlines()[1:])
                        paragraphs = [title] + (self.add_blocks(rest, above_highlights, item_space) if rest.strip() else [])
                        # Keep each entry on one page, unless it's marked `split`.
                        if getattr(entry, "split", None) != "true":
                            for p in paragraphs[:-1]:
                                p.paragraph_format.keep_with_next = True
                        else:
                            title.paragraph_format.keep_with_next = True
                        for p in paragraphs:
                            p.paragraph_format.keep_together = True
                        # `ExperienceEntry.j2.typ` wraps each entry in a block, which takes the text-based spacing.
                        between = between_text if section.entry_type == "ExperienceEntry" else between_regular
                        self.next_space = between
                        if getattr(entry, "logo", None) and len(paragraphs) == 1:
                            # The logo is taller than the title line, so make room before the next entry's logo.
                            self.next_space = Pt(between.pt + 0.1 * 72)

    def build(self) -> DocumentObject:
        self.next_space: Length | int = 0
        self.header()
        self.sections()
        return self.doc


def write_docx(model: RenderCVModel, markdown_to_html: Callable[[str], str], path: Path) -> None:
    docx = io.BytesIO()
    ResumeDocx(model, markdown_to_html).build().save(docx)
    path.write_bytes(embed_fonts(docx.getvalue()))
