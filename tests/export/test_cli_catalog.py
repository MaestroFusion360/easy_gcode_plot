import json

from app.cli import main
from app.tools.definitions import DEFAULT_MILLING_TOOL


def test_catalog_roundtrip(capsys):
    def call(resource, action, key="", **data):
        assert (
            main(["catalog", "--resource", resource, "--action", action, "--key", str(key), "--data", json.dumps(data)])
            == 0
        )
        return json.loads(capsys.readouterr().out)

    assert call("templates", "list")
    item = call("templates", "create", name="Test", body="G0 X1")
    call("templates", "update", item["id"], body="G0 X2")
    assert call("templates", "render", item["id"])["text"] == "G0 X2"
    assert call("templates", "get", item["id"])["body"] == "G0 X2"
    spec = call("milling", "create", "T12", **DEFAULT_MILLING_TOOL)
    assert call("milling", "get", "T12") == spec
    assert main(["catalog", "--resource", "milling", "--action", "create", "--key", "T12"]) == 2
    capsys.readouterr()
    profile = call("kinematics", "get", call("kinematics", "list")[0])
    profile["id"] = "test_machine"
    assert call("kinematics", "create", "test_machine", **profile) == profile
    assert call("kinematics", "get", "test_machine") == profile


def test_generator_and_pose(capsys):
    for name, options in [
        ("pocket", {"pocket_diameter": 30}),
        ("hole_circle", {"diameter": 30, "count": 4, "start_angle": 0, "center_x": 0, "center_y": 0}),
        ("hole_grid", {"start_x": 0, "start_y": 0, "count_x": 3, "count_y": 2, "step_x": 5, "step_y": 10}),
    ]:
        args = ["catalog", "--resource", "generators", "--action", "render", "--key", name]
        assert main([*args, "--data", json.dumps(options)]) == 0
        assert "X" in json.loads(capsys.readouterr().out)["text"]
    for key, angles in [("4ax_table_a", {"A": 30}), ("5ax_table_ac", {"A": 30, "C": 90})]:
        assert (
            main(
                ["catalog", "--resource", "kinematics", "--action", "pose", "--key", key, "--data", json.dumps(angles)]
            )
            == 0
        )
        pose = json.loads(capsys.readouterr().out)
        assert pose["tool"] == pose["table"]
        assert not pose["violations"]


def test_trace_and_analysis_review_share_line_numbers(tmp_path):
    source = tmp_path / "review.nc"
    source.write_text("G17 G90\n\nG0 X10\nG0 X0\nG1 Z-1 F100\nS1000 M3\nG1 Z-2\nM30\n")
    for command in ("trace", "analyze"):
        output = tmp_path / (command + ".json")
        assert main([command, str(source), "-o", str(output)]) == 0
        report = json.loads(output.read_text())
        assert [(d["code"], d["line"]) for d in report["review"]] == [("RAPID_RETURN", 4), ("CHECK_SPINDLE", 5)]
