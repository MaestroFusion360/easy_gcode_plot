"""Run the existing EGP removal models to the end of a verified program."""

from __future__ import annotations

import math
import os
import sys

import numpy as np

from app.gcode.stock import MillingStockSpec, MillingStockTimeline, TurningStockSpec, TurningStockTimeline
from app.gcode.stock.milling_stock_quality import MILLING_ACCURACY_PRESETS
from app.integration.minicad_bundle import bundle_tools

LIMITATIONS = (
    "Collision checking is limited to rapid tool contact with the modeled stock; "
    "fixture, holder, chuck and machine clearance are not checked.",
    "Remaining material is an estimate from EGP's stock model. "
    "No target-part comparison or machining tolerance certification is performed.",
    "Verification starts from the EGP interpreter's initial position "
    "and uses the stock and tool geometry in the manifest.",
)


def _polygon_volume(points):
    # Revolve the positive-radius material section around the Z axis. The
    # first moment of a polygon accounts for tapered and disconnected bands.
    moment = sum((a[0] + b[0]) * (a[0] * b[1] - b[0] * a[1]) for a, b in zip(points, (*points[1:], points[0])))
    return math.pi * abs(moment) / 3


def _turning(result, bundle, tools):
    outer, inner, length, front = bundle.turning_stock
    spec = TurningStockSpec(outer_diameter=outer, inner_diameter=inner, length=length, front_z=front)
    timeline = TurningStockTimeline(result.motions, spec, tools)
    timeline.set_motion_count(len(result.motions))
    contacts = []
    for index, (motion, delta) in enumerate(zip(timeline.motions, timeline.deltas)):
        if motion.move == 0 and delta is not None and any(new for _cell, _old, new in delta.collisions):
            contacts.append(
                {
                    "motion": index + 1,
                    "line": None if motion.source_block is None else motion.source_block + 1,
                    "tool": motion.tool,
                }
            )
    breaks = timeline.profile_breaks
    disconnected = any(len(intervals) != 1 for intervals in timeline.material_intervals)
    initial = math.pi * (outer**2 - inner**2) * length / 4
    remaining = sum(
        _polygon_volume(polygon)
        for index in range(len(timeline.z) - 1)
        for polygon in timeline.material_section(index, breaks=breaks, disconnected=disconnected)
    )
    return (
        {
            "status": "detected" if contacts else "clear",
            "scope": "rapid_tool_stock",
            "events": contacts,
            "remainingMarkedSections": len(timeline.collision_regions),
        },
        {
            "status": "computed",
            "model": "axisymmetric_turning",
            "motionsProcessed": timeline.motion_count,
            "initialVolumeMm3": initial,
            "remainingVolumeMm3": remaining,
            "removedVolumeMm3": max(0.0, initial - remaining),
            "axialStepMm": timeline.step,
        },
    )


def _height_volume(snapshot):
    heights = np.clip(
        snapshot.height.astype(np.float64) - snapshot.spec.z_min, 0, snapshot.spec.z_max - snapshot.spec.z_min
    )
    return float(np.trapezoid(np.trapezoid(heights, dx=snapshot.dx, axis=1), dx=snapshot.dy))


def _milling(result, bundle, tools):
    if any(tool.get("type") in {"slot_mill", "thread_mill"} for tool in tools.values()):
        raise ValueError("Stock removal does not support undercuts of slot or thread mills")
    if any(abs(angle) > 1e-10 for _, angle in result.rotary_angles):
        raise ValueError("3-axis stock only: rotary axes are not supported")
    if any(
        step.tool_axis_control or step.twp_orientation is not None or step.rotary_angles
        for step in result.execution_steps
    ):
        raise ValueError("3-axis stock only: rotary/TCP commands are not supported")
    # Use the same OpenGL compute passes as desktop playback. An offscreen
    # surface has no user-visible window and cannot fall back to dummy geometry.
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from OpenGL import GL  # pylint: disable=import-outside-toplevel
    from PyQt6.QtGui import QOffscreenSurface, QOpenGLContext, QSurfaceFormat  # pylint: disable=import-outside-toplevel
    from PyQt6.QtWidgets import QApplication  # pylint: disable=import-outside-toplevel

    from app.ui.plot.milling_stock_gpu import GpuStock, prepare_frame  # pylint: disable=import-outside-toplevel

    accuracy = bundle.accuracy if bundle.accuracy is not None else 2
    surface_error, edge_error = MILLING_ACCURACY_PRESETS[accuracy]
    spec = MillingStockSpec(*bundle.bounds, cylindrical=bundle.milling_cylinder is not None)
    timeline = MillingStockTimeline(result.motions, spec, tools)
    timeline.surface_error = surface_error
    app = QApplication.instance() or QApplication(["egp-verification"])
    fmt = QSurfaceFormat()
    fmt.setVersion(4, 3)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CompatibilityProfile)
    surface = QOffscreenSurface()
    surface.setFormat(fmt)
    surface.create()
    context = QOpenGLContext()
    context.setFormat(fmt)
    if not surface.isValid() or not context.create() or not context.makeCurrent(surface):
        surface.destroy()
        raise RuntimeError("OpenGL 4.3 offscreen context is unavailable for milling stock verification")
    gpu = GpuStock()
    try:
        gpu.initialize(context)
        gpu.update(prepare_frame(timeline, surface_error, edge_error, lambda: False))
        initial = _height_volume(gpu.snapshot(timeline))
        timeline.set_motion_count(len(result.motions))
        gpu.update(prepare_frame(timeline, surface_error, edge_error, lambda: False))
        snapshot = gpu.snapshot(timeline)
        remaining = _height_volume(snapshot)
        contact_samples = int(np.count_nonzero(snapshot.rapid))
        return (
            {
                "status": "detected" if contact_samples else "clear",
                "scope": "rapid_tool_stock",
                "markedSamples": contact_samples,
            },
            {
                "status": "computed",
                "model": "gpu_milling_heightfield",
                "motionsProcessed": timeline.motion_count,
                "initialVolumeMm3": initial,
                "remainingVolumeMm3": remaining,
                "removedVolumeMm3": max(0.0, initial - remaining),
                "surfaceErrorMm": surface_error,
                "gridPitchMm": [snapshot.dx, snapshot.dy],
                "accuracy": accuracy,
            },
        )
    finally:
        GL.glUseProgram(0)
        GL.glBindVertexArray(0)
        gpu.destroy()
        context.doneCurrent()
        surface.destroy()
        # Keep QApplication alive until the context and surface are released.
        del app


def verify_stock(result, bundle):
    """Return bounded, honest coverage even when material removal is unavailable."""
    unavailable = {"status": "not_checked", "scope": "rapid_tool_stock"}
    stock = {"status": "not_checked"}
    if not result.ok or not result.complete:
        return unavailable, stock, "NC execution is incomplete or contains errors"
    if bundle is None:
        return unavailable, stock, "A verified stock and tooling manifest is required"
    if not result.motions:
        return unavailable, stock, "The program has no resolved motions"
    tools = bundle_tools(bundle)
    missing = {str(motion.tool) for motion in result.motions if motion.tool not in tools}
    if missing:
        return unavailable, stock, "Missing explicit geometry for motion tools: " + ", ".join(sorted(missing))
    try:
        verify = _turning if result.language == "fanuc_turn" else _milling
        collisions, stock = verify(result, bundle, tools)
        return collisions, stock, None
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # Driver and geometry errors are incomplete checks, never a clean result.
        return unavailable, stock, str(exc)
