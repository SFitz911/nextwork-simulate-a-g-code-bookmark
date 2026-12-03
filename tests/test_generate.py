"""Tests for generate.py: structure, travel/extrusion separation, geometry, fan, E."""
import math
import re

import pytest

import analyze
import generate


def lines_of(text):
    return text.splitlines()


def test_default_three_layers_at_0_2_mm_steps():
    text = generate.build_gcode(3).split("; ---- end of print ----")[0]  # footer lifts to Z10
    zs = sorted({float(m.group(1)) for m in re.finditer(r"^G0 Z([\d.]+)", text, re.M)})
    assert zs == pytest.approx([0.2, 0.4, 0.6])


def test_travel_moves_have_no_e_and_extrusion_moves_have_e():
    text = generate.build_gcode(3)
    for line in lines_of(text):
        code = line.split(";")[0].strip()
        if code.startswith("G0 ") and ("X" in code or "Y" in code):
            assert " E" not in f" {code} ", f"travel move carries E: {line}"
        if code.startswith("G1 ") and ("X" in code or "Y" in code):
            assert re.search(r"\sE-?[\d.]+", code), f"extrusion move without E: {line}"


def test_start_and_end_code_for_pla():
    text = generate.build_gcode(3)
    assert "M140 S60" in text and "M190 S60" in text  # PLA bed
    assert "M104 S210" in text and "M109 S210" in text  # PLA nozzle
    assert "M82" in text  # absolute extrusion
    assert "G28" in text  # homing
    assert lines_of(text)[-1].startswith("M84")
    assert "M104 S0" in text and "M140 S0" in text  # heaters off in the end code


def test_fan_is_off_on_layer_one_and_on_above():
    text = generate.build_gcode(3)
    segs = analyze.parse_gcode(text).segments
    layer1 = [s for s in segs if s.kind == "extrude" and round(s.z, 3) == 0.2]
    upper = [s for s in segs if s.kind == "extrude" and round(s.z, 3) > 0.2]
    assert layer1 and upper
    assert all(s.fan == 0 for s in layer1)
    assert all(s.fan == 255 for s in upper)


def test_extrusion_stays_inside_the_bookmark_outline():
    segs = analyze.parse_gcode(generate.build_gcode(4)).segments
    for s in segs:
        if s.kind != "extrude":
            continue
        for x, y in ((s.x0, s.y0), (s.x1, s.y1)):
            assert generate.ORIGIN_X - 1e-6 <= x <= generate.ORIGIN_X + generate.BOOKMARK_W + 1e-6
            assert generate.ORIGIN_Y - 1e-6 <= y <= generate.ORIGIN_Y + generate.BOOKMARK_L + 1e-6


def test_bookmark_base_is_40_by_120_mm():
    segs = analyze.parse_gcode(generate.build_gcode(3)).segments
    base = [s for s in segs if s.kind == "extrude" and round(s.z, 3) <= 0.4]
    xs = [v for s in base for v in (s.x0, s.x1)]
    ys = [v for s in base for v in (s.y0, s.y1)]
    assert max(xs) - min(xs) == pytest.approx(generate.BOOKMARK_W - 2 * generate.PERIM_INSET, abs=0.01)
    assert max(ys) - min(ys) == pytest.approx(generate.BOOKMARK_L - 2 * generate.PERIM_INSET, abs=0.01)


def test_five_motifs_lie_on_the_centre_line():
    centres = generate.motif_centres()
    assert len(centres) == 5
    assert all(cx == pytest.approx(generate.BOOKMARK_W / 2 + generate.ORIGIN_X) for cx, _ in centres)
    ys = [cy for _, cy in centres]
    assert ys == sorted(ys)
    assert generate.CENTRE_Y in ys  # the centre motif sits at the middle


def test_layer_three_prints_each_motif_and_nothing_else():
    segs = analyze.parse_gcode(generate.build_gcode(3)).segments
    top = [s for s in segs if s.kind == "extrude" and round(s.z, 3) == 0.6]
    assert top
    for s in top:
        near = [math.hypot(s.x0 - cx, s.y0 - cy) for cx, cy in generate.motif_centres()]
        assert min(near) <= generate.STAR_OUTER + 0.5
    for cx, cy in generate.motif_centres():
        hits = [s for s in top if math.hypot(s.x0 - cx, s.y0 - cy) <= generate.STAR_OUTER + 0.5]
        assert hits, f"no layer-3 extrusion around motif at y={cy}"


def test_star_outline_alternates_outer_and_inner_radius():
    pts = generate.star_outline(0.0, 0.0)
    assert len(pts) == 10
    radii = [math.hypot(x, y) for x, y in pts]
    for i, r in enumerate(radii):
        expected = generate.STAR_OUTER if i % 2 == 0 else generate.STAR_INNER
        assert r == pytest.approx(expected)


def test_extrusion_rate_matches_line_geometry():
    segs = analyze.parse_gcode(generate.build_gcode(3)).segments
    ext = [s for s in segs if s.kind == "extrude"]
    de = sum(s.de for s in ext)
    length = sum(s.length for s in ext)
    assert de / length == pytest.approx(generate.E_PER_MM, rel=0.005)


def test_main_writes_file_and_reports_layers(tmp_path, capsys):
    out = tmp_path / "bm.gcode"
    assert generate.main(["4", str(out)]) == 0
    assert out.read_text().count("; ---- layer 4") == 1
    assert "4 layers" in capsys.readouterr().out


@pytest.mark.parametrize("bad", [0, 2, 21])
def test_layer_count_out_of_range_is_rejected(bad):
    with pytest.raises(ValueError):
        generate.build_gcode(bad)
