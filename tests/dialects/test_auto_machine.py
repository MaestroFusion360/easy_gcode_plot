from pathlib import Path

import pytest

from app.gcode.execution.source import language_for_path


@pytest.mark.parametrize(
    "source,turning",
    [
        ("G1 X1 Z2", False),
        ("(G96 G18) X1 Z2 ; T0101 G71", False),
        ("T0101 M06\nG1 X1 Z2", False),
        ("T0101\nG0X30Z2", True),
        ("N10G96S200M3", True),
        ("G76P020060", True),
        ("G18 G0 X10 Z2", True),
        ("G18 G0 X10 Z2\nG1 Y1", False),
    ],
)
def test_auto_machine(tmp_path, source, turning):
    path = tmp_path / "part.nc"
    path.write_text(source)
    assert language_for_path(path) == ("fanuc_turn" if turning else "fanuc_mill")
    for mode in ("fanuc_mill", "fanuc_turn"):
        assert language_for_path(path, mode) == mode


@pytest.mark.parametrize("folder,language", [("turning", "fanuc_turn"), ("milling", "fanuc_mill")])
def test_nc_fixture_auto_modes(folder, language):
    root = Path(__file__).resolve().parents[1] / "fixtures" / folder
    programs = [p for p in root.rglob("*") if p.suffix.lower() in {".nc", ".mpf", ".h", ".spf"}]
    assert programs
    assert [p for p in programs if language_for_path(p) != language] == []
