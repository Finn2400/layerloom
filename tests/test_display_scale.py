"""The interface follows the display scale, and still fits into the smaller room that leaves."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

pytest.importorskip("PyQt5.QtWidgets")
pytestmark = pytest.mark.gui


def run(script: str, *, percent: int) -> dict:
    """Run a script without a screen, at the text size that Windows reports for this scale."""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_FONT_DPI=str(96 * percent // 100))
    for name in ("QT_SCALE_FACTOR", "QT_AUTO_SCREEN_SCALE_FACTOR", "QT_ENABLE_HIGHDPI_SCALING"):
        env.pop(name, None)
    if sys.platform == "win32":  # Without a screen, Qt does not find the fonts of Windows by itself.
        env["QT_QPA_FONTDIR"] = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts")
    result = subprocess.run([sys.executable, "-X", "utf8", "-c", script], env=env, capture_output=True,
                            text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("percent", [100, 125, 150, 200])
def test_qt_follows_the_display_scale(percent):
    found = run('''
import json
from PyQt5 import QtCore
from layerloom.display_scale import start_qt
app = start_qt([])
assert start_qt([]) is app
assert app.testAttribute(QtCore.Qt.AA_DisableWindowContextHelpButton)
print(json.dumps({"ratio": app.devicePixelRatio(), "text": app.primaryScreen().logicalDotsPerInch()}))
''', percent=percent)
    # Text keeps its size beside everything else, because both are scaled together.
    assert found == {"ratio": percent / 100, "text": 96}


MAIN_WINDOW = '''
import json
import sys
from PyQt5 import QtCore, QtGui, QtWidgets
import pyvistaqt

class Anything:
    """Stands in for whatever the window asks of the 3D view."""
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return Anything()
    def __call__(self, *args, **kwargs):
        return Anything()
    def __iter__(self):
        return iter(())
    def __bool__(self):
        return False
    def __float__(self):
        return 1.0
    __getitem__ = __call__

class NoView(QtWidgets.QWidget):
    __getattr__ = Anything.__getattr__
    def __init__(self, parent=None, **kwargs):
        super().__init__(parent)

pyvistaqt.QtInteractor = NoView
from layerloom.display_scale import start_qt
from layerloom.gui_app import _load_current_gui_module
app = start_qt([])
if sys.platform == "win32":
    app.setFont(QtGui.QFont("Tahoma", 8))  # What Qt 5 uses there.
app, window = _load_current_gui_module().create_main_window()
'''


def test_every_button_is_readable_on_a_small_laptop():
    pytest.importorskip("pyvistaqt")
    found = run(MAIN_WINDOW + '''
room = window.screen().availableSize()
found = {"opens on the screen": window.width() <= room.width() and window.height() <= room.height()}
window.setMinimumSize(1, 1)
window.resize(1280, 650)  # What 1920 x 1080 at 150% leaves for the window's content.
window.show()
for _ in range(3):
    app.processEvents()
column = window.findChild(QtWidgets.QScrollArea, "sidebarScroll")
column.verticalScrollBar().setValue(column.verticalScrollBar().maximum())
app.processEvents()
swatches = window._palette_swatches
found["columns"] = window._palette_columns
found["rows apart"] = all(b.y() - a.y() >= a.height() for a, b in zip(swatches, swatches[window._palette_columns:]))
window.req_buttons["m"].click()
found["filtered"] = [len(window._palette_swatches), all("m" in b.entry["token"] for b in window._palette_swatches)]
window.req_buttons["g"].click()  # No recipe has green as long as green is not added.
found["no match"] = len(window._palette_swatches)
window.add_green_checkbox.click()
found["green added"] = len(window._palette_swatches) > 0
window.req_buttons["m"].click(), window.req_buttons["g"].click(), window.add_green_checkbox.click()
app.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)  # The colors shown before.
app.processEvents()
found["cut off"] = [
    button.text() for button in window.findChildren(QtWidgets.QAbstractButton)
    if button.isVisible() and button.text() and type(button).__name__ != "PaletteSwatchButton"
    and (button.width() < button.sizeHint().width() - 8 or button.height() < button.sizeHint().height())]
swatches = window.palette_scroll
found["colors in view"] = column.viewport().rect().contains(
    QtCore.QRect(swatches.mapTo(column.viewport(), QtCore.QPoint(0, 0)), swatches.size()))
tools, camera = window.viewer_top_overlay.geometry(), window.camera_overlay.geometry()
found["panels apart"] = not tools.intersects(camera) and window.viewer_host.rect().contains(tools.united(camera))
print(json.dumps(found))
''', percent=150)
    columns, filtered = found.pop("columns"), found.pop("filtered")
    assert columns >= 6
    assert filtered[0] > 0 and filtered[1]
    assert found == {"opens on the screen": True, "rows apart": True, "no match": 0, "green added": True,
                     "cut off": [], "colors in view": True, "panels apart": True}


def test_the_camera_buttons_stay_beside_the_tools_while_both_are_readable():
    pytest.importorskip("pyvistaqt")
    found = run(MAIN_WINDOW + '''
tools, camera = window.viewer_top_overlay, window.camera_overlay
window.show()
found = {}
for width in (*range(1900, 1180, -40), 1540):  # At last the size that the window opens with.
    window.resize(width, 980)
    for _ in range(3):
        app.processEvents()
    names = [button for button in tools.findChildren(QtWidgets.QToolButton) if button.isVisible()]
    found[width] = {
        "beside": camera.y() == tools.y(),
        "readable": all(b.width() >= b.fontMetrics().horizontalAdvance(b.text()) + 8 for b in names)
                    and tools.width() >= max(row.minimumSize().width() for row in
                                             (tools.layout().itemAt(1), tools.layout().itemAt(2))),
        "narrower": any(b.width() < b.sizeHint().width() for b in names),
        "apart": not tools.geometry().intersects(camera.geometry())}
print(json.dumps(found))
''', percent=100)
    assert all(step["readable"] and step["apart"] for step in found.values())
    beside = [found[width]["beside"] for width in sorted(found, key=int, reverse=True)]
    assert beside[0] and not beside[-1] and beside == sorted(beside, reverse=True)
    assert any(step["beside"] and step["narrower"] for step in found.values())
    if sys.platform in ("darwin", "win32"):  # Elsewhere the letters may be wider.
        assert found["1540"]["beside"]


def test_the_3d_view_follows_its_window_to_another_screen():
    from PyQt5 import QtCore, QtGui
    from layerloom.display_scale import OwnScreenPixels

    class View:
        screen, drawn, shown = 1.5, [], 0

        def devicePixelRatioF(self):
            return self.screen

        def size(self):
            return QtCore.QSize(300, 200)

        def resizeEvent(self, event):
            self.drawn.append((event.size().width(), self._getPixelRatio()))

        def paintEvent(self, event):
            self.shown += 1

    class FollowingView(OwnScreenPixels, View):
        pass

    view = FollowingView()
    view.paintEvent(None)
    view.resizeEvent(QtGui.QResizeEvent(view.size(), view.size()))
    view.paintEvent(None)
    assert view.drawn == [(300, 1.5)]
    view.screen = 1.0
    view.paintEvent(None)
    view.paintEvent(None)
    assert view.drawn == [(300, 1.5), (300, 1.0)] and view.shown == 4
