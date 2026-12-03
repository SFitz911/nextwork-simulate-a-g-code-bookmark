#!/usr/bin/env python3
"""Analyse a G-code file for a PLA print in an open chamber.

Usage:
    python analyze.py FILE.gcode          # readable text report
    python analyze.py FILE.gcode --json   # machine-readable report

Reports layer count, travel vs extrusion distance, filament use, estimated
print time, and findings with a severity and the numbers behind each one.
The thresholds below are the same ones the viewer uses (viewer.html).
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import re
import sys
from dataclasses import dataclass, field

EPS = 1e-9
FILAMENT_D = 1.75
PLA_DENSITY_G_CM3 = 1.24

# Thresholds (keep in sync with viewer.html)
PLA_BED_RANGE = (50.0, 65.0)
BED_WARN_C = 55.0  # below this, layer-1 adhesion is marginal
PLA_NOZZLE_RANGE = (190.0, 230.0)
FIRST_LAYER_MAX_FEED = 1800.0  # 30 mm/s
FOOTPRINT_HIGH_MM2 = 2000.0
FOOTPRINT_MED_MM2 = 800.0
FAN_MIN_HIGH = 128  # 50 % on layers 2+
FAN_FULL = 255
LAYER_TIME_HIGH_S = 5.0
LAYER_TIME_MED_S = 10.0
RETRACT_MIN_TRAVEL = 2.0  # travels longer than this should be retracted
TRAVEL_RATIO_MED = 0.5

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}

_WORD = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")
_CMD = re.compile(r"([GM])\s*(\d+)", re.IGNORECASE)


@dataclass
class Segment:
    kind: str  # extrude | travel | retract | prime
    x0: float
    y0: float
    x1: float
    y1: float
    z: float
    length: float
    de: float
    feed: float
    fan: int
    line: int
    time_s: float
    retracted: bool = False  # travels only: filament was retracted beforehand
    layer: int = 0


@dataclass
class Parsed:
    segments: list = field(default_factory=list)
    filament_mm: float = 0.0  # net E (retractions cancel unretractions)
    bed_temps: list = field(default_factory=list)
    nozzle_temps: list = field(default_factory=list)


def _words(text: str) -> dict:
    return {k.upper(): float(v) for k, v in _WORD.findall(text)}


def _axis(words: dict, key: str, current: float, absolute: bool) -> float:
    if key not in words:
        return current
    return words[key] if absolute else current + words[key]


def parse_gcode(text: str) -> Parsed:
    """Walk the program and classify every move as extrude/travel/retract/prime."""
    out = Parsed()
    x = y = z = e = 0.0
    feed = 1500.0
    abs_xyz = True
    abs_e = True
    fan = 0
    retract_pending = False

    for line_no, raw in enumerate(text.splitlines(), 1):
        code = re.sub(r"\([^)]*\)", "", raw.split(";", 1)[0]).strip()
        m = _CMD.match(code)
        if not m:
            continue
        letter, num = m.group(1).upper(), int(m.group(2))
        w = _words(code[m.end():])

        if letter == "G" and num in (0, 1):
            nx = _axis(w, "X", x, abs_xyz)
            ny = _axis(w, "Y", y, abs_xyz)
            nz = _axis(w, "Z", z, abs_xyz)
            if "E" in w:
                ne = w["E"] if abs_e else e + w["E"]
            else:
                ne = e
            if "F" in w:
                feed = w["F"]
            length = math.hypot(nx - x, ny - y)
            de = ne - e
            if abs(de) > EPS:
                out.filament_mm += de

            kind = None
            if length > EPS:
                kind = "extrude" if (num == 1 and de > EPS) else "travel"
            elif de > EPS:
                kind = "prime"
            elif de < -EPS:
                kind = "retract"

            if kind:
                rate = feed / 60.0
                time_s = (length if kind in ("extrude", "travel") else abs(de)) / rate
                out.segments.append(Segment(
                    kind=kind, x0=x, y0=y, x1=nx, y1=ny, z=nz, length=length,
                    de=de, feed=feed, fan=fan, line=line_no, time_s=time_s,
                    retracted=(kind == "travel" and retract_pending),
                ))
                if kind == "retract":
                    retract_pending = True
                elif kind in ("extrude", "prime"):
                    retract_pending = False
            x, y, z, e = nx, ny, nz, ne

        elif letter == "G" and num == 28:
            if w:
                if "X" in w:
                    x = 0.0
                if "Y" in w:
                    y = 0.0
                if "Z" in w:
                    z = 0.0
            else:
                x = y = z = 0.0
        elif letter == "G" and num == 90:
            abs_xyz = True
        elif letter == "G" and num == 91:
            abs_xyz = False
        elif letter == "G" and num == 92:
            if "E" in w:
                e = w["E"]
            x = w.get("X", x)
            y = w.get("Y", y)
            z = w.get("Z", z)
        elif letter == "M" and num == 82:
            abs_e = True
        elif letter == "M" and num == 83:
            abs_e = False
        elif letter == "M" and num in (104, 109):
            if "S" in w:
                out.nozzle_temps.append(w["S"])
        elif letter == "M" and num in (140, 190):
            if "S" in w:
                out.bed_temps.append(w["S"])
        elif letter == "M" and num == 106:
            fan = int(w.get("S", FAN_FULL))
        elif letter == "M" and num == 107:
            fan = 0
    return out


def _fmt_time(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def _finding(fid, category, severity, title, detail, **numbers) -> dict:
    return {
        "id": fid,
        "category": category,
        "severity": severity,
        "title": title,
        "detail": detail,
        "numbers": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in numbers.items()},
    }


def analyze_text(text: str, name: str = "<text>") -> dict:
    parsed = parse_gcode(text)
    segs = parsed.segments
    z_levels = sorted({round(s.z, 3) for s in segs if s.kind == "extrude"})
    for s in segs:
        s.layer = bisect.bisect_right(z_levels, round(s.z, 3))

    layers = []
    for i, zl in enumerate(z_levels, 1):
        ls = [s for s in segs if s.layer == i]
        ext = [s for s in ls if s.kind == "extrude"]
        trav = [s for s in ls if s.kind == "travel"]
        xs = [v for s in ext for v in (s.x0, s.x1)]
        ys = [v for s in ext for v in (s.y0, s.y1)]
        width = (max(xs) - min(xs)) if xs else 0.0
        depth = (max(ys) - min(ys)) if ys else 0.0
        layers.append({
            "layer": i,
            "z": zl,
            "extrude_moves": len(ext),
            "travel_moves": len(trav),
            "extrude_mm": sum(s.length for s in ext),
            "travel_mm": sum(s.length for s in trav),
            "time_s": sum(s.time_s for s in ls),
            "fan": ext[0].fan if ext else 0,
            "max_extrude_feed": max((s.feed for s in ext), default=0.0),
            "footprint": {
                "x_min": min(xs) if xs else 0.0,
                "x_max": max(xs) if xs else 0.0,
                "y_min": min(ys) if ys else 0.0,
                "y_max": max(ys) if ys else 0.0,
                "width_mm": width,
                "depth_mm": depth,
                "area_mm2": width * depth,
            },
        })

    extrude_mm = sum(s.length for s in segs if s.kind == "extrude")
    travels = [s for s in segs if s.kind == "travel"]
    travel_mm = sum(s.length for s in travels)
    retracts = [s for s in segs if s.kind == "retract"]
    long_travels = [s for s in travels if s.length > RETRACT_MIN_TRAVEL]
    unretracted = [s for s in long_travels if not s.retracted]
    retracted_long = [s for s in long_travels if s.retracted]
    filament_vol = parsed.filament_mm * math.pi * (FILAMENT_D / 2) ** 2
    print_time = sum(s.time_s for s in segs)

    stats = {
        "layers": len(z_levels),
        "layer_heights_mm": z_levels,
        "extrude_mm": extrude_mm,
        "travel_mm": travel_mm,
        "travel_to_extrude_ratio": (travel_mm / extrude_mm) if extrude_mm else 0.0,
        "extrude_moves": sum(1 for s in segs if s.kind == "extrude"),
        "travel_moves": len(travels),
        "retractions": len(retracts),
        "filament_mm": parsed.filament_mm,
        "filament_cm3": filament_vol / 1000.0,
        "filament_g": filament_vol / 1000.0 * PLA_DENSITY_G_CM3,
        "print_time_s": print_time,
        "print_time": _fmt_time(print_time),
    }

    findings = _findings(parsed, layers, stats, long_travels, unretracted, retracted_long, retracts)
    findings.sort(key=lambda f: SEVERITY_ORDER[f["severity"]])
    return {"file": name, "stats": stats, "layers": layers, "findings": findings}


def _findings(parsed, layers, stats, long_travels, unretracted, retracted_long, retracts) -> list:
    out = []
    first = layers[0] if layers else None

    # Adhesion
    bed = parsed.bed_temps[0] if parsed.bed_temps else None
    if bed is None:
        out.append(_finding("bed_temperature", "adhesion", "high",
                            "No bed temperature set",
                            "No M140/M190 S value was found; PLA needs a heated bed.", bed_c=0.0))
    elif bed < PLA_BED_RANGE[0]:
        out.append(_finding("bed_temperature", "adhesion", "high",
                            "Bed too cold for PLA first layer",
                            f"Bed set to {bed:g} C; PLA sticks poorly below about {PLA_BED_RANGE[0]:g} C.",
                            bed_c=bed))
    elif bed < BED_WARN_C:
        out.append(_finding("bed_temperature", "adhesion", "medium",
                            "Bed on the low side for PLA",
                            f"Bed set to {bed:g} C; {BED_WARN_C:g}-{PLA_BED_RANGE[1]:g} C gives more margin.",
                            bed_c=bed))
    else:
        out.append(_finding("bed_temperature", "adhesion", "info",
                            "Bed temperature suits PLA",
                            f"Bed set to {bed:g} C, inside the {PLA_BED_RANGE[0]:g}-{PLA_BED_RANGE[1]:g} C PLA range.",
                            bed_c=bed))

    nozzle = parsed.nozzle_temps[0] if parsed.nozzle_temps else None
    if nozzle is not None:
        lo, hi = PLA_NOZZLE_RANGE
        if lo <= nozzle <= hi:
            sev, txt = "info", "Nozzle temperature suits PLA"
        else:
            sev, txt = "medium", "Nozzle temperature outside typical PLA range"
        out.append(_finding("nozzle_temperature", "adhesion", sev, txt,
                            f"Nozzle set to {nozzle:g} C; typical PLA range is {lo:g}-{hi:g} C.",
                            nozzle_c=nozzle))

    if first:
        fan1 = first["fan"]
        if fan1 > 0:
            out.append(_finding("first_layer_fan", "adhesion", "high",
                                "Part fan running on layer 1",
                                "Fan should be off for the first layer so it bonds to the bed.",
                                fan_pwm=fan1, fan_percent=fan1 / FAN_FULL * 100))
        else:
            out.append(_finding("first_layer_fan", "adhesion", "info",
                                "Fan off on layer 1",
                                "Part fan is off for the first layer, as intended.",
                                fan_pwm=fan1, fan_percent=0.0))

        feed1 = first["max_extrude_feed"]
        if feed1 > FIRST_LAYER_MAX_FEED:
            sev, title = "medium", "First layer printed fast"
            detail = "Fast first layers can under-stick; slow to 20-30 mm/s."
        else:
            sev, title = "info", "First-layer speed is gentle"
            detail = "Peak extrusion speed on layer 1 is within the 30 mm/s guideline."
        out.append(_finding("first_layer_speed", "adhesion", sev, title, detail,
                            max_feed_mm_min=feed1, max_feed_mm_s=feed1 / 60.0))

        # Warping
        area = first["footprint"]["area_mm2"]
        fw, fd = first["footprint"]["width_mm"], first["footprint"]["depth_mm"]
        if area > FOOTPRINT_HIGH_MM2:
            sev = "high"
        elif area > FOOTPRINT_MED_MM2:
            sev = "medium"
        else:
            sev = "low"
        out.append(_finding(
            "warping_footprint", "warping", sev,
            "Large flat first layer in an open chamber",
            f"Layer 1 is {fw:.1f} x {fd:.1f} mm ({area:.0f} mm2). PLA shrinks as it cools and the "
            "corners lift, especially with draughts. Use a brim or draft shield and keep the bed at 60 C.",
            width_mm=fw, depth_mm=fd, area_mm2=area, area_high_threshold_mm2=FOOTPRINT_HIGH_MM2))

    # Cooling
    upper = [l for l in layers if l["layer"] >= 2 and l["extrude_moves"] > 0]
    if upper:
        fan_min = min(l["fan"] for l in upper)
        if fan_min < FAN_MIN_HIGH:
            sev, title = "high", "Part fan below 50 % on upper layers"
            detail = "Bridges and small motifs need strong cooling; raise the fan to at least 50 %."
        elif fan_min < FAN_FULL:
            sev, title = "medium", "Part fan below 100 % on upper layers"
            detail = "Full fan is recommended for PLA motifs once the first layers are down."
        else:
            sev, title = "info", "Part fan at 100 % on upper layers"
            detail = "Fan is at full power from layer 2, as intended for PLA."
        out.append(_finding("cooling_fan", "cooling", sev, title, detail,
                            fan_min_pwm=fan_min, fan_min_percent=fan_min / FAN_FULL * 100))

    timed = [l for l in layers if l["extrude_moves"] > 0]
    if timed:
        slowest = min(timed, key=lambda l: l["time_s"])
        t = slowest["time_s"]
        if t < LAYER_TIME_HIGH_S:
            sev, title = "high", "Layer prints too fast to cool"
        elif t < LAYER_TIME_MED_S:
            sev, title = "medium", "Short layer time, little cooling between layers"
        else:
            sev, title = "info", "Layer times leave room to cool"
        out.append(_finding(
            "layer_time", "cooling", sev, title,
            f"Fastest layer is layer {slowest['layer']} at {t:.1f} s. PLA needs roughly "
            f"{LAYER_TIME_MED_S:g} s per layer on small features so the last layer can set.",
            layer=slowest["layer"], layer_time_s=t, min_recommended_s=LAYER_TIME_MED_S))

    # Stringing
    if unretracted:
        out.append(_finding(
            "stringing_unretracted", "stringing", "high",
            "Long travels without retraction",
            f"{len(unretracted)} travel(s) longer than {RETRACT_MIN_TRAVEL:g} mm have no retraction; "
            "they will leave strings across the motifs.",
            count=len(unretracted), longest_mm=max(s.length for s in unretracted),
            total_mm=sum(s.length for s in unretracted)))
    elif retracted_long:
        amounts = [abs(s.de) for s in retracts]
        out.append(_finding(
            "stringing_travel", "stringing", "low",
            "Travels between motifs rely on retraction",
            f"{len(retracted_long)} travel(s) over {RETRACT_MIN_TRAVEL:g} mm are retracted. Open-chamber "
            "draughts can still string on the longest ones.",
            count=len(retracted_long), total_mm=sum(s.length for s in retracted_long),
            longest_mm=max(s.length for s in retracted_long),
            retract_mm=(sum(amounts) / len(amounts)) if amounts else 0.0))
    else:
        out.append(_finding("stringing_travel", "stringing", "info",
                            "No long travels needing retraction",
                            "All travels are short enough that stringing is unlikely.",
                            count=0))

    ratio = stats["travel_to_extrude_ratio"]
    if ratio > TRAVEL_RATIO_MED:
        sev, title = "medium", "Travel distance is high compared with extrusion"
    else:
        sev, title = "info", "Travel distance is modest"
    out.append(_finding("travel_ratio", "stringing", sev, title,
                        f"Travel is {stats['travel_mm']:.1f} mm against {stats['extrude_mm']:.1f} mm of extrusion.",
                        travel_mm=stats["travel_mm"], extrude_mm=stats["extrude_mm"], ratio=ratio))
    return out


def analyze_file(path: str) -> dict:
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    return analyze_text(text, name=path)


def format_text(report: dict) -> str:
    s = report["stats"]
    lines = [
        f"G-code analysis: {report['file']}",
        "=" * 60,
        f"Layers:            {s['layers']}  (z = {', '.join(f'{z:g}' for z in s['layer_heights_mm'])} mm)",
        f"Travel distance:   {s['travel_mm']:.1f} mm  ({s['travel_moves']} moves)",
        f"Extrusion distance:{s['extrude_mm']:.1f} mm  ({s['extrude_moves']} moves)",
        f"Travel / extrude:  {s['travel_to_extrude_ratio']:.3f}",
        f"Retractions:       {s['retractions']}",
        f"Filament used:     {s['filament_mm'] / 1000:.3f} m  ({s['filament_cm3']:.2f} cm3, {s['filament_g']:.2f} g PLA)",
        f"Estimated time:    {s['print_time']}  (h:mm:ss, no acceleration model)",
        "",
        "Per layer:",
        "  layer  z(mm)  extrude(mm)  travel(mm)  time(s)  fan  footprint(mm)",
    ]
    for l in report["layers"]:
        fp = l["footprint"]
        lines.append(
            f"  {l['layer']:>5}  {l['z']:>5.2f}  {l['extrude_mm']:>11.1f}  {l['travel_mm']:>10.1f}  "
            f"{l['time_s']:>7.1f}  {l['fan']:>3}  {fp['width_mm']:.1f} x {fp['depth_mm']:.1f}"
        )
    lines += ["", f"Findings ({len(report['findings'])}):"]
    for f in report["findings"]:
        lines.append(f"  [{f['severity'].upper():<6}] {f['title']}  ({f['category']})")
        lines.append(f"           {f['detail']}")
        nums = ", ".join(f"{k}={v}" for k, v in f["numbers"].items())
        lines.append(f"           numbers: {nums}")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Analyse a G-code file for a PLA bookmark print.")
    parser.add_argument("gcode", help="path to a .gcode file")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    report = analyze_file(args.gcode)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        sys.stdout.write(format_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
