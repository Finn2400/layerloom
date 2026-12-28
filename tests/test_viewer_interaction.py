"""What a click hits and what cancelling a drag undoes, without opening a window."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

pytest.importorskip("pyvistaqt")
pytestmark = pytest.mark.gui

from layerloom.gui_app import _load_current_gui_module


class Picker:
    """Finds an actor only at the listed VTK positions."""

    def __init__(self, hits):
        self.hits, self.tried, self.actor = hits, [], None

    def Pick(self, x, y, z, renderer):
        self.tried.append((x, y))
        self.actor = self.hits.get((x, y))

    def GetActor(self):
        return self.actor

    def GetPickPosition(self):
        return 1.0, 2.0, 3.0

    def GetCellId(self):
        return 7


def mouse(x, y, button="LeftButton"):
    from qtpy import QtCore
    return SimpleNamespace(button=lambda: getattr(QtCore.Qt, button), pos=lambda: QtCore.QPoint(x, y))


@pytest.fixture
def viewer(monkeypatch):
    """The current viewer class around two real actors and a stand-in plotter."""
    import pyvista as pv
    cls = _load_current_gui_module().EmbeddedPVViewerV65
    viewer = cls.__new__(cls)
    plotter = MagicMock(window_size=(800, 600))
    plotter.height.return_value, plotter.devicePixelRatioF.return_value = 300, 2.0
    monkeypatch.setattr(cls, "__getattr__", lambda self, name: MagicMock(name=name), raising=False)
    # Cursors and labels would need a running application.
    for name in ("_set_viewer_cursor", "_show_rotation_feedback", "_hide_rotation_feedback"):
        monkeypatch.setattr(cls, name, lambda self, *args: None)
    viewer.plotter, viewer.tool_mode = plotter, "gizmo"
    viewer.actors_by_name = {name: pv.Actor(mapper=pv.DataSetMapper(pv.Cube(center=(x, 100, 5))))
                             for name, x in (("a", 100), ("b", 110))}
    viewer.gizmo_actors, viewer.selection_outline_actor = {}, None
    viewer._active_move = viewer._active_rotation = viewer._active_drag = None
    viewer._temp_transform_active, viewer._plate_warning_state, viewer._profile_enabled = False, None, False
    viewer._cursor_kind, viewer._v65_observer_ids = "default", [1]
    viewer._hover_model_pick_cache, viewer._hover_model_pick_last_at = None, 0.0
    # Look straight down: 10 pixels per millimetre.
    monkeypatch.setattr(cls, "_display_pos", lambda self, point: np.asarray(point, dtype=float) * [10, 10, 0])
    viewer.committed, viewer.cancelled = [], []
    viewer.on_rotation_commit = lambda rotation, center=None: viewer.committed.append(rotation)
    viewer.on_tool_cancel = lambda: viewer.cancelled.append(True)
    viewer.on_rotation_status = None
    return viewer


def matrices(viewer):
    return [np.array(actor.user_matrix) for actor in viewer.actors_by_name.values()]


def test_empty_space_does_not_pick_the_part_mirrored_above_it(viewer):
    part = viewer.actors_by_name["a"]
    viewer._picker = Picker({(400, 412): part})
    assert viewer._pick_at_display((400, 412))[:3] == ("a", part, 7)
    assert viewer._pick_at_display((400, 600 - 412)) == (None, None, -1, None)
    assert viewer._picker.tried == [(400, 412), (400, 188)]


def test_pressing_a_ring_converts_the_qt_position_before_picking(viewer, monkeypatch):
    ring = object()
    viewer.gizmo_actors = {"z": ring}
    # Qt (100, 50) in a 300 pixel high window on a 2x display.
    viewer._picker = Picker({(200, 500): ring})
    monkeypatch.setattr(type(viewer), "_actor_name", lambda self, actor: "__gizmo_z__" if actor is ring else None)
    monkeypatch.setattr(type(viewer), "_pick_gizmo_ring_at_display", lambda *args, **kwargs: (None, None, 1e9))
    started = []
    monkeypatch.setattr(type(viewer), "_start_rotation_drag", lambda self, *args: started.append(args) or True)
    assert viewer._qt_mouse_press(mouse(100, 50))
    assert viewer._picker.tried == [(200, 500)]
    (axis, point, display), = started
    assert axis == "z" and point.tolist() == [1, 2, 3] and display == (200, 500)


@pytest.mark.parametrize("cancel", ["escape", "right button", "other tool", None])
def test_only_releasing_the_mouse_commits_a_rotation(viewer, cancel):
    before = matrices(viewer)
    assert viewer._start_rotation_drag("z", (125, 100, 5), (1250, 1000))
    viewer._update_rotation_drag((1250, 1200))
    assert not np.allclose(matrices(viewer), before)
    if cancel == "escape":
        assert viewer._handle_escape()
    elif cancel == "right button":
        viewer._on_right_button_press()
    elif cancel == "other tool":
        viewer.set_tool_mode("move")
    else:
        viewer._finish_rotation_drag()
    assert viewer._active_rotation is None
    if cancel is None:
        assert len(viewer.committed) == 1
        assert not np.allclose(viewer.committed[0], np.eye(3))
    else:
        assert not viewer.committed
        np.testing.assert_allclose(matrices(viewer), before)
        assert viewer.cancelled == ([] if cancel == "other tool" else [True])
        viewer._finish_rotation_drag()  # The late mouse release changes nothing.
        assert not viewer.committed


def test_place_rests_all_parts_where_they_are_now(viewer, monkeypatch):
    viewer._surface_place_cache = {}
    monkeypatch.setattr(type(viewer), "_display_ray", lambda self, pos: (np.array([*pos, 50.0]), np.array([0, 0, -1.0])))
    lowered = np.eye(4)
    lowered[2, 3] = -4
    viewer.actors_by_name["b"].user_matrix = lowered
    # Cubes of 1 mm at x = 100 and x = 110, the second one 4 mm lower.
    turn, patch = viewer._surface_pick_result_at_display((105, 100))
    lowest = [((np.asarray(actor.mapper.dataset.points) + matrix[:3, 3]) @ turn.T)[:, 2].min()
              for actor, matrix in zip(viewer.actors_by_name.values(), matrices(viewer))]
    assert lowest[0] == pytest.approx(lowest[1])
    np.testing.assert_allclose(patch.points @ turn.T @ [0, 0, 1], lowest[0], atol=1e-4)
    assert viewer._surface_pick_result_at_display((50, 50)) is None
    # A changed placement asks again, also after Place was switched on.
    viewer.actors_by_name["b"].user_matrix = np.eye(4)
    viewer.set_tool_mode("surface")
    turn, _patch = viewer._surface_pick_result_at_display((105, 100))
    np.testing.assert_allclose(turn @ [0, 0, 1], [0, 0, -1], atol=1e-12)


@pytest.mark.parametrize("tool", ["normal", "surface"])
def test_only_a_still_pointer_clicks(viewer, monkeypatch, tool):
    viewer.tool_mode, viewer._normal_click_press, viewer._camera_drag_forwarded = tool, None, False
    clicks, pointer = [], [400, 400]
    monkeypatch.setattr(type(viewer), "_current_event_xy", lambda self: tuple(pointer))
    monkeypatch.setattr(type(viewer), "_handle_left_click", lambda self, pos: clicks.append(("normal", pos)))
    monkeypatch.setattr(type(viewer), "_commit_surface_pick_at_display", lambda self, pos: clicks.append(("surface", pos)))
    # On a 2x display, a hand that trembles by 4 points moves 8 pixels.
    for start, end in ((400, 408), (400, 440)):
        pointer[0] = start
        viewer._on_left_button_press()
        pointer[0] = end
        viewer._on_left_button_release()
    viewer._on_left_button_release()  # Pressed somewhere else.
    assert clicks == [(tool, (408, 400))]
