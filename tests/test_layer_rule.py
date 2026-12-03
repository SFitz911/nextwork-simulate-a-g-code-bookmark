"""The 4-layer rule: `python generate.py 4 out.gcode` adds a layer that raises only the centre motif."""
import math

import pytest

import analyze
import generate

LAYER4_Z = 0.8


def layer4_extrusions(text):
    segs = analyze.parse_gcode(text).segments
    return [s for s in segs if s.kind == "extrude" and round(s.z, 3) == LAYER4_Z]


def test_four_layer_file_has_a_fourth_layer_at_0_8_mm(tmp_path):
    out = tmp_path / "out.gcode"
    assert generate.main(["4", str(out)]) == 0
    assert layer4_extrusions(out.read_text())


def test_layer_four_raises_only_the_centre_motif():
    ext = layer4_extrusions(generate.build_gcode(4))
    cx, cy = generate.CENTRE_X, generate.CENTRE_Y
    # Every layer-4 extrusion point is within the centre star's radius.
    for s in ext:
        for x, y in ((s.x0, s.y0), (s.x1, s.y1)):
            assert math.hypot(x - cx, y - cy) <= generate.STAR_OUTER + 0.5
    # Nothing on layer 4 near the four other motifs.
    for mx, my in generate.motif_centres():
        if (mx, my) == (cx, cy):
            continue
        for s in ext:
            assert math.hypot(s.x0 - mx, s.y0 - my) > generate.STAR_OUTER + 0.5
            assert math.hypot(s.x1 - mx, s.y1 - my) > generate.STAR_OUTER + 0.5


def test_layer_four_is_one_motif_in_the_analysis():
    report = analyze.analyze_text(generate.build_gcode(4), "out.gcode")
    assert report["stats"]["layers"] == 4
    layer4 = report["layers"][3]
    assert layer4["layer"] == 4
    assert layer4["extrude_mm"] > 0
    fp = layer4["footprint"]
    assert fp["width_mm"] < 2 * generate.STAR_OUTER + 0.5
    assert fp["depth_mm"] < 2 * generate.STAR_OUTER + 0.5
    # The star is centred on CENTRE_X; its points reach about 7 mm up and 5.7 mm down.
    assert fp["x_min"] + fp["x_max"] == pytest.approx(2 * generate.CENTRE_X, abs=0.5)
    assert fp["y_min"] < generate.CENTRE_Y < fp["y_max"]


def test_layers_one_to_three_are_identical_with_or_without_layer_four():
    three = generate.build_gcode(3)
    four = generate.build_gcode(4)
    body3 = three.split("; ---- end of print ----")[0].splitlines()
    head4 = four.split("; ---- layer 4")[0].splitlines()
    # Line 2 names the layer count, so compare everything else.
    assert body3[:1] + body3[2:] == head4[:1] + head4[2:]


def test_layer_four_is_slowed_so_it_has_time_to_cool():
    report = analyze.analyze_text(generate.build_gcode(4), "out.gcode")
    layer4 = report["layers"][3]
    assert layer4["time_s"] >= generate.MIN_LAYER_TIME_S - 0.5


def test_five_layers_keep_only_the_centre_motif_above_layer_three():
    report = analyze.analyze_text(generate.build_gcode(5), "out.gcode")
    assert report["stats"]["layers"] == 5
    upper = [l for l in report["layers"] if l["layer"] >= 4]
    widths = [l["footprint"]["width_mm"] for l in upper]
    assert all(w < 2 * generate.STAR_OUTER + 0.5 for w in widths)
