"""Source-container detection and lightweight SINUMERIK mode inspection."""

from __future__ import annotations

import re
from pathlib import Path

from app.gcode.comments import strip_comments

SOURCE_DIALECT_FANUC = "fanuc"
SOURCE_DIALECT_SINUMERIK = "sinumerik"
SOURCE_DIALECT_HEIDENHAIN = "heidenhain"
SINUMERIK_MODE_SIEMENS = "siemens"
SINUMERIK_MODE_ISO = "iso"

_SINUMERIK_SUFFIXES = frozenset({".mpf", ".spf"})
_MODE_RE = re.compile(r"(?<![A-Z_])G\s*(290|291)(?![0-9.])", re.IGNORECASE)
_NATIVE_RE = re.compile(
    r"(?<![A-Z_])(?:SUPA|CIP|TRANS|ATRANS|ROT|AROT|RPL|SCALE|ASCALE|MIRROR|AMIRROR|MCALL|"
    r"TRAORI|TRAFOOF|WORKPIECE|DIAMON|DIAMOF|DIAM90|CYCLE\d+|POCKET[1-4]|HOLES[12]|LONGHOLE|SLOT[12])\b",
    re.I,
)


def source_dialect_for_path(path: str | Path | None, source: str | None = None) -> str:
    """Select the source container; MPF/SPF always starts in native mode.

    Named files retain their container contract. Unnamed text uses native signatures.
    """
    if path and Path(str(path)).suffix.lower() in _SINUMERIK_SUFFIXES:
        return SOURCE_DIALECT_SINUMERIK
    if path and Path(str(path)).suffix.lower() == ".h":
        return SOURCE_DIALECT_HEIDENHAIN
    if (
        not path
        and source
        and re.search(r"^\s*(?:\d+\s+)?BEGIN\s+PGM\s+.+\s+(?:MM|INCH)\s*(?:;.*)?$", source, re.I | re.M)
    ):
        return SOURCE_DIALECT_HEIDENHAIN
    if not path and source and has_sinumerik_signature(source):
        return SOURCE_DIALECT_SINUMERIK
    return SOURCE_DIALECT_FANUC


def has_sinumerik_signature(source: str) -> bool:
    """Recognize executable native keywords, excluding strings and comments."""
    for raw in str(source).splitlines():
        code = strip_comments(re.sub(r'"(?:[^"\n]|"")*"', "", raw))
        if _NATIVE_RE.search(code) or _MODE_RE.search(code):
            return True
    return False


def has_sinumerik_turning_signature(source: str) -> bool:
    """Recognize unambiguous turning constructs, excluding comments and strings."""
    for raw in str(source).splitlines():
        code = strip_comments(re.sub(r'"(?:[^"\n]|"")*"', "", raw))
        if re.search(r"\b(?:DIAMON|DIAMOF|DIAM90|CYCLE(?:93|95|97))\b", code, re.I):
            return True
    return False


def _is_fanuc_turning(cycle: bool, tool_pair: bool, xz_plane: bool, x: bool, z: bool) -> bool:
    if cycle or (xz_plane and tool_pair):
        return True
    return bool((tool_pair or xz_plane) and x and z)


def _fanuc_language(stream) -> str:
    tool_pair = xz_plane = x = z = cycle = False
    for line in stream:
        code = strip_comments(re.sub(r'"[^"]*"', "", line)).upper()
        if re.search(r"G0*96(?![\d.])", code):
            return "fanuc_turn"
        if re.search(r"(?:Y[+-]?\d|G0*(?:17|43)(?![\d.])|M0*6(?!\d))", code):
            return "fanuc_mill"
        cycle |= bool(re.search(r"G0*(?:71|72|76)(?![\d.])", code))
        tool_pair |= bool(re.search(r"T\d{4}(?!\d)", code))
        xz_plane |= bool(re.search(r"G0*18(?![\d.])", code))
        x |= "X" in code
        z |= "Z" in code
    return "fanuc_turn" if _is_fanuc_turning(cycle, tool_pair, xz_plane, x, z) else "fanuc_mill"


def language_for_path(path: str | Path, language: str | None = None) -> str:
    """Respect an explicit machine type, otherwise use the source container."""
    if language is not None:
        return language
    dialect = source_dialect_for_path(path)
    if dialect == SOURCE_DIALECT_HEIDENHAIN or not Path(path).is_file():
        return "fanuc_mill"
    with Path(path).open(encoding="utf-8", errors="replace") as stream:
        if dialect == SOURCE_DIALECT_SINUMERIK:
            return "fanuc_turn" if has_sinumerik_turning_signature(stream.read()) else "fanuc_mill"
        return _fanuc_language(stream)


def sinumerik_initial_mode(source: str) -> str:
    """Return the first explicit SINUMERIK language mode, defaulting to G290.

    MPF/SPF files are native SINUMERIK containers.  If the first explicit
    language switch is G291, the document starts its executable section in ISO
    dialect; otherwise native Siemens syntax remains the document default.
    """
    for raw in str(source).splitlines():
        code = strip_comments(re.sub(r'"(?:[^"\n]|"")*"', "", raw))
        match = _MODE_RE.search(code)
        if match is None:
            continue
        return SINUMERIK_MODE_ISO if int(match.group(1)) == 291 else SINUMERIK_MODE_SIEMENS
    return SINUMERIK_MODE_SIEMENS
