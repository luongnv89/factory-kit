"""btop-style terminal rendering, standard library only (issue #176).

The style layer of the ``factorykit`` CLI (epic #174), after the
btop-style spec §2-§4 (the spec file is kept outside this repository).

- §2 decisions: :func:`decide` and :func:`decide_width` are the only
  functions that read the environment or the output stream. They return
  a :class:`Mode` (styled or plain, color tier, glyph set, width), and
  every renderer takes that ``Mode`` explicitly, so rendering never
  depends on a TTY.
- §3 theme: :func:`paint` maps a role to a foreground SGR code for the
  16, 256 or 24-bit tier. No role ever sets a background color.
- §4 shapes: :func:`box` (title and footer notches), :func:`meter`,
  :func:`table` (the 80/60/40/24 layout tiers),
  :func:`table_body` (a table's lines without the frame), :func:`status`,
  :func:`error_line`, :func:`hint_line` and :func:`plain_record`.

Renderers take raw text and escape it themselves: C0, DEL and C1
control characters become visible ``\\t``, ``\\n`` or ``\\xNN``, and plain
records also double ``\\``. Widths are display cells measured with
``unicodedata.east_asian_width`` (W and F count 2, Mn, Me and Cf count
0) after the SGR codes are stripped.
"""

import codecs
import itertools
import math
import os
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TextIO

TIERS = ("none", "16", "256", "24bit")
GLYPH_SETS = ("unicode", "ascii")
LEVELS = ("ok", "warn", "fail")
DEFAULT_WIDTH = 80
MIN_WIDTH = 20

# Layout tiers (spec §4): full table, table with hidden columns,
# stacked framed blocks, stacked blocks with no frame.
FULL_WIDTH = 80
HIDE_WIDTH = 60
FRAME_WIDTH = 30
METER_MIN_CELLS = 10
METER_MAX_CELLS = 20
GAP = 2

#: A line :func:`box` draws as a separator (├───┤). NUL never survives
#: :func:`escape`, so no rendered text can collide with it.
RULE = "\x00rule\x00"


@dataclass(frozen=True)
class Mode:
    """How one output stream is rendered.

    ``styled`` False is plain output: one record per line, no frame, no
    header, no SGR. ``tier`` is the color tier (``none`` draws frames
    and glyphs with no SGR), ``glyphs`` the glyph set, ``width`` the
    width in display cells.
    """

    styled: bool
    tier: str
    glyphs: str
    width: int

    def __post_init__(self) -> None:
        if self.tier not in TIERS:
            raise ValueError(f"unknown color tier {self.tier!r}; "
                             f"expected one of {', '.join(TIERS)}")
        if self.glyphs not in GLYPH_SETS:
            raise ValueError(f"unknown glyph set {self.glyphs!r}; "
                             f"expected unicode or ascii")
        if self.width < 1:
            raise ValueError(f"width must be at least 1, got {self.width}")


PLAIN = Mode(styled=False, tier="none", glyphs="ascii", width=DEFAULT_WIDTH)


# -- §2 decisions --------------------------------------------------------

def decide_width(env: Mapping[str, str] | None, stream: TextIO) -> int:
    """The output width in cells.

    ``COLUMNS`` when it is all ASCII digits and above 0, else the
    terminal size of ``stream`` when it is a TTY, else 80; never below
    20. ``env`` None reads ``os.environ``. ``shutil.get_terminal_size``
    is not used because it reads ``os.environ`` behind ``env``.
    """
    env = os.environ if env is None else env
    columns = env.get("COLUMNS", "")
    width = 0
    if columns.isascii() and columns.isdigit() and int(columns) > 0:
        width = int(columns)
    elif stream.isatty():
        try:
            width = os.get_terminal_size(stream.fileno()).columns
        except (AttributeError, OSError, ValueError):
            width = 0
    if width <= 0:
        width = DEFAULT_WIDTH
    return max(MIN_WIDTH, width)


def _is_utf8(encoding: str | None) -> bool:
    if not encoding:
        return False
    try:
        return codecs.lookup(encoding).name == "utf-8"
    except LookupError:
        return False


def decide(stream: TextIO, *, fmt: str = "text", no_color: bool = False,
           env: Mapping[str, str] | None = None) -> Mode:
    """The :class:`Mode` for ``stream``, in spec §2 precedence order.

    1. A machine format (any ``fmt`` but ``text``) is plain, whatever
       ``FORCE_COLOR`` says.
    2. ``TERM=dumb`` is plain.
    3. A stream that is not a TTY is plain unless ``FORCE_COLOR`` is
       non-empty and not ``0``.
    4. ``no_color`` (``--no-color``) or a non-empty ``NO_COLOR`` keeps
       frames and glyphs but sets tier ``none``.
    5. ``COLORTERM`` ``truecolor`` or ``24bit`` is tier ``24bit``, a
       ``TERM`` ending in ``256color`` is ``256``, anything else ``16``.

    Glyphs are Unicode only when the stream encoding is UTF-8.
    """
    env = os.environ if env is None else env
    width = decide_width(env, stream)
    glyphs = "unicode" if _is_utf8(stream.encoding) else "ascii"
    forced = env.get("FORCE_COLOR", "") not in ("", "0")
    term = env.get("TERM", "")
    if fmt != "text" or term == "dumb" or not (stream.isatty() or forced):
        return Mode(styled=False, tier="none", glyphs=glyphs, width=width)
    if no_color or env.get("NO_COLOR", ""):
        tier = "none"
    elif env.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        tier = "24bit"
    elif term.endswith("256color"):
        tier = "256"
    else:
        tier = "16"
    return Mode(styled=True, tier=tier, glyphs=glyphs, width=width)


# -- §3 theme ------------------------------------------------------------

_RGB = {
    "title": (122, 196, 255),
    "border": (94, 106, 140),
    "label": (150, 170, 220),
    "value": (220, 223, 228),
    "dim": (128, 128, 128),
    "ok": (120, 200, 120),
    "warn": (230, 200, 90),
    "fail": (235, 95, 95),
    "accent": (200, 140, 220),
    "low": (120, 200, 120),
    "mid": (230, 200, 90),
    "high": (235, 95, 95),
}
_BOLD = frozenset({"title", "label"})

# Foreground only: 3x/9x in 16 colors, 38;5 and 38;2 above it. A
# background code (4x, 10x, 48;...) is never emitted.
_THEME: dict[str, dict[str, str]] = {
    "16": {
        "title": "1;96", "border": "36", "label": "1;94", "value": "39",
        "dim": "2", "ok": "32", "warn": "33", "fail": "31",
        "accent": "35", "low": "32", "mid": "33", "high": "31",
    },
    "256": {
        "title": "1;38;5;117", "border": "38;5;60", "label": "1;38;5;111",
        "value": "38;5;253", "dim": "38;5;244", "ok": "38;5;114",
        "warn": "38;5;221", "fail": "38;5;203", "accent": "38;5;176",
        "low": "38;5;114", "mid": "38;5;221", "high": "38;5;203",
    },
    "24bit": {
        role: ("1;" if role in _BOLD else "") + "38;2;%d;%d;%d" % rgb
        for role, rgb in _RGB.items()
    },
}
ROLES = tuple(_RGB)


def paint(role: str, text: str, mode: Mode) -> str:
    """``text`` in the theme color of ``role``; unchanged when ``mode``
    is plain or tier ``none``, or ``text`` is empty."""
    if role not in _RGB:
        raise ValueError(f"unknown theme role {role!r}; "
                         f"expected one of {', '.join(ROLES)}")
    if not mode.styled or mode.tier == "none" or not text:
        return text
    return f"\x1b[{_THEME[mode.tier][role]}m{text}\x1b[0m"


# -- glyphs --------------------------------------------------------------

_GLYPHS: dict[str, dict[str, str]] = {
    "unicode": {
        "tl": "╭", "tr": "╮", "bl": "╰", "br": "╯", "h": "─", "v": "│",
        "lt": "├", "rt": "┤", "top_l": "┐", "top_r": "┌",
        "bot_l": "┘", "bot_r": "└", "fill": "■", "empty": "·",
        "ok": "●", "warn": "▲", "fail": "✗", "ellipsis": "…",
        "sep": " · ",
    },
    "ascii": {
        "tl": "+", "tr": "+", "bl": "+", "br": "+", "h": "-", "v": "|",
        "lt": "+", "rt": "+", "top_l": "[", "top_r": "]",
        "bot_l": "[", "bot_r": "]", "fill": "#", "empty": ".",
        "ok": "+", "warn": "!", "fail": "x", "ellipsis": "...",
        "sep": "; ",
    },
}


def _g(mode: Mode, name: str) -> str:
    return _GLYPHS[mode.glyphs][name]


# -- text: escaping and cell width ---------------------------------------

_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_SGR_SPLIT_RE = re.compile(r"(\x1b\[[0-9;]*m)")
_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f]")
_PLAIN_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f\\\\]")
_NAMED = {"\t": "\\t", "\n": "\\n", "\\": "\\\\"}


def _escape_char(match: re.Match[str]) -> str:
    ch = match.group(0)
    return _NAMED.get(ch) or f"\\x{ord(ch):02x}"


def escape(text: str, *, plain: bool = False) -> str:
    """``text`` with C0, DEL and C1 control characters made visible as
    ``\\t``, ``\\n`` or ``\\xNN``; ``plain`` also escapes ``\\`` as ``\\\\``
    so a plain record decodes unambiguously."""
    pattern = _PLAIN_CONTROL_RE if plain else _CONTROL_RE
    return pattern.sub(_escape_char, text)


def strip_sgr(text: str) -> str:
    """``text`` without SGR escape sequences."""
    return _SGR_RE.sub("", text)


def _char_width(ch: str) -> int:
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def cell_width(text: str) -> int:
    """Display cells ``text`` takes, SGR codes excluded."""
    return sum(_char_width(ch) for ch in strip_sgr(text))


def _cut(text: str, limit: int) -> str:
    """The longest prefix of ``text`` within ``limit`` cells; SGR codes
    pass through, and a reset closes a cut that dropped one."""
    out: list[str] = []
    used = 0
    styled = False
    for token in _SGR_SPLIT_RE.split(text):
        if _SGR_RE.fullmatch(token):
            out.append(token)
            styled = True
            continue
        for ch in token:
            w = _char_width(ch)
            if used + w > limit:
                return "".join(out) + ("\x1b[0m" if styled else "")
            out.append(ch)
            used += w
    return "".join(out)


def fit(text: str, width: int, mode: Mode) -> str:
    """``text`` shortened to ``width`` cells, ending in the ellipsis
    glyph when it was cut. A width narrower than the ellipsis is a hard
    cut."""
    if cell_width(text) <= width:
        return text
    ellipsis = _g(mode, "ellipsis")
    room = width - cell_width(ellipsis)
    if room < 0:
        return _cut(text, max(width, 0))
    return _cut(text, room) + ellipsis


def wrap_cells(text: str, width: int) -> list[str]:
    """``text`` hard-broken into lines of at most ``width`` cells.

    No character is dropped and a wide character is never split; one
    wider than ``width`` sits alone on its line.
    """
    if width < 1:
        raise ValueError(f"wrap width must be at least 1, got {width}")
    lines: list[str] = []
    current: list[str] = []
    used = 0
    for ch in text:
        w = _char_width(ch)
        if current and used + w > width:
            lines.append("".join(current))
            current, used = [], 0
        current.append(ch)
        used += w
    lines.append("".join(current))
    return lines


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - cell_width(text))


# -- §4 shapes -----------------------------------------------------------

def _level(level: str) -> str:
    if level not in LEVELS:
        raise ValueError(f"unknown status level {level!r}; "
                         f"expected ok, warn or fail")
    return level


def symbol(level: str, mode: Mode) -> str:
    """The status glyph for ``level`` (● ▲ ✗, or + ! x), painted."""
    return paint(level, _g(mode, _level(level)), mode)


def status(level: str, word: str, mode: Mode) -> str:
    """``<symbol> <word>``, e.g. ``● ok``, painted in the level color."""
    return paint(level, f"{_g(mode, _level(level))} {escape(word)}", mode)


def error_line(message: str, mode: Mode) -> str:
    """``✗ error: <message>`` (ASCII ``x error:``) for stderr."""
    prefix = paint("fail", f"{_g(mode, 'fail')} error:", mode)
    return f"{prefix} {escape(message)}"


def hint_line(message: str, mode: Mode) -> str:
    """``hint: <message>`` for stderr, under an :func:`error_line`."""
    return f"{paint('accent', 'hint:', mode)} {escape(message)}"


def plain_record(fields: Sequence[object]) -> str:
    """One plain record: the fields tab-separated, each escaped with
    ``plain=True`` so a tab or newline in a value keeps the count."""
    return "\t".join(escape(str(field), plain=True) for field in fields)


def meter(value: float, width: int, mode: Mode) -> str:
    """A ``width``-cell bar and its percentage, e.g. ``■■■■■····· 50%``.

    ``value`` is clamped to 0-100. Cell ``i`` (1-based) is filled when
    ``value >= floor(i * 100 / width + 0.5)``; ``math.floor`` is used
    rather than ``round`` because ``round`` rounds half to even.
    """
    if width < 1:
        raise ValueError(f"meter width must be at least 1, got {width}")
    value = min(100.0, max(0.0, float(value)))
    roles: list[str] = []
    for i in range(1, width + 1):
        if value >= math.floor(i * 100 / width + 0.5):
            roles.append("low" if i * 3 <= width else
                         "mid" if i * 3 <= width * 2 else "high")
        else:
            roles.append("dim")
    # One SGR run per color band, not one per cell.
    bar = "".join(
        paint(role, _g(mode, "empty" if role == "dim" else "fill")
              * len(list(run)), mode)
        for role, run in itertools.groupby(roles))
    percent = paint("value", f"{math.floor(value + 0.5)}%", mode)
    return bar + " " + percent


def box(title: str, lines: Sequence[str], *, footer: str | None = None,
        mode: Mode) -> list[str]:
    """``lines`` in a rounded frame ``mode.width`` cells wide.

    The title sits in a notch of the top border (``╭─┐title┌──╮``, ASCII
    ``+-[title]--+``), the footer in one of the bottom border. Both are
    raw text; ``lines`` are rendered text (escape before painting). A
    :data:`RULE` line is a ``├──┤`` separator, and a line too wide ends
    in the ellipsis. Under 30 cells there is no frame; plain output
    keeps only the lines.
    """
    width = mode.width
    if not mode.styled:
        return [line for line in lines if line != RULE]
    title = escape(title)
    foot = escape(footer) if footer else ""
    if width < FRAME_WIDTH:
        out = [paint("title", fit(title, width, mode), mode)] if title \
            else []
        out += ["" if line == RULE else fit(line, width, mode)
                for line in lines]
        if foot:
            out.append(paint("dim", fit(foot, width, mode), mode))
        return out
    h, v = _g(mode, "h"), _g(mode, "v")
    inner = width - 4

    def border(left: str, right: str, notch_l: str, notch_r: str,
               text: str, role: str) -> str:
        if not text:
            return paint("border", left + h * (width - 2) + right, mode)
        text = fit(text, width - 6, mode)
        rest = width - 5 - cell_width(text)
        return (paint("border", left + h + notch_l, mode)
                + paint(role, text, mode)
                + paint("border", notch_r + h * rest + right, mode))

    out = [border(_g(mode, "tl"), _g(mode, "tr"), _g(mode, "top_l"),
                  _g(mode, "top_r"), title, "title")]
    side = paint("border", v, mode)
    for line in lines:
        if line == RULE:
            out.append(paint("border", _g(mode, "lt") + h * (width - 2)
                             + _g(mode, "rt"), mode))
        else:
            out.append(f"{side} {_pad(fit(line, inner, mode), inner)} {side}")
    out.append(border(_g(mode, "bl"), _g(mode, "br"), _g(mode, "bot_l"),
                      _g(mode, "bot_r"), foot, "dim"))
    return out


@dataclass(frozen=True)
class Column:
    """One table column. ``priority`` 1 is always shown; higher numbers
    are hidden first when the table does not fit. A ``meter`` column
    takes 0-100 numbers and draws a 10-20 cell :func:`meter`."""

    name: str
    priority: int = 1
    kind: str = "text"
    min_width: int | None = None
    max_width: int | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("text", "meter"):
            raise ValueError(f"unknown column kind {self.kind!r}; "
                             f"expected text or meter")
        if self.priority < 1:
            raise ValueError(f"column priority must be at least 1, "
                             f"got {self.priority}")


_METER_SUFFIX = 5  # " 100%"


def _number(column: Column, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"meter column {column.name!r} takes a number "
                        f"from 0 to 100, got {value!r}")
    return float(value)


def _cell(value: object) -> str:
    return escape(str(value))


def _natural(column: Column, rows: Sequence[Sequence[object]],
             index: int) -> int:
    if column.kind == "meter":
        return max(cell_width(column.name), METER_MIN_CELLS + _METER_SUFFIX)
    width = max([cell_width(escape(column.name))]
                + [cell_width(_cell(row[index])) for row in rows])
    if column.max_width is not None:
        width = min(width, column.max_width)
    if column.min_width is not None:
        width = max(width, column.min_width)
    return width


def _floor(column: Column, natural: int) -> int:
    if column.kind == "meter":
        return natural
    if column.min_width is not None:
        return column.min_width
    return min(natural, max(cell_width(escape(column.name)), 6))


def _shrink(widths: list[int], floors: list[int], room: int) -> bool:
    """Narrow the widest shrinkable columns until ``widths`` fit in
    ``room``; False when the floors alone do not fit."""
    while sum(widths) > room:
        candidates = [i for i, w in enumerate(widths) if w > floors[i]]
        if not candidates:
            return False
        widest = max(candidates, key=lambda i: widths[i])
        widths[widest] -= 1
    return True


def _layout(columns: Sequence[Column], rows: Sequence[Sequence[object]],
            inner: int, *,
            shrink_first: bool) -> tuple[list[int], list[int]] | None:
    """Visible column indexes and their widths in ``inner`` cells, or
    None when the priority-1 columns cannot fit."""
    visible = list(range(len(columns)))
    natural = [_natural(c, rows, i) for i, c in enumerate(columns)]
    while True:
        room = inner - GAP * (len(visible) - 1)
        widths = [natural[i] for i in visible]
        if sum(widths) <= room:
            break
        droppable = [i for i in visible if columns[i].priority > 1]
        if shrink_first or not droppable:
            floors = [_floor(columns[i], natural[i]) for i in visible]
            if _shrink(widths, floors, room):
                break
        if not droppable:
            return None
        # Lowest priority first; the rightmost of equals.
        visible.remove(max(droppable,
                           key=lambda i: (columns[i].priority, i)))
    # Meters grow from 10 toward 20 cells with what is left.
    spare = room - sum(widths)
    for pos, i in enumerate(visible):
        if columns[i].kind == "meter" and spare > 0:
            grow = min(spare, METER_MAX_CELLS - METER_MIN_CELLS)
            widths[pos] += grow
            spare -= grow
    return visible, widths


def _tabular(columns: Sequence[Column], rows: Sequence[Sequence[object]],
             visible: list[int], widths: list[int], inner: int,
             mode: Mode) -> list[str]:
    gap = " " * GAP
    header = gap.join(
        paint("label", _pad(fit(escape(columns[i].name), w, mode), w), mode)
        for i, w in zip(visible, widths))
    out = [header.rstrip(" ")]
    for row in rows:
        cells = []
        for i, w in zip(visible, widths):
            column = columns[i]
            if column.kind == "meter":
                text = meter(_number(column, row[i]), w - _METER_SUFFIX,
                             mode)
            else:
                text = fit(_cell(row[i]), w, mode)
            cells.append(_pad(text, w))
        out.append(gap.join(cells).rstrip(" "))
    hidden = [escape(c.name) for i, c in enumerate(columns)
              if i not in visible]
    if hidden:
        note = (f"hidden: {', '.join(hidden)}{_g(mode, 'sep')}"
                f"all fields: --format json")
        out += [paint("dim", part, mode) for part in wrap_cells(note, inner)]
    return out


def _stacked(columns: Sequence[Column], rows: Sequence[Sequence[object]],
             inner: int, mode: Mode) -> list[str]:
    labels = [escape(c.name) + ": " for c in columns]
    label_w = min(max(cell_width(label) for label in labels), inner // 2)
    value_w = inner - label_w
    out: list[str] = []
    for n, row in enumerate(rows):
        if n:
            out.append(RULE)
        for i, column in enumerate(columns):
            label = paint("label", _pad(fit(labels[i], label_w, mode),
                                        label_w), mode)
            if column.kind == "meter":
                cells = max(1, min(METER_MAX_CELLS,
                                   value_w - _METER_SUFFIX))
                parts = [meter(_number(column, row[i]), cells, mode)]
            else:
                parts = wrap_cells(_cell(row[i]), value_w)
            out.append(label + parts[0])
            out += [" " * label_w + part for part in parts[1:]]
    return out


def inner_width(width: int) -> int:
    """The cells :func:`box` leaves for its lines at ``width``: four
    fewer (border and padding) from :data:`FRAME_WIDTH` up, all of them
    below it, where there is no frame."""
    return width - 4 if width >= FRAME_WIDTH else width


def table_body(columns: Sequence[Column],
               rows: Sequence[Sequence[object]], mode: Mode, *,
               width: int | None = None) -> list[str]:
    """:func:`table` without its frame: the lines its tier gives for
    an outer ``width`` (default ``mode.width``), each fitting
    :func:`inner_width`, so several tables can share one :func:`box`.
    Plain output is one :func:`plain_record` per row."""
    if not columns:
        raise ValueError("a table needs at least one column")
    for row in rows:
        if len(row) != len(columns):
            raise ValueError(f"a row has {len(row)} fields for "
                             f"{len(columns)} columns")
    if not mode.styled:
        return [plain_record(row) for row in rows]
    mode = replace(mode, width=mode.width if width is None else width)
    inner = inner_width(mode.width)
    layout = None
    if mode.width >= HIDE_WIDTH:
        layout = _layout(columns, rows, inner,
                         shrink_first=mode.width >= FULL_WIDTH)
    if layout is None:
        return _stacked(columns, rows, inner, mode)
    return _tabular(columns, rows, *layout, inner, mode)


def table(columns: Sequence[Column], rows: Sequence[Sequence[object]],
          mode: Mode, *, width: int | None = None, title: str = "",
          footer: str | None = None) -> list[str]:
    """``rows`` of raw values under ``columns``, laid out for the width.

    ``width`` defaults to ``mode.width``. Plain output is one
    :func:`plain_record` per row with every column, and no header.
    Styled output, framed by :func:`box` with ``title`` and ``footer``:

    1. at 80 cells or more, the full table: columns shrink (ending in
       the ellipsis) before any is hidden;
    2. at 60 or more, low-priority columns are hidden first, and a dim
       ``hidden: <cols> · all fields: --format json`` line names them;
    3. under 60, one stacked block per record, separated by ``├───┤``,
       with every field present (long values wrap, never cut);
    4. under 30, the stacked blocks with no frame.

    :func:`table_body` gives the same lines without the frame.
    """
    lines = table_body(columns, rows, mode, width=width)
    if not mode.styled:
        return lines
    mode = replace(mode, width=mode.width if width is None else width)
    return box(title, lines, footer=footer, mode=mode)
