"""Turn demo/transcript.json (from demo/record.py) into docs/demo.gif.

Every line shown is real output from the recorded run; only the waits are shortened.
Needs Pillow: pip install pillow
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
OUT = HERE.parent / "docs" / "demo.gif"

WIDTH, HEIGHT = 920, 560
PAD_X, TOP, LINE_H, FONT_SIZE = 18, 44, 21, 15
ROWS = (HEIGHT - TOP - 14) // LINE_H

BG, BAR, DIM, TEXT, WHITE = "#0d1117", "#161b22", "#8b949e", "#c9d1d9", "#f0f6fc"
GREEN, RED, ORANGE, BLUE, PURPLE = "#3fb950", "#f85149", "#d29922", "#58a6ff", "#bc8cff"
SEVERITY = {"[High]": RED, "[Medium]": ORANGE, "[Low]": BLUE}

TYPE_MS = 45  # per typed character
MAX_GAP_S = 0.45  # longest pause between output lines
FINAL_HOLD_MS = 6000


def load_font(bold: bool = False) -> ImageFont.FreeTypeFont:
    names = ["consolab.ttf" if bold else "consola.ttf", "DejaVuSansMono-Bold.ttf" if bold else "DejaVuSansMono.ttf",
             "Menlo.ttc"]
    for name in names:
        for folder in ("C:/Windows/Fonts", "/usr/share/fonts/truetype/dejavu", "/System/Library/Fonts"):
            path = Path(folder) / name
            if path.exists():
                return ImageFont.truetype(str(path), FONT_SIZE)
    return ImageFont.load_default()


FONT, BOLD = load_font(), load_font(bold=True)

# A line is a list of (text, colour, bold) spans.
Span = tuple[str, str, bool]


def style(line: str) -> list[Span]:
    if line.startswith("$ "):
        cmd, _, comment = line[2:].partition("   #")
        spans = [("$ ", GREEN, True), (cmd, WHITE, True)]
        return spans + ([("   #" + comment, DIM, False)] if comment else [])
    if re.match(r"^\S+: \d+ issues found", line):
        return [(line, WHITE, True)]
    m = re.match(r"^(\s+\d+\. )(\[\w+\])( .*)$", line)
    if m and m.group(2) in SEVERITY:
        return [(m.group(1), DIM, False), (m.group(2), SEVERITY[m.group(2)], True), (m.group(3), TEXT, False)]
    if line.startswith(("Report:", "JSON:")):
        label, _, rest = line.partition(":")
        return [(label + ":", GREEN, True), (rest, TEXT, False)]
    if line.strip().startswith("AI"):
        return [(line, PURPLE, False)]
    return [(line, DIM, False)]


def wrap(spans: list[Span], max_chars: int) -> list[list[Span]]:
    """Split a styled line into screen rows, breaking at spaces, with a hanging indent."""
    text = "".join(t for t, _, _ in spans)
    if len(text) <= max_chars:
        return [spans]
    m = re.match(r"^(\s*\d+\.\s|\s*)", text)
    indent = " " * len(m.group(1)) if m else ""
    # Character-level styles, so breaks can fall anywhere without losing colours.
    chars = [(c, colour, bold) for t, colour, bold in spans for c in t]
    rows: list[list[tuple[str, str, bool]]] = []
    while chars:
        limit = max_chars - (len(indent) if rows else 0)
        if len(chars) <= limit:
            cut = len(chars)
        else:
            cut = max((i for i in range(limit) if chars[i][0] == " "), default=limit)
        row, chars = chars[:cut], chars[cut:]
        while chars and chars[0][0] == " ":
            chars = chars[1:]
        if rows:
            row = [(c, DIM, False) for c in indent] + row
        rows.append(row)

    def merge(row):
        out: list[Span] = []
        for c, colour, bold in row:
            if out and out[-1][1] == colour and out[-1][2] == bold:
                out[-1] = (out[-1][0] + c, colour, bold)
            else:
                out.append((c, colour, bold))
        return out

    return [merge(r) for r in rows]


def shorten(line: str) -> str:
    """Show report paths relative to the project, never the full local path."""
    m = re.match(r"^(Report:|JSON:)\s*(.+)$", line)
    if m:
        return f"{m.group(1):<8}reports/{Path(m.group(2).replace(chr(92), '/')).name}"
    return line


def draw(lines: list[list[Span]], cursor: bool) -> Image.Image:
    img = Image.new("RGB", (WIDTH, HEIGHT), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, WIDTH, 30], fill=BAR)
    for i, colour in enumerate(("#ff5f57", "#febc2e", "#28c840")):
        d.ellipse([14 + i * 20, 10, 26 + i * 20, 22], fill=colour)
    d.text((WIDTH // 2, 15), "AI Bug Hunter · real run on a demo site with planted bugs (sped up)",
           font=FONT, fill=DIM, anchor="mm")

    visible = lines[-ROWS:]
    for row, spans in enumerate(visible):
        x, y = PAD_X, TOP + row * LINE_H
        for text, colour, bold in spans:
            font = BOLD if bold else FONT
            d.text((x, y), text, font=font, fill=colour)
            x += d.textlength(text, font=font)
        if cursor and row == len(visible) - 1:
            d.rectangle([x + 2, y + 2, x + 10, y + LINE_H - 4], fill=TEXT)
    return img


def main() -> int:
    data = json.loads((HERE / "transcript.json").read_text(encoding="utf-8"))
    if data["exit_code"] != 0:
        print("The recorded run failed; record again first.", file=sys.stderr)
        return 1
    command = f"$ {data['command']}   # demo site with planted bugs"

    frames: list[Image.Image] = []
    durations: list[int] = []

    def add(lines: list[list[Span]], ms: int, cursor: bool = False) -> None:
        frames.append(draw(lines, cursor))
        durations.append(ms)

    add([style("$ ")], 700, cursor=True)
    for n in range(4, len(command) + 1, 2):  # type the command, two characters per frame
        add([style(command[:n])], TYPE_MS * 2, cursor=True)
    add([style(command)], 500)

    shown: list[list[Span]] = [style(command)]
    events = data["lines"]
    max_chars = int((WIDTH - 2 * PAD_X) // FONT.getlength("M"))
    for i, (t, line) in enumerate(events):
        shown.extend(wrap(style(shorten(line)), max_chars))
        gap = (events[i + 1][0] - t) if i + 1 < len(events) else 0
        is_result = bool(re.match(r"^\s+\d+\. \[", line))
        ms = 260 if is_result else int(min(max(gap, 0.06), MAX_GAP_S) * 1000)
        add(list(shown), ms)
    durations[-1] = FINAL_HOLD_MS

    OUT.parent.mkdir(parents=True, exist_ok=True)
    palette = frames[-1].quantize(colors=64, method=Image.Quantize.MAXCOVERAGE)
    quantized = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames]
    quantized[0].save(OUT, save_all=True, append_images=quantized[1:], duration=durations, loop=0,
                      optimize=True, disposal=1)
    print(f"Wrote {OUT} ({OUT.stat().st_size / 1024:.0f} KB, {len(frames)} frames, "
          f"{sum(durations) / 1000:.1f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
