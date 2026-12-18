"""Milling and turning stock configuration dialog."""

from __future__ import annotations

from PyQt6.QtCore import QCoreApplication, Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QMessageBox,
    QPushButton,
    QSlider,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.ui.generated.dialogs.stock import Ui_StockDialog
from app.ui.support.units import metric_value, register_length_spinboxes, set_length_units, set_metric_value

_ACCURACY_RESOLUTIONS = (2.0, 1.0, 0.5, 0.25, 0.1)
_DEFAULT_ACCURACY_INDEX = _ACCURACY_RESOLUTIONS.index(0.5)


class StockDialog(QDialog):
    """Edit milling and turning stock without mutating settings on Cancel."""

    def __init__(self, window):
        super().__init__(window)
        self.ui = Ui_StockDialog()
        self.ui.setupUi(self)
        self.window = window
        self.enabled = self.ui.enabledCheck
        self.outer = self.ui.outerSpin
        self.inner = self.ui.innerSpin
        self.length = self.ui.lengthSpin
        self.front_z = self.ui.frontAllowanceSpin
        self.accuracy = self.ui.accuracySlider
        self.inches = self.ui.inchesCheck
        self.reset_auto_button = self.ui.resetAutoButton
        self._length_controls = (self.outer, self.inner, self.length, self.front_z)
        register_length_spinboxes(self._length_controls)
        self._front_base_z = 0.0
        self._reset_turning_pending = False
        self._initial_values = {}
        for control in self._length_controls:
            control.valueChanged.connect(self._turning_value_changed)
        self.inches.toggled.connect(self._set_units)
        self.reset_auto_button.clicked.connect(self._reset_to_auto)
        self.ui.buttonBox.accepted.connect(self._apply)
        self.ui.buttonBox.rejected.connect(self.reject)
        self._setup_milling_tab()
        self.resize(465, self.sizeHint().height())

    def _setup_milling_tab(self):
        """Keep the existing turning form and add one independent milling form."""
        root, tabs = self._create_stock_tabs()
        self._create_milling_form(root, tabs)

    def _create_stock_tabs(self):
        root = self.layout()
        elements = []
        while root.count():
            elements.append(root.takeAt(0))
        tabs = QTabWidget(self)
        tabs.setObjectName("stockTabs")
        turning = QWidget(tabs)
        turning_layout = QVBoxLayout(turning)
        for element in elements:
            layout = element.layout()
            if layout is not None:
                turning_layout.addLayout(layout)
            elif element.widget() is not None:
                turning_layout.addWidget(element.widget())
        # The Ok/Cancel buttons must remain available on both tabs.
        button_layout = self.ui.buttonLayout
        button_layout.removeWidget(self.ui.buttonBox)
        self.ui.buttonBox.setParent(self)
        tabs.addTab(turning, QCoreApplication.translate("StockDialog", "Turning"))
        return root, tabs

    def _create_milling_form(self, root, tabs):
        milling = QWidget(tabs)
        form = QFormLayout(milling)
        self.milling_form = form
        self.milling_manual = QCheckBox(QCoreApplication.translate("StockDialog", "Manual stock"), milling)
        self.milling_manual.toggled.connect(self._set_milling_manual)
        form.addRow(self.milling_manual)
        self.milling_shape = QComboBox(milling)
        self.milling_shape.setObjectName("millingStockShapeCombo")
        self.milling_shape.addItem(QCoreApplication.translate("StockDialog", "Box"), "box")
        self.milling_shape.addItem(QCoreApplication.translate("StockDialog", "Cylinder"), "cylinder")
        self.milling_shape.currentIndexChanged.connect(self._milling_shape_changed)
        form.addRow(QCoreApplication.translate("StockDialog", "Stock shape"), self.milling_shape)
        self.milling_fields = {}
        for key, label in (
            ("x_minus", QCoreApplication.translate("StockDialog", "X- from WCS")),
            ("x_plus", QCoreApplication.translate("StockDialog", "X+ from WCS")),
            ("y_minus", QCoreApplication.translate("StockDialog", "Y- from WCS")),
            ("y_plus", QCoreApplication.translate("StockDialog", "Y+ from WCS")),
        ):
            self._add_milling_field(form, milling, self.milling_fields, key, label)
        self.milling_cylinder_fields = {}
        for key, label, minimum, maximum in (
            ("center_x", QCoreApplication.translate("StockDialog", "Center X from WCS"), -100000.0, 100000.0),
            ("center_y", QCoreApplication.translate("StockDialog", "Center Y from WCS"), -100000.0, 100000.0),
            ("diameter", QCoreApplication.translate("StockDialog", "Diameter"), 0.001, 200000.0),
        ):
            self._add_milling_field(
                form,
                milling,
                self.milling_cylinder_fields,
                key,
                label,
                prefix="Cylinder",
                minimum=minimum,
                maximum=maximum,
            )
        for key, label in (
            ("z_minus", QCoreApplication.translate("StockDialog", "Z- from WCS")),
            ("z_plus", QCoreApplication.translate("StockDialog", "Z+ from WCS")),
        ):
            self._add_milling_field(form, milling, self.milling_fields, key, label)
        self.milling_allowance = self._milling_length_spin(
            milling, "millingStockAllowanceSpin", minimum=0.0, maximum=10000.0
        )
        form.addRow(QCoreApplication.translate("StockDialog", "Automatic stock allowance"), self.milling_allowance)
        self._create_milling_accuracy(milling, form)
        self._milling_length_controls = (
            *self.milling_fields.values(),
            *self.milling_cylinder_fields.values(),
            self.milling_allowance,
        )
        register_length_spinboxes(self._milling_length_controls)
        self.milling_inches = QCheckBox(QCoreApplication.translate("StockDialog", "Inches"), milling)
        self.milling_inches.setObjectName("millingStockInchesCheck")
        self.milling_inches.toggled.connect(self._set_milling_units)
        form.addRow(self.milling_inches)
        self.milling_reset = QPushButton(QCoreApplication.translate("StockDialog", "Use automatic bounds"), milling)
        self.milling_reset.clicked.connect(self._milling_reset_to_auto)
        form.addRow(self.milling_reset)
        self._milling_box_xy = tuple(self.milling_fields[key] for key in ("x_minus", "x_plus", "y_minus", "y_plus"))
        tabs.addTab(milling, QCoreApplication.translate("StockDialog", "Milling"))
        root.addWidget(tabs)
        root.addWidget(self.ui.buttonBox)
        self.stock_tabs = tabs
        self._milling_shape_changed()
        self._set_milling_manual(self.milling_manual.isChecked())

    def _add_milling_field(
        self,
        form,
        parent,
        fields,
        key,
        label,
        *,
        prefix="",
        minimum=-100000.0,
        maximum=100000.0,
    ):
        spin = self._milling_length_spin(
            parent,
            "millingStock" + prefix + key.title().replace("_", "") + "Spin",
            minimum=minimum,
            maximum=maximum,
        )
        form.addRow(label, spin)
        fields[key] = spin
        return spin

    @staticmethod
    def _milling_length_spin(parent, object_name, *, minimum=-100000.0, maximum=100000.0):
        spin = QDoubleSpinBox(parent)
        spin.setObjectName(object_name)
        spin.setDecimals(3)
        spin.setRange(minimum, maximum)
        spin.setSuffix(" mm")
        return spin

    def _create_milling_accuracy(self, milling, form):
        self.milling_accuracy = QSlider(Qt.Orientation.Horizontal, milling)
        self.milling_accuracy.setObjectName("millingStockAccuracySlider")
        self.milling_accuracy.setRange(0, 4)
        self.milling_accuracy.setPageStep(1)
        self.milling_accuracy.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.milling_accuracy.setTickInterval(1)
        self.milling_accuracy.setToolTip(
            QCoreApplication.translate(
                "StockDialog", "Higher accuracy gives a finer stock model and uses more processing time."
            )
        )
        form.addRow(QCoreApplication.translate("StockDialog", "Accuracy"), self.milling_accuracy)

    def _set_milling_manual(self, enabled):
        for spin in (*self.milling_fields.values(), *self.milling_cylinder_fields.values()):
            spin.setEnabled(enabled)
        self.milling_shape.setEnabled(enabled)
        if not enabled:
            self._select_milling_shape(0)

    def _milling_shape_changed(self, _index=None):
        cylindrical = self.milling_shape.currentIndex() == 1
        for spin in self._milling_box_xy:
            self.milling_form.setRowVisible(spin, not cylindrical)
        for spin in self.milling_cylinder_fields.values():
            self.milling_form.setRowVisible(spin, cylindrical)

    def _select_milling_shape(self, index):
        previous = self.milling_shape.blockSignals(True)
        try:
            self.milling_shape.setCurrentIndex(1 if index == 1 else 0)
        finally:
            self.milling_shape.blockSignals(previous)
        self._milling_shape_changed()

    def _set_milling_box_values(self, values):
        for key, spin in self.milling_fields.items():
            set_metric_value(spin, values[key])

    def _set_milling_cylinder_values(self, values):
        for key, spin in self.milling_cylinder_fields.items():
            set_metric_value(spin, values[key])

    @staticmethod
    def _box_to_cylinder(box):
        diameter = max(0.001, min(box["x_plus"] - box["x_minus"], box["y_plus"] - box["y_minus"]))
        return {
            "center_x": (box["x_minus"] + box["x_plus"]) / 2.0,
            "center_y": (box["y_minus"] + box["y_plus"]) / 2.0,
            "diameter": diameter,
        }

    def _milling_reset_to_auto(self):
        self.milling_manual.setChecked(False)
        self._load_milling_values(force_auto=True)

    def _load_milling_values(self, *, force_auto=False):
        spec = self.window.millingStockDialogSpec(force_auto=force_auto)
        if spec is not None:
            ox, oy, oz = self.window.millingStockOrigin()
            box = {
                "x_minus": spec.x_min - ox,
                "x_plus": spec.x_max - ox,
                "y_minus": spec.y_min - oy,
                "y_plus": spec.y_max - oy,
                "z_minus": spec.z_min - oz,
                "z_plus": spec.z_max - oz,
            }
            self._set_milling_box_values(box)
            if spec.cylindrical:
                self._set_milling_cylinder_values(
                    {
                        "center_x": (spec.x_min + spec.x_max) / 2.0 - ox,
                        "center_y": (spec.y_min + spec.y_max) / 2.0 - oy,
                        "diameter": spec.x_max - spec.x_min,
                    }
                )
                self._select_milling_shape(1)
            else:
                self._set_milling_cylinder_values(self._box_to_cylinder(box))
                self._select_milling_shape(0)
        self.milling_manual.setChecked(False if force_auto else bool(getattr(self.window, "millingStockManual", False)))
        self._set_milling_manual(self.milling_manual.isChecked())
        set_metric_value(self.milling_allowance, float(getattr(self.window, "millingStockAllowance", 3.0)))
        self.milling_accuracy.setValue(int(getattr(self.window, "millingStockAccuracy", 2)))

    @staticmethod
    def _accuracy_index_for_resolution(resolution: float) -> int:
        return min(
            range(len(_ACCURACY_RESOLUTIONS)),
            key=lambda index: abs(_ACCURACY_RESOLUTIONS[index] - float(resolution)),
        )

    def resolution(self) -> float:
        return _ACCURACY_RESOLUTIONS[self.accuracy.value()]

    def _set_units(self, inches: bool):
        reset_pending = self._reset_turning_pending
        set_length_units(self._length_controls, bool(inches), suffix=True, context="StockDialog")
        self._reset_turning_pending = reset_pending

    def _set_milling_units(self, inches: bool):
        set_length_units(self._milling_length_controls, bool(inches), suffix=True, context="StockDialog")

    def showEvent(self, event):
        self._load_turning_values()
        self._reset_turning_pending = False
        self._load_milling_values()
        self._initial_values = {0: self._turning_values(), 1: self._milling_values()}
        self.stock_tabs.setCurrentIndex(0 if self.window.latheMode else 1)
        super().showEvent(event)

    def _load_turning_values(self, *, force_auto=False):
        self.enabled.setChecked(getattr(self.window, "stockEnabled", False))
        front_allowance = max(0.0, float(getattr(self.window, "turnStockFrontAllowance", 2.0)))
        suggestion = getattr(self.window, "_stock_auto_suggestion", None)
        use_auto = force_auto or not getattr(self.window, "_stock_manual_override", False)
        if use_auto and suggestion is not None:
            self._front_base_z = float(suggestion.front_z)
            set_metric_value(self.outer, max(0.01, float(suggestion.outer_diameter)))
            set_metric_value(self.inner, float(suggestion.inner_diameter))
            set_metric_value(self.length, max(0.01, float(suggestion.length) + front_allowance))
            set_metric_value(self.front_z, self._front_base_z + front_allowance)
        else:
            manual_front = float(
                getattr(
                    self.window,
                    "turnStockFrontZ",
                    getattr(self.window, "turnStockFrontAllowance", 2.0),
                )
            )
            self._front_base_z = manual_front - front_allowance
            set_metric_value(self.outer, getattr(self.window, "turnStockDiameter", 50.0))
            set_metric_value(self.inner, getattr(self.window, "turnStockInnerDiameter", 0.0))
            set_metric_value(self.length, getattr(self.window, "turnStockLength", 100.0))
            set_metric_value(self.front_z, manual_front)
        resolution = float(getattr(self.window, "turnStockResolution", 0.5))
        self.accuracy.setValue(self._accuracy_index_for_resolution(resolution))

    def _turning_value_changed(self, _value):
        self._reset_turning_pending = False

    def _reset_to_auto(self):
        self._load_turning_values(force_auto=True)
        self._reset_turning_pending = True

    def _milling_values(self):
        manual = self.milling_manual.isChecked()
        cylindrical = manual and self.milling_shape.currentIndex() == 1
        if cylindrical:
            center_x = metric_value(self.milling_cylinder_fields["center_x"])
            center_y = metric_value(self.milling_cylinder_fields["center_y"])
            radius = metric_value(self.milling_cylinder_fields["diameter"]) / 2.0
            values = {
                "x_minus": center_x - radius,
                "x_plus": center_x + radius,
                "y_minus": center_y - radius,
                "y_plus": center_y + radius,
                "z_minus": metric_value(self.milling_fields["z_minus"]),
                "z_plus": metric_value(self.milling_fields["z_plus"]),
            }
        else:
            values = {key: metric_value(spin) for key, spin in self.milling_fields.items()}
        values.update(
            manual=manual,
            allowance=metric_value(self.milling_allowance),
            resolution=self.window.millingStockResolution,
            accuracy=self.milling_accuracy.value(),
            cylindrical=cylindrical,
        )
        return values

    def _turning_values(self):
        front_z = metric_value(self.front_z)
        return {
            "enabled": self.enabled.isChecked(),
            "outer_diameter": metric_value(self.outer),
            "inner_diameter": metric_value(self.inner),
            "length": metric_value(self.length),
            "front_allowance": max(0.0, front_z - self._front_base_z),
            "front_z": front_z,
            "resolution": self.resolution(),
        }

    def _apply(self):
        tab = self.stock_tabs.currentIndex()
        values = self._milling_values() if tab == 1 else self._turning_values()
        try:
            if tab == 0 and self._reset_turning_pending:
                values["manual"] = False
                self.window.applyStockSettings(values)
            elif values != self._initial_values.get(tab):
                apply = self.window.applyMillingStockSettings if tab == 1 else self.window.applyStockSettings
                apply(values)
        except ValueError as exc:
            QMessageBox.warning(self, "Stock", str(exc))
            return
        self.accept()
