"""Interactive surface-paint prototype: ``python -m layerloom.paint_gui [model]``.

The source mesh owns face colors; the VTK scene is only a view. Paint strokes do
not split or repair geometry. Printable conversion is performed by paint_export.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
import sys
import threading
import time
import traceback

import numpy as np
import pyvista as pv
from pyvistaqt import QtInteractor
from qtpy import QtCore, QtGui, QtWidgets
import vtk

from . import file_dialogs
from .display_scale import OwnScreenPixels, fit_to_screen, start_qt
from .export_feedback import ExportResultDock, slicer_instruction
from .paint_model import PaintDocument
from .paint_export_control import DEFAULT_MEMORY_BUDGET_BYTES, ExportCancelled, estimate_export_resources
from .paint_io import load_paint_document, save_paint_document
from .palette_assignment import PALETTE_FILES, load_palette_entries
from .paint_selection import build_topology, select_area, select_color_region, select_surface
from .unique_rows import unique_rows


MODEL_FILTER = "Models and paint projects (*.llpaint *.3mf *.glb *.gltf *.stl *.obj *.ply);;All files (*)"


def _hex(rgb) -> str:
    return "#{:02X}{:02X}{:02X}".format(*(int(x) for x in rgb[:3]))


def _rgb(hx: str) -> np.ndarray:
    return np.array([int(hx[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.uint8)


def _text_on(rgb) -> str:
    """Black or white, whichever has more contrast on this color (WCAG 2)."""
    brightness = (np.asarray(rgb[:3]) / 255) ** 2.2 @ (0.2126, 0.7152, 0.0722)
    return "#111" if brightness > 0.179 else "#fff"


class ToolSettingsMenu(QtWidgets.QMenu):
    """Dismiss outside clicks without replaying them onto the model."""

    def mousePressEvent(self, event):
        if not self.rect().contains(event.pos()):
            # QMenu's default outside-press handling can reset NoMouseReplay
            # before closing. Accept the dismissal here so the native viewport
            # never receives a queued copy of this press after the popup hides.
            self.setAttribute(QtCore.Qt.WA_NoMouseReplay, True)
            self.close()
            event.accept()
            return
        super().mousePressEvent(event)


class PaintInteractor(OwnScreenPixels, QtInteractor):
    """Consume painting gestures while retaining right/middle camera gestures."""

    def __init__(self, owner, parent=None):
        # Camera gestures and edits already request renders. An idle timer also
        # redraws hidden tabs and keeps large models/GPU drivers busy needlessly.
        super().__init__(parent, auto_update=False)
        self.owner = owner
        self._painting = False
        self._selecting = False
        self._orbit_last = None
        self._dismissed_settings_press = False

    def finish_gesture(self):
        """Commit delivered paint when focus/mode changes interrupt a drag."""
        self._painting = False
        self._selecting = False
        self._orbit_last = None
        self._dismissed_settings_press = False
        owner = getattr(self, "owner", None)
        if owner is not None:
            owner.end_stroke()

    def focusOutEvent(self, event):
        self.finish_gesture()
        super().focusOutEvent(event)

    def hideEvent(self, event):
        self.finish_gesture()
        super().hideEvent(event)

    def mousePressEvent(self, event):
        if self._dismissed_settings_press:
            event.accept()
            return
        if self.owner.tool_settings_menu.isVisible():
            self.owner.tool_settings_menu.close()
            self._dismissed_settings_press = True
            event.accept()
            return
        if (event.button() == QtCore.Qt.RightButton or
                (event.button() == QtCore.Qt.LeftButton and event.modifiers() & QtCore.Qt.AltModifier)):
            self._orbit_last = event.pos()
            event.accept()
            return
        if (event.button() == QtCore.Qt.LeftButton and self.owner.tool != "Navigate"
                and not (event.modifiers() & QtCore.Qt.AltModifier)):
            if self.owner.tool in {"Area select", "Surface select", "Color region select"}:
                self._selecting = True
                self.owner.begin_selection(event.modifiers())
                self.owner.select_at(event.pos())
                event.accept()
                return
            self._painting = True
            self.owner.begin_stroke()
            self.owner.paint_at(event.pos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dismissed_settings_press:
            event.accept()
            return
        if self._orbit_last is not None:
            self._orbit_to(event.pos())
            event.accept()
            return
        if self._selecting:
            if self.owner.tool == "Area select":
                self.owner.select_at(event.pos())
            event.accept()
            return
        if self._painting:
            if self.owner.tool in {"Brush", "Erase"}:
                self.owner.paint_at(event.pos())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def _orbit_to(self, position):
        """Apply each delivered pointer position, including the release point."""
        delta = position - self._orbit_last
        self._orbit_last = position
        if delta.isNull():
            return
        self.camera.Azimuth(-float(delta.x()) * 0.4)
        self.camera.Elevation(float(delta.y()) * 0.4)
        self.camera.OrthogonalizeViewUp()
        self.renderer.ResetCameraClippingRange()
        self.render()

    def mouseReleaseEvent(self, event):
        if self._dismissed_settings_press:
            self._dismissed_settings_press = False
            event.accept()
            return
        if event.button() in (QtCore.Qt.LeftButton, QtCore.Qt.RightButton) and self._orbit_last is not None:
            self._orbit_to(event.pos())
            self._orbit_last = None
            event.accept()
            return
        if event.button() == QtCore.Qt.LeftButton and self._selecting:
            if self.owner.tool == "Area select":
                self.owner.select_at(event.pos())
            self._selecting = False
            event.accept()
            return
        if event.button() == QtCore.Qt.LeftButton and self._painting:
            if self.owner.tool in {"Brush", "Erase"}:
                self.owner.paint_at(event.pos())
            self._painting = False
            self.owner.end_stroke()
            event.accept()
            return
        super().mouseReleaseEvent(event)


def _open_paint_document(path, **options):
    document = load_paint_document(path, **options)
    if Path(path).suffix.lower() != ".llpaint":
        from .paint_model import center_document_on_plate
        center_document_on_plate(document)
    return document


class LoadWorker(QtCore.QObject):
    """Read CPU/file data only; the receiving GUI thread owns all VTK actors."""

    stage = QtCore.Signal(str)
    succeeded = QtCore.Signal(object)
    failed = QtCore.Signal(str)
    finished = QtCore.Signal()

    def __init__(self, path):
        super().__init__()
        self.path = str(path)

    @QtCore.Slot()
    def run(self):
        try:
            self.succeeded.emit(_open_paint_document(self.path, stage=self.stage.emit))
        except Exception as exc:
            traceback.print_exc()
            self.failed.emit(str(exc) or ("There was not enough memory to open this model."
                                         if isinstance(exc, MemoryError) else "The model could not be opened."))
        finally:
            self.finished.emit()


class ExportWorker(QtCore.QObject):
    progress = QtCore.Signal(int, int)
    stage = QtCore.Signal(str)
    succeeded = QtCore.Signal(object)
    cancelled = QtCore.Signal()
    failed = QtCore.Signal(str)
    finished = QtCore.Signal()

    def __init__(self, document, output, settings, cancel_event=None):
        super().__init__()
        self.document = document
        self.output = output
        self.settings = settings
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()

    @QtCore.Slot()
    def run(self):
        try:
            from .paint_export import export_painted_3mf
            report = export_painted_3mf(
                self.document, self.output, progress=self.progress.emit, stage=self.stage.emit,
                cancel_requested=self.cancel_event.is_set, **self.settings
            )
            report["export_format"] = "volumes"
            self.succeeded.emit(report)
        except ExportCancelled:
            self.cancelled.emit()
        except Exception as exc:
            traceback.print_exc()
            self.failed.emit(str(exc) or ("Not enough memory to finish this export. Increase sampling size or reduce model complexity."
                                         if isinstance(exc, MemoryError) else "The export failed unexpectedly."))
        finally:
            self.finished.emit()


class PaintWindow(QtWidgets.QMainWindow):
    """Face-based painting, durable projects and background printable export."""

    documentChanged = QtCore.Signal(object)
    paintChanged = QtCore.Signal()
    geometryChanged = QtCore.Signal()
    appearanceChanged = QtCore.Signal()
    exportCompleted = QtCore.Signal(object)
    loadingChanged = QtCore.Signal(bool)

    def __init__(self, path=None, *, document: PaintDocument | None = None, parent=None):
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WA_DeleteOnClose)
        fit_to_screen(self, 1250, 850)
        self.document = None
        self.project_path = None
        self.dirty = False
        self.save_count = 0
        self.tool = "Navigate"
        self.paint_rgba = np.array([0, 190, 220, 255], dtype=np.uint8)
        self._polys = {}
        self._actors = {}
        self._topology = {}
        self._locators = {}
        self._brush_pos = self._brush_stamp = None
        self._selection = {}
        self._selection_operation = "add"
        self._stroke = {}
        self._undo = []
        self._redo = []
        self._mapping = {}
        self._mapping_mode = "woven"
        self._loading = False
        self._load_thread = None
        self._load_worker = None
        self._load_result = None
        self._load_error = None
        self._load_stage_text = ""
        self._load_started = 0.0
        self._load_timer = QtCore.QTimer(self)
        self._load_timer.setInterval(250)
        self._load_timer.timeout.connect(self._refresh_load_status)
        self._export_thread = None
        self._export_worker = None
        self._export_cancel_event = None
        self.last_export_report = None
        self._build_ui()
        self._update_title()
        if document is not None:
            self.set_document(document)
        elif path:
            QtCore.QTimer.singleShot(0, lambda: self.start_open_path(path))

    def _build_ui(self):
        toolbar = self.addToolBar("Paint project")
        self.project_toolbar = toolbar
        toolbar.setMovable(False)
        self.open_action = toolbar.addAction("Open…", self.open_dialog)
        self.save_action = toolbar.addAction("Save paint…", self.save_dialog)
        file_menu = self.menuBar().addMenu("File")
        file_menu.addAction(self.open_action)
        file_menu.addAction(self.save_action)
        toolbar.addSeparator()
        self.undo_action = toolbar.addAction("Undo", self.undo)
        self.undo_action.setShortcut(QtGui.QKeySequence.Undo)
        self.redo_action = toolbar.addAction("Redo", self.redo)
        self.redo_action.setShortcut(QtGui.QKeySequence.Redo)
        toolbar.addSeparator()
        self.export_action = toolbar.addAction("Weave", self.export_dialog)
        file_menu.addAction(self.export_action)
        toolbar.addSeparator()
        toolbar.addAction("Fit view", self.fit_view)
        toolbar.addAction("Top", lambda: self.view("top"))
        toolbar.addAction("Front", lambda: self.view("front"))
        toolbar.addAction("Isometric", lambda: self.view("iso"))

        split = QtWidgets.QSplitter()
        split.setChildrenCollapsible(False)
        self.setCentralWidget(split)
        self.controls_scroll = QtWidgets.QScrollArea()
        self.controls_scroll.setObjectName("paintControlsScroll")
        self.controls_scroll.setWidgetResizable(True)
        self.controls_scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.controls_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.controls_scroll.setMinimumWidth(330)
        self.controls_scroll.setMaximumWidth(380)
        self.controls_panel = QtWidgets.QWidget()
        self.controls_panel.setObjectName("paintControls")
        layout = QtWidgets.QVBoxLayout(self.controls_panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(9)
        self.controls_scroll.setWidget(self.controls_panel)
        title = QtWidgets.QLabel("Paint")
        title.setStyleSheet("font-size: 18px; font-weight: 600;")
        layout.addWidget(title)
        self.model_label = QtWidgets.QLabel("Open a model to begin.")
        self.model_label.setWordWrap(True)
        self.model_label.setStyleSheet("font-size: 12px;")
        layout.addWidget(self.model_label)

        layout.addWidget(QtWidgets.QLabel("Tool"))
        tool_row = QtWidgets.QHBoxLayout()
        self.tool_combo = QtWidgets.QComboBox()
        self.tool_combo.setObjectName("paintTool")
        self.tool_combo.setAccessibleName("Paint tool")
        self.tool_combo.addItems(["Navigate", "Surface select", "Area select", "Color region select",
                                  "Brush", "Connected fill", "Object fill", "Erase"])
        self.tool_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.tool_combo.setMinimumContentsLength(14)
        self.tool_combo.currentTextChanged.connect(self._set_tool)
        tool_row.addWidget(self.tool_combo, 1)
        self.tool_settings_button = QtWidgets.QToolButton()
        self.tool_settings_button.setObjectName("paintToolSettings")
        self.tool_settings_button.setText("Settings…")
        self.tool_settings_button.setToolTip("Adjust the selected tool")
        self.tool_settings_button.setAccessibleName("Paint tool settings")
        self.tool_settings_button.clicked.connect(self._show_tool_settings)
        tool_row.addWidget(self.tool_settings_button)
        layout.addLayout(tool_row)
        self.settings_summary = QtWidgets.QLabel()
        self.settings_summary.setWordWrap(True)
        self.settings_summary.setStyleSheet("font-size: 12px;")
        layout.addWidget(self.settings_summary)
        self._build_tool_settings()

        layout.addWidget(QtWidgets.QLabel("Paint color"))
        self.color_button = QtWidgets.QPushButton()
        self.color_button.setObjectName("paintColor")
        self.color_button.setAccessibleName("Choose paint color")
        self.color_button.clicked.connect(self.choose_color)
        layout.addWidget(self.color_button)
        quick = QtWidgets.QHBoxLayout()
        for name, color in [("Cyan", "#00FFFF"), ("Magenta", "#FF00FF"), ("Yellow", "#FFFF00"),
                            ("White", "#FFFFFF"), ("Black", "#202020"), ("Red", "#FF4040")]:
            button = QtWidgets.QPushButton()
            button.setFixedSize(30, 25)
            button.setToolTip(f"{name} · {color}")
            button.setAccessibleName(f"Paint {name.lower()}")
            button.setStyleSheet(f"background: {color}; border: 1px solid #777;")
            button.clicked.connect(lambda _checked=False, hx=color: self.set_paint_color(hx))
            quick.addWidget(button)
        quick.addStretch()
        layout.addLayout(quick)

        self.selection_label = QtWidgets.QLabel("No faces selected")
        self.selection_label.setWordWrap(True)
        layout.addWidget(self.selection_label)
        selection_row = QtWidgets.QHBoxLayout()
        self.apply_selection_button = QtWidgets.QPushButton("Apply paint")
        self.apply_selection_button.setObjectName("applySelectedPaint")
        self.apply_selection_button.clicked.connect(self.paint_selection)
        self.clear_selection_button = QtWidgets.QPushButton("Clear")
        self.clear_selection_button.setObjectName("clearPaintSelection")
        self.clear_selection_button.setAccessibleName("Clear paint selection")
        self.clear_selection_button.setToolTip("Clear the highlighted selection")
        self.clear_selection_button.clicked.connect(self.clear_selection)
        selection_row.addWidget(self.apply_selection_button, 1)
        selection_row.addWidget(self.clear_selection_button)
        layout.addLayout(selection_row)
        self.tool_hint = QtWidgets.QLabel()
        self.tool_hint.setWordWrap(True)
        self.tool_hint.setStyleSheet("font-size: 12px;")
        layout.addWidget(self.tool_hint)
        paint_help = QtWidgets.QLabel(
            "Yellow highlights are selections, not paint. Weave converts applied colors "
            "into filament layers, using the nearest surface color through the interior.")
        paint_help.setObjectName("paintWeaveHelp")
        paint_help.setWordWrap(True)
        layout.addWidget(paint_help)
        self.camera_hint = camera_hint = QtWidgets.QLabel()
        camera_hint.setWordWrap(True)
        camera_hint.setStyleSheet("font-size: 12px;")

        self.mapping_toggle = QtWidgets.QToolButton()
        self.mapping_toggle.setObjectName("paintMappingToggle")
        self.mapping_toggle.setText("Color mapping")
        self.mapping_toggle.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        self.mapping_toggle.setArrowType(QtCore.Qt.RightArrow)
        self.mapping_toggle.setCheckable(True)
        self.mapping_toggle.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        self.mapping_toggle.toggled.connect(self._set_mapping_expanded)
        layout.addSpacing(6)
        layout.addWidget(self.mapping_toggle)
        self.mapping_label = QtWidgets.QLabel("Woven colors · assign a palette before export.")
        self.mapping_label.setWordWrap(True)
        self.mapping_label.setStyleSheet("font-size: 12px;")
        layout.addWidget(self.mapping_label)
        self.mapping_section = QtWidgets.QWidget()
        mapping_layout = QtWidgets.QVBoxLayout(self.mapping_section)
        mapping_layout.setContentsMargins(0, 0, 0, 0)
        self.palette_combo = QtWidgets.QComboBox()
        self.palette_combo.setObjectName("paintPalette")
        self.palette_combo.setAccessibleName("Print palette")
        self.palette_combo.addItems(list(PALETTE_FILES))
        self.palette_combo.setCurrentText("Normal")
        self.palette_combo.currentTextChanged.connect(self._palette_changed)
        mapping_layout.addWidget(self.palette_combo)
        self.mapping_mode_combo = QtWidgets.QComboBox()
        self.mapping_mode_combo.setObjectName("paintMappingMode")
        self.mapping_mode_combo.setAccessibleName("Printable color mode")
        self.mapping_mode_combo.addItem("Woven apparent colors", "woven")
        self.mapping_mode_combo.addItem("Direct physical filament colors", "direct")
        self.mapping_mode_combo.addItem("Exact colors — one material each", "source")
        self.mapping_mode_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.mapping_mode_combo.setMinimumContentsLength(18)
        self.mapping_mode_combo.currentIndexChanged.connect(self._palette_changed)
        mapping_layout.addWidget(self.mapping_mode_combo)
        self.map_button = QtWidgets.QPushButton("Assign colors to palette")
        self.map_button.setObjectName("assignPaintPalette")
        self.map_button.clicked.connect(self.assign_colors)
        mapping_layout.addWidget(self.map_button)
        self.preview_mapping = QtWidgets.QCheckBox("Preview mapped colors")
        self.preview_mapping.toggled.connect(self._mapping_preview_changed)
        mapping_layout.addWidget(self.preview_mapping)
        self.mapping_table = QtWidgets.QTableWidget(0, 3)
        self.mapping_table.setHorizontalHeaderLabels(["Paint", "Mapped", "Recipe"])
        self.mapping_table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        self.mapping_table.verticalHeader().hide()
        self.mapping_table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.mapping_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.mapping_table.setMinimumHeight(140)
        self.mapping_table.setMaximumHeight(190)
        self.mapping_table.cellClicked.connect(self._mapping_color_clicked)
        mapping_layout.addWidget(self.mapping_table)
        layout.addWidget(self.mapping_section)
        self.mapping_section.hide()
        layout.addStretch(1)
        layout.addWidget(camera_hint)

        split.addWidget(self.controls_scroll)
        self.plotter = PaintInteractor(self, split)
        self.plotter.setObjectName("paintViewport")
        split.addWidget(self.plotter)
        split.setSizes([350, 950])
        self.plotter.set_background("#222831")
        self.plotter.show_axes()
        self.progress = QtWidgets.QProgressBar()
        self.progress.setMaximumWidth(240)
        self.progress.hide()
        self.statusBar().addPermanentWidget(self.progress)
        self.export_cancel_button = QtWidgets.QPushButton("Cancel export")
        self.export_cancel_button.setObjectName("cancelGeometryExport")
        self.export_cancel_button.setToolTip("Stop at the next safe point; a running geometry operation may take time.")
        self.export_cancel_button.clicked.connect(self.cancel_export)
        self.export_cancel_button.hide()
        self.statusBar().addPermanentWidget(self.export_cancel_button)
        self.statusBar().showMessage("Open a painted model or a mesh to begin.")
        self.set_paint_color(_hex(self.paint_rgba))
        self._sync_mapping_controls()
        self._set_tool(self.tool_combo.currentText())
        self._update_actions()

    def _build_tool_settings(self):
        self.tool_settings_menu = ToolSettingsMenu(self)
        self.tool_settings_menu.setObjectName("paintToolSettingsPopover")
        self.tool_settings_menu.setAttribute(QtCore.Qt.WA_NoMouseReplay, True)
        content = QtWidgets.QWidget()
        content.setMinimumWidth(275)
        layout = QtWidgets.QVBoxLayout(content)
        layout.setContentsMargins(12, 10, 12, 10)
        self.settings_title = QtWidgets.QLabel("Tool settings")
        self.settings_title.setStyleSheet("font-weight: 600;")
        layout.addWidget(self.settings_title)
        self._radius_settings = QtWidgets.QWidget()
        radius_form = QtWidgets.QFormLayout(self._radius_settings)
        radius_form.setContentsMargins(0, 0, 0, 0)
        self.radius_spin = QtWidgets.QDoubleSpinBox()
        self.radius_spin.setObjectName("paintRadius")
        self.radius_spin.setAccessibleName("Brush radius")
        self.radius_spin.setRange(0.001, 100000)
        self.radius_spin.setDecimals(3)
        self.radius_spin.setValue(2.0)
        self.radius_spin.setSuffix(" mm")
        self.radius_spin.valueChanged.connect(self._update_tool_settings)
        radius_form.addRow("Radius", self.radius_spin)
        layout.addWidget(self._radius_settings)
        self._surface_settings = QtWidgets.QWidget()
        surface_form = QtWidgets.QFormLayout(self._surface_settings)
        surface_form.setContentsMargins(0, 0, 0, 0)
        self.edge_angle_spin = QtWidgets.QDoubleSpinBox()
        self.edge_angle_spin.setObjectName("surfaceEdgeAngle")
        self.edge_angle_spin.setAccessibleName("Surface edge angle")
        self.edge_angle_spin.setRange(0, 180)
        self.edge_angle_spin.setValue(35)
        self.edge_angle_spin.setSuffix("°")
        self.edge_angle_spin.setToolTip("Stop at a crease greater than this angle. Select the surface again after changing it.")
        self.edge_angle_spin.valueChanged.connect(self._update_tool_settings)
        surface_form.addRow("Edge angle", self.edge_angle_spin)
        self.seed_angle_spin = QtWidgets.QDoubleSpinBox()
        self.seed_angle_spin.setObjectName("surfaceNormalSpan")
        self.seed_angle_spin.setAccessibleName("Surface span")
        self.seed_angle_spin.setRange(0, 89)
        self.seed_angle_spin.setValue(60)
        self.seed_angle_spin.setSuffix("°")
        self.seed_angle_spin.setToolTip("Limit how far selection follows a curved surface away from the picked face.")
        self.seed_angle_spin.valueChanged.connect(self._update_tool_settings)
        surface_form.addRow("Surface span", self.seed_angle_spin)
        layout.addWidget(self._surface_settings)
        note = QtWidgets.QLabel("Select again to use changed settings. Esc closes this panel.")
        note.setWordWrap(True)
        note.setMaximumWidth(280)
        layout.addWidget(note)
        action = QtWidgets.QWidgetAction(self.tool_settings_menu)
        action.setDefaultWidget(content)
        self.tool_settings_menu.addAction(action)
        self.tool_settings_menu.aboutToHide.connect(self._tool_settings_hidden)

    def _tool_settings_hidden(self):
        self.tool_settings_button.setFocus(QtCore.Qt.PopupFocusReason)

    def _show_tool_settings(self):
        if not self.tool_settings_button.isEnabled():
            return
        self._update_tool_settings()
        self.tool_settings_menu.popup(self.tool_settings_button.mapToGlobal(
            QtCore.QPoint(0, self.tool_settings_button.height())))
        spin = self.edge_angle_spin if self.tool == "Surface select" else self.radius_spin
        spin.setFocus(QtCore.Qt.PopupFocusReason)

    def _update_tool_settings(self, *_args):
        # Signals can fire while the controls themselves are being constructed.
        if not hasattr(self, "seed_angle_spin"):
            return
        radius = self.tool in {"Brush", "Erase", "Area select"}
        surface = self.tool == "Surface select"
        self._radius_settings.setVisible(radius)
        self._surface_settings.setVisible(surface)
        self.radius_spin.setEnabled(radius)
        self.edge_angle_spin.setEnabled(surface)
        self.seed_angle_spin.setEnabled(surface)
        self.tool_settings_button.setEnabled(radius or surface)
        self.settings_title.setText(f"{self.tool} settings")
        if surface:
            text = f"Edges {self.edge_angle_spin.value():g}° · span {self.seed_angle_spin.value():g}°"
        elif radius:
            text = f"Radius {self.radius_spin.value():g} mm"
        else:
            text = ""
            self.tool_settings_menu.close()
        self.settings_summary.setText(text)
        self.settings_summary.setVisible(bool(text))

    def _set_mapping_expanded(self, expanded):
        self.mapping_section.setVisible(expanded)
        self.mapping_toggle.setArrowType(QtCore.Qt.DownArrow if expanded else QtCore.Qt.RightArrow)

    def _set_tool(self, tool):
        self.end_stroke()
        self.tool = tool
        self.plotter.setCursor(QtCore.Qt.ArrowCursor if tool == "Navigate" else QtCore.Qt.CrossCursor)
        self._update_tool_settings()
        hints = {
            "Navigate": "Drag to orbit the model without changing paint.",
            "Surface select": "Click a surface, then Apply paint. Shift adds; Ctrl removes.",
            "Area select": "Drag an area, then Apply paint. Shift adds; Ctrl removes.",
            "Color region select": "Select a connected color region, including hidden faces, then Apply paint.",
            "Brush": "Drag to paint inside the brush radius.",
            "Connected fill": "Click to repaint a connected color region, including hidden faces.",
            "Object fill": "Click to repaint the entire object.",
            "Erase": "Drag to restore imported colors inside the brush radius.",
        }
        self.tool_hint.setText(hints[tool])
        left = ("Left-click selects; Apply paint colors the selection" if "select" in tool
                else "Left-drag rotates" if tool == "Navigate"
                else "Left-click restores original paint" if tool == "Erase"
                else "Left-click / drag applies paint")
        navigation = f"Right-click drag to rotate · {left} · Scroll to zoom"
        self.camera_hint.setText(navigation)
        self.statusBar().showMessage(navigation)

    def set_paint_color(self, hx):
        self.paint_rgba = np.append(_rgb(hx), np.uint8(255)).astype(np.uint8)
        self.color_button.setText(hx.upper())
        # Without a border, Qt would lighten the color like a raised button.
        self.color_button.setStyleSheet(
            f"background: {hx}; color: {_text_on(self.paint_rgba)}; padding: 5px;"
            "border: 1px solid #777; border-radius: 4px;")

    def choose_color(self):
        color = QtWidgets.QColorDialog.getColor(QtGui.QColor(_hex(self.paint_rgba)), self, "Paint color")
        if color.isValid():
            self.set_paint_color(color.name())

    def _confirm_discard(self):
        self.end_stroke()
        if not self.dirty:
            return True
        answer = QtWidgets.QMessageBox.question(
            self, "Unsaved paint", "Save your paint changes before continuing?",
            QtWidgets.QMessageBox.Save | QtWidgets.QMessageBox.Discard | QtWidgets.QMessageBox.Cancel,
            QtWidgets.QMessageBox.Save,
        )
        if answer == QtWidgets.QMessageBox.Cancel:
            return False
        return self.save_dialog() if answer == QtWidgets.QMessageBox.Save else True

    def open_dialog(self):
        if self._loading or self._export_thread is not None:
            return
        if not self._confirm_discard():
            return
        path, _ = file_dialogs.get_open_file_name(self, "Open model or paint project", "", MODEL_FILTER)
        if path:
            self.start_open_path(path)

    def start_open_path(self, path):
        """Start a user-facing load without blocking the Qt event loop.

        True means accepted, not completed. Keep open_path for callers that
        need a synchronous result (scripts and fixtures).
        """
        if self._loading or self._export_thread is not None:
            return False
        self.end_stroke()
        self._loading = True
        self._load_path = str(path)
        self._load_result = self._load_error = None
        self._load_started = time.monotonic()
        self._load_stage_text = f"Reading {Path(path).name}…"
        self._load_enabled_state = self.centralWidget().isEnabled()
        self.centralWidget().setEnabled(False)
        self._update_actions()
        self.progress.setRange(0, 0)
        self.progress.show()
        self._refresh_load_status()
        self._load_timer.start()
        self.loadingChanged.emit(True)
        thread = QtCore.QThread(self)
        worker = LoadWorker(path)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.stage.connect(self._load_stage)
        worker.succeeded.connect(self._load_succeeded)
        worker.failed.connect(self._load_failed)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._load_finished)
        thread.finished.connect(thread.deleteLater)
        self._load_thread, self._load_worker = thread, worker
        thread.start()
        return True

    @QtCore.Slot(str)
    def _load_stage(self, message):
        if self._loading:
            self._load_stage_text = message
            self._refresh_load_status()

    def _refresh_load_status(self):
        if self._loading:
            elapsed = time.monotonic() - self._load_started
            self.statusBar().showMessage(f"{self._load_stage_text}  ·  {elapsed:.0f}s elapsed")

    @QtCore.Slot(object)
    def _load_succeeded(self, document):
        self._load_result = document

    @QtCore.Slot(str)
    def _load_failed(self, message):
        self._load_error = message

    @QtCore.Slot()
    def _load_finished(self):
        self._load_thread = self._load_worker = None
        self._load_stage("Preparing 3D view…")
        # Let the stage label paint before uploading the scene on the GUI thread.
        QtCore.QTimer.singleShot(0, self._install_loaded_document)

    def _install_loaded_document(self):
        try:
            if self._load_error is not None:
                raise RuntimeError(self._load_error)
            self.set_document(self._load_result)
            self._report_opened(self._load_result, self._load_path,
                                elapsed=time.monotonic() - self._load_started)
        except Exception as exc:
            traceback.print_exc()
            self._load_timer.stop()
            self.statusBar().showMessage(f"Could not open {Path(self._load_path).name}.")
            QtWidgets.QMessageBox.critical(self, "Open failed", str(exc))
        finally:
            self._load_result = self._load_error = None
            self._load_timer.stop()
            self._loading = False
            self.progress.hide()
            self.centralWidget().setEnabled(self._load_enabled_state)
            self._update_actions()
            self.loadingChanged.emit(False)

    def _report_opened(self, document, path, *, elapsed=None):
        self.project_path = str(path) if Path(path).suffix.lower() == ".llpaint" else None
        self._update_title()
        message = f"Opened {Path(path).name}"
        if elapsed is not None:
            faces = sum(len(mesh.faces) for mesh in document.meshes)
            message += f" · {len(document.meshes):,} parts · {faces:,} faces · {elapsed:.1f}s"
        warnings = document.metadata.get("warnings", [])
        if isinstance(warnings, str):
            warnings = [warnings]
        if isinstance(warnings, (list, tuple)) and warnings:
            message += " · " + " · ".join(str(w) for w in warnings[:3])
        self.statusBar().showMessage(message)

    def open_path(self, path):
        """Blocking programmatic load; interactive actions use start_open_path."""
        if self._loading or self._export_thread is not None:
            return False
        logging.getLogger('layerloom.model').info('Opening model: %s', path)
        self.statusBar().showMessage(f"Reading {Path(path).name}…")
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)
        QtWidgets.QApplication.processEvents()
        try:
            document = _open_paint_document(str(path))
            self.set_document(document)
            self._report_opened(document, path)
            return True
        except Exception as exc:
            logging.getLogger('layerloom.model').exception('Model import failed: %s', path)
            traceback.print_exc()
            QtWidgets.QMessageBox.critical(self, "Open failed", str(exc))
            return False
        finally:
            QtWidgets.QApplication.restoreOverrideCursor()

    def set_document(self, document):
        if hasattr(self, "export_result_dock"):
            self.export_result_dock.hide()
        document.validate()
        # Prepare VTK data before replacing the current project and its history.
        # Invalid mesh/array input must leave the existing edit session intact.
        prepared = {}
        for index, mesh in enumerate(document.meshes):
            cells = np.column_stack([np.full(len(mesh.faces), 3), mesh.faces]).ravel()
            poly = pv.PolyData(mesh.vertices.copy(), cells)
            poly.cell_data["paint_rgba"] = mesh.face_rgba.copy()
            poly.cell_data["source_face_id"] = np.arange(len(mesh.faces), dtype=np.int64)
            prepared[index] = poly
        palette = document.metadata.get("paint_palette", "Normal")
        if not isinstance(palette, str) or palette not in PALETTE_FILES:
            palette = "Normal"
        mode = document.metadata.get("paint_mapping_mode", "woven")
        if not isinstance(mode, str) or mode not in {"woven", "direct", "source"}:
            mode = "woven"
        self.document = document
        self.project_path = None
        self.suggested_output_directory = None
        self.dirty = False
        self._undo.clear()
        self._redo.clear()
        self._stroke.clear()
        self._topology.clear()
        self._locators.clear()
        self._selection.clear()
        self._mapping.clear()
        self._polys.clear()
        self._actors.clear()
        self.mapping_table.setRowCount(0)
        self.preview_mapping.setChecked(False)
        self.plotter.clear()
        self.plotter.enable_lightkit()
        self.plotter.show_axes()
        for index in prepared:
            poly = prepared[index]
            actor = self.plotter.add_mesh(
                poly, scalars="paint_rgba", rgba=True, preference="cell", name=f"paint_{index}",
                show_scalar_bar=False, smooth_shading=False, ambient=0.4, diffuse=0.6,
                specular=0.0, pickable=True, reset_camera=False, render=False,
            )
            self._polys[index] = poly
            self._actors[index] = actor
        size = self._update_model_label()
        self.radius_spin.setValue(max(float(size.max()) / 30.0, 0.01))
        blocker = QtCore.QSignalBlocker(self.palette_combo)
        self.palette_combo.setCurrentText(palette)
        del blocker
        blocker = QtCore.QSignalBlocker(self.mapping_mode_combo)
        self.mapping_mode_combo.setCurrentIndex(max(0, self.mapping_mode_combo.findData(mode)))
        del blocker
        self._mapping_mode = self.mapping_mode_combo.currentData()
        self._sync_mapping_controls()
        self._restore_saved_mapping()
        self.fit_view()
        self._update_actions()
        self._update_title()
        self.documentChanged.emit(document)

    def _update_model_label(self):
        document = self.document
        size = (np.max([m.vertices.max(axis=0) for m in document.meshes], axis=0)
                - np.min([m.vertices.min(axis=0) for m in document.meshes], axis=0))
        face_count = sum(len(m.faces) for m in document.meshes)
        self.model_label.setText(
            f"{Path(document.source_path).name if document.source_path else 'Paint project'}\n"
            f"{len(document.meshes)} part(s) · {face_count:,} faces\n"
            f"{size[0]:.1f} × {size[1]:.1f} × {size[2]:.1f} mm"
        )
        return size

    def refresh_geometry(self, *, mark_dirty=True, reset_camera=False):
        """Refresh a shared placement without replacing the editable document.

        The caller may update vertices only. Face identity, paint history,
        selection, recipes and the current project path survive the placement.
        """
        if self.document is None:
            return False
        self.document.validate()
        changed = []
        for index, mesh in enumerate(self.document.meshes):
            poly = self._polys.get(index)
            if (poly is None or poly.n_points != len(mesh.vertices)
                    or poly.n_cells != len(mesh.faces)
                    or not np.array_equal(poly.faces.reshape(-1, 4)[:, 1:], mesh.faces)):
                raise ValueError("Placement refresh must preserve mesh topology and face order")
            if not np.array_equal(poly.points, mesh.vertices):
                changed.append(index)
        if not changed:
            return False
        self.end_stroke()
        for index in changed:
            poly = self._polys[index]
            poly.points = self.document.meshes[index].vertices.copy()
            # Explicit normals from a previous consumer are stale after rotation.
            for attributes in (poly.point_data, poly.cell_data):
                if "Normals" in attributes:
                    del attributes["Normals"]
            poly.Modified()
        self._topology.clear()
        self._locators.clear()
        self._update_model_label()
        if mark_dirty:
            self.dirty = True
        if reset_camera:
            self.plotter.reset_camera()
        self.plotter.reset_camera_clipping_range()
        if self.isVisible():
            self.plotter.render()
        self._update_title()
        self.geometryChanged.emit()
        return True

    def fill_mesh(self, index, rgba):
        """Apply a whole-part color as one undoable edit, retaining brush color."""
        if self.document is None:
            return False
        color = np.asarray(rgba)
        if (color.shape != (4,) or not np.isfinite(color).all()
                or np.any(color < 0) or np.any(color > 255)
                or np.any(color != np.floor(color))):
            raise ValueError("Part paint must contain four integer RGBA values from 0 to 255")
        color = color.astype(np.uint8)
        self.end_stroke()
        mesh = self.document.meshes[index]
        ids = np.flatnonzero(np.any(mesh.face_rgba != color, axis=1))
        if not len(ids):
            return False
        before = mesh.face_rgba[ids].copy()
        mesh.face_rgba[ids] = color
        self._undo.append({index: (ids, before, mesh.face_rgba[ids].copy())})
        self._redo.clear()
        self._after_edit()
        return True

    def fit_view(self):
        self.plotter.view_isometric()
        self.plotter.reset_camera()
        self.plotter.render()

    def view(self, direction):
        if direction == "top":
            self.plotter.view_xy()
        elif direction == "front":
            self.plotter.view_xz()
        else:
            self.plotter.view_isometric()
        self.plotter.render()

    def _mesh_locator(self, index):
        """Finds the triangle on a line without testing them all."""
        if index not in self._locators:
            # Without the colors, as each change to them would start the search tree afresh.
            shape = self._polys[index].copy(deep=False)
            shape.clear_data()
            locator = vtk.vtkCellLocator()
            locator.SetDataSet(shape)
            locator.BuildLocator()
            self._locators[index] = locator
        return self._locators[index]

    def pick_at(self, pos):
        """Part, triangle and point exactly under a position in the 3D view, or None."""
        pos = QtCore.QPointF(pos)
        # A drag may leave the view, but must not change what lies out of sight.
        if self.document is None or not QtCore.QRectF(self.plotter.rect()).contains(pos):
            return None
        ratio, renderer = float(self.plotter.devicePixelRatioF()), self.plotter.renderer
        line = []
        for depth in (0.0, 1.0):
            renderer.SetDisplayPoint(pos.x() * ratio, (self.plotter.height() - pos.y() - 1) * ratio, depth)
            renderer.DisplayToWorld()
            world = np.asarray(renderer.GetWorldPoint())
            if world[3] == 0:
                return None
            line.append(world[:3] / world[3])
        # Just enough that no line slips between two triangles along their edge.
        tolerance = 1e-9 * float(np.linalg.norm(line[1] - line[0]))
        found, nearest = None, np.inf
        for index in self._polys:
            distance, point, face = vtk.mutable(0.0), [0.0] * 3, vtk.mutable(0)
            if (self._mesh_locator(index).IntersectWithLine(
                    *line, tolerance, distance, point, [0.0] * 3, vtk.mutable(0), face)
                    and float(distance) < nearest):
                found, nearest = (index, int(face), np.array(point)), float(distance)
        return found

    def _mesh_topology(self, index):
        if index not in self._topology:
            mesh = self.document.meshes[index]
            self._topology[index] = build_topology(mesh.vertices, mesh.faces)
        return self._topology[index]

    def affected_faces(self, index, seed, point):
        mesh = self.document.meshes[index]
        if self.tool == "Object fill":
            return np.arange(len(mesh.faces), dtype=np.int64)
        topology = self._mesh_topology(index)
        if self.tool == "Surface select":
            return select_surface(topology, seed, edge_angle=self.edge_angle_spin.value(),
                                  seed_angle=self.seed_angle_spin.value())
        if self.tool in {"Connected fill", "Color region select"}:
            return select_color_region(topology, seed, mesh.face_rgba)
        return select_area(topology, seed, point, self.radius_spin.value())

    def brush_to(self, pos):
        """Triangles of each part under the brush since the last pointer position.

        The mouse reports a fast stroke only at a few positions, often further
        apart than the brush is wide. Follow the straight line between them.
        """
        start = QtCore.QPointF(pos if self._brush_pos is None else self._brush_pos)
        way = QtCore.QPointF(pos) - start
        steps = max(1, round(max(abs(way.x()), abs(way.y()))))
        self._brush_pos = pos
        found = {}
        for step in range(1, steps + 1):
            hit = self.pick_at(start + way * (step / steps))
            if hit is None:
                continue
            index, seed, point = hit
            if step < steps and self._brush_stamp is not None:
                part, center, faces = self._brush_stamp
                if (part == index and np.linalg.norm(point - center) < 0.5 * self.radius_spin.value()
                        and np.any(faces == seed)):
                    continue
            faces = self.affected_faces(index, seed, point)
            self._brush_stamp = index, point, faces
            found.setdefault(index, []).append(faces)
        return {index: np.unique(np.concatenate(faces)) for index, faces in found.items()}

    def begin_selection(self, modifiers=QtCore.Qt.NoModifier):
        self.end_stroke()
        self._brush_pos = self._brush_stamp = None
        if modifiers & QtCore.Qt.ControlModifier:
            self._selection_operation = "subtract"
        else:
            self._selection_operation = "add"
            if not modifiers & QtCore.Qt.ShiftModifier:
                self.clear_selection()

    def select_at(self, pos):
        if self.tool == "Area select":
            found = self.brush_to(pos)
        else:
            hit = self.pick_at(pos)
            found = {} if hit is None else {hit[0]: self.affected_faces(*hit)}
        if not found:
            return
        for index, faces in found.items():
            mesh = self.document.meshes[index]
            selection = self._selection.setdefault(index, np.zeros(len(mesh.faces), dtype=bool))
            selection[faces] = self._selection_operation != "subtract"
            self._update_mesh_colors(index)
        self._update_selection_controls()
        self.plotter.render()

    def _update_selection_controls(self):
        count = sum(int(mask.sum()) for mask in self._selection.values())
        self.selection_label.setText(f"{count:,} faces selected" if count else "No faces selected")
        self.apply_selection_button.setEnabled(bool(count))
        self.clear_selection_button.setEnabled(bool(count))

    def clear_selection(self):
        indices = list(self._selection)
        self._selection.clear()
        for index in indices:
            if index in self._polys:
                self._update_mesh_colors(index)
        self._update_selection_controls()
        self.plotter.render()

    def paint_selection(self):
        if self.document is None:
            return
        self.begin_stroke()
        count = 0
        for index, mask in self._selection.items():
            ids = np.flatnonzero(mask)
            count += len(ids)
            self.apply_faces(index, ids)
        self.end_stroke()
        self.clear_selection()
        self.statusBar().showMessage(f"Applied paint to {count:,} selected faces.")

    def begin_stroke(self):
        self.end_stroke()
        self._stroke = {}
        self._brush_pos = self._brush_stamp = None

    def paint_at(self, pos):
        for index, faces in self.brush_to(pos).items():
            self.apply_faces(index, faces, erase=self.tool == "Erase")

    def apply_faces(self, index, face_ids, *, erase=False):
        """Apply one stroke sample; used by pointer handling and focused tests."""
        if self.document is None:
            return
        mesh = self.document.meshes[index]
        face_ids = np.asarray(face_ids, dtype=np.int64)
        replacement = mesh.source_rgba[face_ids] if erase else np.tile(self.paint_rgba, (len(face_ids), 1))
        changed = np.any(mesh.face_rgba[face_ids] != replacement, axis=1)
        face_ids, replacement = face_ids[changed], replacement[changed]
        before = self._stroke.setdefault(index, {})
        for face in face_ids:
            before.setdefault(int(face), mesh.face_rgba[face].copy())
        mesh.face_rgba[face_ids] = replacement
        if len(face_ids):
            self._update_mesh_colors(index, mapped=False)
            self.plotter.render()

    def end_stroke(self):
        if self.document is None or not self._stroke:
            return
        command = {}
        for index, before in self._stroke.items():
            if before:
                ids = np.asarray(list(before), dtype=np.int64)
                command[index] = (ids, np.asarray(list(before.values())), self.document.meshes[index].face_rgba[ids].copy())
        self._stroke = {}
        if command:
            self._undo.append(command)
            self._redo.clear()
            self._after_edit()

    def undo(self):
        self.end_stroke()
        if self._undo:
            command = self._undo.pop()
            for index, (ids, before, _after) in command.items():
                self.document.meshes[index].face_rgba[ids] = before
            self._redo.append(command)
            self._after_edit()

    def redo(self):
        self.end_stroke()
        if self._redo:
            command = self._redo.pop()
            for index, (ids, _before, after) in command.items():
                self.document.meshes[index].face_rgba[ids] = after
            self._undo.append(command)
            self._after_edit()

    def _after_edit(self):
        self.dirty = True
        self._mapping = {}
        self.document.metadata.pop("paint_mapping", None)
        self.mapping_table.setRowCount(0)
        self.mapping_label.setText("Paint changed. Assign colors to refresh the mapping.")
        self.preview_mapping.setChecked(False)
        for index in self._polys:
            self._update_mesh_colors(index, mapped=False)
        self.plotter.render()
        self._update_actions()
        self._update_title()
        self.paintChanged.emit()

    def display_mesh_colors(self, index, *, mapped=None, include_selection=True):
        """One color projection for both views; selection tint belongs to Paint."""
        mesh = self.document.meshes[index]
        colors = mesh.face_rgba.copy()
        if mapped is None:
            mapped = self.preview_mapping.isChecked()
        if mapped and self._mapping:
            unique, inverse = unique_rows(colors[:, :3])
            targets = np.array([_rgb(self._mapping[_hex(rgb)]["hex"]) if _hex(rgb) in self._mapping else rgb
                                for rgb in unique], dtype=np.uint8)
            colors[:, :3] = targets[inverse]
        selected = self._selection.get(index) if include_selection else None
        if selected is not None and selected.any():
            colors[selected, :3] = (colors[selected, :3].astype(float) * .4
                                    + np.array([255, 215, 50]) * .6).astype(np.uint8)
            colors[selected, 3] = 255
        return colors

    def _update_mesh_colors(self, index, *, mapped=None):
        colors = self.display_mesh_colors(index, mapped=mapped)
        self._polys[index].cell_data["paint_rgba"] = colors
        self._polys[index].Modified()

    def _palette_changed(self, _value):
        self._mapping = {}
        self.mapping_table.setRowCount(0)
        self.preview_mapping.setChecked(False)
        self._mapping_mode = self.mapping_mode_combo.currentData()
        self._sync_mapping_controls()
        if self.document is not None:
            self.document.metadata["paint_palette"] = self.palette_combo.currentText()
            self.document.metadata["paint_mapping_mode"] = self._mapping_mode
            self.document.metadata.pop("paint_mapping", None)
            self.dirty = True
            self._update_title()
            self.appearanceChanged.emit()

    def _sync_mapping_controls(self):
        source = self.mapping_mode_combo.currentData() == "source"
        self.palette_combo.setEnabled(not source)
        self.map_button.setText("Assign each color to a material" if source else "Assign colors to palette")
        self.preview_mapping.setEnabled(not source)

    def _restore_saved_mapping(self):
        """Restore only recipes valid for both current paint and selected palette."""
        stored = self.document.metadata.get("paint_mapping")
        self.mapping_label.setText("Assign colors to preview the selected print mode.")
        if not isinstance(stored, dict) or not stored:
            return
        try:
            source_keys = {_hex(rgb) for rgb in np.unique(np.concatenate(
                [m.face_rgba[:, :3] for m in self.document.meshes]), axis=0)}
            eligible = ({entry["token"]: entry for entry in load_palette_entries(self.palette_combo.currentText())
                         if self._mapping_mode == "woven" or len(entry["token"]) == 1}
                        if self._mapping_mode != "source" else {})
            mapping = {str(key).upper(): dict(value) for key, value in stored.items()}
            if set(mapping) != source_keys:
                raise ValueError("saved mapping does not match paint colors")
            for key, entry in mapping.items():
                if self._mapping_mode == "source":
                    if entry.get("token") != key or str(entry.get("hex", "")).upper() != key:
                        raise ValueError("saved source mapping changed paint colors")
                    continue
                expected = eligible.get(entry.get("token"))
                if expected is None or str(entry.get("hex", "")).upper() != expected["hex"].upper():
                    raise ValueError("saved recipe does not match the selected palette")
            self._mapping = mapping
            self._populate_mapping_table()
        except (ValueError, TypeError, KeyError):
            self.document.metadata.pop("paint_mapping", None)
            self.mapping_label.setText("Saved mapping no longer matches the paint. Assign colors to refresh it.")

    def _populate_mapping_table(self):
        items = sorted(self._mapping.items())
        source_mode = self._mapping_mode == "source"
        self.mapping_table.setHorizontalHeaderLabels(["Paint", "Output", "Slot" if source_mode else "Recipe"])
        self.mapping_table.setRowCount(min(len(items), 1000))
        for row, (source, entry) in enumerate(items[:1000]):
            for col, value in enumerate([source, entry["hex"], str(row + 1) if source_mode else entry["token"]]):
                item = QtWidgets.QTableWidgetItem(str(value))
                if col < 2:
                    item.setBackground(QtGui.QColor(str(value)))
                    item.setForeground(QtGui.QColor(_text_on(_rgb(str(value)))))
                self.mapping_table.setItem(row, col, item)
        recipes = len({entry["token"] for entry in self._mapping.values()})
        if source_mode:
            self.mapping_label.setText(f"{len(items):,} paint colors → {len(items):,} filament slots. "
                                      "Each color becomes separate material geometry. Click a row to reuse it.")
            return
        filaments = sorted({token for entry in self._mapping.values() for token in entry["token"]})
        mode = "woven recipes" if self._mapping_mode == "woven" else "physical filaments"
        self.mapping_label.setText(
            f"{len(items):,} paint colors → {recipes:,} {mode}. "
            + f"Requires {len(filaments)} physical filaments: {', '.join(t.upper() for t in filaments)}. "
            + ("Showing first 1,000 colors. " if len(items) > 1000 else "")
            + "Click a row to reuse its paint color."
        )

    def _preferred_recipe_overrides(self, *, mode=None, palette_name=None):
        """Keep explicit Arrange recipes for matching colors and palettes."""
        mode = self.mapping_mode_combo.currentData() if mode is None else mode
        if self.document is None or mode == "source":
            return {}
        palette_name = self.palette_combo.currentText() if palette_name is None else palette_name
        preferences = self.document.metadata.get("paint_recipe_preferences", {})
        stored = preferences.get(palette_name, {}) if isinstance(preferences, dict) else {}
        if not isinstance(stored, dict):
            return {}
        eligible = {entry["token"] for entry in load_palette_entries(palette_name)
                    if mode == "woven" or len(entry["token"]) == 1}
        result = {}
        for color, token in stored.items():
            if not isinstance(color, str) or not isinstance(token, str):
                continue
            color, token = color.upper(), token.lower()
            if (len(color) == 7 and color.startswith("#")
                    and all(c in "0123456789ABCDEF" for c in color[1:]) and token in eligible):
                result[color] = token
        return result

    def assign_colors(self):
        if self.document is None:
            return False
        self.end_stroke()
        try:
            from .paint_export import assign_palette
            self._mapping_mode = self.mapping_mode_combo.currentData()
            self._mapping = assign_palette(self.document, self.palette_combo.currentText(), mode=self._mapping_mode,
                                           recipe_overrides=self._preferred_recipe_overrides())
            self._populate_mapping_table()
            saved_mapping = {
                "paint_palette": self.palette_combo.currentText(),
                "paint_mapping_mode": self._mapping_mode,
                "paint_mapping": self._mapping,
            }
            changed = any(self.document.metadata.get(key) != value for key, value in saved_mapping.items())
            self.document.metadata.update(saved_mapping)
            self.dirty = self.dirty or changed
            self._update_title()
            self._mapping_preview_changed(self.preview_mapping.isChecked())
            if changed:
                self.statusBar().showMessage("Color choices updated. Save paint… to keep them in your editable project.")
            return True
        except Exception as exc:
            traceback.print_exc()
            QtWidgets.QMessageBox.critical(self, "Palette mapping failed", str(exc))
            return False

    def _mapping_color_clicked(self, row, _column):
        item = self.mapping_table.item(row, 0)
        if item:
            self.set_paint_color(item.text())

    def _mapping_preview_changed(self, enabled):
        if enabled and not self._mapping and not self.assign_colors():
            self.preview_mapping.setChecked(False)
            return
        for index in self._polys:
            self._update_mesh_colors(index, mapped=enabled)
        self.plotter.render()
        self.appearanceChanged.emit()

    def save_dialog(self):
        if self.document is None or self._loading:
            return False
        self.end_stroke()
        default = self.default_save_path(".llpaint")
        path, _ = file_dialogs.get_save_file_name(self, "Save editable paint project", default, "LayerLoom paint (*.llpaint)")
        if not path:
            return False
        if not path.lower().endswith(".llpaint"):
            path += ".llpaint"
        try:
            save_paint_document(self.document, path)
            self.project_path = path
            self.dirty = False
            self.save_count += 1
            self._update_title()
            self.statusBar().showMessage(f"Saved {path}")
            return True
        except Exception as exc:
            logging.getLogger('layerloom.project').exception('Project save failed: %s', path)
            QtWidgets.QMessageBox.critical(self, "Save failed", str(exc))
            return False

    def default_save_path(self, suffix):
        """Keep temporary examples' suggested output in a persistent user folder."""
        source = Path(self.project_path or self.document.source_path or "painted_model")
        if not self.project_path and self.suggested_output_directory is not None:
            source = Path(self.suggested_output_directory) / source.name
        if suffix == ".llpaint":
            return str(source.with_suffix(suffix))
        return str(source.with_suffix("")) + suffix

    def export_dialog(self):
        if self.document is None or self._export_thread is not None or self._loading:
            return
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Weave — create printable 3MF")
        layout = QtWidgets.QFormLayout(dialog)
        mode = QtWidgets.QComboBox()
        mode.setObjectName("geometryExportMode")
        mode.addItem("Woven apparent colors", "woven")
        mode.addItem("Direct physical filament colors", "direct")
        mode.addItem("Exact colors — one material each", "source")
        mode.setCurrentIndex(max(0, mode.findData(self.mapping_mode_combo.currentData())))
        layer = QtWidgets.QDoubleSpinBox()
        layer.setObjectName("geometryExportLayerHeight")
        layer.setDecimals(3)
        layer.setRange(0.04, 2.0)
        layer.setSingleStep(0.04)
        # Tutorial defaults belong to the document, so reopening its editable
        # project retains the correct height without affecting another model.
        preferred_height = self.document.metadata.get("paint_export_layer_height_mm", 0.2)
        if (isinstance(preferred_height, bool) or not isinstance(preferred_height, (int, float))
                or not 0.04 <= preferred_height <= 2.0):
            preferred_height = 0.2
        layer.setValue(preferred_height)
        layer.setSuffix(" mm")
        pitch = QtWidgets.QDoubleSpinBox()
        pitch.setObjectName("geometryExportPitch")
        pitch.setDecimals(3)
        pitch.setRange(0.05, 10.0)
        pitch.setSingleStep(0.1)
        pitch.setValue(0.5)
        pitch.setSuffix(" mm")
        memory = QtWidgets.QSpinBox()
        memory.setObjectName("geometryExportMemoryBudget")
        memory.setRange(64, 65536)
        memory.setSingleStep(256)
        default_budget = DEFAULT_MEMORY_BUDGET_BYTES // (1024 ** 2)
        preferred_budget = self.document.metadata.get("paint_export_memory_budget_mib", default_budget)
        if (isinstance(preferred_budget, bool) or not isinstance(preferred_budget, int)
                or not 64 <= preferred_budget <= 65536):
            preferred_budget = default_budget
        memory.setValue(preferred_budget)
        memory.setSuffix(" MiB")
        memory.setToolTip("Budget for estimated additional export memory. Leave room for the model, application and other programs.")
        layout.addRow("Color mode", mode)
        layout.addRow("Layer height", layer)
        layout.addRow("XY sampling size", pitch)
        advanced_button = QtWidgets.QToolButton()
        advanced_button.setText("Advanced export settings")
        advanced_button.setCheckable(True)
        advanced_button.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        advanced_button.setArrowType(QtCore.Qt.RightArrow)
        advanced = QtWidgets.QWidget()
        advanced_form = QtWidgets.QFormLayout(advanced)
        advanced_form.setContentsMargins(0, 0, 0, 0)
        cells = QtWidgets.QDoubleSpinBox()
        cells.setObjectName("geometryExportCellBudget")
        cells.setDecimals(1)
        cells.setRange(0.1, 2000.0)
        cells.setValue(2.0)
        cells.setSuffix(" million cells")
        cells.setToolTip("Maximum sampling work. Larger models may require a higher limit; the memory budget is checked separately.")
        precision = QtWidgets.QComboBox()
        precision.setObjectName("geometryExportPrecision")
        precision.addItem("Standard (0.001 mm)", 0.001)
        precision.addItem("Fine (0.00001 mm)", 0.00001)
        precision.setToolTip("Fine precision preserves small features during geometry operations and can take longer.")
        advanced_form.addRow("Export memory budget", memory)
        advanced_form.addRow("Sampling budget", cells)
        advanced_form.addRow("Geometry precision", precision)
        advanced.hide()
        def toggle_advanced(checked):
            advanced.setVisible(checked)
            advanced_button.setArrowType(QtCore.Qt.DownArrow if checked else QtCore.Qt.RightArrow)
            dialog.adjustSize()
        advanced_button.toggled.connect(toggle_advanced)
        layout.addRow(advanced_button)
        layout.addRow(advanced)
        estimate_label = QtWidgets.QLabel()
        estimate_label.setObjectName("geometryExportEstimate")
        estimate_label.setWordWrap(True)
        estimate_label.setMaximumWidth(440)
        advanced_form.addRow(estimate_label)
        validation_label = QtWidgets.QLabel()
        validation_label.setObjectName("geometryExportValidation")
        validation_label.setWordWrap(True)
        validation_label.setMaximumWidth(440)
        validation_label.hide()
        layout.addRow(validation_label)
        note = QtWidgets.QLabel(
            "Exports separate material geometry with no surface paint. Paint guides the "
            "material assignment through the full volume from the nearest surface; there is no "
            "shell-depth control. The exported exterior follows discrete layer steps. "
            "Smaller sampling sizes retain more detail and take longer. Use the chosen "
            "layer height in your slicer. Closed solids are required. The assembly is "
            "centered and grounded. Save a .llpaint project to keep editable paint."
        )
        note.setWordWrap(True)
        note.setMaximumWidth(440)
        advanced_form.addRow(note)
        summary = QtWidgets.QLabel("Next, choose a filename and folder. Use this layer height in your slicer.")
        summary.setWordWrap(True)
        summary.setMaximumWidth(440)
        layout.addRow(summary)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        buttons.button(QtWidgets.QDialogButtonBox.Ok).setText("Choose save location…")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)

        def update_estimate():
            budget_summary = f"Export memory budget: {memory.value():,} MiB. "
            try:
                estimate = estimate_export_resources(self.document, layer_height=layer.value(), pitch=pitch.value(),
                                                     max_cells=round(cells.value() * 1_000_000))
                estimate.check_budget(memory.value() * 1024 ** 2)
                estimate_label.setText(
                    budget_summary + f"Estimated additional memory: {estimate.estimated_peak_bytes / 1024 ** 2:,.0f} MiB. "
                    f"{estimate.layers:,} layers; approximately {estimate.estimated_cells:,} sampling cells. "
                    "This is a planning estimate, not a hard limit on total application memory."
                )
                buttons.button(QtWidgets.QDialogButtonBox.Ok).setEnabled(True)
                validation_label.hide()
            except (ValueError, OverflowError) as exc:
                estimate_label.setText(budget_summary + str(exc))
                validation_label.setText(str(exc) + " Adjust the sampling size or open Advanced export settings.")
                validation_label.show()
                buttons.button(QtWidgets.QDialogButtonBox.Ok).setEnabled(False)

        for control in (layer, pitch, memory, cells):
            control.valueChanged.connect(update_estimate)
        update_estimate()
        if dialog.exec_() != QtWidgets.QDialog.Accepted:
            return
        self.mapping_mode_combo.setCurrentIndex(self.mapping_mode_combo.findData(mode.currentData()))
        if not self._mapping and not self.assign_colors():
            return
        self.preview_mapping.setChecked(mode.currentData() != "source")
        default = self.default_save_path("_geometry.3mf")
        output, _ = file_dialogs.get_save_file_name(self, "Save geometry 3MF", default, "3MF (*.3mf)")
        if not output:
            return
        if not output.lower().endswith(".3mf"):
            output += ".3mf"
        self.start_export(output, mode=mode.currentData(), layer_height=layer.value(), pitch=pitch.value(),
                          palette_name=self.palette_combo.currentText(), memory_budget_bytes=memory.value() * 1024 ** 2,
                          max_cells=round(cells.value() * 1_000_000), precision=precision.currentData())

    def start_export(self, output, **settings):
        """Export a snapshot; editing may continue while conversion runs."""
        if self.document is None or self._export_thread is not None or self._loading:
            return False
        logging.getLogger('layerloom.export').info('Export requested: %s; settings=%s', output, settings)
        self.end_stroke()
        self.last_export_report = None
        # Refuse expensive settings before duplicating the editable arrays or
        # creating a thread. The snapshot stays on the UI thread so an Arrange
        # transform or paint stroke cannot race with its construction.
        try:
            settings.setdefault("memory_budget_bytes", DEFAULT_MEMORY_BUDGET_BYTES)
            estimate = estimate_export_resources(
                self.document, layer_height=settings.get("layer_height", .2),
                pitch=settings.get("pitch", .5), max_cells=settings.get("max_cells", 2_000_000))
            estimate.check_budget(settings["memory_budget_bytes"])
            snapshot = self.document.copy(include_metadata=False)
        except Exception as exc:
            self._export_failure(str(exc) or "There was not enough memory to prepare the export snapshot.")
            return False
        if (self._mapping and self._mapping_mode != "source" and settings.get("mode", "woven") == self._mapping_mode
                and settings.get("palette_name", "Normal") == self.palette_combo.currentText()):
            settings.setdefault("recipe_overrides", {key: entry["token"] for key, entry in self._mapping.items()})
        else:
            settings.setdefault("recipe_overrides", self._preferred_recipe_overrides(
                mode=settings.get("mode", "woven"), palette_name=settings.get("palette_name", "Normal")))
        thread = QtCore.QThread(self)
        cancel_event = threading.Event()
        worker = ExportWorker(snapshot, str(output), settings, cancel_event)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._export_progress)
        worker.stage.connect(self._export_stage)
        worker.succeeded.connect(self._export_success)
        worker.cancelled.connect(self._export_cancelled)
        worker.failed.connect(self._export_failure)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._export_finished)
        thread.finished.connect(thread.deleteLater)
        self._export_thread, self._export_worker = thread, worker
        self._export_cancel_event = cancel_event
        self.progress.setRange(0, 0)
        self.progress.show()
        self.export_cancel_button.setText("Cancel export")
        self.export_cancel_button.setEnabled(True)
        self.export_cancel_button.show()
        self.export_action.setEnabled(False)
        self.statusBar().showMessage("Converting paint assignments into material geometry…")
        thread.start()
        return True

    def cancel_export(self):
        """Signal directly: queued worker slots cannot run during conversion."""
        if self._export_cancel_event is None or self._export_cancel_event.is_set():
            return False
        self._export_cancel_event.set()
        self.export_cancel_button.setText("Cancelling…")
        self.export_cancel_button.setEnabled(False)
        self.statusBar().showMessage("Cancelling export after the current geometry operation…")
        return True

    @QtCore.Slot(str)
    def _export_stage(self, message):
        logging.getLogger('layerloom.export').info('Export stage: %s', message)
        if self._export_cancel_event is not None and not self._export_cancel_event.is_set():
            self.progress.setRange(0, 0)
            self.statusBar().showMessage(message)

    @QtCore.Slot()
    def _export_cancelled(self):
        logging.getLogger('layerloom.export').info('Export cancelled')
        self.statusBar().showMessage("Export cancelled. Existing output files and your paint project are unchanged.")

    @QtCore.Slot(int, int)
    def _export_progress(self, current, total):
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(current)

    @QtCore.Slot(object)
    def _export_success(self, report):
        logging.getLogger('layerloom.export').info('Export completed: %s', report.get('output_path', report.get('output_3mf', '')))
        self.last_export_report = report
        path = report.get("output_path", report.get("output_3mf", ""))
        warnings = report.get("warnings", [])
        note = (" — saved under a new name" if "requested_output_3mf" in report
                else " — audit report warning" if not report.get("report_written", True)
                else " — please read the note" if warnings else "")
        self.statusBar().showMessage(f"Geometry export complete. {path}{note}")
        self.exportCompleted.emit(report)
        if not getattr(self, "external_export_feedback", False):
            if not hasattr(self, "export_result_dock"):
                self.export_result_dock = ExportResultDock(self)
            self.export_result_dock.show_result(path, slicer_instruction(report), warnings)

    @QtCore.Slot(str)
    def _export_failure(self, message):
        logging.getLogger('layerloom.export').error('Export failed: %s', message)
        self.statusBar().showMessage("Printable export failed; paint project is unchanged.")
        QtWidgets.QMessageBox.critical(self, "Printable export failed", message)

    @QtCore.Slot()
    def _export_finished(self):
        self._export_thread = None
        self._export_worker = None
        self._export_cancel_event = None
        self.progress.hide()
        self.export_cancel_button.hide()
        self._update_actions()

    def _update_actions(self):
        loaded = self.document is not None and not self._loading
        self.open_action.setEnabled(not self._loading and self._export_thread is None)
        self.save_action.setEnabled(loaded)
        self.export_action.setEnabled(loaded and self._export_thread is None)
        self.undo_action.setEnabled(bool(self._undo) and not self._loading)
        self.redo_action.setEnabled(bool(self._redo) and not self._loading)
        self.map_button.setEnabled(loaded)
        self._update_selection_controls()

    def _update_title(self):
        path = self.project_path or (self.document.source_path if self.document else None)
        name = Path(path).name if path else "New project"
        self.setWindowTitle(f"LayerLoom Paint — {name}{' *' if self.dirty else ''}")

    def can_close(self):
        if self._loading:
            QtWidgets.QMessageBox.information(
                self, "Model is loading", "The model is still loading. Please wait for it to finish before closing.")
            return False
        if self._export_thread is not None:
            QtWidgets.QMessageBox.information(
                self, "Export in progress",
                "Use Cancel export in the footer to stop the conversion, then close again once it finishes. "
                "A running geometry operation may take time to stop.")
            return False
        return self._confirm_discard()

    def shutdown(self):
        """Dispose the viewer after the owner has accepted can_close()."""
        self.plotter.close()

    def closeEvent(self, event):
        if not self.can_close():
            event.ignore()
            return
        self.shutdown()
        event.accept()


class PaintPanel(QtWidgets.QWidget):
    """Reusable main-UI paint surface; never creates a detached editor window.

    ``editor`` exposes tool controls and the complete painting API. Main-window
    owners should call ``can_close()`` before closing and ``shutdown()`` once
    the close is accepted. Tab switching does not dispose or reload its state.
    """

    def __init__(self, parent=None, path=None, *, document=None, compact=False):
        super().__init__(parent)
        self._disposed = False
        self.editor = PaintWindow(path, document=document, parent=self)
        self.editor.setWindowFlags(QtCore.Qt.Widget)
        self.editor.setAttribute(QtCore.Qt.WA_DeleteOnClose, False)
        self.editor.menuBar().setNativeMenuBar(False)
        self.editor.menuBar().hide()
        if compact:
            self.editor.project_toolbar.hide()
            self.editor.statusBar().hide()
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.editor)
        self.editor.tool_combo.setCurrentText("Surface select")

    def hideEvent(self, event):
        self.editor.tool_settings_menu.close()
        super().hideEvent(event)

    @property
    def document(self):
        return self.editor.document

    def open_path(self, path):
        return self.editor.open_path(path)

    def set_document(self, document):
        return self.editor.set_document(document)

    def can_close(self):
        return self.editor.can_close()

    def shutdown(self):
        if not self._disposed:
            self.editor.shutdown()
            self._disposed = True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", help="3MF, GLB, mesh, or .llpaint project")
    args = parser.parse_args(argv)
    app = start_qt(sys.argv[:1])
    app.setApplicationName("LayerLoom Paint")
    window = PaintWindow(args.path)
    window.show()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
