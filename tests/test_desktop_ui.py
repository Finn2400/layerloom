from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("pyvistaqt")
from PyQt5 import QtCore, QtGui, QtTest, QtWidgets

from layerloom import file_dialogs
from layerloom.desktop_ui import install_desktop_ui
from layerloom.example_assets import find_example_file
from layerloom.gui_app import _load_current_gui_module
from layerloom.paint_io import load_paint_document, save_paint_document

pytestmark = pytest.mark.skipif(
    os.environ.get("LAYERLOOM_RUN_DESKTOP_INTEGRATION") != "1",
    reason="Live Qt/VTK tests require a desktop graphics session; enable LAYERLOOM_RUN_DESKTOP_INTEGRATION=1.",
)


@pytest.fixture(scope="session")
def application():
    # Keep one QApplication alive across native modules and their Qt objects.
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    yield app


@pytest.fixture
def desktop(application, monkeypatch):
    module = _load_current_gui_module()
    window = module.QtAssignColorsApp()
    monkeypatch.setattr(window, "_ask_keep_paint", lambda: "keep")
    controller = install_desktop_ui(window)
    errors = []
    monkeypatch.setattr(window, "_error", lambda title, text: errors.append((title, text)))
    window.resize(1200, 800)
    window.show()
    application.processEvents()
    yield window, controller, errors, module
    _wait_for_document_load(window)
    window.paint_panel.editor.dirty = False
    window.close()
    if controller.example_directory:
        controller.example_directory.cleanup()
    window.deleteLater()
    application.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
    application.processEvents()


def _wait_for_document_load(window):
    deadline = time.monotonic() + 10
    while window.paint_panel.editor._loading:
        assert time.monotonic() < deadline, "Dropped model did not finish loading"
        QtTest.QTest.qWait(10)


def _click_paint_mode(window, enabled):
    if window._paint_active() != enabled:
        button = window._main_toolbar.widgetForAction(window._paint_action if enabled else window._arrange_action)
        assert button is not None and button.isVisible() and button.isEnabled()
        QtTest.QTest.mouseClick(button, QtCore.Qt.LeftButton)
        QtWidgets.QApplication.processEvents()
    assert window._paint_active() == enabled
    assert window._paint_action.isChecked() == enabled


def _drop_files(application, viewport, urls):
    mime = QtCore.QMimeData()
    mime.setUrls(urls)
    enter = QtGui.QDragEnterEvent(QtCore.QPoint(10, 10), QtCore.Qt.CopyAction,
                                  mime, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier)
    application.sendEvent(viewport, enter)
    drop = QtGui.QDropEvent(QtCore.QPointF(10, 10), QtCore.Qt.CopyAction,
                           mime, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier)
    if enter.isAccepted():
        application.sendEvent(viewport, drop)
    application.processEvents()
    return enter.isAccepted(), drop.isAccepted()


@pytest.mark.parametrize("paint", [False, True])
def test_drop_registers_real_model_instead_of_viewer_only_mesh(desktop, application, monkeypatch, paint):
    import pyvista
    window, controller, errors, _ = desktop
    _click_paint_mode(window, paint)
    monkeypatch.setattr(pyvista, "read", lambda *_: pytest.fail("Generic viewer drop bypassed LayerLoom"))
    viewport = window.paint_panel.editor.plotter if paint else window.viewer.plotter
    source = find_example_file("tutorial_cmy_cubes.3mf")
    assert _drop_files(application, viewport, [QtCore.QUrl.fromLocalFile(str(source))]) == (True, True)
    _wait_for_document_load(window)
    assert window.paint_panel.editor.document is not None
    assert window._shared_paint_active()
    assert len(window.model_objects) == 4
    assert not errors


def test_glb_drop_and_open_share_settings_and_cancel_preserves_model(desktop, application, monkeypatch, tmp_path):
    from layerloom import glb_import_dialog
    from layerloom.desktop_glb_import import ImportSettings
    import trimesh
    window, controller, errors, _ = desktop
    controller.try_example()
    previous = window.paint_panel.editor.document
    source = tmp_path / "colored é model.glb"
    mesh = trimesh.creation.box()
    mesh.visual.vertex_colors = [0, 255, 255, 255]
    source.write_bytes(mesh.export(file_type="glb"))
    choices = []
    def cancel(path, parent):
        choices.append(str(path))
        return None
    monkeypatch.setattr(glb_import_dialog, "choose_settings", cancel)
    assert _drop_files(application, window.viewer.plotter, [QtCore.QUrl.fromLocalFile(str(source))]) == (True, True)
    assert window.paint_panel.editor.document is previous
    monkeypatch.setattr(file_dialogs, "get_open_file_name", lambda *_: (str(source), ""))
    window._on_open_glb()
    assert choices == [str(source), str(source)]
    assert window.paint_panel.editor.document is previous
    monkeypatch.setattr(glb_import_dialog, "choose_settings", lambda *_: ImportSettings())
    _drop_files(application, window.viewer.plotter, [QtCore.QUrl.fromLocalFile(str(source))])
    assert window._region_import_active
    assert window.model_objects and window.assignments
    assert window._next_glb_settings is None
    assert not errors


def test_drop_rejects_multiple_remote_and_unsupported_files(desktop, application, tmp_path):
    window, controller, errors, _ = desktop
    source = find_example_file("tutorial_cmy_cubes.3mf")
    local = QtCore.QUrl.fromLocalFile(str(source))
    other = tmp_path / "notes.txt"
    other.write_text("not a model")
    for urls in ([local, local], [QtCore.QUrl("https://example.com/model.glb")],
                 [QtCore.QUrl.fromLocalFile(str(other))]):
        assert _drop_files(application, window.viewer.plotter, urls) == (False, False)
    assert window.paint_panel.editor.document is None
    assert not errors


def test_cancelled_or_failed_drop_keeps_editable_model(desktop, application, monkeypatch, tmp_path):
    from layerloom import glb_import_dialog
    from layerloom.desktop_glb_import import ImportSettings
    window, controller, errors, _ = desktop
    controller.try_example()
    editor = window.paint_panel.editor
    previous = editor.document
    editor.dirty = True
    vertices = [mesh.vertices.copy() for mesh in previous.meshes]
    assignments = dict(window.assignments)
    source = tmp_path / "broken.glb"
    source.write_bytes(b"invalid GLB")
    monkeypatch.setattr(glb_import_dialog, "choose_settings", lambda *_: ImportSettings())
    monkeypatch.setattr(window.paint_panel, "can_close", lambda: False)
    _drop_files(application, window.viewer.plotter, [QtCore.QUrl.fromLocalFile(str(source))])
    assert editor.document is previous and editor.dirty and not errors
    monkeypatch.setattr(window.paint_panel, "can_close", lambda: True)
    _drop_files(application, window.viewer.plotter, [QtCore.QUrl.fromLocalFile(str(source))])
    assert errors and "Failed to import GLB" in errors[-1][1]
    assert editor.document is previous and editor.dirty
    assert window.assignments == assignments
    for expected, mesh in zip(vertices, previous.meshes):
        np.testing.assert_array_equal(mesh.vertices, expected)
    assert window._next_glb_settings is None


def test_welcome_actions_follow_visible_workspace_and_open_model(desktop, application, monkeypatch):
    window, controller, errors, _ = desktop
    assert install_desktop_ui(window) is controller
    assert not window._paint_active() and not window._paint_action.isChecked()
    assert window.paint_panel.editor.document is None
    assert window.viewer_empty_hint.isVisible() and not controller.paint_welcome.isVisible()
    actors = window.viewer.plotter.actors
    for name in ("__build_plate__", "__plate_ascii_0__", "__plate_ascii_1__"):
        assert name in actors and actors[name].GetVisibility(), name
        assert actors[name].GetMapper().GetInput().GetNumberOfCells() > 0, name
    panel = window.viewer_empty_hint
    buttons = panel.findChildren(QtWidgets.QPushButton)
    assert len(buttons) == 2
    for button in buttons:
        assert button.isVisible() and button.isEnabled()
        assert panel.rect().contains(button.mapTo(panel, button.rect().center()))
    opened = []
    monkeypatch.setattr(window, "_on_open", lambda: opened.append(True))
    open_button = next(button for button in buttons if button.text() == "Open a model")
    QtTest.QTest.mouseClick(open_button, QtCore.Qt.LeftButton)
    assert opened == [True]
    _click_paint_mode(window, True)
    panel = controller.paint_welcome
    assert panel.isVisible() and not window.viewer_empty_hint.isVisible()
    viewport = window.paint_panel.editor.plotter
    center = panel.mapTo(window.paint_panel.editor, panel.rect().center())
    origin = viewport.mapTo(window.paint_panel.editor, viewport.rect().topLeft())
    assert viewport.rect().translated(origin).contains(center)
    assert all(button.isVisible() and button.isEnabled()
               for button in panel.findChildren(QtWidgets.QPushButton))
    _click_paint_mode(window, False)
    assert window.viewer_empty_hint.isVisible() and not panel.isVisible()
    assert window.paint_panel.editor.document is None and not errors


@pytest.mark.parametrize("initial_paint", [False, True], ids=["arrange", "paint"])
def test_example_preserves_mode_source_and_shared_paint_recipes(desktop, application, tmp_path, initial_paint):
    window, controller, errors, _ = desktop
    _click_paint_mode(window, initial_paint)
    decoration = {name: actor for name, actor in window.viewer.plotter.actors.items()
                  if name.startswith(("__plate_ascii_", "__layer_static_ruler"))}
    assert "__plate_ascii_0__" in decoration and "__plate_ascii_1__" in decoration
    assert any(name.startswith("__layer_static_ruler") for name in decoration)
    source = find_example_file("tutorial_cmy_cubes.3mf")
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    assert controller.try_example()
    application.processEvents()
    editor = window.paint_panel.editor
    document = editor.document
    points = np.concatenate([mesh.vertices for mesh in document.meshes])
    np.testing.assert_allclose((points.min(axis=0)+points.max(axis=0))[:2]/2, [128, 128], atol=1e-6)
    assert points[:, 2].min() == pytest.approx(0, abs=1e-6)
    assert window._paint_active() == initial_paint
    assert window._paint_action.isChecked() == initial_paint
    for name, actor in decoration.items():
        assert window.viewer.plotter.actors.get(name) is actor and actor.GetVisibility(), name
    assert not errors and window._shared_paint_active()
    assert window._shared_paint_workspace.model.document is document
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert Path(window.base_file).parent.resolve() == Path(controller.example_directory.name).resolve()
    assert Path(window.source_file_path).parent.resolve() == Path(controller.example_directory.name).resolve()
    assert window.base_file != str(source)
    assert len(document.meshes) == len(window.model_objects) == 4
    assert all(f"__ID_{oid}__" in name for oid, name in window.model_objects)
    assert {entry["token"] for entry in window.assignments.values()} == {"c", "y", "cy", "cm"}
    assert {entry["token"] for entry in editor._mapping.values()} == {"c", "y", "cy", "cm"}
    assert not editor.dirty and not editor._undo
    for mesh in document.meshes:
        np.testing.assert_array_equal(mesh.face_rgba, mesh.source_rgba)
        assert not np.all(mesh.face_rgba[:, :3] == [180, 180, 180])
    project = tmp_path / "edited-example.llpaint"
    save_paint_document(document, project)
    saved = load_paint_document(project)
    assert saved.metadata["paint_recipe_preferences"] == document.metadata["paint_recipe_preferences"]
    for original, reopened in zip(document.meshes, saved.meshes):
        np.testing.assert_array_equal(original.source_rgba, reopened.source_rgba)
    active_plotter = editor.plotter if initial_paint else window.viewer.plotter
    def capture_viewport():
        active_plotter.render()
        application.processEvents()
        if isinstance(active_plotter, QtWidgets.QOpenGLWidget):
            frame = active_plotter.grabFramebuffer().convertToFormat(QtGui.QImage.Format_RGB888)
            assert not frame.isNull()
            rows = np.frombuffer(frame.constBits().asstring(frame.byteCount()), dtype=np.uint8)
            rgb = rows.reshape(frame.height(), frame.bytesPerLine())[:, :frame.width() * 3]
            return rgb.reshape(frame.height(), frame.width(), 3).copy()
        return np.asarray(active_plotter.screenshot(return_img=True)).copy()

    # Compare the model to its own hidden control. The background and plate
    # decorations can vary with the graphics driver and do not prove a mesh rendered.
    actors = list(editor._actors.values() if initial_paint else window.viewer.actors_by_name.values())
    visible = capture_viewport()
    try:
        for actor in actors:
            actor.SetVisibility(False)
        hidden = capture_viewport()
    finally:
        for actor in actors:
            actor.SetVisibility(True)
        active_plotter.render()
    assert np.count_nonzero(np.any(visible != hidden, axis=2)) > 500
    assert not controller.paint_welcome.isVisible()
    assert not window.viewer_empty_hint.isVisible()
    _click_paint_mode(window, not initial_paint)
    _click_paint_mode(window, initial_paint)
    for name, actor in decoration.items():
        assert window.viewer.plotter.actors.get(name) is actor and actor.GetVisibility(), name
    _click_paint_mode(window, False)
    window._set_viewer_hint("Preview temporarily unavailable")
    application.processEvents()
    assert window.viewer_empty_hint.isVisible()
    assert not window.viewer_empty_hint.actions.isVisible()
    window._set_viewer_hint(None)


def test_example_export_uses_tutorial_height_after_project_reopen_without_affecting_other_models(
        desktop, monkeypatch, tmp_path):
    window, controller, errors, _ = desktop
    editor = window.paint_panel.editor
    observed = []
    exports = []

    def accept_export(dialog):
        height = dialog.findChild(QtWidgets.QDoubleSpinBox, "geometryExportLayerHeight")
        observed.append(height.value())
        return QtWidgets.QDialog.Accepted

    monkeypatch.setattr(QtWidgets.QDialog, "exec_", accept_export)
    monkeypatch.setattr(file_dialogs, "get_save_file_name",
                        lambda *args: (str(tmp_path / "tutorial.3mf"), ""))
    monkeypatch.setattr(editor, "start_export", lambda output, **settings: exports.append(settings))
    assert controller.try_example()
    window._on_weave()
    project = tmp_path / "saved tutorial.llpaint"
    save_paint_document(editor.document, project)
    assert editor.open_path(project)
    window._on_weave()
    assert observed == [0.16, 0.16]
    assert [settings["layer_height"] for settings in exports] == [0.16, 0.16]

    # Opening an ordinary model must not inherit the previous tutorial's default.
    assert editor.open_path(find_example_file("tutorial_cmy_cubes.3mf"))
    window._on_weave()
    assert observed[-1] == 0.2 and exports[-1]["layer_height"] == 0.2
    assert not errors


def test_benchy_export_budget_is_visible_and_does_not_leak_to_other_models(desktop, monkeypatch, tmp_path):
    window, controller, errors, _ = desktop
    editor = window.paint_panel.editor
    source = find_example_file("tutorial_cmy_benchy_cutup.3mf")
    original = hashlib.sha256(source.read_bytes()).hexdigest()
    observed = []

    def inspect_export(dialog):
        memory = dialog.findChild(QtWidgets.QSpinBox, "geometryExportMemoryBudget")
        summary = dialog.findChild(QtWidgets.QLabel, "geometryExportEstimate")
        assert f"Export memory budget: {memory.value():,} MiB" in summary.text()
        observed.append(memory.value())
        return QtWidgets.QDialog.Rejected

    monkeypatch.setattr(QtWidgets.QDialog, "exec_", inspect_export)
    assert controller.try_benchy_example()
    assert not window._paint_active() and not window._paint_action.isChecked()
    assert "larger example" in window.status_bar.currentMessage()
    assert "0.16 mm layers · filaments C, M, Y" in window.model_info_label.text()
    window._on_weave()
    project = tmp_path / "saved benchy.llpaint"
    save_paint_document(editor.document, project)
    assert editor.open_path(project)
    window._on_weave()
    assert controller.try_example()
    window._on_weave()
    assert editor.open_path(find_example_file("tutorial_cmy_cubes.3mf"))
    window._on_weave()
    assert observed == [4096, 4096, 2048, 2048]
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original
    assert not errors


def test_repeating_example_replaces_private_copy_without_modifying_source(desktop, application):
    window, controller, errors, _ = desktop
    assert controller.try_example()
    first = Path(controller.example_directory.name)
    assert controller.try_example()
    application.processEvents()
    second = Path(controller.example_directory.name)
    assert first != second
    assert not first.exists()
    assert Path(window.base_file).parent.resolve() == second.resolve()
    assert second.exists() and not errors


def test_cancelled_example_keeps_edits_previous_copy_and_result(desktop, application, monkeypatch, tmp_path):
    from layerloom import desktop_ui
    window, controller, errors, _ = desktop
    assert controller.try_example()
    first = Path(controller.example_directory.name)
    editor = window.paint_panel.editor
    editor.fill_mesh(0, [255, 0, 0, 255])
    document, undo = editor.document, list(editor._undo)
    colors = document.meshes[0].face_rgba.copy()
    controller.weave_complete(tmp_path / "previous-output.3mf")
    created = []
    temporary_directory = desktop_ui.tempfile.TemporaryDirectory
    def record_temporary(*args, **kwargs):
        directory = temporary_directory(*args, **kwargs)
        created.append(Path(directory.name))
        return directory
    monkeypatch.setattr(desktop_ui.tempfile, "TemporaryDirectory", record_temporary)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *args: QtWidgets.QMessageBox.Cancel)
    assert not controller.try_example()
    application.processEvents()
    assert editor.document is document and editor.dirty
    assert len(editor._undo) == len(undo) and all(a is b for a, b in zip(editor._undo, undo))
    np.testing.assert_array_equal(editor.document.meshes[0].face_rgba, colors)
    assert Path(controller.example_directory.name) == first and first.exists()
    assert created and all(not path.exists() for path in created)
    assert controller.result_dock.isVisible() and not errors


def test_failed_example_load_keeps_previous_private_copy(desktop, monkeypatch):
    window, controller, errors, _ = desktop
    assert controller.try_example()
    first = Path(controller.example_directory.name)
    document = window.paint_panel.editor.document
    attempted = []
    def decline(path):
        attempted.append(Path(path))
        assert Path(path).exists()
        return False
    monkeypatch.setattr(window, "open_model_path", decline)
    assert not controller.try_example()
    assert attempted and not attempted[0].parent.exists()
    assert controller.example_directory.name == str(first) and first.exists()
    assert window.paint_panel.editor.document is document and not errors


def test_benchy_toolbar_routes_private_copy_through_mode_preserving_loader(desktop, application, monkeypatch):
    window, controller, errors, _ = desktop
    source = find_example_file("tutorial_cmy_benchy_cutup.3mf")
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    loaded = []
    def decline_after_inspection(path):
        local = Path(path)
        loaded.append(local)
        assert local != source and local.name == source.name
        assert hashlib.sha256(local.read_bytes()).hexdigest() == before
        return False
    monkeypatch.setattr(window, "open_model_path", decline_after_inspection)
    monkeypatch.setattr(window, "_load_canonical_model", lambda *args: pytest.fail("Examples must use shared Paint loading"))
    window._load_example_action.trigger()
    application.processEvents()
    assert len(loaded) == 1 and not loaded[0].parent.exists()
    assert not window._paint_active() and not window._paint_action.isChecked()
    assert controller.example_directory is None
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert not errors


def test_paint_completion_uses_report_layer_height_in_result_panel(desktop, application, monkeypatch, tmp_path):
    window, controller, errors, _ = desktop
    window.layer_height_spin.setValue(.16)
    output = tmp_path / "painted geometry.3mf"
    report = {"output_3mf": str(output), "layer_height_mm": .24}
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *args: pytest.fail("Success must not open a modal alert"))
    window.paint_panel.editor._export_success(report)
    application.processEvents()
    assert controller.result_dock.isVisible()
    assert controller.output_path == output.resolve()
    text = controller.result_text.text()
    assert output.name in text and str(output.parent) in text
    assert "0.24 mm for both first and subsequent layers" in text
    assert "disable adaptive layer height" in text
    assert "0.16" not in text and not errors


def test_legacy_weave_completion_hook_remains_available(desktop, application, tmp_path):
    window, controller, errors, _ = desktop
    window.layer_height_spin.setValue(.16)
    output = tmp_path / "legacy-woven.3mf"
    window._on_weave_complete(output)
    application.processEvents()
    assert controller.result_dock.isVisible()
    assert controller.output_path == output.resolve()
    assert "0.16 mm" in controller.result_text.text() and not errors


def test_example_save_and_export_defaults_outlive_private_copy(desktop, monkeypatch, tmp_path):
    window, controller, errors, _ = desktop
    documents = tmp_path / "LayerLoom"
    documents.mkdir()
    monkeypatch.setattr("layerloom.desktop_ui.default_output_directory", lambda: documents)
    assert controller.try_example()
    private = Path(controller.example_directory.name).resolve()
    editor = window.paint_panel.editor
    project = Path(editor.default_save_path(".llpaint"))
    geometry = Path(editor.default_save_path("_geometry.3mf"))
    assert project.parent == geometry.parent == documents
    assert project.name == "tutorial_cmy_cubes.llpaint"
    assert geometry.name == "tutorial_cmy_cubes_geometry.3mf"
    assert private not in project.parents and private not in geometry.parents
    monkeypatch.setattr(file_dialogs, "get_save_file_name", lambda _parent, _title, default, _filter: (default, ""))
    assert editor.save_dialog() and project.is_file()
    saved = project.read_bytes()
    assert controller.try_example()
    assert not private.exists()
    assert project.read_bytes() == saved and not errors


def test_welcome_loads_benchy_with_equal_buttons(desktop, application, tmp_path):
    window, controller, errors, _ = desktop
    panel = window.viewer_empty_hint
    buttons = panel.actions.findChildren(QtWidgets.QPushButton)
    assert [button.text() for button in buttons] == ["Load example", "Open a model"]
    assert abs(buttons[0].width() - buttons[1].width()) <= 1
    assert window.grab().save(str(tmp_path / "welcome.png"))
    QtTest.QTest.mouseClick(buttons[0], QtCore.Qt.LeftButton)
    application.processEvents()
    assert Path(window.paint_panel.editor.document.source_path).name == "tutorial_cmy_benchy_cutup.3mf"
    assert not window._paint_active() and not errors
