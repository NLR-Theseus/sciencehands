"""Build the README banner, in a dark and a light version, on one pixel grid.

Every element is a native pixel map drawn on a single grid of CELL-pixel
cells. The characters, title and the hands were sampled from the original
banner with remove_grid.py from https://github.com/ahtoshkaa/pixel-grid-tools
(per-cell median, each element on its own grid), the atom was redrawn on the
grid and the tagline uses the bitmap font in tagline_font.py.

The characters and title are drawn at 3x3 cells, the hands at 2x2, the atom,
bars and tagline at 1x1.

Run from the repository root:

    python assets/src/build_banner.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from tagline_font import render as render_tagline

CELL = 3  # output pixels per grid cell
GRID_W, GRID_H = 400, 106  # 1200 x 318 output pixels
OUT_DIR = Path(__file__).resolve().parents[2] / "docs" / "assets"

TAGLINE = "> research teams of humans and agents, native to GitHub"

# Native pixel maps. "." is empty; other letters index the palette.
WOMAN = [
    "..AAAAA..",
    ".AAAAAAA.",
    ".ABBBBBA.",
    ".ABCBCBA.",
    "AABBBBBAA",
    ".DDDDDDD.",
    ".BDEEEDB.",
    ".BDDDDDB.",
    "..FF.FF..",
    "..FF.FF..",
]
ROBOT = [
    "...K...",
    ".LLLLL.",
    ".LMLML.",
    ".LLLLL.",
    ".LNNNL.",
    "OOOOOOO",
    "O.OPO.O",
    "O.OOO.O",
    ".OO.OO.",
    ".OO.OO.",
]
MAN = [
    "..QQQ..",
    ".QQQQQ.",
    ".QRRRQ.",
    ".RCRCR.",
    ".RRRRR.",
    "DDDPDDD",
    "DDDPDDD",
    "RDDPDDR",
    ".FF.FF.",
    ".FF.FF.",
]
LEFT_HAND = [
    "...KK...",
    ".KKKKKKK",
    "KKKK....",
    "KKKKKKKK",
    "KKKK....",
    "KKKKKKKK",
    "KKKK....",
    ".KKKKKKK",
]
RIGHT_HAND = [
    "...KK...",
    "KKKKKKK.",
    "....KKKK",
    "KKKKKKKK",
    "....KKKK",
    "KKKKKKKK",
    "....KKKK",
    "KKKKKKK.",
]
ATOM = [
    ".....###.....###.....",
    "....##.##...##.##....",
    "....#...##.##...#....",
    "....#....###....#....",
    "....#....###....#....",
    "....##..##.##..##....",
    "...###############...",
    ".###.#.##...##.#.###.",
    "##...###..S..###...##",
    "#.....#..SSS..#.....#",
    "##...###..S..###...##",
    ".###.#.##...##.#.###.",
    "...###############...",
    "....##..##.##..##....",
    "....#....###....#....",
    "....#....###....#....",
    "....#...##.##...#....",
    "....##.##...##.##....",
    ".....###.....###.....",
]
ATOM = [row.replace("#", "G") for row in ATOM]
TITLE = [
    ".WWWW.........W...........................Y...Y.................Y......",
    "W.........................................Y...Y.................Y......",
    "W......WWWW..WW....WWW..WWWW...WWWW..WWW..Y...Y..YYY..YYYY...YYYY..YYYY",
    ".WWW..W.......W...W...W.W...W.W.....W...W.YYYYY.....Y.Y...Y.Y...Y.Y....",
    "....W.W.......W...WWWWW.W...W.W.....WWWWW.Y...Y..YYYY.Y...Y.Y...Y..YYY.",
    "....W.W.......W...W.....W...W.W.....W.....Y...Y.Y...Y.Y...Y.Y...Y.....Y",
    "WWWW...WWWW..WWW...WWWW.W...W..WWWW..WWWW.Y...Y..YYYY.Y...Y..YYYY.YYYY.",
]
BAR_ROWS = "XZVZX"  # palette keys of the five bar rows, top to bottom
BAR_COLS = 32

# Characters, art and bars use the same colours in both themes, except where a
# light background needs a darker one.
SHARED = {
    "A": "#f2c14e",  # woman's hair
    "B": "#9c6b3e",  # woman's skin
    "C": "#111827",  # eyes
    "D": "#f3f4f6",  # shirts
    "E": "#f06a24",  # woman's badge
    "F": "#334155",  # trousers
    "K": "#f5c518",  # hands, antenna
    "L": "#9aa5b1",  # robot head
    "M": "#22d3ee",  # robot eyes
    "N": "#1e293b",  # robot mouth
    "O": "#2f80ed",  # robot body
    "P": "#4ade80",  # robot button, tie
    "Q": "#7a4a24",  # man's hair
    "R": "#f2c7a0",  # man's skin
    "S": "#f06a24",  # nucleus
    "V": "#f08a24",  # middle bar row
    "X": "#7c8796",  # outer bar rows
    "Z": "#4ade80",  # inner bar rows
}
THEMES = {
    "dark": {
        **SHARED,
        "bg": "#0e131b",
        "border": None,
        "G": "#e7dfc9",  # atom
        "W": "#f3f4f6",  # "Science"
        "Y": "#f5c518",  # "Hands"
        "T": "#4ade80",  # tagline
    },
    "light": {
        **SHARED,
        "bg": "#f6f8fa",
        "border": "#d0d7de",
        "D": "#d8dee4",  # shirts: white would vanish on the light card
        "F": "#334155",
        "G": "#57606a",
        "K": "#d4a017",
        "S": "#cf4f0c",
        "W": "#1f2328",
        "Y": "#bf8700",
        "T": "#1a7f37",
        "X": "#8c959f",
        "Z": "#2da44e",
    },
}

# Pixel-stepped rounded corners: cells cut from each row at a corner.
CORNER = [4, 2, 1, 1]


def hex_rgb(value: str) -> tuple[int, int, int, int]:
    return tuple(int(value[i : i + 2], 16) for i in (1, 3, 5)) + (255,)


def build(theme: str) -> Image.Image:
    colours = THEMES[theme]
    grid = [[None] * GRID_W for _ in range(GRID_H)]

    def put(x: int, y: int, key: str) -> None:
        if 0 <= x < GRID_W and 0 <= y < GRID_H:
            grid[y][x] = key

    def stamp(pixmap: list[str], x0: int, y0: int, scale: int = 1) -> None:
        for r, row in enumerate(pixmap):
            for c, key in enumerate(row):
                if key == ".":
                    continue
                for dy in range(scale):
                    for dx in range(scale):
                        put(x0 + c * scale + dx, y0 + r * scale + dy, key)

    # Background card with stepped corners and an optional border.
    for y in range(GRID_H):
        for x in range(GRID_W):
            grid[y][x] = "bg"
    for i, cut in enumerate(CORNER):
        for x in range(cut):
            for y, xx in ((i, x), (i, GRID_W - 1 - x), (GRID_H - 1 - i, x), (GRID_H - 1 - i, GRID_W - 1 - x)):
                grid[y][xx] = None
    if colours["border"]:
        for y in range(GRID_H):
            for x in range(GRID_W):
                if grid[y][x] is None:
                    continue
                edge = any(
                    not (0 <= x + dx < GRID_W and 0 <= y + dy < GRID_H) or grid[y + dy][x + dx] is None
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
                )
                if edge:
                    grid[y][x] = "border"

    # Left column: icons, characters, status bars.
    left = 30
    figures_top = 39
    stamp(WOMAN, left, figures_top, 3)
    stamp(ROBOT, left + 39, figures_top, 3)
    stamp(MAN, left + 75, figures_top, 3)
    stamp(LEFT_HAND, left + 5, 20, 2)
    stamp(RIGHT_HAND, left + 78, 20, 2)
    stamp(ATOM, left + 39, 17)
    bars_top = figures_top + 30 + 4
    for r, key in enumerate(BAR_ROWS):
        for c in range(BAR_COLS):
            stamp([key * 2] * 2, left + c * 3, bars_top + r * 3)

    # Right column: title and tagline.
    text_left = left + 108
    stamp(TITLE, text_left, 33, 3)
    tagline = [row.replace("#", "T") for row in render_tagline(TAGLINE)]
    stamp(tagline, text_left, 63)

    image = Image.new("RGBA", (GRID_W, GRID_H), (0, 0, 0, 0))
    pixels = image.load()
    for y in range(GRID_H):
        for x in range(GRID_W):
            key = grid[y][x]
            if key is not None:
                pixels[x, y] = hex_rgb(colours[key])
    return image.resize((GRID_W * CELL, GRID_H * CELL), Image.NEAREST)


def main() -> None:
    for theme in THEMES:
        out = OUT_DIR / f"sciencehands-banner-{theme}.png"
        build(theme).save(out, optimize=True)
        print(f"wrote {out}")


if __name__ == "__main__":
    main()
