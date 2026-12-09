"""The parts of `uharfbuzz` that `docx_fonts.py` uses, which ships no type stubs for its compiled module."""

class Face:
    upem: int
    def __init__(self, blob: bytes) -> None: ...

class Font:
    face: Face
    def __init__(self, face: Face) -> None: ...

class GlyphPosition:
    x_advance: int

class Buffer:
    glyph_positions: list[GlyphPosition]
    def add_str(self, text: str) -> None: ...
    def guess_segment_properties(self) -> None: ...

def shape(font: Font, buffer: Buffer, features: dict[str, bool] | None = None) -> None: ...
