"""JSON access to EGP libraries and the validated MiniCAD simulation model."""

import inspect
import json
import sqlite3
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from app import paths
from app.gcode.generators import PocketParameters, hole_circle, hole_grid, pocket_program
from app.gcode.kernel.milling import kinematics
from app.gcode.snippets.snippet_templates import TemplateContext, parameters, render
from app.gcode.snippets.snippets import SnippetLibrary
from app.integration.minicad_bundle import edit_bundle, read_bundle
from app.tools.validation import normalized_milling_tools, normalized_tools


def add_catalog(sub):
    cmd = sub.add_parser("catalog", help="Inspect, validate or edit EGP engineering data as JSON")
    cmd.add_argument(
        "--resource",
        required=True,
        choices=["templates", "milling", "turning", "kinematics", "simulation", "generators"],
    )
    cmd.add_argument(
        "--action", choices=["list", "get", "validate", "create", "update", "render", "pose"], default="list"
    )
    cmd.add_argument("--key", help="Template id, T number or profile id")
    cmd.add_argument("--controller", default="fanuc_mill", help="Template language id")
    cmd.add_argument("--data", help="JSON object with template body/name, render values, tool spec or profile")
    cmd.add_argument("--bundle", type=Path, help="MiniCAD manifest or directory for simulation list")


def _templates(args, data):
    with SnippetLibrary(str(Path(paths.config_dir()) / "snippets.db")) as db:
        db.ensure_defaults()
        if args.controller not in dict(db.list_languages()):
            raise ValueError("Unknown template controller")
        records = {str(r.id): r for r in db.list_snippets(args.controller)}
        if args.action == "list":
            return [{"id": r.id, "name": r.name} for r in records.values()]
        if args.action in ("create", "update", "validate"):
            body = data["body"]
            if not isinstance(body, str) or not body.strip():
                raise ValueError("Expected template body")
            fields = [asdict(p) for p in parameters(body)]
            if args.action == "validate":
                return fields
            if args.action == "create":
                return asdict(db.add(data["name"], body, args.controller))
            db.update_body(records[args.key].id, body)
            return {"id": args.key, "body": body}
        entry = records[args.key]
        fields = parameters(entry.body)
        if args.action == "get":
            return {**asdict(entry), "parameters": [asdict(p) for p in fields]}
        values = data.get("values", {})
        if not isinstance(values, dict) or set(values) - {p.name for p in fields}:
            raise ValueError("Unknown template parameters")
        context = TemplateContext(
            selection=data.get("selection", ""), instant=datetime.fromisoformat(data.get("instant", "2000-01-01"))
        )
        return asdict(render(entry.body, values, context))


def _generate(args, data):
    generators = {"pocket": PocketParameters, "hole_circle": hole_circle, "hole_grid": hole_grid}
    if args.action == "list":
        return list(generators)
    generator = generators[args.key]
    if args.action == "get":
        return {
            key: {
                "type": str(field.annotation),
                "required": field.default is inspect.Parameter.empty,
                "default": None if field.default is inspect.Parameter.empty else field.default,
            }
            for key, field in inspect.signature(generator).parameters.items()
            if key != "source_dialect"
        }
    if args.action not in ("validate", "render"):
        raise ValueError("Generator supports list, get, validate or render")
    dialect = {"fanuc_mill": "fanuc", "sinumerik_mill": "sinumerik", "heidenhain": "heidenhain"}[args.controller]
    for key, value in data.items():
        annotation = inspect.signature(generator).parameters[key].annotation
        types = {"float": (int, float), "int": (int,), "bool": (bool,)}
        if type(value) not in types.get(annotation, ()):
            raise ValueError(f"Invalid parameter: {key}")
    if generator is PocketParameters:
        text = pocket_program(PocketParameters(**data), source_dialect=dialect)
    else:
        text = generator(**data, source_dialect=dialect)
    return {"text": text} if args.action == "render" else {"valid": True}


def _pose(args, data):
    if args.resource != "kinematics":
        raise ValueError("Pose requires kinematics")
    machine = kinematics.load_catalog(ignore_user_errors=False)[args.key]
    axes = {j.address for j in machine.table_rotary_axes + machine.head_rotary_axes}
    if set(data) - axes or any(type(value) not in (int, float) for value in data.values()):
        raise ValueError("Expected numeric angles for the configured axes")
    return {
        "tool": kinematics.effective_orientation(machine, data),
        "table": kinematics.point_orientation(machine, data),
        "violations": kinematics.rotary_limit_violations(machine, data),
    }


def _simulation(args, data):
    if not args.bundle or args.action == "render":
        raise ValueError("Expected --bundle and a simulation action")
    if args.action == "list":
        if not args.bundle.is_dir():
            raise ValueError("Expected bundle directory")
        return sorted(str(p) for p in args.bundle.glob("**/simulation.json") if p.is_file())
    if args.action == "get" or (args.action == "validate" and not data):
        return asdict(read_bundle(args.bundle))
    return asdict(edit_bundle(args.bundle, data, args.action))


def _validate_entry_mutation(args, entries):
    if args.action == "create" and args.key in entries:
        raise ValueError("Key already exists")
    if args.action == "update" and args.key not in entries:
        raise ValueError("Unknown key")


def _save_profile_entry(args, data):
    if data.get("id") != args.key:
        raise ValueError("Expected matching profile id")
    kinematics.parse_catalog({"schema_version": 1, "profiles": [data]})
    if args.action != "validate":
        kinematics.save_profile_override(args.key, data)
    return data


def _save_tool_entry(args, data, database):
    normalize = normalized_milling_tools if args.resource == "milling" else normalized_tools
    normalized = normalize({args.key: data})
    if args.key not in normalized:
        raise ValueError("Invalid tool key or geometry")
    result = normalized[args.key]
    if args.action != "validate":
        database.save_tool(args.resource, args.key, result)
    return result


def _library_entry(args, data):
    profile = args.resource == "kinematics"
    database = None
    if profile:
        entries = kinematics.load_catalog(ignore_user_errors=False)
    else:
        from app.settings import get_tool_library  # pylint: disable=import-outside-toplevel

        database = get_tool_library()
        entries = database.tools_by_kind(args.resource)
    if args.action == "list":
        return sorted(entries)
    if not args.key:
        raise ValueError("Expected --key")
    if args.action == "get":
        return kinematics.profile_document(args.key) if profile else entries[args.key]
    _validate_entry_mutation(args, entries)
    if profile:
        return _save_profile_entry(args, data)
    return _save_tool_entry(args, data, database)


def _catalog(args, data):
    if args.resource == "generators":
        return _generate(args, data)
    if args.action == "pose":
        return _pose(args, data)
    if args.resource == "simulation":
        return _simulation(args, data)
    if args.resource == "templates":
        return _templates(args, data)
    if args.action == "render":
        raise ValueError("Only templates can be rendered")
    return _library_entry(args, data)


def run_catalog(args):
    try:
        data = json.loads(args.data if args.data is not None else "{}")
        if not isinstance(data, dict):
            raise ValueError("Expected an object")
        json.dumps(data, allow_nan=False)
        result = _catalog(args, data)
        print(json.dumps(result, default=str, allow_nan=False))
        return 0
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, OverflowError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
