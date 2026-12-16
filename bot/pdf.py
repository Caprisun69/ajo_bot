"""A tiny PDF writer for text reports (no extra packages needed).

It supports what the bot's reports need: A4 pages, headings, paragraphs, fixed-width tables
and a page footer. Only the standard PDF fonts are used, so text is limited to what they can
show: accented letters are simplified and the naira sign is written as NGN.
"""
from __future__ import annotations

import unicodedata

PAGE_W, PAGE_H = 595.28, 841.89
MARGIN_X, MARGIN_TOP, MARGIN_BOTTOM = 42, 52, 56
FONTS = {"regular": "F1", "bold": "F2", "mono": "F3", "mono-bold": "F4"}
CHAR_WIDTH = {"mono": 0.6, "mono-bold": 0.6}  # Courier is 0.6 em wide per character


def ascii_text(text: str) -> str:
    """Make text safe for the standard PDF fonts."""
    text = str(text).replace("₦", "NGN ")
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in stripped)
    return cleaned.encode("latin-1", "replace").decode("latin-1")


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class SimplePdf:
    def __init__(self, title: str, footer_left: str = ""):
        self.title, self.footer_left = ascii_text(title), ascii_text(footer_left)
        self.pages: list[list[str]] = [[]]
        self.y = PAGE_H - MARGIN_TOP

    # ---- layout --------------------------------------------------------
    def _need(self, height: float) -> None:
        if self.y - height < MARGIN_BOTTOM:
            self.pages.append([])
            self.y = PAGE_H - MARGIN_TOP

    def _line(self, text: str, font: str, size: float, indent: float = 0) -> None:
        height = size * 1.35
        self._need(height)
        self.y -= height
        self.pages[-1].append(
            f"BT /{FONTS[font]} {size:.1f} Tf {MARGIN_X + indent:.1f} {self.y:.1f} Td ({_escape(ascii_text(text))}) Tj ET"
        )

    def gap(self, height: float = 8) -> None:
        self.y -= height

    def heading(self, text: str, size: float = 15) -> None:
        self.gap(4)
        self._line(text, "bold", size)
        self.gap(3)

    def paragraph(self, text: str, size: float = 10, bold: bool = False) -> None:
        width = int((PAGE_W - 2 * MARGIN_X) / (size * 0.5))  # rough average character width
        words, line = ascii_text(text).split(), ""
        for word in words:
            if len(line) + len(word) + 1 > width and line:
                self._line(line, "bold" if bold else "regular", size)
                line = word
            else:
                line = f"{line} {word}".strip()
        if line:
            self._line(line, "bold" if bold else "regular", size)

    def table(self, header: list[str], rows: list[list[str]], aligns: str | None = None, size: float = 8) -> None:
        """A fixed-width table. `aligns` is a string such as 'lrl' (left or right for each column)."""
        aligns = aligns or "l" * len(header)
        cells = [[ascii_text(c) for c in row] for row in [header] + rows]
        widths = [max(len(row[i]) for row in cells) for i in range(len(header))]
        usable = int((PAGE_W - 2 * MARGIN_X) / (size * CHAR_WIDTH["mono"]))
        while sum(widths) + 2 * (len(widths) - 1) > usable:  # too wide: shorten the widest column
            widest = max(range(len(widths)), key=lambda i: widths[i])
            widths[widest] -= 1

        def render(row: list[str]) -> str:
            parts = []
            for text, width, align in zip(row, widths, aligns):
                text = text if len(text) <= width else text[: max(0, width - 1)] + "."
                parts.append(text.rjust(width) if align == "r" else text.ljust(width))
            return "  ".join(parts).rstrip()

        self._line(render(cells[0]), "mono-bold", size)
        self._line("-" * min(usable, sum(widths) + 2 * (len(widths) - 1)), "mono", size)
        for row in cells[1:]:
            self._line(render(row), "mono", size)
        self.gap(6)

    # ---- output --------------------------------------------------------
    def render(self) -> bytes:
        total = len(self.pages)
        streams = []
        for number, commands in enumerate(self.pages, start=1):
            footer = [
                f"BT /F1 8 Tf {MARGIN_X} 30 Td ({_escape(self.footer_left)}) Tj ET",
                f"BT /F1 8 Tf {PAGE_W - MARGIN_X - 60:.1f} 30 Td (Page {number} of {total}) Tj ET",
            ]
            streams.append("\n".join(commands + footer).encode("latin-1"))

        objects: list[bytes] = []  # object n is objects[n - 1]
        font_ids = {}
        first_page_id = 3 + len(FONTS) + 1
        kids = " ".join(f"{first_page_id + 2 * i} 0 R" for i in range(total))
        objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {total} >>".encode())
        for key, name in (("regular", "Helvetica"), ("bold", "Helvetica-Bold"), ("mono", "Courier"), ("mono-bold", "Courier-Bold")):
            objects.append(f"<< /Type /Font /Subtype /Type1 /BaseFont /{name} /Encoding /WinAnsiEncoding >>".encode())
            font_ids[FONTS[key]] = len(objects)
        info_id = len(objects) + 1
        objects.append(f"<< /Title ({_escape(self.title)}) /Producer (Group Savings Bot) >>".encode())
        resources = "<< /Font << " + " ".join(f"/{k} {v} 0 R" for k, v in font_ids.items()) + " >> >>"
        for i, stream in enumerate(streams):
            page_id = len(objects) + 1
            objects.append(
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}] /Resources {resources} "
                f"/Contents {page_id + 1} 0 R >>".encode()
            )
            objects.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")

        out = bytearray(b"%PDF-1.4\n")
        offsets = []
        for number, body in enumerate(objects, start=1):
            offsets.append(len(out))
            out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
        xref = len(out)
        out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
        for offset in offsets:
            out += f"{offset:010d} 00000 n \n".encode()
        out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info {info_id} 0 R >>\n"
                f"startxref\n{xref}\n%%EOF\n").encode()
        return bytes(out)
