"""Tests for analyze.py: parsing, distances, filament, time, findings and the CLI."""
import json
import re

import pytest

import analyze
import generate

HEADER = "M140 S60\nM104 S210\nM82\nG90\nG92 E0\nM107\n"


def findings_by_id(report):
    return {f["id"]: f for f in report["findings"]}


def test_distances_and_filament_on_a_known_program():
    text = (
        HEADER
        + "G0 Z0.2 F600\n"
        + "G0 X0 Y0 F9000\n"
        + "G1 X10 Y0 E1 F1200\n"   # extrude 10 mm
        + "G0 X10 Y20 F9000\n"     # travel 20 mm
        + "G1 X10 Y30 E2 F1200\n"  # extrude 10 mm
    )
    r = analyze.analyze_text(text)
    s = r["stats"]
    assert s["layers"] == 1
    assert s["extrude_mm"] == pytest.approx(20.0)
    assert s["travel_mm"] == pytest.approx(20.0)
    assert s["extrude_moves"] == 2
    assert s["travel_moves"] == 1
    assert s["filament_mm"] == pytest.approx(2.0)
    assert s["filament_cm3"] == pytest.approx(2.0 * 3.14159265 * 0.875 ** 2 / 1000, rel=1e-4)
    assert s["filament_g"] == pytest.approx(s["filament_cm3"] * 1.24)


def test_travel_is_not_counted_as_extrusion_and_vice_versa():
    text = HEADER + "G0 Z0.2\nG0 X0 Y0\nG0 X50 Y0\n"  # travels only, no E at all
    s = analyze.analyze_text(text)["stats"]
    assert s["extrude_mm"] == 0
    assert s["travel_mm"] == pytest.approx(50.0)
    assert s["filament_mm"] == 0


def test_relative_extrusion_mode_is_understood():
    text = (
        "M140 S60\nM104 S210\nM83\nG90\nG92 E0\nM107\n"
        "G0 Z0.2\nG1 X10 Y0 E1 F1200\nG1 X20 Y0 E1 F1200\n"
    )
    s = analyze.analyze_text(text)["stats"]
    assert s["filament_mm"] == pytest.approx(2.0)
    assert s["extrude_mm"] == pytest.approx(20.0)


def test_long_unretracted_travel_is_high_stringing_risk():
    text = HEADER + "G0 Z0.2\nG0 X0 Y0\nG1 X10 Y0 E1 F1200\nG0 X10 Y30 F9000\nG1 X20 Y30 E2 F1200\n"
    f = findings_by_id(analyze.analyze_text(text))["stringing_unretracted"]
    assert f["severity"] == "high"
    assert f["numbers"]["count"] == 1
    assert f["numbers"]["longest_mm"] == pytest.approx(30.0)  # (10,0) -> (10,30)


def test_retracted_travel_is_low_not_high():
    text = (
        HEADER + "G0 Z0.2\nG0 X0 Y0\nG1 X10 Y0 E1 F1200\n"
        "G1 E0.2 F2100\n"          # retract
        "G0 X10 Y30 F9000\n"
        "G1 E1.0 F2100\n"          # unretract
        "G1 X20 Y30 E2 F1200\n"
    )
    by = findings_by_id(analyze.analyze_text(text))
    assert "stringing_unretracted" not in by
    assert by["stringing_travel"]["severity"] == "low"
    assert by["stringing_travel"]["numbers"]["count"] == 1


def test_fan_on_layer_one_is_flagged_high():
    text = HEADER.replace("M107\n", "M106 S255\n") + "G0 Z0.2\nG0 X0 Y0\nG1 X10 Y0 E1 F1200\n"
    f = findings_by_id(analyze.analyze_text(text))["first_layer_fan"]
    assert f["severity"] == "high"
    assert f["numbers"]["fan_pwm"] == 255


def test_cold_bed_is_flagged():
    text = "M140 S40\nM104 S210\nG0 Z0.2\nG1 X10 Y0 E1 F1200\n"
    f = findings_by_id(analyze.analyze_text(text))["bed_temperature"]
    assert f["severity"] == "high"
    assert f["numbers"]["bed_c"] == 40


def test_weak_upper_layer_fan_is_flagged():
    text = (
        HEADER + "G0 Z0.2\nG1 X10 Y0 E1 F1200\n"
        "G0 Z0.4\nM106 S60\nG1 X20 Y0 E2 F1200\n"
    )
    f = findings_by_id(analyze.analyze_text(text))["cooling_fan"]
    assert f["severity"] == "high"
    assert f["numbers"]["fan_min_pwm"] == 60


def test_fast_layer_is_flagged_for_cooling():
    text = HEADER + "G0 Z0.2\nG1 X10 Y0 E1 F1200\nG0 Z0.4\nG1 X15 Y0 E1.5 F2400\n"
    f = findings_by_id(analyze.analyze_text(text))["layer_time"]
    assert f["severity"] == "high"
    assert f["numbers"]["layer"] == 2


def test_generated_bookmark_findings_have_numbers_and_severity():
    report = analyze.analyze_text(generate.build_gcode(3), "bookmark.gcode")
    valid = {"high", "medium", "low", "info"}
    assert report["findings"]
    for f in report["findings"]:
        assert f["severity"] in valid
        assert f["numbers"], f"finding without numbers: {f['id']}"
        assert f["title"] and f["detail"]
    ids = findings_by_id(report)
    assert ids["warping_footprint"]["severity"] == "high"
    assert ids["warping_footprint"]["numbers"]["area_mm2"] > 4000
    assert ids["first_layer_fan"]["severity"] == "info"
    assert ids["cooling_fan"]["severity"] == "info"


def test_findings_sorted_by_severity():
    report = analyze.analyze_text(generate.build_gcode(3))
    order = [analyze.SEVERITY_ORDER[f["severity"]] for f in report["findings"]]
    assert order == sorted(order)


def test_generated_bookmark_summary_numbers_are_sane():
    s = analyze.analyze_text(generate.build_gcode(3))["stats"]
    assert s["layers"] == 3
    assert s["extrude_mm"] > s["travel_mm"] > 0
    assert s["filament_mm"] > 0
    assert re.fullmatch(r"\d+:\d{2}:\d{2}", s["print_time"])
    assert s["print_time_s"] > 0


def test_report_is_json_serialisable():
    report = analyze.analyze_text(generate.build_gcode(4))
    json.dumps(report)


def test_cli_text_and_json(tmp_path, capsys):
    path = tmp_path / "bm.gcode"
    path.write_text(generate.build_gcode(4), encoding="utf-8")
    assert analyze.main([str(path)]) == 0
    text_out = capsys.readouterr().out
    assert "Layers:" in text_out and "Findings" in text_out
    assert analyze.main([str(path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["stats"]["layers"] == 4
    assert isinstance(data["findings"], list)
