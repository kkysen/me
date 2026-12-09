"""Embed the PDF's XCharter font in a Word `.docx`.

XCharter ships with `rendercv_fonts` as CFF-based OpenType,
but Word only embeds fonts with TrueType outlines,
so this converts its outlines to TrueType quadratics, as `fontTools`' `otf2ttf` does,
and embeds the four styles as obfuscated `.odttf` parts, per ECMA-376 Part 1, section 17.8.
Apps that ignore embedded fonts see the font table's alternate name, Georgia, the closest common serif.

The fonts' license, Bitstream's Charter license (in `rendercv_fonts/XCharter/README`),
allows modifying and redistributing them as long as its notice stays intact,
so this copies the notice into each font's license `name` entry.
"""

import io
import uuid
import zipfile
from functools import cache
from pathlib import Path
from typing import Protocol, cast

import lxml.etree
import rendercv_fonts
import uharfbuzz as hb
from fontTools import subset
from fontTools.pens.cu2quPen import Cu2QuPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont, newTable
from fontTools.ttLib.tables._g_l_y_f import Glyph

FAMILY = "XCharter"
# The fallback for apps that ignore embedded fonts.
FALLBACK = "Georgia"
FONTS_DIR = Path(rendercv_fonts.__file__).parent / FAMILY
# Word's embedding slot for each style, and the file it comes from.
STYLES = {
    "embedRegular": "Regular",
    "embedBold": "Bold",
    "embedItalic": "Italic",
    "embedBoldItalic": "BoldItalic",
}
# Keep Latin, punctuation, and symbols, so the embedded fonts still cover edits, but drop small caps, Greek, and Cyrillic.
UNICODES = [
    *range(0x20, 0x7F),
    *range(0xA0, 0x250),
    *range(0x2000, 0x2070),
    *range(0x20A0, 0x20C0),
    *range(0x2100, 0x2200),
    *range(0x2200, 0x2300),
    *range(0x25A0, 0x2600),
]
EM_SPACE = 0x2003
EM_SPACE_GLYPH = "uni2003"
# The end of the notice that Bitstream's license says to keep.
TRADEMARK = "BITSTREAM CHARTER is a registered trademark of Bitstream Inc."
# The tolerance for approximating cubic curves with quadratics, in font units (1000 per em), as in `otf2ttf`.
MAX_ERR = 1.0

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
FONT_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/font"
FONT_TYPE = "application/vnd.openxmlformats-officedocument.obfuscatedFont"
# The `w:settings` children that the schema puts after `w:embedTrueTypeFonts`.
SETTINGS_AFTER_EMBED = (
    "embedSystemFonts",
    "saveSubsetFonts",
    "saveFormsData",
    "mirrorMargins",
    "alignBordersAndEdges",
    "bordersDoNotSurroundHeader",
    "bordersDoNotSurroundFooter",
    "gutterAtTop",
    "hideSpellingErrors",
    "hideGrammaticalErrors",
    "activeWritingStyle",
    "proofState",
    "formsDesign",
    "attachedTemplate",
    "linkStyles",
    "stylePaneFormatFilter",
    "stylePaneSortMethod",
    "documentType",
    "mailMerge",
    "revisionView",
    "trackRevisions",
    "doNotTrackMoves",
    "doNotTrackFormatting",
    "documentProtection",
    "autoFormatOverride",
    "styleLockTheme",
    "styleLockQFSet",
    "defaultTabStop",
)


def w(tag: str) -> str:
    return f"{{{W}}}{tag}"


class Glyf(Protocol):
    glyphOrder: list[str]
    glyphs: dict[str, Glyph]


class Head(Protocol):
    unitsPerEm: int
    glyphDataFormat: int


class Hmtx(Protocol):
    metrics: dict[str, tuple[int, int]]


class Maxp(Protocol):
    tableVersion: int
    maxZones: int
    maxTwilightPoints: int
    maxStorage: int
    maxFunctionDefs: int
    maxInstructionDefs: int
    maxStackElements: int
    maxSizeOfInstructions: int


class OS2(Protocol):
    sCapHeight: int


class Post(Protocol):
    formatType: float
    extraNames: list[str]
    mapping: dict[str, int]
    glyphOrder: list[str]


def table[T](font: TTFont, tag: str, kind: type[T]) -> T:
    """The font's `tag` table, typed by the attributes this module uses, which `fontTools` sets dynamically."""
    return cast(T, font[tag])


def to_truetype(font: TTFont) -> None:
    """Replace a CFF font's outlines with TrueType ones, in place, as `fontTools`' `otf2ttf` snippet does.

    It also adds a blank em-wide glyph for the em space that the inline sub-bullets use,
    which XCharter lacks, so Word doesn't take it from another font.
    """
    glyph_set = font.getGlyphSet()
    glyph_order = [*font.getGlyphOrder(), EM_SPACE_GLYPH]
    glyf_table = newTable("glyf")
    glyf = cast(Glyf, glyf_table)
    glyf.glyphOrder = glyph_order
    glyf.glyphs = {}
    for name in glyph_order:
        # CFF has no composite glyphs, so the pen needs no glyph set to look them up in.
        pen = TTGlyphPen(None)
        if name != EM_SPACE_GLYPH:
            glyph_set[name].draw(Cu2QuPen(pen, MAX_ERR, reverse_direction=True))
        glyf.glyphs[name] = pen.glyph()
    font.setGlyphOrder(glyph_order)
    font["loca"] = newTable("loca")
    font["glyf"] = glyf_table
    del font["CFF "]
    head = table(font, "head", Head)
    head.glyphDataFormat = 0
    table(font, "hmtx", Hmtx).metrics[EM_SPACE_GLYPH] = (head.unitsPerEm, 0)
    for cmap in font["cmap"].tables:
        if cmap.isUnicode():
            cmap.cmap[EM_SPACE] = EM_SPACE_GLYPH
    # Version 1 has the TrueType fields, which `fontTools` fills in from the glyphs on save, besides these.
    maxp = table(font, "maxp", Maxp)
    maxp.tableVersion = 0x00010000
    maxp.maxZones = 1
    maxp.maxTwilightPoints = 0
    maxp.maxStorage = 0
    maxp.maxFunctionDefs = 0
    maxp.maxInstructionDefs = 0
    maxp.maxStackElements = 0
    maxp.maxSizeOfInstructions = 0
    post = table(font, "post", Post)
    post.formatType = 2.0
    post.extraNames = []
    post.mapping = {}
    post.glyphOrder = glyph_order
    font.sfntVersion = "\0\1\0\0"


def add_license(font: TTFont) -> None:
    """Copy the Bitstream notice, which the license says must stay intact on all copies, into the font."""
    readme = (FONTS_DIR / "README").read_text()
    start = readme.index("(c) Copyright 1989")
    end = readme.index(TRADEMARK) + len(TRADEMARK)
    notice = "\n".join(line.strip() for line in readme[start:end].splitlines())
    font["name"].setName(notice, 13, 3, 1, 0x409)
    font["name"].setName(notice, 13, 1, 0, 0)


@cache
def truetype(style: str) -> bytes:
    """XCharter's `style`, subset and converted to TrueType."""
    font = TTFont(FONTS_DIR / f"{FAMILY}-{style}.otf")
    options = subset.Options()
    # Typst kerns and makes ligatures, and so does Word, as `docx_resume.py` asks it to.
    options.layout_features = ["kern", "liga"]
    options.notdef_outline = True
    options.drop_tables += ["FFTM"]
    subsetter = subset.Subsetter(options)
    subsetter.populate(unicodes=UNICODES)
    subsetter.subset(font)
    to_truetype(font)
    add_license(font)
    out = io.BytesIO()
    font.save(out)
    return out.getvalue()


def font_key(style: str) -> str:
    """A fixed GUID per style, so rebuilding the same document gives the same bytes."""
    return "{" + str(uuid.uuid5(uuid.NAMESPACE_URL, f"docx-font:{FAMILY}-{style}")).upper() + "}"


def obfuscate(data: bytes, key: str) -> bytes:
    """XOR the first 32 bytes with the key's bytes in reverse, per ECMA-376 Part 1, section 17.8.1."""
    key_bytes = bytes.fromhex(key.strip("{}").replace("-", ""))[::-1]
    head = bytes(b ^ key_bytes[i % 16] for i, b in enumerate(data[:32]))
    return head + data[32:]


def font_element(rel_ids: dict[str, str]) -> lxml.etree._Element:
    regular = TTFont(io.BytesIO(truetype("Regular")))
    os2 = regular["OS/2"]
    font = lxml.etree.Element(w("font"), {w("name"): FAMILY})
    lxml.etree.SubElement(font, w("altName"), {w("val"): FALLBACK})
    panose = os2.panose
    panose_hex = "".join(
        f"{getattr(panose, attr):02X}"
        for attr in (
            "bFamilyType",
            "bSerifStyle",
            "bWeight",
            "bProportion",
            "bContrast",
            "bStrokeVariation",
            "bArmStyle",
            "bLetterForm",
            "bMidline",
            "bXHeight",
        )
    )
    lxml.etree.SubElement(font, w("panose1"), {w("val"): panose_hex})
    lxml.etree.SubElement(font, w("charset"), {w("val"): "00"})
    lxml.etree.SubElement(font, w("family"), {w("val"): "roman"})
    lxml.etree.SubElement(font, w("pitch"), {w("val"): "variable"})
    lxml.etree.SubElement(
        font,
        w("sig"),
        {
            w("usb0"): f"{os2.ulUnicodeRange1:08X}",
            w("usb1"): f"{os2.ulUnicodeRange2:08X}",
            w("usb2"): f"{os2.ulUnicodeRange3:08X}",
            w("usb3"): f"{os2.ulUnicodeRange4:08X}",
            w("csb0"): f"{os2.ulCodePageRange1:08X}",
            w("csb1"): f"{os2.ulCodePageRange2:08X}",
        },
    )
    for slot, style in STYLES.items():
        lxml.etree.SubElement(font, w(slot), {f"{{{R}}}id": rel_ids[slot], w("fontKey"): font_key(style)})
    return font


def embed_fonts(docx: bytes) -> bytes:
    """Return the `.docx` with XCharter embedded in it."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(docx)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        parts = {name: src.read(name) for name in src.namelist()}

        types = lxml.etree.fromstring(parts["[Content_Types].xml"])
        if not any(d.get("Extension") == "odttf" for d in types.iter(f"{{{CONTENT_TYPES}}}Default")):
            lxml.etree.SubElement(types, f"{{{CONTENT_TYPES}}}Default", Extension="odttf", ContentType=FONT_TYPE)
        parts["[Content_Types].xml"] = lxml.etree.tostring(types, xml_declaration=True, encoding="UTF-8", standalone=True)

        rels_name = "word/_rels/fontTable.xml.rels"
        rels = (
            lxml.etree.fromstring(parts[rels_name]) if rels_name in parts else lxml.etree.Element(f"{{{PKG_RELS}}}Relationships")
        )
        rel_ids: dict[str, str] = {}
        for i, (slot, style) in enumerate(STYLES.items(), 1):
            target = f"fonts/{FAMILY}-{style}.odttf"
            rel_id = f"rIdFont{i}"
            lxml.etree.SubElement(rels, f"{{{PKG_RELS}}}Relationship", Id=rel_id, Type=FONT_REL, Target=target)
            parts[f"word/{target}"] = obfuscate(truetype(style), font_key(style))
            rel_ids[slot] = rel_id
        parts[rels_name] = lxml.etree.tostring(rels, xml_declaration=True, encoding="UTF-8", standalone=True)

        fonts = lxml.etree.fromstring(parts["word/fontTable.xml"])
        fonts.insert(0, font_element(rel_ids))
        parts["word/fontTable.xml"] = lxml.etree.tostring(fonts, xml_declaration=True, encoding="UTF-8", standalone=True)

        settings = lxml.etree.fromstring(parts["word/settings.xml"])
        embed = lxml.etree.Element(w("embedTrueTypeFonts"))
        after = next((c for c in settings if lxml.etree.QName(c).localname in SETTINGS_AFTER_EMBED), None)
        if after is not None:
            after.addprevious(embed)
        else:
            settings.append(embed)
        parts["word/settings.xml"] = lxml.etree.tostring(settings, xml_declaration=True, encoding="UTF-8", standalone=True)

        for name, data in parts.items():
            dst.writestr(name, data)
    return out.getvalue()


def cap_height_em() -> float:
    """XCharter's cap height, as a fraction of its size."""
    font = TTFont(FONTS_DIR / f"{FAMILY}-Regular.otf")
    return table(font, "OS/2", OS2).sCapHeight / table(font, "head", Head).unitsPerEm


def advance_em(char: str) -> float:
    """How far XCharter advances past `char`, as a fraction of its size."""
    font = TTFont(FONTS_DIR / f"{FAMILY}-Regular.otf")
    cmap = font.getBestCmap()
    assert cmap is not None
    glyph = cmap[ord(char)]
    return table(font, "hmtx", Hmtx).metrics[glyph][0] / table(font, "head", Head).unitsPerEm


def style_name(bold: bool, italic: bool) -> str:
    return ("Bold" if bold else "") + ("Italic" if italic else "") or "Regular"


@cache
def shaper(style: str) -> hb.Font:
    return hb.Font(hb.Face(truetype(style)))


def text_width(text: str, bold: bool, italic: bool, size: float) -> float:
    """How wide Word sets `text` in XCharter at `size`, kerned and with ligatures, in the same units as `size`."""
    font = shaper(style_name(bold, italic))
    buf = hb.Buffer()
    buf.add_str(text)
    buf.guess_segment_properties()
    hb.shape(font, buf, {"kern": True, "liga": True})
    return sum(p.x_advance for p in buf.glyph_positions) / font.face.upem * size
