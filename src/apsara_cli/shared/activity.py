"""The working indicator: four small squares that light up in turn, plus a verb.

The mark is two terminal cells wide. Each cell is split top/bottom with ``▀``
(foreground paints the top half, background the bottom), so the two cells
hold a 2 x 2 grid of nearly square blocks. One block is lit at a time and the
light walks clockwise, leaving a short fading trail.
"""

from __future__ import annotations

ACTIVE_STATES = frozenset({"thinking", "working", "verifying", "speaking", "waiting", "retrying"})

# Playful verbs; they rotate every few seconds so a long turn feels alive.
_VERBS = {
    "thinking": ("Thinking", "Pondering", "Musing", "Mulling it over", "Dreaming up a plan"),
    "working": ("Cooking", "Crafting", "Weaving", "Tinkering", "Conjuring"),
    "read": ("Reading", "Exploring", "Studying the carvings", "Scouring"),
    "edit": ("Carving", "Sculpting", "Cooking", "Chiselling"),
    "run": ("Running", "Brewing", "Cooking", "Stirring the pot"),
    "verifying": ("Verifying", "Double-checking", "Inspecting the stonework"),
    "speaking": ("Writing", "Composing", "Weaving words"),
    "waiting": ("Awaiting your approval",),
    "retrying": ("Catching my breath",),
}
_TOOL_KIND = (
    (("read", "search", "grep", "glob", "list", "find", "fetch"), "read"),
    (("edit", "write", "replace", "create", "move", "delete", "patch"), "edit"),
    (("bash", "command", "run", "exec", "test"), "run"),
)


def verb_for(state: str, tool_name: str = "", elapsed: float = 0.0) -> str:
    """The word for what Apsara is doing now, rotating every ~4.5 seconds."""
    key = state
    if state == "working" and tool_name:
        name = tool_name.lower()
        for needles, kind in _TOOL_KIND:
            if any(n in name for n in needles):
                key = kind
                break
    verbs = _VERBS.get(key) or _VERBS["thinking"]
    return verbs[int(max(0.0, elapsed) / 4.5) % len(verbs)]


# Clockwise order of the four blocks: (cell, half) with half 0 = top.
_ORDER = ((0, 0), (1, 0), (1, 1), (0, 1))
_TRAIL = (1.0, 0.5, 0.26, 0.0)  # brightness of the lit block and the ones behind it
_IDLE = 0.16  # unlit blocks: a faint tint so the square's shape stays visible
_STEPS_PER_SECOND = {"thinking": 6.0, "working": 9.0, "verifying": 7.0, "speaking": 8.0, "retrying": 3.0, "waiting": 2.5}
# Without colour: a single quadrant glyph walks around the cell.
_PLAIN = ("▘ ", "▝ ", "▗ ", "▖ ")
_ASCII = ("| ", "/ ", "- ", "\\ ")


def _rgb(hex6: str) -> tuple[int, int, int]:
    hex6 = hex6.lstrip("#")
    return int(hex6[0:2], 16), int(hex6[2:4], 16), int(hex6[4:6], 16)


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))  # type: ignore[return-value]


def step(state: str, t: float, animate: bool = True) -> int:
    """Which block is lit (0..3) at time ``t``."""
    if not animate:
        return 0
    return int(t * _STEPS_PER_SECOND.get(state, 6.0)) % 4


def square_mark(
    state: str,
    t: float,
    *,
    color_hex: str,
    surface_hex: str,
    use_color: bool = True,
    ascii_only: bool = False,
    animate: bool = True,
) -> str:
    """Two cells: the four-square loader in ``color_hex`` over ``surface_hex``."""
    lit = step(state, t, animate)
    if ascii_only:
        return _ASCII[lit]
    if not use_color:
        return _PLAIN[lit]
    color, surface = _rgb(color_hex), _rgb(surface_hex)
    shade: dict[tuple[int, int], tuple[int, int, int]] = {}
    for i, block in enumerate(_ORDER):
        behind = (lit - i) % 4
        level = max(_IDLE, _TRAIL[behind]) if animate else (1.0 if i == 0 else _IDLE)
        shade[block] = _mix(surface, color, level)
    out = []
    for cell in (0, 1):
        top, bottom = shade[(cell, 0)], shade[(cell, 1)]
        out.append("\x1b[38;2;%d;%d;%d;48;2;%d;%d;%dm▀" % (*top, *bottom))
    return "".join(out) + "\x1b[0m"


def mark_width() -> int:
    return 2
