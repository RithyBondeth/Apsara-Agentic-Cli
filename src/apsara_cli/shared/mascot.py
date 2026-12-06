"""Apsara's event-driven truecolor pixel-art mascot renderer for text terminals."""

from __future__ import annotations

import json
import os
import struct
import sys
import threading
import time
import zlib
from functools import lru_cache
from importlib.resources import files
from typing import Any, Callable

_LABELS = {
    "idle": "Ready when you are", "thinking": "Thinking", "working": "Using tools",
    "verifying": "Checking changes", "speaking": "Responding", "waiting": "Awaiting approval",
    "retrying": "Waiting to retry",
    "success": "Finished", "unverified": "Needs verification", "blocked": "Needs attention",
    "error": "Turn failed", "cancelled": "Interrupted",
}
_TERMINAL_STATES = frozenset({"success", "unverified", "blocked", "error", "cancelled"})
_OUTCOMES = {
    "completed": "success", "completed_verified": "success",
    "completed_unverified": "unverified", "blocked": "blocked", "failed": "error",
    "cancelled": "cancelled",
}
_SHEET_STATES = ("idle", "thinking", "working", "verifying", "waiting", "success", "error")
_QUADRANTS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█"
_PORTRAIT_RATIO = 0.67  # Upper bust crop: golden spire crown + expressive eyes + hands/badge


def ascii_required() -> bool:
    try:
        "▀▄█·▘▝▖▌▞▛▗▚▐▜▙▟".encode(sys.stdout.encoding or "utf-8")
        return os.environ.get("TERM") == "dumb"
    except UnicodeEncodeError:
        return True


@lru_cache(maxsize=1)
def artwork() -> dict[str, Any]:
    return json.loads(files("apsara_cli.shared").joinpath("assets/apsara.json").read_text("utf-8"))


def _decode_rgba_png(data: bytes) -> tuple[int, int, list[bytearray]]:
    """Zero-dependency stdlib decoder for non-interlaced 8-bit RGBA PNG sprite sheets."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Expected PNG sprite sheet")
    pos = 8
    compressed = bytearray()
    width = height = 0
    while pos < len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        if kind == b"IHDR":
            width, height, depth, color, comp, filt, interlace = struct.unpack(">IIBBBBB", chunk)
            if (depth, color, comp, filt, interlace) != (8, 6, 0, 0, 0):
                raise ValueError("Expected non-interlaced 8-bit RGBA PNG")
        elif kind == b"IDAT":
            compressed.extend(chunk)
        pos += length + 12
    raw = zlib.decompress(compressed)
    stride = width * 4
    rows: list[bytearray] = []
    prev = bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        kind_b = raw[start]
        row = bytearray(raw[start + 1:start + stride + 1])
        if kind_b == 1:
            for x in range(4, stride):
                row[x] = (row[x] + row[x - 4]) & 255
        elif kind_b == 2:
            for x in range(stride):
                row[x] = (row[x] + prev[x]) & 255
        elif kind_b == 3:
            for x in range(stride):
                a = row[x - 4] if x >= 4 else 0
                row[x] = (row[x] + ((a + prev[x]) >> 1)) & 255
        elif kind_b == 4:
            for x in range(stride):
                a = row[x - 4] if x >= 4 else 0
                b = prev[x]
                c = prev[x - 4] if x >= 4 else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[x] = (row[x] + pred) & 255
        rows.append(row)
        prev = row
    return width, height, rows


@lru_cache(maxsize=1)
def _rgba_frames() -> tuple[int, int, dict[str, list[bytearray]]]:
    """Decode the bundled 7-pose Desktop Apsara RGBA sprite sheet once per process."""
    data = files("apsara_cli.shared").joinpath("assets/apsara.png").read_bytes()
    width, sheet_h, rows = _decode_rgba_png(data)
    frame_h = sheet_h // len(_SHEET_STATES)
    frames = {
        state: rows[idx * frame_h:(idx + 1) * frame_h]
        for idx, state in enumerate(_SHEET_STATES)
    }
    return width, frame_h, frames


def _cell_rows_for_width(width: int, *, portrait: bool = False) -> int:
    """Terminal line height preserving true chibi proportions (cells are ~1:2 aspect)."""
    inner_cols = max(4, width - 2)
    if portrait:
        # Upper bust crop (80 x ~74): aspect ~0.92 -> in 1:2 terminal cells, rows ≈ cols * 0.46
        return max(4, round(inner_cols * 0.48) + 1)
    # Full body (80 x 110): aspect 1.375 -> in 1:2 terminal cells, rows ≈ cols * 0.6875
    return max(3, round(inner_cols * 0.66) + 1)


@lru_cache(maxsize=256)
def _resample_pose_rgba(
    width: int,
    pose: str,
    portrait: bool = False,
) -> tuple[int, int, tuple[tuple[tuple[int, int, int, int], ...], ...]]:
    """Area-weighted box resample into 2x2 subpixel resolution with 1-subpixel motion margin."""
    src_w, src_h, frames = _rgba_frames()
    src_rows = frames.get(pose, frames["idle"])
    crop_h = max(1, round(src_h * _PORTRAIT_RATIO)) if portrait else src_h

    inner_cols = max(4, width - 2)
    cell_rows = _cell_rows_for_width(width, portrait=portrait)
    # Leave 1 transparent subpixel row top & bottom for smooth half-cell levitation!
    sub_w = inner_cols * 2
    sub_h = max(2, cell_rows * 2 - 2)
    total_sub_w = width * 2
    pad_l = (total_sub_w - sub_w) // 2
    pad_r = total_sub_w - sub_w - pad_l

    transparent = (0, 0, 0, 0)
    empty_row = (transparent,) * total_sub_w
    out: list[tuple[tuple[int, int, int, int], ...]] = [empty_row]

    scale_x = src_w / sub_w
    scale_y = crop_h / sub_h

    for dy in range(sub_h):
        sy0 = int(dy * scale_y)
        sy1 = min(crop_h, max(sy0 + 1, int((dy + 1) * scale_y + 0.999)))
        row_pixels: list[tuple[int, int, int, int]] = [transparent] * pad_l
        for dx in range(sub_w):
            sx0 = int(dx * scale_x)
            sx1 = min(src_w, max(sx0 + 1, int((dx + 1) * scale_x + 0.999)))
            r_sum = g_sum = b_sum = a_sum = weight = count = 0
            for sy in range(sy0, sy1):
                srow = src_rows[sy]
                for sx in range(sx0, sx1):
                    off = sx * 4
                    a = srow[off + 3]
                    a_sum += a
                    count += 1
                    if a > 0:
                        r_sum += srow[off] * a
                        g_sum += srow[off + 1] * a
                        b_sum += srow[off + 2] * a
                        weight += a
            avg_a = a_sum // count if count else 0
            if weight > 0 and avg_a >= 36:
                row_pixels.append((r_sum // weight, g_sum // weight, b_sum // weight, avg_a))
            else:
                row_pixels.append(transparent)
        row_pixels.extend([transparent] * pad_r)
        out.append(tuple(row_pixels))

    out.append(empty_row)
    return total_sub_w, len(out), tuple(out)


def _blend_rgb(
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
    alpha_255: int,
) -> tuple[int, int, int]:
    if alpha_255 >= 210:
        return fg
    # Slightly boost outline opacity so dark pixel-art edges stay razor sharp on light sandstone!
    t = min(1.0, (alpha_255 / 255.0) ** 0.72)
    return (
        round(bg[0] + (fg[0] - bg[0]) * t),
        round(bg[1] + (fg[1] - bg[1]) * t),
        round(bg[2] + (fg[2] - bg[2]) * t),
    )


def _avg_rgb(samples: list[tuple[int, int, int]]) -> tuple[int, int, int]:
    n = len(samples)
    if n == 1:
        return samples[0]
    return (
        sum(s[0] for s in samples) // n,
        sum(s[1] for s in samples) // n,
        sum(s[2] for s in samples) // n,
    )


def _fit_quadrant_cell(
    p00: tuple[int, int, int, int],
    p10: tuple[int, int, int, int],
    p01: tuple[int, int, int, int],
    p11: tuple[int, int, int, int],
    bg_rgb: tuple[int, int, int] | None,
) -> tuple[str, tuple[int, int, int] | None, tuple[int, int, int] | None]:
    """Fit 4 RGBA subpixels into a single 2x2 Unicode quadrant cell (glyph, fg, bg)."""
    quad = (p00, p10, p01, p11)
    vis = [i for i, px in enumerate(quad) if px[3] >= 92]
    if not vis:
        return (" ", None, bg_rgb)

    if len(vis) < 4:
        mask = 0
        samples: list[tuple[int, int, int]] = []
        for i in vis:
            mask |= 1 << i
            r, g, b, a = quad[i]
            samples.append(_blend_rgb(bg_rgb, (r, g, b), a) if bg_rgb is not None else (r, g, b))
        return (_QUADRANTS[mask], _avg_rgb(samples), bg_rgb)

    colors = [
        _blend_rgb(bg_rgb, (r, g, b), a) if bg_rgb is not None else (r, g, b)
        for r, g, b, a in quad
    ]
    c0 = colors[0]
    if colors[1] == c0 and colors[2] == c0 and colors[3] == c0:
        return ("█", c0, bg_rgb)

    best_err = 1 << 60
    best_mask = 1
    best_fg = c0
    best_bg = c0
    for mask in range(1, 8):
        front: list[tuple[int, int, int]] = []
        back: list[tuple[int, int, int]] = []
        for i in range(4):
            if mask & (1 << i):
                front.append(colors[i])
            else:
                back.append(colors[i])
        fg = _avg_rgb(front)
        bg = _avg_rgb(back)
        err = 0
        for r, g, b in front:
            dr, dg, db = r - fg[0], g - fg[1], b - fg[2]
            err += dr * dr + dg * dg + db * db
        for r, g, b in back:
            dr, dg, db = r - bg[0], g - bg[1], b - bg[2]
            err += dr * dr + dg * dg + db * db
        if err < best_err:
            best_err = err
            best_mask = mask
            best_fg = fg
            best_bg = bg
    return (_QUADRANTS[best_mask], best_fg, best_bg)


def _render_ascii_fallback(
    width: int,
    pose: str,
    hop: bool,
    portrait: bool,
) -> tuple[str, ...]:
    """Pure ASCII renderer for dumb/non-Unicode terminals."""
    sub_w, sub_h, sub_rows = _resample_pose_rgba(width, pose, portrait=portrait)
    rows_list = list(sub_rows)
    if hop and len(rows_list) > 2:
        rows_list = rows_list[1:] + [rows_list[0]]
    lines: list[str] = []
    for y in range(0, len(rows_list), 2):
        r0, r1 = rows_list[y], rows_list[y + 1]
        chars: list[str] = []
        for cx in range(width):
            x = cx * 2
            quad = (r0[x], r0[x + 1], r1[x], r1[x + 1])
            vis = [p for p in quad if p[3] >= 92]
            if not vis:
                chars.append(" ")
                continue
            r = sum(p[0] for p in vis) // len(vis)
            g = sum(p[1] for p in vis) // len(vis)
            b = sum(p[2] for p in vis) // len(vis)
            if b > r + 25 and b > g + 10:
                chars.append("*")
            elif r > 180 and g > 130:
                chars.append("+")
            else:
                chars.append("#")
        lines.append("".join(chars))
    return tuple(lines)


@lru_cache(maxsize=512)
def _render(
    width: int,
    state: str,
    phase: int,
    color: bool,
    ascii_only: bool,
    bg_hex: str = "",
    portrait: bool = False,
) -> tuple[str, ...]:
    pose = {"speaking": "thinking", "retrying": "waiting"}.get(state, state)
    hop = state in {"thinking", "working", "verifying", "speaking", "success"} and phase % 4 == 1
    if ascii_only:
        return _render_ascii_fallback(width, pose, hop, portrait)

    _sub_w, _sub_h, sub_rows = _resample_pose_rgba(width, pose, portrait=portrait)
    rows_list = list(sub_rows)
    if hop and len(rows_list) > 2:
        # Sub-row silky celestial levitation (shift up by 1 subpixel = half a terminal line!)
        rows_list = rows_list[1:] + [rows_list[0]]

    bg_rgb: tuple[int, int, int] | None = None
    if bg_hex and color:
        cleaned = bg_hex.lstrip("#")
        if len(cleaned) == 6:
            bg_rgb = (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))

    lines: list[str] = []
    for y in range(0, len(rows_list), 2):
        r0, r1 = rows_list[y], rows_list[y + 1]
        if not color:
            row_chars: list[str] = []
            for cx in range(width):
                x = cx * 2
                mask = (
                    (1 if r0[x][3] >= 92 else 0)
                    | (2 if r0[x + 1][3] >= 92 else 0)
                    | (4 if r1[x][3] >= 92 else 0)
                    | (8 if r1[x + 1][3] >= 92 else 0)
                )
                row_chars.append(_QUADRANTS[mask])
            lines.append("".join(row_chars))
            continue

        # Run-length encode adjacent cells with identical (fg, bg) for lean ANSI output
        runs: list[tuple[tuple[tuple[int, int, int] | None, tuple[int, int, int] | None], list[str]]] = []
        for cx in range(width):
            x = cx * 2
            glyph, fg, bg = _fit_quadrant_cell(r0[x], r0[x + 1], r1[x], r1[x + 1], bg_rgb)
            key = (fg, bg)
            if runs and runs[-1][0] == key:
                runs[-1][1].append(glyph)
            else:
                runs.append((key, [glyph]))

        pieces: list[str] = []
        for (fg, bg), glyphs in runs:
            text = "".join(glyphs)
            codes: list[str] = []
            if fg is not None:
                codes.append(f"38;2;{fg[0]};{fg[1]};{fg[2]}")
            if bg is not None:
                codes.append(f"48;2;{bg[0]};{bg[1]};{bg[2]}")
            if codes:
                pieces.append(f"\x1b[{';'.join(codes)}m{text}\x1b[0m")
            else:
                pieces.append(text)
        lines.append("".join(pieces))
    return tuple(lines)


class ApsaraMascot:
    """Thread-safe state shared by the worker's events and the TUI's paint loop."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.enabled = True
        self.animation = True
        self.state = "idle"
        self._settled = False
        self._clock = clock
        self._since = clock()
        self._lock = threading.Lock()

    def configure(self, ui_config: Any) -> None:
        self.enabled = getattr(ui_config, "mascot", None) is not False
        self.animation = (
            getattr(ui_config, "mascot_animation", None) is not False
            and not os.environ.get("CI")
            and os.environ.get("TERM") != "dumb"
        )

    def begin_turn(self) -> None:
        with self._lock:
            self._settled = False
            self.state = "thinking"
            self._since = self._clock()

    def set_state(self, state: str) -> bool:
        if state not in _LABELS:
            raise ValueError(f"Unknown mascot state: {state}")
        with self._lock:
            if self._settled and state not in _TERMINAL_STATES:
                return False
            changed = self.state != state
            if changed:
                self.state = state
                self._since = self._clock()
            if state in _TERMINAL_STATES:
                self._settled = True
            return changed

    def observe(self, event: dict[str, Any]) -> bool:
        kind = event.get("type")
        if kind == "run_state":
            state = str(event.get("state", ""))
            activity = _OUTCOMES.get(state) or {
                "planning": "thinking", "running": "working", "verifying": "verifying",
            }.get(state)
        else:
            activity = {
                "status": "thinking", "assistant_dispatch": "thinking", "tool_call": "working",
                "tool_result": "thinking", "response_start": "speaking", "text_chunk": "speaking",
                "response_end": "thinking", "final_answer": "speaking",
                "retry_notice": "retrying", "blocked": "blocked", "error": "error",
            }.get(kind)
            if kind == "status" and "retry" in str(event.get("message", "")).lower():
                activity = "retrying"
            elif kind == "tool_call" and event.get("name") in {"verify_project", "request_critic"}:
                activity = "verifying"
        return self.set_state(activity) if activity else False

    def finish_turn(self, outcome: str = "", run_state: str = "completed") -> None:
        with self._lock:
            if self._settled:
                return
        self.set_state({"error": "error", "blocked": "blocked"}.get(
            outcome, _OUTCOMES.get(run_state, "success")
        ))

    def label(self) -> str:
        with self._lock:
            return _LABELS[self.state]

    def render(
        self,
        width: int = 28,
        color: bool = True,
        ascii_only: bool = False,
        bg_hex: str = "",
        portrait: bool = False,
    ) -> tuple[str, ...]:
        width = max(6, min(96, width))
        with self._lock:
            state = self.state
            phase = int(max(0, self._clock() - self._since) * 4) % 16 if self.animation else 0
            # The celebration settles after one short hop; it never implies verification.
            if state == "success" and self._clock() - self._since > 2:
                phase = 0
        return _render(width, state, phase, color, ascii_only, bg_hex, portrait)

    def render_pose(
        self,
        state: str,
        width: int = 20,
        *,
        color: bool = True,
        ascii_only: bool = False,
        bg_hex: str = "",
        phase: int = 0,
        portrait: bool = False,
    ) -> tuple[str, ...]:
        """Render a specific mascot pose (e.g. ``waiting`` for the Approval Card)."""
        width = max(6, min(96, width))
        return _render(width, state, phase if self.animation else 0, color, ascii_only, bg_hex, portrait)

    @staticmethod
    def height(width: int, *, portrait: bool = False) -> int:
        return _cell_rows_for_width(max(6, min(96, width)), portrait=portrait)
