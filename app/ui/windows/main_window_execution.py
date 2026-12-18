"""Execution, playback, auto-refresh, and statistics helpers for the main window."""

import logging
from copy import deepcopy
from functools import partial
from math import asin, ceil, floor, pi, sqrt
from threading import Event
from time import perf_counter

from PyQt6.QtCore import QCoreApplication, QEventLoop, QSignalBlocker

from app.gcode.comments import format_comment
from app.gcode.execution.program import execute_program
from app.gcode.execution.source import SOURCE_DIALECT_HEIDENHAIN, source_dialect_for_path
from app.gcode.kernel.api.resources import ExecutionLimits
from app.gcode.trace import RenderLimitExceeded, render_trace, trace_statistics
from app.settings import AUTO_UPDATE_SEGMENTS_MAX, GENERATED_MOTIONS_DEFAULT
from app.tools.discovery_rules import default_settings
from app.tools.setup import refresh_setup
from app.ui.plot.playback import (
    PLAYBACK_ARC_MIN_FRAMES,
    PLAYBACK_VISUAL_FRAME_MIN_MS,
    arc_playback_samples,
    build_playback_movements,
)
from app.ui.windows.execution_worker import run_execution
from app.ui.windows.main_window_documents import MainWindowDocumentsMixin

AUTO_REFRESH_MAX_POINTS = AUTO_UPDATE_SEGMENTS_MAX
AUTO_REFRESH_DELAY_MS = 500
LOGGER = logging.getLogger(__name__)
PLAYBACK_INTERVALS_MS = (1000, 250, 100, 40, 10)


def _apply_native_source_dialect(owner, source):
    """Switch to native Klartext when iTNC is selected or the source is a program."""
    # pylint: disable=protected-access
    combo = getattr(owner.ui, "fileTypeCombo", None)
    native_file_type = combo is not None and combo.currentIndex() == 2
    detected = source_dialect_for_path(getattr(owner, "curFile", ""), source)
    if not native_file_type and detected != SOURCE_DIALECT_HEIDENHAIN:
        return
    owner._document_source_dialect = SOURCE_DIALECT_HEIDENHAIN
    owner._document_arc_type = 1
    if owner.latheMode:
        owner._restore_document_mode(False)
        owner._view_mode = "3d"


class _PlotUpdateCancelledError(Exception):
    """Stop an in-progress GUI publication at a cooperative checkpoint."""


def _active_document(owner):
    """Return the current document by identity, including during close/replace."""
    return MainWindowDocumentsMixin.active_document(owner)


class _PlotCompletion:
    """Publish worker output while retaining completion/cancellation state."""

    def __init__(self, owner, deferred_result=None, expected_source=None):
        self.owner = owner
        self.deferred_result = deferred_result
        self.expected_source = owner.ui.editor.text() if expected_source is None else expected_source
        self.document = _active_document(owner)
        self.auto_fit = expected_source is not None
        self.finished = False
        self.cancelled = False

    def is_current(self):
        # pylint: disable=protected-access
        return _active_document(self.owner) is self.document and self.owner.ui.editor.text() == self.expected_source

    def _finish(self, result, points, cancelled, publication_state=None):
        if cancelled() or not self.is_current():
            self.cancelled = True
            return
        if result is not None and result.motions and points is not None:
            self.finished = bool(
                self.owner.finishDataUpdate(
                    result,
                    points,
                    cancelled=cancelled,
                    auto_fit_milling=self.auto_fit,
                    publication_state=publication_state,
                )
            )
            self.cancelled = not self.finished and (cancelled() or not self.is_current())

    def calculation(self, payload, cancelled):
        result, points, updated_tools, inferred, execution_ms, render_limited = payload
        if not render_limited:
            # Scene publication also draws the cutter. Publish this execution's
            # program assignments before it can display geometry from the old setup.
            attribute = "tools" if self.owner.latheMode else "millingTools"
            inference = dict(getattr(self.owner, "program_tool_inference", {}) or {})
            inference[attribute] = deepcopy(inferred)
            self._finish(
                result,
                points,
                cancelled,
                {
                    attribute: deepcopy(updated_tools),
                    "program_tool_inference": inference,
                    "_last_execution_ms": execution_ms,
                },
            )
        return payload

    def rendered_points(self, points, cancelled):
        self._finish(self.deferred_result, points, cancelled)
        return points


def _arc_points_per_circle(result, tolerance_value: float) -> int:
    radii = [motion.arc.radius for motion in result.motions if motion.arc is not None]
    if not radii:
        return 3
    radius = max(radii)
    tolerance = min(max(float(tolerance_value), 1e-9), radius * 2)
    angle = 2.0 * asin(sqrt((tolerance / radius) * 0.5))
    return max(3, ceil(pi / angle)) if angle > 0 else 3


def _calculate_source(
    snapshot_source,
    *,
    current_tools,
    previous_inference,
    turning,
    correction_enabled,
    render,
    arc_tolerance,
    max_points,
    is_cancelled,
    maximum_circular_radius=1000.0,
    minimum_circular_radius=0.01,
    minimum_chord_length=0.25,
    **snapshot_options,
):
    snapshot_options["include_instructions"] = False
    execution_started = perf_counter()
    result, updated_tools, inferred = execute_program(
        snapshot_source,
        current_tools=current_tools,
        previous_inference=previous_inference,
        correction_enabled=correction_enabled,
        **snapshot_options,
    )
    execution_ms = (perf_counter() - execution_started) * 1000.0
    if not result.motions and any(d.code == "EXECUTION_CANCELLED" for d in result.diagnostics):
        raise InterruptedError("Program preparation cancelled")
    points = None
    render_limited = False
    if render and result is not None and result.motions:
        try:
            points = render_trace(
                result,
                lathe_radius_view=turning,
                chord_error=arc_tolerance,
                maximum_circular_radius=maximum_circular_radius,
                minimum_circular_radius=minimum_circular_radius,
                minimum_chord_length=minimum_chord_length,
                max_points=max_points,
                cancelled=is_cancelled,
            )
        except RenderLimitExceeded:
            render_limited = True
        except InterruptedError:
            return result, None, updated_tools, inferred, execution_ms, False
    return result, points, updated_tools, inferred, execution_ms, render_limited


def playback_interval_ms(speed: int) -> int:
    """Map CNCEditor-compatible speed level 1..5 to a timer interval."""
    level = max(1, min(5, int(speed)))
    return PLAYBACK_INTERVALS_MS[level - 1]


def playback_speed_level(interval_ms: int) -> int:
    """Map a legacy timer interval to its nearest speed level."""
    interval = max(1, int(interval_ms))
    return min(range(1, 6), key=lambda level: abs(playback_interval_ms(level) - interval))


def _cancellation_requested(cancelled) -> bool:
    QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 5)
    return bool(cancelled is not None and cancelled())


class MainWindowExecutionMixin:
    def _macro_playback_position_changed(self, value):
        self._playback_at_program_end = False
        if hasattr(self, "tokensDlg"):
            self.tokensDlg.playback_position_changed(value)

    def _set_playback_program_end(self, active):
        self._playback_at_program_end = bool(active)
        if hasattr(self, "tokensDlg"):
            self.tokensDlg.refresh_macro_variables_if_visible()

    def _clear_playback_visual_state(self):
        self._playback_visual_samples = ()
        self._playback_visual_sample_index = 0
        self._playback_visual_motion_index = None

    def _playback_visual_interval(self):
        samples = self._playback_visual_samples
        return max(PLAYBACK_VISUAL_FRAME_MIN_MS, self.speedTimer // max(1, len(samples)))

    def _playback_arc_visuals(self, playback_value):
        result = self.execution_result
        movements = getattr(self, "_playback_movements", ())
        if result is None or not 1 <= playback_value <= len(movements):
            return None, ()
        playback = movements[playback_value - 1]
        if playback.motion_end - playback.motion_start != 1:
            return None, ()
        motion_index = playback.motion_start
        motion = result.motions[motion_index]
        if motion.move not in (2, 3) or motion.arc is None:
            return None, ()
        # A changing tool vector needs orientation interpolation, which logical
        # playback does not currently model.  Keep those moves atomic rather
        # than animating the tool with a knowingly wrong orientation.
        if motion.start_tool_orientation != motion.tool_orientation:
            return None, ()
        # Even at maximum speed a circle must visit all quadrants; two samples
        # reduce a full revolution to a jump along one diameter.
        max_frames = max(PLAYBACK_ARC_MIN_FRAMES, self.speedTimer // PLAYBACK_VISUAL_FRAME_MIN_MS)
        samples = arc_playback_samples(motion, motion_index, max_frames=max_frames)
        if len(samples) < 2:
            return None, ()
        return motion_index, samples

    def _start_playback_arc_visual(self, playback_value):
        motion_index, samples = self._playback_arc_visuals(playback_value)
        if not samples:
            return False
        self._playback_visual_samples = samples
        self._playback_visual_sample_index = 1
        self._playback_visual_motion_index = motion_index
        self.ui.horizontalSlider.setValue(playback_value)
        self._show_playback_visual_sample(motion_index, samples[0])
        self.timer.start(self._playback_visual_interval(), self)
        return True

    def _advance_playback_arc_visual(self):
        samples = self._playback_visual_samples
        if not samples:
            return False
        index = self._playback_visual_sample_index
        if index >= len(samples):
            self._clear_playback_visual_state()
            return False
        motion_index = self._playback_visual_motion_index
        self._show_playback_visual_sample(motion_index, samples[index])
        self._playback_visual_sample_index = index + 1
        self.timer.start(self._playback_visual_interval(), self)
        return True

    def _advance_stock_playback(self):
        """Advance only when the previous stock frame is ready."""
        if not self.latheMode and self._milling_frame_worker is not None:
            return
        maximum = self.ui.horizontalSlider.maximum()
        value = self.ui.horizontalSlider.value()
        if maximum <= 0 or value >= maximum:
            LOGGER.debug(
                "playback_reached_end value=%d maximum=%d stock_animation=True",
                value,
                maximum,
            )
            self.ui.actionPlay.setChecked(False)
            self.timer.stop()
            self._set_playback_program_end(True)
            return
        if not self.latheMode:
            self._advance_milling_stock_playback(maximum, value)
        else:
            self.ui.horizontalSlider.setValue(value + 1)

    def timerEvent(self, event):
        """Advance playback, visually sampling analytical arcs while Play runs."""
        if event.timerId() != self.timer.timerId():
            return super().timerEvent(event)

        if self._stock_animation_active:
            self._advance_stock_playback()
            return

        if self._advance_playback_arc_visual():
            return

        maximum = self.ui.horizontalSlider.maximum()
        value = self.ui.horizontalSlider.value()
        if maximum <= 0 or value >= maximum:
            LOGGER.debug(
                "playback_reached_end value=%d maximum=%d stock_animation=False",
                value,
                maximum,
            )
            self.ui.actionPlay.setChecked(False)
            self.timer.stop()
            self._set_playback_program_end(True)
            return

        target = value + 1
        if self._start_playback_arc_visual(target):
            return
        self.ui.horizontalSlider.setValue(target)
        # Restore the configured interval after an arc's visual subframes.
        self.timer.start(self.speedTimer, self)

    def backward(self):
        """Move one logical motion backward."""
        self._pause_playback()
        value = self.ui.horizontalSlider.value()
        self.ui.horizontalSlider.setValue(max(self.ui.horizontalSlider.minimum(), value - 1))

    def forward(self):
        """Move one logical motion forward."""
        self._pause_playback()
        value = self.ui.horizontalSlider.value()
        self.ui.horizontalSlider.setValue(min(self.ui.horizontalSlider.maximum(), value + 1))

    def play(self):
        """Start or pause playback of toolpath highlighting."""
        self._milling_play_clock = None
        if self.ui.actionPlay.isChecked():
            if self.ui.horizontalSlider.value() >= self.ui.horizontalSlider.maximum():
                self._clear_playback_visual_state()
                self.ui.horizontalSlider.setValue(self.ui.horizontalSlider.minimum())
            interval = self._playback_visual_interval() if self._playback_visual_samples else self.speedTimer
            self.timer.start(interval, self)
            LOGGER.info(
                "playback_started lathe=%s stock_animation=%s value=%d maximum=%d interval_ms=%d",
                self.latheMode,
                self._stock_animation_active,
                self.ui.horizontalSlider.value(),
                self.ui.horizontalSlider.maximum(),
                self.speedTimer,
            )
        else:
            self.timer.stop()
            LOGGER.info(
                "playback_paused stock_animation=%s value=%d maximum=%d",
                self._stock_animation_active,
                self.ui.horizontalSlider.value(),
                self.ui.horizontalSlider.maximum(),
            )

    def stop(self):
        """Stop playback, completing a stock preview before restoring the trace."""
        if self._kernel_execution_active:
            self._kernel_cancel_requested = True
            self.ui.statusbar.showMessage(QCoreApplication.translate("MainWindow", "Cancelling CNC execution..."))
            return
        stock_animation = bool(self._stock_animation_active)
        self.ui.actionPlay.setChecked(False)
        self.timer.stop()
        self._clear_playback_visual_state()
        self.step = 0
        if stock_animation:
            maximum = self.ui.horizontalSlider.maximum()
            with QSignalBlocker(self.ui.horizontalSlider):
                self.ui.horizontalSlider.setValue(maximum)
            self._leave_stock_animation()
            if self.execution_result is not None and self.execution_result.motions:
                self.valueHandler(maximum, sync_editor=False)
        else:
            self.ui.horizontalSlider.setValue(0)
        LOGGER.info(
            "playback_stopped stock_animation=%s value=%d maximum=%d",
            stock_animation,
            self.ui.horizontalSlider.value(),
            self.ui.horizontalSlider.maximum(),
        )

    def _pause_playback(self):
        if self.ui.actionPlay.isChecked():
            self.ui.actionPlay.setChecked(False)
        self.timer.stop()
        self._clear_playback_visual_state()

    def sliderDrag(self):
        """Synchronize editor cursor with the selected logical motion."""
        if self.ui.actionPlay.isChecked():
            self.timer.stop()
            self.ui.actionPlay.setChecked(False)
        self._clear_playback_visual_state()
        value = self.ui.horizontalSlider.value()
        if value > 0:
            self._sync_editor_to_motion(self._playback_movements[value - 1].motion_end - 1)

    def scheduleAutoUpdate(self, *, show_dialog=False):
        """Mark the displayed trace stale and debounce a non-blocking editor refresh."""
        if self._loading_document:
            return
        refresh_source = getattr(self, "_refresh_unnamed_source_mode", None)
        if refresh_source is not None:
            refresh_source()
        self.autoUpdateTimer.stop()
        if self._stock_animation_active:
            self.ui.actionPlay.setChecked(False)
            self.timer.stop()
            self._leave_stock_animation()
        self._plot_source_stale = True
        self._deferred_execution_result = None
        self._deferred_execution_source = None
        self._auto_update_show_dialog = bool(show_dialog)
        if hasattr(self, "updateExecutionStatus"):
            self.updateExecutionStatus("STALE")
        if hasattr(self, "tokensDlg"):
            self.tokensDlg.refresh_macro_variables_if_visible()
        if self._auto_update_in_progress:
            self._kernel_cancel_requested = True
            self._auto_update_pending = True
            return
        if getattr(self, "autoUpdateEnabled", True):
            self.autoUpdateTimer.start()

    def _calculate_editor_source(
        self,
        *,
        show_errors=True,
        render=False,
        max_points=None,
        completion=None,
        show_dialog=True,
        require_current_source=False,
    ):
        if self._kernel_execution_active:
            self._kernel_cancel_requested = True
            return None, None, False

        source = self.ui.editor.text()
        _apply_native_source_dialect(self, source)
        document = _active_document(self)
        language = "fanuc_turn" if self.latheMode else "fanuc_mill"
        turning = bool(self.latheMode)
        default_unit_scale = 25.4 if getattr(self, "defaultUnits", "mm") == "inch" else 1.0
        home_x = self.xPosMach * 2.0 if turning else self.xPosMach
        wcs_offsets = deepcopy(getattr(self, "wcsOffsets", None))
        if getattr(self, "_simulation_bundle_version", None) == 2:
            wcs_offsets = {i: (0.0, 0.0, 0.0) for i in range(54, 60)}
        if turning and wcs_offsets is not None:
            wcs_offsets = {code: (values[0] * 2.0, *values[1:]) for code, values in wcs_offsets.items()}

        attribute = "tools" if turning else "millingTools"
        current_tools = deepcopy(getattr(self, attribute, {}) or {})
        inference = deepcopy(getattr(self, "program_tool_inference", {}) or {})
        previous_inference = inference.get(attribute, {})
        correction_enabled = bool(getattr(self, "correctionEnabled", True))
        arc_tolerance = float(getattr(self, "arcTolerance", 0.01))
        maximum_circular_radius = float(getattr(self, "maximumCircularRadius", 1000.0))
        minimum_circular_radius = float(getattr(self, "minimumCircularRadius", 0.01))
        minimum_chord_length = float(getattr(self, "minimumChordLength", 0.25))

        self._kernel_execution_active = True
        self._kernel_cancel_requested = False
        cancellation = Event()

        def cancelled():
            return cancellation.is_set() or bool(self._kernel_cancel_requested)

        options = deepcopy(
            {
                "language": language,
                "discovery_rules": getattr(self, "toolDiscovery", default_settings()),
                "authoritative_tools": not turning and getattr(self, "_simulation_bundle_version", None) == 2,
                "library_tools": getattr(self, "turningToolLibrary" if turning else "millingToolLibrary", {}) or {},
                "lathe_gcode_system": getattr(self, "latheGcodeSystem", "A"),
                "sinumerik_840d_sl": getattr(self, "sinumerik840dSl", True),
                "kinematics": None
                if turning
                else (getattr(self, "_bundle_kinematics", None) or getattr(self, "rotaryKinematics", None)),
                "source_dialect": self._document_source_dialect,
                "source_arc_type": self._document_arc_type or getattr(self, "arc_type", 1),
                "autodetect_arc_type": getattr(self, "autodetectArcType", True)
                and not self._manual_arc_type_override
                and self._document_arc_type is None,
                "skip_optional_blocks": getattr(self, "ignoreBlockSkip", False),
                "arc_tolerance": arc_tolerance,
                "default_unit_scale": default_unit_scale,
                "home_x": home_x,
                "home_y": self.yPosMach,
                "home_z": self.zPosMach,
                "wcs_offsets": wcs_offsets,
                "emulate_g28_home": getattr(self, "homeConfigured", True),
                "cancelled": cancelled,
                "limits": ExecutionLimits(
                    generated_motions=max(1, int(getattr(self, "maxGeneratedMotions", GENERATED_MOTIONS_DEFAULT)))
                ),
            }
        )

        cache_key = (source, options["source_dialect"], turning)
        cached = self._parsed_program_cache
        if cached is not None and cached[0] == cache_key:
            options["parsed_program"] = cached[1]

        calculate = partial(
            _calculate_source,
            current_tools=current_tools,
            previous_inference=previous_inference,
            turning=turning,
            correction_enabled=correction_enabled,
            render=render,
            arc_tolerance=arc_tolerance,
            maximum_circular_radius=maximum_circular_radius,
            minimum_circular_radius=minimum_circular_radius,
            minimum_chord_length=minimum_chord_length,
            max_points=max_points,
            is_cancelled=cancelled,
        )

        try:
            result, points, updated_tools, inferred, execution_ms, render_limited = run_execution(
                self,
                calculate,
                source,
                options,
                cancellation.set,
                completion=(lambda payload: completion(payload, cancelled)) if completion is not None else None,
                title=QCoreApplication.translate("MainWindow", "CNC execution"),
                finalizing_text=QCoreApplication.translate("MainWindow", "Updating plot…"),
                status_text=QCoreApplication.translate("MainWindow", "Executing CNC program…"),
                cancelling_text=QCoreApplication.translate("MainWindow", "Cancelling CNC execution…"),
                show_dialog=show_dialog,
            )
        except InterruptedError:
            return None, None, False
        finally:
            self._kernel_execution_active = False

        # Completion guards the plotted scene.  Guard the tool/inference
        # updates as well, including an identical source in another document.
        if (
            cancelled()
            or _active_document(self) is not document
            or (require_current_source and self.ui.editor.text() != source)
        ):
            return None, None, False

        setattr(self, attribute, updated_tools)
        if getattr(result, "program", None) is not None:
            self._parsed_program_cache = (cache_key, result.program)
        inference[attribute] = inferred
        self.program_tool_inference = inference
        self._last_execution_ms = execution_ms
        LOGGER.debug(
            "execution language=%s ok=%s complete=%s motions=%d steps=%d diagnostics=%d duration_ms=%.3f "
            "source_chars=%d",
            language,
            result.ok,
            getattr(result, "complete", result.ok),
            len(result.motions),
            len(getattr(result, "execution_steps", ())),
            len(result.diagnostics),
            self._last_execution_ms,
            len(source),
        )
        if result.diagnostics and show_errors and hasattr(self, "updateExecutionStatus"):
            self.updateExecutionStatus(result=result, elapsed_ms=execution_ms)
        return result, points, render_limited

    def _execute_editor_source(self, *, show_errors=True):
        result, _points, _render_limited = self._calculate_editor_source(show_errors=show_errors)
        return result

    def discover_program_tools(self, source):
        attribute = "tools" if self.latheMode else "millingTools"
        current = getattr(self, attribute, None)
        if current is None:
            current = {}
            setattr(self, attribute, current)
        inference = getattr(self, "program_tool_inference", {})
        inference[attribute] = refresh_setup(
            source,
            current,
            inference.get(attribute, {}),
            turning=self.latheMode,
            library_tools=getattr(self, "turningToolLibrary" if self.latheMode else "millingToolLibrary", {}),
            source_dialect=self._document_source_dialect,
            default_unit_scale=25.4 if getattr(self, "defaultUnits", "mm") == "inch" else 1.0,
            rules=getattr(self, "toolDiscovery", default_settings()),
        )
        self.program_tool_inference = inference

    def arcPointsPerCircle(self, result):
        """Convert the configured maximum chord error to a sampling count."""
        return _arc_points_per_circle(result, self.arcTolerance)

    def arcSamplingOptions(self):
        """Return render-only arc sampling limits configured by the user."""
        return {
            "chord_error": self.arcTolerance,
            "maximum_circular_radius": self.maximumCircularRadius,
            "minimum_circular_radius": self.minimumCircularRadius,
            "minimum_chord_length": self.minimumChordLength,
        }

    def analyzeEditorSource(self):
        """Return a fresh kernel analysis for read-only UI consumers."""
        return self._execute_editor_source(show_errors=False)

    def _countProgramPoints(self):
        result = self.execution_result or self._execute_editor_source(show_errors=False)
        if result is None or not result.motions:
            return 0
        return len(
            render_trace(
                result,
                lathe_radius_view=self.latheMode,
                **self.arcSamplingOptions(),
            )
        )

    def _finish_auto_update_run(self, source_snapshot):
        self._auto_update_in_progress = False
        source_changed = self.ui.editor.text() != source_snapshot
        pending = bool(self._auto_update_pending)
        self._auto_update_pending = False
        if (pending or source_changed) and getattr(self, "autoUpdateEnabled", True):
            self.autoUpdateTimer.stop()
            self.autoUpdateTimer.start()
        return source_changed

    def _publish_auto_update_result(
        self,
        result,
        points,
        render_limited,
        *,
        auto_limit,
        source_snapshot,
        completion,
        source_changed,
    ):
        if completion is not None and completion.finished:
            self._auto_update_deferred = False
            return True
        if (completion is not None and completion.cancelled) or source_changed:
            return False
        if result is None or not result.motions:
            if result is not None:
                self.clearPlot()
                self.execution_result = result if not result.ok else None
                self._plot_source_stale = False
            if hasattr(self, "updateExecutionStatus"):
                self.updateExecutionStatus(result=result, elapsed_ms=self._last_execution_ms)
            return False
        if render_limited:
            self._auto_update_deferred = True
            self._deferred_execution_result = result
            self._deferred_execution_source = source_snapshot
            self.ui.statusbar.showMessage(
                QCoreApplication.translate(
                    "MainWindow", "Trajectory exceeds the Auto Update limit of %1 points; press Update."
                ).replace("%1", f"{auto_limit:,}"),
                10000,
            )
            return False
        if points is None:
            return False
        self._auto_update_deferred = False
        return bool(self._finishDataUpdate(result, points, auto_fit_milling=True))

    def autoUpdate(self):
        """Debounced refresh for programs whose sampled render path is small."""
        if self._kernel_execution_active:
            self._auto_update_pending = True
            return False
        if self._stock_animation_active:
            self._clear_stock_animation()

        auto_limit = max(1, int(getattr(self, "autoUpdateMaxSegments", AUTO_REFRESH_MAX_POINTS)))
        show_dialog = bool(self._auto_update_show_dialog)
        self._auto_update_show_dialog = False
        source_snapshot = self.ui.editor.text()
        completion = _PlotCompletion(self, expected_source=source_snapshot)
        self._auto_update_in_progress = True
        self._auto_update_pending = False
        try:
            result, points, render_limited = self._calculate_editor_source(
                show_errors=False,
                render=True,
                max_points=auto_limit,
                completion=completion.calculation,
                show_dialog=show_dialog,
                require_current_source=True,
            )
        finally:
            source_changed = self._finish_auto_update_run(source_snapshot)

        return self._publish_auto_update_result(
            result,
            points,
            render_limited,
            auto_limit=auto_limit,
            source_snapshot=source_snapshot,
            completion=completion,
            source_changed=source_changed,
        )

    def _render_existing_result(self, result, *, completion=None):
        cancellation = Event()
        self._kernel_execution_active = True
        self._kernel_cancel_requested = False

        def cancelled():
            return cancellation.is_set() or bool(self._kernel_cancel_requested)

        try:
            try:
                return run_execution(
                    self,
                    lambda _source, **_options: render_trace(
                        result,
                        lathe_radius_view=self.latheMode,
                        **self.arcSamplingOptions(),
                        cancelled=cancelled,
                    ),
                    "",
                    {},
                    cancellation.set,
                    completion=(lambda points: completion(points, cancelled)) if completion is not None else None,
                    title=QCoreApplication.translate("MainWindow", "CNC execution"),
                    finalizing_text=QCoreApplication.translate("MainWindow", "Updating plot…"),
                    status_text=QCoreApplication.translate("MainWindow", "Building toolpath…"),
                    cancelling_text=QCoreApplication.translate("MainWindow", "Cancelling toolpath calculation…"),
                )
            except InterruptedError:
                return None
        finally:
            self._kernel_execution_active = False

    def updateData(self, *, show_errors=True):
        """Execute editor source through the single authoritative CNC kernel."""
        if self._kernel_execution_active:
            return False
        if hasattr(self, "updateExecutionStatus"):
            self.updateExecutionStatus("UPDATING")
        if self._stock_animation_active:
            self.ui.actionPlay.setChecked(False)
            self.timer.stop()
            self._clear_stock_animation()
        if hasattr(self, "autoUpdateTimer"):
            self.autoUpdateTimer.stop()
        source = self.ui.editor.text()
        deferred_result = self._deferred_execution_result
        completion = _PlotCompletion(self, deferred_result)

        if deferred_result is not None and self._deferred_execution_source == source:
            result = deferred_result
            points = self._render_existing_result(result, completion=completion.rendered_points)
        else:
            self._deferred_execution_result = None
            self._deferred_execution_source = None
            result, points, _render_limited = self._calculate_editor_source(
                show_errors=show_errors,
                render=True,
                completion=completion.calculation,
                require_current_source=True,
            )
        if completion.finished:
            self._auto_update_deferred = False
            return True
        if completion.cancelled or result is None:
            return False
        if not result.motions:
            self._publish_empty_result(result)
            return False
        if points is None:
            return False
        self._finishDataUpdate(result, points)
        self._auto_update_deferred = False
        return True

    def _publish_empty_result(self, result):
        self.clearPlot()
        self.execution_result = result if result is not None and not result.ok else None
        if result is not None:
            self._plot_source_stale = False
        if hasattr(self, "updateExecutionStatus"):
            self.updateExecutionStatus(result=result, elapsed_ms=self._last_execution_ms)

    def rerenderCurrentResult(self):
        """Resample the current trace without re-executing the CNC program."""
        result = self.execution_result
        if result is None or not result.motions:
            return False
        points = self._render_existing_result(result)
        if points is None:
            return False
        return bool(self._finishDataUpdate(result, points))

    def _prepare_playback_metadata(self, result, cancelled):
        movements, motion_to_playback = build_playback_movements(result.motions)
        if _cancellation_requested(cancelled):
            raise _PlotUpdateCancelledError
        source_motion_index = {}
        motion_unit_scales = []
        for step in result.execution_steps:
            motion_unit_scales.extend([float(step.unit_scale)] * step.emitted_count)
        if len(motion_unit_scales) < len(result.motions):
            motion_unit_scales.extend([1.0] * (len(result.motions) - len(motion_unit_scales)))
        else:
            del motion_unit_scales[len(result.motions) :]
        for idx, motion in enumerate(result.motions):
            if idx % 4096 == 0 and _cancellation_requested(cancelled):
                raise _PlotUpdateCancelledError
            if motion.source_block is not None:
                # A canned-cycle source block can expand to many motions.  An
                # editor click should select the first generated motion, while
                # playback still walks all generated motions normally.
                source_motion_index.setdefault(motion.source_block, motion_to_playback[idx])
        return movements, motion_to_playback, source_motion_index, motion_unit_scales

    def _prepare_render_index(self, result, points, cancelled):
        motion_render_end = [0] * len(result.motions)
        for point_index, point in enumerate(points, start=1):
            if point_index % 4096 == 0 and _cancellation_requested(cancelled):
                raise _PlotUpdateCancelledError
            if 0 <= point.motion_index < len(motion_render_end):
                motion_render_end[point.motion_index] = point_index
        last = 0
        for idx, end in enumerate(motion_render_end):
            if end:
                last = end
            motion_render_end[idx] = last
        return motion_render_end

    def _configure_playback_controls(self, result, playback_value):
        enabled = bool(result.motions)
        self.ui.actionStep_Backward.setEnabled(enabled)
        self.ui.actionStep_Forward.setEnabled(enabled)
        self.ui.actionPlay.setEnabled(enabled)
        self.ui.actionStop.setEnabled(enabled)
        with QSignalBlocker(self.ui.horizontalSlider):
            self.ui.horizontalSlider.setMinimum(0)
            playback_count = len(self._playback_movements)
            self.ui.horizontalSlider.setMaximum(playback_count)
            self.ui.horizontalSlider.setPageStep(max(1, playback_count // 10))
            if self._fit_view_after_program_load or playback_value is None:
                playback_value = playback_count
            playback_value = max(0, min(int(playback_value), playback_count))
            self.ui.horizontalSlider.setValue(playback_value)
        return playback_value

    def _publish_plot_scene(self, result, playback_value, *, auto_fit_milling=False):
        if hasattr(self, "_refresh_auto_stock_suggestion"):
            self._refresh_auto_stock_suggestion()
        self.loadPlot()
        self._create_trace_items()
        if hasattr(self, "_update_stock_outline"):
            self._update_stock_outline()
        if result.motions:
            self.valueHandler(playback_value, sync_editor=False)
        if self._fit_view_after_program_load:
            self._fit_view_after_program_load = False
            self.fitToView()
        elif auto_fit_milling:
            self.fitToView()
        return True

    def _finish_data_update_impl(
        self,
        result=None,
        points=None,
        playback_value=None,
        cancelled=None,
        *,
        auto_fit_milling=False,
        publication_state=None,
    ):
        """Bind ``ExecutionResult`` to render, statistics and playback consumers."""
        started = perf_counter()
        publication = _PlotCompletion(self)

        def preparation_cancelled():
            return (cancelled is not None and cancelled()) or not publication.is_current()

        if _cancellation_requested(preparation_cancelled):
            raise _PlotUpdateCancelledError
        result = result if result is not None else self.execution_result
        if result is None:
            raise _PlotUpdateCancelledError
        render_started = perf_counter()
        if points is None:
            points = render_trace(
                result,
                lathe_radius_view=self.latheMode,
                **self.arcSamplingOptions(),
            )
        fit_new_milling_path = bool(
            auto_fit_milling
            and hasattr(self, "_should_auto_fit_milling")
            and self._should_auto_fit_milling(self._cached_toolpath_bounds(), points)
        )
        metadata = self._prepare_playback_metadata(result, preparation_cancelled)
        motion_render_end = self._prepare_render_index(result, points, preparation_cancelled)
        if _cancellation_requested(preparation_cancelled):
            raise _PlotUpdateCancelledError
        # Commit without pumping Qt events: callbacks may observe either complete
        # trace, never a new model with the previous VBO, slider or scene. All
        # cancellable preparation above leaves the displayed trace untouched.
        self._clear_playback_visual_state()
        (
            self._playback_movements,
            self._motion_to_playback,
            self._source_motion_index,
            self._motion_unit_scales,
        ) = metadata
        self._motion_render_end = motion_render_end
        for attribute, value in (publication_state or {}).items():
            setattr(self, attribute, value)
        self._deferred_execution_result = None
        self._deferred_execution_source = None
        self.execution_result = result
        self.render_points = points
        self._plot_source_stale = False
        if hasattr(self, "updateExecutionStatus"):
            self.updateExecutionStatus(result=result, elapsed_ms=self._last_execution_ms)
        render_ms = (perf_counter() - render_started) * 1000.0
        pack_started = perf_counter()
        self._set_trace_geometry()
        pack_ms = (perf_counter() - pack_started) * 1000.0
        statistics_started = perf_counter()
        self.calcDist()
        statistics_ms = (perf_counter() - statistics_started) * 1000.0
        playback_value = self._configure_playback_controls(result, playback_value)
        scene_started = perf_counter()
        self._publish_plot_scene(result, playback_value, auto_fit_milling=fit_new_milling_path)
        self._set_playback_program_end(playback_value == len(self._playback_movements))
        LOGGER.info(
            "plot_updated total_ms=%.3f render_ms=%.3f pack_ms=%.3f statistics_ms=%.3f scene_ms=%.3f "
            "motions=%d render_points=%d lathe=%s playback=%d",
            (perf_counter() - started) * 1000.0,
            render_ms,
            pack_ms,
            statistics_ms,
            (perf_counter() - scene_started) * 1000.0,
            len(result.motions),
            len(self.render_points),
            self.latheMode,
            playback_value,
        )
        return True

    def finishDataUpdate(
        self,
        result=None,
        points=None,
        playback_value=None,
        cancelled=None,
        *,
        auto_fit_milling=False,
        publication_state=None,
    ):
        """Publish a result and convert cooperative cancellation to a false result."""
        try:
            return self._finish_data_update_impl(
                result,
                points,
                playback_value,
                cancelled,
                auto_fit_milling=auto_fit_milling,
                publication_state=publication_state,
            )
        except _PlotUpdateCancelledError:
            return False

    def _finishDataUpdate(
        self, result=None, points=None, playback_value=None, cancelled=None, *, auto_fit_milling=False
    ):
        """Compatibility wrapper for existing main-window consumers."""
        return self.finishDataUpdate(result, points, playback_value, cancelled, auto_fit_milling=auto_fit_milling)

    def toolPath(self):
        """Return trace-based path length and estimated machining time."""
        if self.execution_result is None or not self.execution_result.motions:
            return ""
        stats = trace_statistics(
            self.execution_result,
            lathe_radius_view=self.latheMode,
            rapid_feed=self.rapidFeed,
        )
        time_value = stats["total_time_min"]
        if time_value is None:
            time_text = "UNKNOWN"
        else:
            time_min = float(time_value)
            time_sec = time_min * 60
            time_text = "{h:02}:{m:02}:{s:02}".format(
                h=floor(time_min / 60), m=floor(time_min % 60), s=floor(time_sec % 60)
            )
        style = self._document_comment_style or self.commentStyle
        return "\n".join(
            (
                format_comment(f"Toolpath Length: {float(stats['total_length']):.3f}", style),
                format_comment(f"Estimated motion time: {time_text}", style),
                "",
            )
        )

    def toolPathLimits(self):
        """Return min/max extents from the authoritative trace."""
        if self.execution_result is None or not self.execution_result.motions:
            return ""
        stats = trace_statistics(
            self.execution_result,
            lathe_radius_view=False,
            rapid_feed=self.rapidFeed,
        )
        bounds = stats["bounds"]
        if bounds is None:
            return ""
        (xmin, xmax), (ymin, ymax), (zmin, zmax) = bounds
        style = self._document_comment_style or self.commentStyle
        return "\n".join(
            format_comment(f"{axis} {bound}: {round(value, 3)}", style)
            for axis, bound, value in (
                ("X", "MIN", xmin),
                ("Y", "MIN", ymin),
                ("Z", "MIN", zmin),
                ("X", "MAX", xmax),
                ("Y", "MAX", ymax),
                ("Z", "MAX", zmax),
            )
        )

    def statistics(self):
        """Display path length, machining time, and limits in the statistics window."""
        if self.execution_result is not None and self.execution_result.motions:
            stats = trace_statistics(self.execution_result, rapid_feed=self.rapidFeed)
            item = getattr(self, "_toolpath_item", None)
            segments = (
                tuple((s.start, s.end, s.move, s.tool) for s in item.source_segments) if item is not None else None
            )
            self.statisticsDlg.show_statistics(
                stats, source_path=self.curFile, execution=self.execution_result, plot_segments=segments
            )
        else:
            self.statisticsDlg.show_report(QCoreApplication.translate("StatisticsReport", "No Data Available"))
