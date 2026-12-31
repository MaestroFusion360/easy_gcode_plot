"""Qt-free 2D X/Z silhouettes for turning tools."""

from __future__ import annotations

import math

from app.gcode.kernel.geometry.tool_orientation import TIP_DIRECTIONS as _TIP_DIRECTIONS
from app.tools.definitions import applications_for_orientation, tool_application

EPS = 1e-9

INSERT_GEOMETRY = {
    "diamond_80": (80.0, 5.0),
    "diamond_35": (35.0, 3.0),
    "square": (90.0, 0.0),
    "triangle": (60.0, 0.0),
}

TIP_DIRECTIONS = {key: tuple(float(value) for value in vector) for key, vector in _TIP_DIRECTIONS.items()}

ORIENTATION_SCREEN_ANGLES = {
    1: -45.0,
    2: -135.0,
    3: 135.0,
    4: 45.0,
    5: 0.0,
    6: -90.0,
    7: 180.0,
    8: 90.0,
}


def lathe_view_point(x_value: float, z_value: float) -> tuple[float, float]:
    """Project an X/Z tool point like the fixed Stock Removal lathe camera."""
    return z_value, -x_value


def canonical_turning_tool_type(value: object) -> str:
    """Return a normalized canonical type key for runtime dispatch."""
    return str(value or "").strip().lower()


def positive_float(spec: dict[str, object], key: str, default: float = 0.0) -> float:
    try:
        value = float(spec.get(key, default))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0.0 else default


def nonnegative_float(spec: dict[str, object], key: str, default: float = 0.0) -> float:
    try:
        value = float(spec.get(key, default))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value >= 0.0 else default


def tip_orientation(spec: dict[str, object], default: int) -> int:
    try:
        orientation = int(spec.get("tipOrientation", default))
    except (TypeError, ValueError):
        return default
    return orientation if orientation in range(1, 10) else default


def default_groove_orientation(application: str) -> int:
    return 2 if application == "id" else 3


def allowed_groove_orientations(application: str) -> tuple[int, ...]:
    if application == "od":
        return (3, 4)
    if application == "id":
        return (1, 2)
    if application == "face":
        return (2, 3)
    return ()


def normalize_groove_orientation(spec: dict[str, object], application: str | None = None) -> int:
    application = tool_application(spec, application)
    allowed = allowed_groove_orientations(application)
    default = default_groove_orientation(application)
    orientation = tip_orientation(spec, default)
    return orientation if orientation in allowed else default


def cutting_insert_points(
    length: float,
    insert_angle: float,
    edge_angle: float,
    orientation: int,
    *,
    internal: bool,
) -> tuple[tuple[float, float], ...]:
    """Build a display insert polygon whose main edge starts at the programmed tip."""
    points = stock_insert_points(length, insert_angle, edge_angle, internal=internal)
    if orientation == 9:
        center_x = (min(x for x, _z in points) + max(x for x, _z in points)) * 0.5
        center_z = (min(z for _x, z in points) + max(z for _x, z in points)) * 0.5
        return tuple((x - center_x, z - center_z) for x, z in points)
    expected = 2 if internal else 3
    angle = ORIENTATION_SCREEN_ANGLES.get(orientation, ORIENTATION_SCREEN_ANGLES[expected])
    base_angle = ORIENTATION_SCREEN_ANGLES[expected]
    return _rotate_polygon(points, angle - base_angle)


def _rotate_polygon(
    points: tuple[tuple[float, float], ...],
    angle_degrees: float,
) -> tuple[tuple[float, float], ...]:
    angle = math.radians(angle_degrees)
    cosine = math.cos(angle)
    sine = math.sin(angle)
    return tuple((x_value * cosine - z_value * sine, x_value * sine + z_value * cosine) for x_value, z_value in points)


def _align_trace_direction(
    points: tuple[tuple[float, float], ...],
    screen_angle_degrees: float,
) -> tuple[tuple[float, float], ...]:
    """Rotate a symmetric insert so its programmed point faces an exact screen direction."""
    center_x = (min(x for x, _z in points) + max(x for x, _z in points)) * 0.5
    center_z = (min(z for _x, z in points) + max(z for _x, z in points)) * 0.5
    if math.hypot(center_x, center_z) <= EPS:
        return points

    trace_angle = math.radians(screen_angle_degrees)
    target_center_x = -math.sin(trace_angle)
    target_center_z = -math.cos(trace_angle)
    current_angle = math.atan2(center_z, center_x)
    target_angle = math.atan2(target_center_z, target_center_x)
    return _rotate_polygon(points, math.degrees(target_angle - current_angle))


def stock_insert_points(
    length: float,
    insert_angle: float,
    edge_angle: float,
    *,
    internal: bool,
) -> tuple[tuple[float, float], ...]:
    """Return the sharp P3-OD/P2-ID rhombus used for stock removal."""
    radial_sign = -1.0 if internal else 1.0
    main_angle = math.radians(edge_angle)
    other_angle = math.radians(edge_angle + insert_angle)
    main = (
        radial_sign * length * math.cos(main_angle),
        length * math.sin(main_angle),
    )
    other = (
        radial_sign * length * math.cos(other_angle),
        length * math.sin(other_angle),
    )
    return ((0.0, 0.0), main, (main[0] + other[0], main[1] + other[1]), other)


def stock_triangle_points(
    length: float,
    edge_angle: float,
    *,
    internal: bool,
) -> tuple[tuple[float, float], ...]:
    """Return an equilateral triangular insert with its programmed tip at the origin."""
    radial_sign = -1.0 if internal else 1.0
    main_angle = math.radians(edge_angle)
    other_angle = math.radians(edge_angle + 60.0)
    main = (
        radial_sign * length * math.cos(main_angle),
        length * math.sin(main_angle),
    )
    other = (
        radial_sign * length * math.cos(other_angle),
        length * math.sin(other_angle),
    )
    return ((0.0, 0.0), main, other)


def _fillet_parameters(before_unit, after_unit, before_length, after_length, radius):
    corner_angle = math.acos(max(-1.0, min(1.0, before_unit[0] * after_unit[0] + before_unit[1] * after_unit[1])))
    tangent = radius / max(math.tan(corner_angle * 0.5), EPS)
    tangent = min(tangent, before_length * 0.45, after_length * 0.45)
    effective_radius = tangent * math.tan(corner_angle * 0.5)
    bisector = (before_unit[0] + after_unit[0], before_unit[1] + after_unit[1])
    bisector_length = math.hypot(*bisector)
    return corner_angle, effective_radius, bisector, bisector_length, tangent


def rounded_polygon(
    points: tuple[tuple[float, float], ...],
    radius: float,
    *,
    segments: int = 8,
) -> tuple[tuple[float, float], ...]:
    """Replace convex polygon corners with tangent circular arcs."""
    if radius <= EPS or len(points) < 3:
        return points
    area = sum(
        points[index][0] * points[(index + 1) % len(points)][1]
        - points[(index + 1) % len(points)][0] * points[index][1]
        for index in range(len(points))
    )
    direction = 1.0 if area > 0.0 else -1.0
    rounded: list[tuple[float, float]] = []
    for index, point in enumerate(points):
        previous = points[index - 1]
        following = points[(index + 1) % len(points)]
        before = (previous[0] - point[0], previous[1] - point[1])
        after = (following[0] - point[0], following[1] - point[1])
        # Reentrant shoulder corners are retained; only convex corners get
        # a fillet. Treating a shoulder as convex creates a nearly full circle.
        cross = before[0] * after[1] - before[1] * after[0]
        before_length = math.hypot(*before)
        after_length = math.hypot(*after)
        if cross * direction >= -EPS or before_length <= EPS or after_length <= EPS:
            rounded.append(point)
            continue
        before_unit = (before[0] / before_length, before[1] / before_length)
        after_unit = (after[0] / after_length, after[1] / after_length)
        corner_angle, effective_radius, bisector, bisector_length, tangent = _fillet_parameters(
            before_unit, after_unit, before_length, after_length, radius
        )
        if bisector_length <= EPS:
            rounded.append(point)
            continue
        center_distance = effective_radius / max(math.sin(corner_angle * 0.5), EPS)
        center = (
            point[0] + bisector[0] / bisector_length * center_distance,
            point[1] + bisector[1] / bisector_length * center_distance,
        )
        tangent_before = (
            point[0] + before_unit[0] * tangent,
            point[1] + before_unit[1] * tangent,
        )
        tangent_after = (
            point[0] + after_unit[0] * tangent,
            point[1] + after_unit[1] * tangent,
        )
        start = math.atan2(tangent_before[1] - center[1], tangent_before[0] - center[0])
        end = math.atan2(tangent_after[1] - center[1], tangent_after[0] - center[0])
        if direction > 0.0:
            while end <= start:
                end += 2.0 * math.pi
        else:
            while end >= start:
                end -= 2.0 * math.pi
        angles = [start + (end - start) * step / segments for step in range(segments + 1)]
        low = min(start, end)
        high = max(start, end)
        for quarter_turn in range(-8, 9):
            angle = quarter_turn * math.pi * 0.5
            if low + EPS < angle < high - EPS and all(abs(angle - a) > EPS for a in angles):
                angles.append(angle)
        angles = sorted(set(angles), reverse=end < start)
        rounded.extend(
            (
                center[0] + effective_radius * math.cos(angle),
                center[1] + effective_radius * math.sin(angle),
            )
            for angle in angles
        )
    return tuple(rounded)


def tip_fillet_center(
    points: tuple[tuple[float, float], ...],
    radius: float,
) -> tuple[float, float]:
    """Return the rounded physical nose center for the sharp corner at index 0."""
    point = points[0]
    previous = points[-1]
    following = points[1]
    before = (previous[0] - point[0], previous[1] - point[1])
    after = (following[0] - point[0], following[1] - point[1])
    before_length = math.hypot(*before)
    after_length = math.hypot(*after)
    before_unit = (before[0] / before_length, before[1] / before_length)
    after_unit = (after[0] / after_length, after[1] / after_length)
    corner_angle, effective_radius, bisector, bisector_length, _tangent = _fillet_parameters(
        before_unit, after_unit, before_length, after_length, radius
    )
    center_distance = effective_radius / max(math.sin(corner_angle * 0.5), EPS)
    return (
        point[0] + bisector[0] / bisector_length * center_distance,
        point[1] + bisector[1] / bisector_length * center_distance,
    )


def physical_tool_application(spec: dict[str, object], application: str | None = None) -> str:
    """Resolve a physical geometry variant without consulting UI filters."""
    if application is not None:
        return application
    tool_type = canonical_turning_tool_type(spec.get("type"))
    orientation = tip_orientation(spec, 3)
    if tool_type == "groove":
        if spec.get("grooveCuttingPlane") == "face":
            return "face"
        return "id" if orientation in (1, 2) else "od"
    if tool_type == "diamond_35" and orientation in (6, 8):
        return "id"
    return (applications_for_orientation(tool_type, orientation) or ("od",))[0]


def _physical_geometry_spec(spec, application):
    application = physical_tool_application(spec, application)
    return {**spec, "applications": [application]}, application


# Outline from the reference thread-insert drawing, centred on its D=12
# inscribed circle. Each tooth has its own 60-degree profile; the body edges
# and recessed shoulders are independent of that profile.
THREAD_INSERT_OUTLINE = (
    (-5.988444250162592, 7.782667345353854),
    (-5.383444250162592, 7.782667345353854),
    (-4.475944250162592, 9.354503453222609),
    (-3.568444250162592, 7.782667345353854),
    (-1.514954479321786, 7.782667345353854),
    (9.852640406802130, 1.236832699836573),
    (9.470428539098464, 0.767856060560720),
    (10.377928539098460, -0.803980047308037),
    (8.562928539098461, -0.803980047308037),
    (7.805734941718353, -2.402771400863096),
    (-3.575322347252479, -8.973627890312962),
    (-3.905706518019108, -8.501790395373456),
    (-5.974691030248929, -8.501790395373456),
    (-5.039681468907276, -6.882306329567029),
    (-5.988444250162592, -5.527332654646147),
)


def thread_tool_polygon(spec: dict[str, object]) -> tuple[tuple[float, float], ...]:
    """Scale the fixed D=12 drawing solely by the insert diameter.

    The tooth profile parameters belong to stock removal, not this silhouette.
    P8 has its active vertex down; P6 mirrors it upward in the lathe view.
    """
    scale = positive_float(spec, "insertLength", 12.0) / 12.0
    trace_x, trace_y = THREAD_INSERT_OUTLINE[2]
    local = tuple(((trace_y - y) * scale, (x - trace_x) * scale) for x, y in THREAD_INSERT_OUTLINE)
    orientation = tip_orientation(spec, 8)
    if orientation == 6:
        return tuple((-x, z) for x, z in local)
    if orientation == 9:
        return tuple((-y * scale, x * scale) for x, y in THREAD_INSERT_OUTLINE)
    if orientation == 8:
        return local
    return _rotate_polygon(local, ORIENTATION_SCREEN_ANGLES[orientation] - ORIENTATION_SCREEN_ANGLES[8])


def _orient_thread_polygon(points, spec):
    orientation = tip_orientation(spec, 8)
    if orientation == 9:
        center_x = (min(x for x, _z in points) + max(x for x, _z in points)) * 0.5
        return tuple((x - center_x, z) for x, z in points)
    tip_x, tip_z = TIP_DIRECTIONS[orientation]
    direction_length = math.hypot(tip_x, tip_z)
    body_x, body_z = -tip_x / direction_length, -tip_z / direction_length
    return tuple((x * body_x - z * body_z, x * body_z + z * body_x) for x, z in points)


def thread_cutting_profile(spec: dict[str, object]) -> tuple[tuple[float, float], ...]:
    """Keep the radial removal envelope independent of the schematic body."""
    length = positive_float(spec, "insertLength", 12.0)
    tip_width = min(positive_float(spec, "threadTipWidth", 0.8), length * 0.8)
    angle = min(179.0, max(1.0, positive_float(spec, "threadAngle", 60.0)))
    depth = length * 0.75
    half_width = min(length * 0.5, tip_width * 0.5 + depth * math.tan(math.radians(angle * 0.5)))
    points = rounded_polygon(
        ((0.0, -tip_width * 0.5), (depth, -half_width), (depth, half_width), (0.0, tip_width * 0.5)),
        nonnegative_float(spec, "threadCornerRadius", 0.1),
    )
    return _orient_thread_polygon(points, spec)


_MIRRORED_DIAMOND_35_ORIENTATIONS = {("id", 1), ("od", 4)}
_DIAMOND_35_CARDINAL_ANGLES = {6: 90.0, 7: 180.0, 8: 270.0}


def _round_insert_polygon(spec: dict[str, object]) -> tuple[tuple[float, float], ...]:
    radius = positive_float(spec, "insertLength", 12.0) * 0.5
    direction_x, direction_z = TIP_DIRECTIONS[tip_orientation(spec, 3)]
    direction_length = math.hypot(direction_x, direction_z)
    if direction_length > EPS:
        center_x = -direction_x / direction_length * radius
        center_z = -direction_z / direction_length * radius
    else:
        center_x = 0.0
        center_z = 0.0
    return tuple(
        (
            center_x + radius * math.cos(2.0 * math.pi * step / 32),
            center_z + radius * math.sin(2.0 * math.pi * step / 32),
        )
        for step in range(32)
    )


def _canonical_insert_polygon(
    spec: dict[str, object], tool_type: str, internal: bool
) -> tuple[tuple[float, float], ...]:
    """Build the insert in P2/P3 or directly in its axial orientation."""
    insert_angle, edge_angle = INSERT_GEOMETRY[tool_type]
    nose = positive_float(spec, "noseRadius")
    default_length = 16.0 if tool_type == "diamond_35" else 12.0
    length = positive_float(spec, "insertLength", default_length)
    if nose > EPS:
        minimum_length = nose / max(math.tan(math.radians(insert_angle * 0.5)), EPS) / 0.45
        length = max(length, minimum_length)
    if tool_type == "triangle":
        sharp = stock_triangle_points(length, edge_angle, internal=internal)
    else:
        sharp = stock_insert_points(length, insert_angle, edge_angle, internal=internal)
    orientation = tip_orientation(spec, 2 if internal else 3)
    target_center = (-nose if internal else nose, nose)
    if tool_type == "diamond_35" and orientation in _DIAMOND_35_CARDINAL_ANGLES:
        # Align the sharp diagonal before rounding. The diagonal trace offset
        # of P2/P3 would otherwise skew the axis of the rounded insert.
        sharp = _align_trace_direction(sharp, 180.0)
        target_center = (0.0, nose)
    if nose <= EPS:
        return sharp
    rounded = rounded_polygon(sharp, nose)
    nose_center = tip_fillet_center(sharp, nose)
    shift_x = target_center[0] - nose_center[0]
    shift_z = target_center[1] - nose_center[1]
    return tuple((x_value + shift_x, z_value + shift_z) for x_value, z_value in rounded)


def _orient_insert_polygon(
    canonical: tuple[tuple[float, float], ...],
    tool_type: str,
    application: str,
    orientation: int,
    expected_orientation: int,
) -> tuple[tuple[float, float], ...]:
    """Move a canonical insert outline to the requested tip orientation."""
    if orientation == expected_orientation:
        return canonical
    if orientation == 9:
        center_x = (min(x for x, _z in canonical) + max(x for x, _z in canonical)) * 0.5
        center_z = (min(z for _x, z in canonical) + max(z for _x, z in canonical)) * 0.5
        return tuple((x - center_x, z - center_z) for x, z in canonical)
    if tool_type == "diamond_35":
        if (application, orientation) in _MIRRORED_DIAMOND_35_ORIENTATIONS:
            # P1/P4 are the screen-horizontal mirrors of the accepted P2/P3 geometry.
            return tuple((x, -z) for x, z in reversed(canonical))
        if orientation in _DIAMOND_35_CARDINAL_ANGLES:
            return _rotate_polygon(canonical, 180.0 - _DIAMOND_35_CARDINAL_ANGLES[orientation])
    rotation = ORIENTATION_SCREEN_ANGLES[orientation] - ORIENTATION_SCREEN_ANGLES[expected_orientation]
    return _rotate_polygon(canonical, rotation)


def _insert_polygon(spec: dict[str, object], tool_type: str, application: str) -> tuple[tuple[float, float], ...]:
    internal = application == "id"
    expected_orientation = 2 if internal else 3
    orientation = tip_orientation(spec, expected_orientation)
    canonical = _canonical_insert_polygon(spec, tool_type, internal)
    return _orient_insert_polygon(canonical, tool_type, application, orientation, expected_orientation)


def _groove_side_polygon(spec: dict[str, object], application: str, scale: float):
    """Radial (OD/ID) groove silhouette, or ``None`` when no width is defined."""
    width = positive_float(spec, "width")
    if width <= EPS:
        return None
    length = positive_float(spec, "insertLength", max(scale, width * 2.0))
    direction = -1.0 if application == "id" else 1.0
    orientation = normalize_groove_orientation(spec, application)
    z0, z1 = (0.0, width) if orientation in (2, 3) else (-width, 0.0)
    sharp = (
        (0.0, z0),
        (direction * length, z0),
        (direction * length, z1),
        (0.0, z1),
    )
    return rounded_polygon(sharp, positive_float(spec, "noseRadius"))


def _groove_face_polygon(spec: dict[str, object], stock_diameter: float, scale: float):
    width = positive_float(spec, "width", max(1.0, stock_diameter * 0.03))
    length = max(scale * 1.5, width * 2.0)
    orientation = normalize_groove_orientation(spec, "face")
    x0, x1 = (0.0, width) if orientation == 2 else (-width, 0.0)
    sharp = (
        (x0, 0.0),
        (x1, 0.0),
        (x1, length),
        (x0, length),
    )
    return rounded_polygon(sharp, positive_float(spec, "noseRadius"))


def turning_tool_polygon(
    spec: dict[str, object],
    stock_diameter: float,
    *,
    stock_scope: bool = False,
    application: str | None = None,
) -> tuple[tuple[float, float], ...] | None:
    """Return a cutting footprint or the tool silhouette relative to its trace point.

    Thread previews use the reference insert schematic; stock
    removal uses the radial cutting profile. Other tools share both outlines.
    """
    tool_type = canonical_turning_tool_type(spec.get("type"))
    spec, application = _physical_geometry_spec(spec, application)
    scale = max(3.0, min(12.0, stock_diameter * 0.08))
    if tool_type == "thread":
        return thread_cutting_profile(spec) if stock_scope else thread_tool_polygon(spec)
    if tool_type == "round":
        return _round_insert_polygon(spec)
    if tool_type in INSERT_GEOMETRY:
        return _insert_polygon(spec, tool_type, application)
    if tool_type == "groove" and application in {"od", "id"}:
        return _groove_side_polygon(spec, application, scale)
    if tool_type == "groove" and application == "face":
        return _groove_face_polygon(spec, stock_diameter, scale)
    return None


def display_tool_geometry(spec: dict[str, object], stock_diameter: float, application: str | None = None):
    """Return ``(polygon, preview_depth, cache_key)`` for the OpenGL tool preview."""
    tool_type = canonical_turning_tool_type(spec.get("type"))
    application = physical_tool_application(spec, application)
    scale = max(3.0, min(12.0, stock_diameter * 0.08))
    if tool_type in {"drill", "tap"}:
        diameter = positive_float(spec, "diameter", max(2.0, stock_diameter * 0.1))
        length = positive_float(spec, "length", max(12.0, diameter * 4.0))
        if tool_type == "tap":
            radius = diameter * 0.5
            points = ((-radius, 0.0), (-radius, length), (radius, length), (radius, 0.0))
            return points, max(1.0, diameter * 0.35), (tool_type, diameter, length)
        angle = min(179.0, max(1.0, positive_float(spec, "tipAngle", 60.0 if tool_type == "tap" else 118.0)))
        cone = (diameter * 0.5) / math.tan(math.radians(angle * 0.5))
        points = (
            (0.0, 0.0),
            (-diameter * 0.5, cone),
            (-diameter * 0.5, length),
            (diameter * 0.5, length),
            (diameter * 0.5, cone),
        )
        return points, max(1.0, diameter * 0.35), (tool_type, diameter, length, angle)
    points = turning_tool_polygon(spec, stock_diameter, application=application)
    if points is None:
        return ((0.0, 0.0), (scale, 0.0), (scale, scale), (0.0, scale)), 1.0, (tool_type, "empty")
    width = positive_float(spec, "width")
    nose = positive_float(spec, "noseRadius")
    orientation = tip_orientation(spec, 8 if tool_type == "thread" else 1)
    length = positive_float(spec, "insertLength", 12.0 if tool_type == "thread" else scale)
    if tool_type == "thread":
        return points, max(1.0, length * 0.35), (tool_type, length, orientation)
    cache_key = (tool_type, application, width, nose, orientation, length)
    return points, max(1.0, max(width, length, nose) * 0.35), cache_key
