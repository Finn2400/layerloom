"""Follow the display scale of Windows and Linux. On macOS, Qt always does."""
from __future__ import annotations

from PyQt5 import QtCore, QtGui, QtWidgets


def start_qt(arguments: list[str]) -> QtWidgets.QApplication:
    """The running Qt application, or a new one that follows the display scale.

    Qt 5 must be told before it starts. Otherwise everything measured in pixels
    stays small on a scaled display, while text in points grows and is cut off.
    """
    app = QtWidgets.QApplication.instance()
    if app is None:
        QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_EnableHighDpiScaling)
        QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_UseHighDpiPixmaps)
        # Whole steps only would turn 125% into 100%, and 150% into 200%.
        QtGui.QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            QtCore.Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        # Windows would put a "?" without any function into the title bar of each dialog.
        QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_DisableWindowContextHelpButton)
        app = QtWidgets.QApplication(arguments)
    return app


def fit_to_screen(window: QtWidgets.QWidget, width: int, height: int, *, least: tuple[int, int] = (0, 0)) -> None:
    """Open ``window`` at this size, or smaller where its screen has less room.

    A 1920 x 1080 laptop at 150% has 1280 x 680, and the title bar needs some.
    """
    room = window.screen().availableSize() - QtCore.QSize(0, 40)
    window.setMinimumSize(QtCore.QSize(*least).boundedTo(room))
    window.resize(QtCore.QSize(width, height).boundedTo(room))


class OwnScreenPixels:
    """Mixin for a pyvistaqt view: draw in the pixels of the screen it is on.

    pyvistaqt looks at the scale only when the view changes its size. After a
    move to a screen of another scale, clicks would miss the model.
    """

    _drawn_ratio = None

    def _getPixelRatio(self) -> float:
        # Versions before 0.12 ask here, and would use the screen under the pointer.
        return self.devicePixelRatioF()

    def resizeEvent(self, event):
        self._drawn_ratio = self.devicePixelRatioF()
        super().resizeEvent(event)

    def paintEvent(self, event):
        if self._drawn_ratio not in (None, self.devicePixelRatioF()):
            self.resizeEvent(QtGui.QResizeEvent(self.size(), self.size()))
        super().paintEvent(event)
