"""Paint workspace hosting for LayerLoom's main Qt window.

This adapter owns mode switching and routes main-window actions to the shared
paint document. Geometry and placement remain in paint_workspace and the host's
Arrange implementation. It deliberately does not import any versioned GUI module.
"""

from __future__ import annotations

import os
import json
import logging
from dataclasses import asdict
import tempfile
from pathlib import Path
from copy import deepcopy

import numpy as np

from qtpy import QtCore, QtGui, QtWidgets


_PAINT_ACTION_LABELS = {
    "Open 3MF…": "Open model or paint project…",
    "Open GLB…": "Open another model…",
    "Save Labeled 3MF…": "Save paint project…",
    "Open 3MF": "Open…",
    "Open GLB": "Open model…",
    "Save Labeled 3MF": "Save paint…",
    "Weave": "Weave",
    "Preview 3D": "Fit view",
}


class PaintWorkspaceHostMixin:
    """Cooperative adapter placed before the legacy Arrange window in its MRO.

    State is initialized before the Arrange constructor builds its toolbars;
    the Paint panel is installed once the Arrange widgets are available.
    """

    def __init__(self):
        self._paint_session = None
        self._glb_geometry_issues = []
        self._glb_surface_partition_supported = False
        self._glb_surface_partition_error = None
        self._next_glb_settings = None
        self.paint_panel = None
        self.workspace_tabs = None
        self._paint_pending_source = None
        self._shared_paint_workspace = None
        self._paint_flash_states = {}
        super().__init__()
        self._install_paint_workspace()

    def _install_paint_workspace(self):
        """Use the main toolbar to switch modes without discarding either view."""
        from .paint_gui import PaintPanel
        from .paint_workspace import SharedPaintWorkspace
        self._arrange_toolbars = list(self.findChildren(QtWidgets.QToolBar))
        self._arrange_window_title = self.windowTitle()
        self._workspace_action_labels = [
            (action, action.text()) for action in self.findChildren(QtWidgets.QAction)
            if action.text() in _PAINT_ACTION_LABELS
        ]
        self._arrange_action_enabled = {action: action.isEnabled() for action, _ in self._workspace_action_labels}
        self._arrange_toolbar_visibility = {
            action: action.isVisible() for toolbar in self._arrange_toolbars for action in toolbar.actions()
        }
        self._arrange_only_toolbar_actions = [
            action for action in self._arrange_toolbar_visibility
            if isinstance(action, QtWidgets.QWidgetAction) or action.isSeparator()
            or action.text() in {"Open GLB", "Load Example"}
        ]
        # Source-color settings now live in the per-file Advanced tab.
        for action in self._arrange_toolbar_visibility:
            widget = action.defaultWidget() if isinstance(action, QtWidgets.QWidgetAction) else None
            if widget is self.glb_colors_spin or (isinstance(widget, QtWidgets.QLabel) and widget.text() == "GLB colors"):
                action.setVisible(False)
                self._arrange_toolbar_visibility[action] = False
        arrange = self.centralWidget()
        tabs = QtWidgets.QTabWidget(self)
        # Move directly between parents in the same top-level window. Detaching
        # via takeCentralWidget() first makes an already initialized GL widget
        # temporarily top-level, destroying its context. PyVistaQt 0.13.1 then
        # drops its render-to-repaint observers and does not restore them when
        # Qt recreates the context: camera motion renders but the screen stalls.
        arrange.setParent(tabs)
        tabs.setObjectName("layerloomWorkspaces")
        self.workspace_tabs = tabs
        self.paint_panel = PaintPanel(parent=tabs, compact=True)
        tabs.addTab(self.paint_panel, "Paint surfaces")
        tabs.addTab(arrange, "Arrange & weave")
        tabs.tabBar().hide()
        workspace = QtWidgets.QWidget(self)
        layout = QtWidgets.QVBoxLayout(workspace)
        layout.setContentsMargins(8, 4, 8, 0)
        self.workflow_hint = QtWidgets.QLabel()
        self.workflow_hint.setObjectName("weaveWorkflowHint")
        self.workflow_hint.setWordWrap(True)
        layout.addWidget(self.workflow_hint)
        layout.addWidget(tabs, 1)
        self.setCentralWidget(workspace)
        tabs.currentChanged.connect(self._workspace_changed)
        editor = self.paint_panel.editor
        editor.tool_combo.setCurrentText("Brush")
        editor.windowTitleChanged.connect(self._paint_title_changed)
        editor.statusBar().messageChanged.connect(self._paint_status_changed)
        editor.loadingChanged.connect(self._paint_loading_changed)
        # Both controls belong to the host footer so an export remains
        # cancellable while the user switches between Paint and Arrange.
        for widget in (editor.progress, editor.export_cancel_button):
            editor.statusBar().removeWidget(widget)
            self.status_bar.addPermanentWidget(widget)
            widget.hide()
        self._paint_history_actions = [editor.undo_action, editor.redo_action]
        self._paint_shortcuts = {action: action.shortcut() for action in self._paint_history_actions}
        for action in self._paint_history_actions:
            self._main_toolbar.addAction(action)
        editor.export_action.changed.connect(self._sync_paint_host_actions)
        editor.save_action.changed.connect(self._sync_paint_host_actions)
        self._shared_paint_workspace = SharedPaintWorkspace(self, editor)
        # The plate is the primary workspace, including before a model loads.
        # Initialize its scenery once; mode toggles must preserve its camera.
        self.viewer._ensure_plotter()
        self.viewer._set_default_loaded_camera()
        self.workspace_tabs.setCurrentIndex(1)
        self._promote_weave_button()
        # Fit after Qt has laid out the real viewport, including narrow screens.
        QtCore.QTimer.singleShot(0, self._fit_initial_build_plate)

    def _fit_initial_build_plate(self):
        if not self._shared_paint_active() and self.paint_panel.editor.document is None:
            self.viewer.plotter.reset_camera()

    def _shared_paint_active(self):
        return self._shared_paint_workspace is not None and self._shared_paint_workspace.active

    def _paint_active(self):
        return (self.workspace_tabs is not None and self.paint_panel is not None
                and self.workspace_tabs.currentWidget() is self.paint_panel)

    def _paint_title_changed(self, title):
        if self._paint_active() or self._shared_paint_active():
            mode = "Paint" if self._paint_active() else "Arrange"
            model = title.removeprefix("LayerLoom Paint — ")
            self.setWindowTitle(f"LayerLoom — {mode} — {model}")

    def _paint_status_changed(self, message):
        if self._paint_active() or self._shared_paint_active() or self.paint_panel.editor._loading:
            self.status_bar.showMessage(message)

    def _paint_loading_changed(self, loading):
        # Lock both views while replacing their shared document. Keep the host
        # footer enabled so the indeterminate progress bar continues animating.
        if loading:
            widgets = [self.centralWidget(), self.menuBar(), *self._arrange_toolbars]
            self._load_host_enabled = [(widget, widget.isEnabled()) for widget in widgets]
            for widget, _enabled in self._load_host_enabled:
                widget.setEnabled(False)
        else:
            for widget, enabled in getattr(self, "_load_host_enabled", []):
                widget.setEnabled(enabled)
            self._load_host_enabled = []
            self._sync_paint_host_actions()

    def _sync_paint_host_actions(self):
        paint = self._paint_active() or self._shared_paint_active()
        editor = self.paint_panel.editor
        for action, original in self._workspace_action_labels:
            if original == "Weave":
                action.setEnabled(editor.export_action.isEnabled() if paint else self._arrange_action_enabled[action])
            elif original.startswith("Save Labeled 3MF"):
                action.setEnabled(editor.save_action.isEnabled() if paint else self._arrange_action_enabled[action])

    def _hide_extra_separators(self):
        """Hidden settings leave their lines behind; show one between two groups."""
        for toolbar in self._arrange_toolbars:
            group, line = False, None
            for action in toolbar.actions():
                if action.isSeparator():
                    line = action if group and action.isVisible() and line is None else line
                    action.setVisible(False)
                elif action.isVisible():
                    if line is not None:
                        line.setVisible(True)
                    group, line = True, None

    def _workspace_changed(self, index):
        paint = self._paint_active()
        shared = self._shared_paint_active()
        for toolbar in self._arrange_toolbars:
            toolbar.show()
        for action in self._arrange_only_toolbar_actions:
            legacy_setting = isinstance(action, QtWidgets.QWidgetAction)
            action.setVisible(False if paint or (shared and legacy_setting)
                              else self._arrange_toolbar_visibility[action])
        for action, original in self._workspace_action_labels:
            action.setText(_PAINT_ACTION_LABELS[original] if paint or shared or original == "Weave" else original)
        for action in self._paint_history_actions:
            action.setVisible(paint or shared)
            action.setShortcut(self._paint_shortcuts[action] if paint or shared else QtGui.QKeySequence())
        self._hide_extra_separators()
        self._sync_paint_host_actions()
        if hasattr(self, "_paint_action"):
            self._paint_action.setChecked(paint)
            self._paint_action.setText("Back to build plate" if paint else "Paint")
            button = self._main_toolbar.widgetForAction(self._paint_action)
            if button is not None:
                button.setStyleSheet(
                    "QToolButton { background: #28648c; color: white; border: 1px solid #80bce5; "
                    "border-radius: 5px; padding: 5px 14px; font-weight: 700; } "
                    "QToolButton:hover { background: #347fab; }"
                    if paint else "")
            self._paint_action.setToolTip(
                "Return to the build plate and choose whether to keep or discard your paint changes."
                if paint else "Paint areas of the model before weaving.")
        self.workflow_hint.setText(
            "Choose a color and paint the model, then press Weave. "
            "Back to build plate lets you keep or discard your edits."
            if paint else
            "Select or paint the colors, then press Weave to create your printable 3MF.")
        if not paint and getattr(self, '_glb_geometry_issues', []):
            self.workflow_hint.setText(
                "Select colors, then press Weave. Surface colors extend into the solid; the exterior follows printer layers."
                if self._glb_surface_partition_supported else
                "Colors imported for inspection. The original model needs a closed, valid surface before weaving.")
        if paint:
            self._begin_paint_session()
            self._paint_title_changed(self.paint_panel.editor.windowTitle())
            message = self.paint_panel.editor.statusBar().currentMessage()
            self.status_bar.showMessage(message or "Paint · select an area, choose a color, then Apply paint")
            pending = self._paint_pending_source
            if pending:
                if not self.paint_panel.can_close():
                    self.workspace_tabs.setCurrentIndex(1)
                    return
                if self.paint_panel.editor.start_open_path(pending):
                    self._paint_pending_source = None
            self.paint_panel.editor.plotter.setFocus(QtCore.Qt.OtherFocusReason)
        else:
            menu = getattr(self.paint_panel.editor, "tool_settings_menu", None)
            if menu is not None:
                menu.hide()
            self.setWindowTitle(self._arrange_window_title)
            self._refresh_status_summary()
            if shared:
                self._paint_title_changed(self.paint_panel.editor.windowTitle())
            plotter = getattr(self.viewer, "plotter", None)
            (plotter if plotter is not None else self.viewer_host).setFocus(QtCore.Qt.OtherFocusReason)

    def open_model_path(self, path, *, background=False):
        """Open in the current mode; Arrange GLBs retain colored-region geometry."""
        if not self.paint_panel.can_close():
            return False
        self._paint_pending_source = None
        if Path(path).suffix.lower() in {".glb", ".gltf"} and not self._paint_active():
            return self._open_region_model(path)
        if background:
            return self.paint_panel.editor.start_open_path(path)
        return self.paint_panel.open_path(path)

    def _open_region_model(self, path):
        old_document = self.paint_panel.editor.document
        self._opening_region_model = True
        try:
            opened = super()._open_glb_regions_path(str(path))
            if opened:
                self._region_import_active = True
                self._glb_geometry_issues = getattr(self, "_pending_glb_geometry_issues", [])
                self._glb_surface_partition_supported = self._pending_glb_surface_partition_supported
                self._glb_surface_partition_error = self._pending_glb_surface_partition_error
                self._workspace_changed(self.workspace_tabs.currentIndex())
            return opened
        except Exception as exc:
            logging.getLogger("layerloom.import").exception("GLB import failed: %s", path)
            if old_document is not None:
                self.paint_panel.set_document(old_document)
            self._error("Open GLB", str(exc))
            return False
        finally:
            self._opening_region_model = False

    def _load_canonical_model(self, path):
        if getattr(self, "_region_woven_preview_pending", False):
            # Printable exports use one component assembly. Flatten only the
            # disposable preview so Arrange can identify the individual parts.
            from .normalize_3mf_import import normalize_3mf_import
            path = self._stamp_for_preview(normalize_3mf_import(path, cache_dir=self._temp_dir).normalized_path)
            self._region_woven_preview_pending = False
        # Conversion/normalization must succeed before replacing a shared model.
        if getattr(self, "_opening_region_model", False):
            editor = self.paint_panel.editor
            self._shared_paint_workspace.model = None
            editor.document = None
            editor.project_path = None
            editor.dirty = False
            editor._undo.clear()
            editor._redo.clear()
            self._paint_session = None
        return super()._load_canonical_model(path)

    def open_paint_path(self, path):
        """Open a model explicitly in Paint, preserving the existing API."""
        if not self.paint_panel.can_close():
            return False
        self._paint_pending_source = None
        opened = self.paint_panel.open_path(path)
        if opened:
            self.workspace_tabs.setCurrentWidget(self.paint_panel)
        return opened

    def _on_open(self):
        if self.paint_panel is None:
            return super()._on_open()
        if self._paint_active():
            return self.paint_panel.editor.open_dialog()
        from . import file_dialogs
        from .paint_gui import MODEL_FILTER
        path, _ = file_dialogs.get_open_file_name(self, "Open model or paint project", "", MODEL_FILTER)
        if path:
            return self.open_selected_model(path)

    def open_selected_model(self, path):
        """Use identical import settings for file dialogs and viewport drops."""
        if not self._paint_active() and Path(path).suffix.lower() in {'.glb', '.gltf'}:
            from .glb_import_dialog import choose_settings
            settings = choose_settings(path, self)
            if settings is None:
                return False
            self._next_glb_settings = settings
        try:
            return self.open_model_path(path, background=True)
        finally:
            self._next_glb_settings = None

    def _on_open_glb(self):
        return self._on_open()

    def _on_load_example(self):
        if self.paint_panel is not None:
            from .example_assets import DEFAULT_GUI_EXAMPLE, find_example_file
            path = find_example_file(DEFAULT_GUI_EXAMPLE)
            if path is None:
                self._error("Load Example", "The packaged example model could not be found.")
                return
            if self.paint_panel.can_close():
                return self.paint_panel.editor.start_open_path(str(path))
            return
        return super()._on_load_example()

    def _on_save(self):
        if self._paint_active() or self._shared_paint_active():
            if self._shared_paint_active() and not self._ensure_transform_preview_current():
                return
            return self.paint_panel.editor.save_dialog()
        return super()._on_save()

    def _run_glb_import_pipeline(self, glb_path):
        from .desktop_glb_import import ImportSettings
        from .runtime import worker_command
        settings = self._next_glb_settings or ImportSettings()
        self._pending_glb_geometry_issues = []
        self._pending_glb_surface_partition_supported = False
        self._pending_glb_surface_partition_error = None
        # Each launch owns a unique directory; simultaneous imports cannot collide.
        with tempfile.TemporaryDirectory(prefix="layerloom_glb_") as folder:
            output = Path(folder) / "regions.3mf"
            manifest = Path(folder) / "regions.colors.json"
            self._run_external_tool("glb-import", worker_command("glb-import", [
                str(glb_path), "--out", str(output), "--manifest-out", str(manifest),
                "--settings", json.dumps(asdict(settings))]))
            data = json.loads(manifest.read_text(encoding="utf-8"))
            self._pending_glb_geometry_issues = data['geometry_issues']
            self._pending_glb_surface_partition_supported = data.get('surface_partition_supported', False)
            self._pending_glb_surface_partition_error = data.get('surface_partition_error')
            # The legacy canonical loader needs the file after this method returns.
            if not hasattr(self, '_glb_import_storage'):
                self._glb_import_storage = tempfile.TemporaryDirectory(prefix='layerloom_imported_')
            import uuid
            import shutil
            persistent = Path(self._glb_import_storage.name) / (uuid.uuid4().hex + '.3mf')
            shutil.copyfile(output, persistent)
            source_colors = {item['name']: item['source_hex'] for item in data['objects']}
        self.glb_colors_spin.setValue(settings.colors)
        return str(persistent), source_colors, None, settings.colors

    def _run_weave_subprocess(self, input_3mf, *, step, output_path, first_layer_color="auto"):
        if not self._glb_surface_partition_supported:
            return super()._run_weave_subprocess(input_3mf, step=step, output_path=output_path,
                                                first_layer_color=first_layer_color)
        from .runtime import worker_command
        try:
            proc = self._run_external_tool("region-weave", worker_command("region-weave", [
                str(input_3mf), "--out", str(output_path), "--layer-height", str(step),
                "--palette", self.current_palette_name, "--first-layer-color", first_layer_color]))
            # The worker names the file it really wrote. An older file that was
            # locked by a slicer still exists under the requested name.
            try:
                result = json.loads(proc.stdout.strip().splitlines()[-1])
                output_path = result["output"]
            except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
                raise RuntimeError("The weaving worker did not report its output file.") from exc
            self._weave_warnings = list(result.get("warnings", []))
            if not Path(output_path).is_file():
                raise RuntimeError("No validated output was produced.")
            self._region_woven_preview_pending = True
            # The parent loads the finished physical-material solids next.
            self._glb_geometry_issues = []
            self._glb_surface_partition_supported = False
            self._glb_surface_partition_error = None
            self._workspace_changed(self.workspace_tabs.currentIndex())
            return output_path
        except Exception as exc:
            self._error("Weave", str(exc))
            return None

    def _on_weave(self):
        if (self._glb_geometry_issues and not self._glb_surface_partition_supported
                and not self._paint_active() and not self._shared_paint_active()):
            self._warn("Model needs a closed surface", "The original model cannot yet form a valid solid. "
                       "Correct the source geometry before weaving.\n\n" +
                       (self._glb_surface_partition_error or "Some color regions are open surfaces."))
            return
        if self._paint_active() or self._shared_paint_active():
            if self._shared_paint_active() and not self._ensure_transform_preview_current():
                return
            return self.paint_panel.editor.export_dialog()
        return super()._on_weave()

    def _on_preview(self):
        if self._paint_active():
            return self.paint_panel.editor.fit_view()
        if self._shared_paint_active():
            self.viewer._set_default_loaded_camera()
            return
        return super()._on_preview()

    def closeEvent(self, event):
        panel = getattr(self, "paint_panel", None)
        if panel is not None:
            if not panel.can_close():
                event.ignore()
                return
        recorder = getattr(self, '_diagnostic_recorder', None)
        if recorder is not None:
            recorder.stop()
        if panel is not None:
            panel.shutdown()
        return super().closeEvent(event)

    def _build_toolbar(self):
        super()._build_toolbar()
        toolbar = next(iter(self.findChildren(QtWidgets.QToolBar)), None)
        if toolbar is not None:
            self._main_toolbar = toolbar
            action = QtWidgets.QAction("Paint", self)
            action.setObjectName("paintMode")
            action.setCheckable(True)
            action.setToolTip("Toggle surface painting. Paint and Arrange share the same model, colors and placement.")
            action.triggered.connect(self._set_paint_mode)
            toolbar.insertAction(toolbar.actions()[0] if toolbar.actions() else None, action)
            self._paint_action = action

    def _set_paint_mode(self, enabled):
        if enabled:
            self._open_paint_editor()
        elif self.workspace_tabs is not None:
            if not self._finish_paint_session():
                self._paint_action.setChecked(True)
                return
            self.workspace_tabs.setCurrentIndex(1)
            self._shared_paint_workspace.refresh_colors()

    def _begin_paint_session(self):
        editor = self.paint_panel.editor
        document = editor.document
        if document is None or (self._paint_session is not None
                                and self._paint_session["document"] is document):
            return
        self._paint_session = dict(
            document=document, colors=[mesh.face_rgba.copy() for mesh in document.meshes],
            metadata=deepcopy(document.metadata), undo=list(editor._undo), redo=list(editor._redo),
            palette=editor.palette_combo.currentText(), mode=editor.mapping_mode_combo.currentIndex(),
            dirty=editor.dirty, saves=editor.save_count)

    def _ask_keep_paint(self):
        dialog = QtWidgets.QMessageBox(self)
        dialog.setWindowTitle("Return to build plate")
        dialog.setText("Keep your paint changes?")
        dialog.setInformativeText(
            "Keep paint shows it on the build plate and uses it when you weave. "
            "Discard restores the colors from when you entered Paint. Saved files are unchanged.")
        keep = dialog.addButton("Keep paint", QtWidgets.QMessageBox.AcceptRole)
        discard = dialog.addButton("Discard changes", QtWidgets.QMessageBox.DestructiveRole)
        dialog.addButton(QtWidgets.QMessageBox.Cancel)
        dialog.setDefaultButton(keep)
        dialog.exec_()
        return "keep" if dialog.clickedButton() is keep else (
            "discard" if dialog.clickedButton() is discard else "cancel")

    def _finish_paint_session(self):
        editor = self.paint_panel.editor
        editor.plotter.finish_gesture()
        session = self._paint_session
        if session is not None and session["document"] is editor.document:
            changed = any(not np.array_equal(mesh.face_rgba, colors)
                          for mesh, colors in zip(editor.document.meshes, session["colors"]))
            if changed:
                choice = self._ask_keep_paint()
                if choice == "cancel":
                    return False
                if choice == "discard":
                    for mesh, colors in zip(editor.document.meshes, session["colors"]):
                        mesh.face_rgba[:] = colors
                    editor._undo = session["undo"]
                    editor._redo = session["redo"]
                    editor.clear_selection()
                    editor._after_edit()
                    editor.palette_combo.setCurrentText(session["palette"])
                    editor.mapping_mode_combo.setCurrentIndex(session["mode"])
                    editor.document.metadata = deepcopy(session["metadata"])
                    editor._restore_saved_mapping()
                    editor.paintChanged.emit()
                    # A file saved meanwhile holds the discarded paint, so it differs from the model.
                    editor.dirty = session["dirty"] or editor.save_count != session["saves"]
                    editor._update_title()
        self._paint_session = None
        return True

    def _open_paint_editor(self):
        if self.paint_panel is not None:
            source = getattr(self, "source_file_path", None) or getattr(self, "base_file", None)
            if self.paint_panel.editor.document is None and source and os.path.exists(source):
                if not getattr(self, "_region_import_active", False):
                    self._paint_pending_source = source
                else:
                    # Bring the placed geometry and assigned recipes into Paint;
                    # reopening the raw GLB would lose region assignments and scale.
                    if not self._ensure_transform_preview_current():
                        return
                    from .paint_io import load_paint_document
                    with tempfile.TemporaryDirectory(prefix="layerloom_region_paint_") as folder:
                        staged = os.path.join(folder, "assigned.3mf")
                        self._materialize_current_model(staged, include_assignments=True)
                        document = load_paint_document(staged)
                    document.source_path = str(source)
                    self.paint_panel.set_document(document)
            already_active = self._paint_active()
            self.workspace_tabs.setCurrentWidget(self.paint_panel)
            if already_active and self._paint_pending_source:
                self._workspace_changed(0)
