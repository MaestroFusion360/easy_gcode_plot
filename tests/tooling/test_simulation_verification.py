"""CLI verification returns completed model results rather than GUI acknowledgements."""

import hashlib
import json

import pytest

from app.cli import main


def _turning_bundle(directory, source):
    program = directory / "program.nc"
    program.write_text(source, encoding="ascii")
    manifest = directory / "simulation.json"
    manifest.write_text(
        json.dumps(
            {
                "version": 2,
                "units": "mm",
                "dialect": "fanuc_turn",
                "nc": program.name,
                "stock": {"xmin": -10, "xmax": 10, "ymin": -10, "ymax": 10, "zmin": -20, "zmax": -10},
                "turningStock": {"outerDiameter": 20, "innerDiameter": 0, "length": 10, "frontZ": -10},
                "coordinates": {"wcs": "G54", "x": 0, "y": 0, "z": 0},
                "tools": [
                    {
                        "number": 101,
                        "name": "Groove",
                        "h": 0,
                        "d": 0,
                        "type": "groove",
                        "applications": ["od"],
                        "tipOrientation": 3,
                        "width": 1,
                        "noseRadius": 0,
                    }
                ],
                "sha256": {program.name: hashlib.sha256(program.read_bytes()).hexdigest()},
            }
        ),
        encoding="utf-8",
    )
    return program, manifest


@pytest.mark.parametrize("rapid", [False, True])
def test_turning_verification_replays_material_and_reports_rapid_contacts(tmp_path, capsys, rapid):
    code = "G0" if rapid else "G1"
    program, manifest = _turning_bundle(
        tmp_path,
        "G21 G18 G99 G54\n"
        "T0101\n"
        "G97 S800 M3\n"
        "G0 X30 Z2\n"
        "G0 X30 Z-9\n"
        "G1 X18 Z-9 F0.2\n"
        f"{code} Z-16\n"
        "G1 X30\n"
        "G0 Z2\n"
        "M30\n",
    )
    output = tmp_path / "report.json"
    status = main(["simulate", str(program), "--bundle", str(manifest), "--verify", "-o", str(output)])
    report = json.loads(output.read_text(encoding="utf-8"))
    assert json.loads(capsys.readouterr().out) == report
    assert report["completion"] == "complete"
    assert report["analysis"]["ok"] and report["analysis"]["complete"]
    assert report["analysis"]["programEnd"] == "M30"
    assert report["stock"]["model"] == "axisymmetric_turning"
    assert report["stock"]["motionsProcessed"] == report["analysis"]["motionCount"]
    assert 0 < report["stock"]["remainingVolumeMm3"] <= report["stock"]["initialVolumeMm3"]
    if rapid:
        assert status == 2 and report["verdict"] == "failed"
        assert report["collisions"]["status"] == "detected"
        assert any(event["line"] == 7 for event in report["collisions"]["events"])
    else:
        assert status == 0 and report["verdict"] == "passed"
        assert report["collisions"]["status"] == "clear"
        assert report["stock"]["remainingVolumeMm3"] < report["stock"]["initialVolumeMm3"]


def test_verification_without_stock_does_not_claim_success(tmp_path, capsys):
    file = tmp_path / "program.nc"
    file.write_text("G21 G17 G90 G54\nT1 M6\nS1000 M3\nG0 X1 Y2 Z3\nG1 Z0 F100\nM30\n", encoding="ascii")
    assert main(["simulate", str(file), "--verify", "--lang", "fanuc_mill"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["analysis"]["complete"]
    assert report["completion"] == "incomplete" and report["verdict"] == "inconclusive"
    assert report["stock"]["status"] == "not_checked"
    assert report["collisions"]["status"] == "not_checked"
