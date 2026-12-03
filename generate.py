#!/usr/bin/env python3
"""Generate Marlin-style G-code for a flat 40 x 120 mm PLA bookmark.

Usage:
    python generate.py [LAYERS] [OUTPUT]

LAYERS (default 3) is the number of 0.2 mm layers:
    layer 1-2  base: perimeter + zig-zag infill
    layer 3    five star motifs lined up on the centre line
    layer 4+   only the centre motif is raised again
OUTPUT defaults to bookmark.gcode.

Travel moves are G0 with no E word. Extrusion moves are G1 with X/Y and a
positive E word. Retractions are G1 with only a negative E word.
"""
from __future__ import annotations

import math
import sys
from dataclasses import dataclass, replace

# ---- Geometry (mm) -------------------------------------------------------
# The bookmark sits on the bed with its lower-left corner at ORIGIN.
BOOKMARK_W = 40.0
BOOKMARK_L = 120.0
ORIGIN_X = 80.0
ORIGIN_Y = 40.0
CENTRE_X = ORIGIN_X + BOOKMARK_W / 2  # 100
CENTRE_Y = ORIGIN_Y + BOOKMARK_L / 2  # 100

# ---- Process settings ----------------------------------------------------
LAYER_H = 0.2
EXTRUSION_W = 0.45
FILAMENT_D = 1.75
PERIM_INSET = EXTRUSION_W / 2  # perimeter centreline
INFILL_INSET = EXTRUSION_W  # infill stops at the inner edge of the perimeter
INFILL_SPACING = 2.0
STAR_OUTER = 7.0
STAR_INNER = 2.8
STAR_FILL_SPACING = 0.45  # solid-ish fill so the thin star points stay robust
MOTIF_Y_OFFSETS = (24.0, 42.0, 60.0, 78.0, 96.0)  # relative to ORIGIN_Y
CENTRE_MOTIF = 2  # index into MOTIF_Y_OFFSETS

NOZZLE_TEMP = 210  # PLA
BED_TEMP = 60  # PLA
FAN_FULL = 255

F_FIRST_LAYER = 1200  # 20 mm/s
F_PERIMETER = 2400  # 40 mm/s
F_INFILL = 3000  # 50 mm/s
F_MOTIF = 2100  # 35 mm/s
F_TRAVEL = 9000  # 150 mm/s
F_RETRACT = 2100
F_Z = 600
RETRACT_MM = 0.8
RETRACT_MIN_TRAVEL = 2.0  # travels longer than this get a retraction
MIN_LAYER_TIME_S = 12.0  # small layers are slowed so the last layer can cool
MIN_FEED = 600  # 10 mm/s floor when slowing down
MIN_LAYERS = 3
MAX_LAYERS = 20

E_PER_MM = EXTRUSION_W * LAYER_H / (math.pi * (FILAMENT_D / 2) ** 2)


@dataclass(frozen=True)
class Path:
    kind: str
    points: tuple  # ((x, y), ...) in bed coordinates
    feed: int  # mm/min


def polyline_length(points) -> float:
    return sum(math.dist(a, b) for a, b in zip(points, points[1:]))


def perimeter_points() -> tuple:
    x0, y0 = ORIGIN_X + PERIM_INSET, ORIGIN_Y + PERIM_INSET
    x1 = ORIGIN_X + BOOKMARK_W - PERIM_INSET
    y1 = ORIGIN_Y + BOOKMARK_L - PERIM_INSET
    return ((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0))


def infill_points() -> tuple:
    """Zig-zag (boustrophedon) infill: rows along X, alternating direction."""
    x0 = ORIGIN_X + INFILL_INSET
    x1 = ORIGIN_X + BOOKMARK_W - INFILL_INSET
    y0 = ORIGIN_Y + INFILL_INSET
    y1 = ORIGIN_Y + BOOKMARK_L - INFILL_INSET
    rows = int(math.floor((y1 - y0) / INFILL_SPACING + 1e-9)) + 1
    pts = []
    for i in range(rows):
        y = y0 + i * INFILL_SPACING
        pts.extend([(x0, y), (x1, y)] if i % 2 == 0 else [(x1, y), (x0, y)])
    return tuple(pts)


def star_outline(cx: float, cy: float) -> list:
    pts = []
    for i in range(10):
        ang = math.pi / 2 + i * math.pi / 5  # first tip points up
        r = STAR_OUTER if i % 2 == 0 else STAR_INNER
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    return pts


def star_fill_spans(poly, spacing: float) -> list:
    """Scanline fill of a polygon as boustrophedon spans [((x0,y),(x1,y)), ...]."""
    ys = [p[1] for p in poly]
    lo, hi = min(ys), max(ys)
    n = len(poly)
    spans_out = []
    y = lo + spacing / 2
    row = 0
    while y < hi:
        xs = []
        for i in range(n):
            x1, y1 = poly[i]
            x2, y2 = poly[(i + 1) % n]
            if (y1 <= y < y2) or (y2 <= y < y1):
                xs.append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
        xs.sort()
        spans = [(xs[k], xs[k + 1]) for k in range(0, len(xs) - 1, 2)]
        if row % 2:
            spans = [(b, a) for a, b in reversed(spans)]
        spans_out.extend(((a, y), (b, y)) for a, b in spans)
        row += 1
        y += spacing
    return spans_out


def motif_paths(cx: float, cy: float) -> list:
    outline = star_outline(cx, cy)
    paths = [Path("motif-outline", tuple(outline + outline[:1]), F_MOTIF)]
    for span in star_fill_spans(outline, STAR_FILL_SPACING):
        paths.append(Path("motif-fill", span, F_MOTIF))
    return paths


def layer_paths(n: int) -> list:
    if n in (1, 2):
        feed_p = F_FIRST_LAYER if n == 1 else F_PERIMETER
        feed_i = F_FIRST_LAYER if n == 1 else F_INFILL
        return [
            Path("perimeter", perimeter_points(), feed_p),
            Path("infill", infill_points(), feed_i),
        ]
    if n == 3:
        paths: list = []
        for dy in MOTIF_Y_OFFSETS:
            paths += motif_paths(CENTRE_X, ORIGIN_Y + dy)
        return paths
    # Layer 4 and above: only the centre motif is raised again.
    return motif_paths(CENTRE_X, ORIGIN_Y + MOTIF_Y_OFFSETS[CENTRE_MOTIF])


def motif_centres() -> list:
    """Centres of the five motifs on the centre line (bed coordinates)."""
    return [(CENTRE_X, ORIGIN_Y + dy) for dy in MOTIF_Y_OFFSETS]


def slow_for_min_layer_time(paths: list) -> list:
    """Scale feed rates down proportionally if a layer would print too fast."""
    t = sum(polyline_length(p.points) / (p.feed / 60) for p in paths)
    if t >= MIN_LAYER_TIME_S or t <= 0:
        return paths
    k = t / MIN_LAYER_TIME_S
    return [replace(p, feed=max(MIN_FEED, round(p.feed * k))) for p in paths]


class Writer:
    """Tracks head and filament position so retractions and E values are right."""

    def __init__(self):
        self.lines: list = []
        self.x = 0.0  # G28 homes to 0,0 in our assumptions
        self.y = 0.0
        self.e = 0.0
        self.retracted = False
        self._last_kind = None

    def add(self, text: str = "") -> None:
        self.lines.append(text)

    def retract(self) -> None:
        if self.retracted:
            return
        self.e -= RETRACT_MM
        self.add(f"G1 E{self.e:.5f} F{F_RETRACT} ; retract")
        self.retracted = True

    def unretract(self) -> None:
        if not self.retracted:
            return
        self.e += RETRACT_MM
        self.add(f"G1 E{self.e:.5f} F{F_RETRACT} ; unretract")
        self.retracted = False

    def travel_to(self, x: float, y: float) -> None:
        dist = math.hypot(x - self.x, y - self.y)
        if dist < 1e-6:
            return
        if dist > RETRACT_MIN_TRAVEL:
            self.retract()
        self.add(f"G0 X{x:.3f} Y{y:.3f} F{F_TRAVEL} ; travel")
        self.x, self.y = x, y

    def extrude_to(self, x: float, y: float, feed: int) -> None:
        dist = math.hypot(x - self.x, y - self.y)
        if dist < 1e-6:
            return
        self.unretract()
        self.e += dist * E_PER_MM
        self.add(f"G1 X{x:.3f} Y{y:.3f} E{self.e:.5f} F{feed}")
        self.x, self.y = x, y

    def emit_path(self, path: Path) -> None:
        if path.kind != self._last_kind:
            self.add(f"; {path.kind}")
            self._last_kind = path.kind
        start = path.points[0]
        self.travel_to(*start)
        for px, py in path.points[1:]:
            self.extrude_to(px, py, path.feed)


def _header(layers: int) -> list:
    return [
        "; Flat PLA bookmark 40 x 120 mm, 0.4 mm nozzle, 0.2 mm layers",
        f"; Generated by generate.py with {layers} layers",
        f"M140 S{BED_TEMP} ; bed target (PLA)",
        f"M104 S{NOZZLE_TEMP} ; nozzle target (PLA)",
        "G21 ; millimetres",
        "G90 ; absolute XYZ",
        "M82 ; absolute extrusion",
        f"M190 S{BED_TEMP} ; wait for bed",
        f"M109 S{NOZZLE_TEMP} ; wait for nozzle",
        "M107 ; fan off for layer 1",
        "G28 ; home",
        "G92 E0 ; zero extruder",
    ]


def _footer(w: Writer) -> None:
    w.add("; ---- end of print ----")
    w.add("M107 ; fan off")
    w.add(f"M104 S0 ; nozzle off")
    w.add(f"M140 S0 ; bed off")
    w.add("G91 ; relative")
    w.add("G0 Z10 F600 ; lift")
    w.add("G90 ; absolute")
    w.travel_to(0.0, 0.0)  # park at the front-left corner
    w.add("M84 ; motors off")


def build_gcode(layers: int = 3) -> str:
    if not isinstance(layers, int) or not MIN_LAYERS <= layers <= MAX_LAYERS:
        raise ValueError(f"layers must be an integer from {MIN_LAYERS} to {MAX_LAYERS}")
    w = Writer()
    w.lines.extend(_header(layers))
    for n in range(1, layers + 1):
        z = round(n * LAYER_H, 3)
        role = "base" if n <= 2 else ("motifs x5" if n == 3 else "centre motif")
        w.add(f"; ---- layer {n} z={z:.3f} ({role}) ----")
        if n == 1:
            w.add("M107 ; fan off")
        if n == 2:
            w.add(f"M106 S{FAN_FULL} ; part fan on from layer 2")
        w.add(f"G0 Z{z:.3f} F{F_Z} ; layer change")
        w.add("G92 E0 ; reset extruder per layer")
        w.e = 0.0
        for path in slow_for_min_layer_time(layer_paths(n)):
            w.emit_path(path)
    _footer(w)
    return "\n".join(w.lines) + "\n"


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        layers = int(argv[0]) if argv else 3
    except ValueError:
        print("usage: generate.py [LAYERS] [OUTPUT]", file=sys.stderr)
        return 2
    out = argv[1] if len(argv) > 1 else "bookmark.gcode"
    try:
        text = build_gcode(layers)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    print(f"wrote {out}: {layers} layers")
    return 0


if __name__ == "__main__":
    sys.exit(main())
