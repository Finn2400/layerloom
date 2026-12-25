"""Offscreen subprocess lifecycle checks; no source or result mesh is loaded."""
from __future__ import annotations

import os

import sys
import time

import pytest

QtWidgets=pytest.importorskip('qtpy.QtWidgets')
QtCore=pytest.importorskip('qtpy.QtCore')


@pytest.fixture(scope='module')
def app():
    with pytest.MonkeyPatch.context() as env:
        if "QT_QPA_PLATFORM" not in os.environ:
            env.setenv("QT_QPA_PLATFORM", "offscreen")
        instance = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        yield instance


def wait_until(app, predicate, seconds=5):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        app.processEvents()
        if predicate():return
        time.sleep(.01)
    raise AssertionError('Qt worker did not reach expected state')


def configured_dialog(tmp_path):
    from layerloom.contour_gui import create_contour_dialog
    source=tmp_path/'source.3mf';source.write_bytes(b'fixture')
    output=tmp_path/'output.3mf'
    dialog=create_contour_dialog()
    dialog.input.setText(str(source));dialog.output.setText(str(output))
    return dialog,output


def test_worker_success_and_bounded_log(app,monkeypatch,tmp_path):
    from layerloom import contour_gui
    dialog,output=configured_dialog(tmp_path)
    script=f"from pathlib import Path; Path({str(output)!r}).write_bytes(b'fixture'); print('layer 1/1'); [print(i) for i in range(650)]"
    monkeypatch.setattr(contour_gui,'contour_command',lambda *a,**k:[sys.executable,'-c',script])
    dialog.start()
    wait_until(app,lambda:dialog.run_button.isEnabled())
    assert dialog.progress.value()==100
    assert 'Saved' in dialog.status.text()
    assert dialog.log.document().blockCount()<=500
    assert output.exists()
    dialog.close();dialog.deleteLater();app.processEvents()


def test_exit_zero_without_output_not_success(app,monkeypatch,tmp_path):
    from layerloom import contour_gui
    dialog,_=configured_dialog(tmp_path)
    monkeypatch.setattr(contour_gui,'contour_command',lambda *a,**k:[sys.executable,'-c',"print('nothing written')"])
    dialog.start()
    wait_until(app,lambda:dialog.run_button.isEnabled())
    assert dialog.progress.value()==0
    assert 'failed' in dialog.status.text()
    dialog.close();dialog.deleteLater();app.processEvents()


def test_cancel_worker(app,monkeypatch,tmp_path):
    from layerloom import contour_gui
    dialog,_=configured_dialog(tmp_path)
    monkeypatch.setattr(contour_gui,'contour_command',lambda *a,**k:[sys.executable,'-c','import time; time.sleep(30)'])
    dialog.start()
    wait_until(app,lambda:dialog.process.state()==QtCore.QProcess.Running)
    dialog.cancel()
    # A Windows console worker can ignore terminate(). Allow the five-second
    # grace timer to kill it and Qt to deliver the finished signal.
    wait_until(app, lambda: dialog.run_button.isEnabled(), seconds=15)
    assert dialog.cancelled and 'cancelled' in dialog.status.text().lower()
    assert dialog.progress.value()==0
    dialog.close();dialog.deleteLater();app.processEvents()


def test_a_worker_stopped_by_force_leaves_no_scratch_files(app, monkeypatch, tmp_path):
    from layerloom import contour_gui
    dialog, _ = configured_dialog(tmp_path)
    # Like a Windows console program, this one does not react to a polite request.
    script = ("import pathlib, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
              "pathlib.Path(sys.argv[1], 'spool').write_bytes(b'x'); print('layer 1/9', flush=True); time.sleep(30)")
    monkeypatch.setattr(contour_gui, 'contour_command',
                        lambda *a, options, **k: [sys.executable, '-c', script, options.scratch_dir])
    dialog.start()
    wait_until(app, lambda: list(tmp_path.glob('layerloom_run_*/spool')), seconds=15)
    wait_until(app, lambda: 'layer 1' in dialog.log.toPlainText(), seconds=15)
    dialog.process.kill()
    wait_until(app, lambda: dialog.run_button.isEnabled(), seconds=15)
    assert [path.name for path in tmp_path.iterdir()] == ['source.3mf']
    dialog.close(); dialog.deleteLater(); app.processEvents()


def test_a_wrong_setting_leaves_no_scratch_folder(app, monkeypatch, tmp_path):
    from layerloom import contour_gui
    dialog, _ = configured_dialog(tmp_path)
    monkeypatch.setattr(QtWidgets.QMessageBox, 'warning', lambda *a: None)
    def refuse(*a, **k): raise ValueError('wrong')
    monkeypatch.setattr(contour_gui, 'contour_command', refuse)
    dialog.start()
    assert [path.name for path in tmp_path.iterdir()] == ['source.3mf']
    dialog.close(); dialog.deleteLater(); app.processEvents()


def test_same_first_height_display_tracks_layer_height(app,tmp_path):
    dialog,_=configured_dialog(tmp_path)
    dialog.layer.setValue(.2)
    assert dialog.first.value()==.2 and not dialog.first.isEnabled()
    dialog.same_first.setChecked(False);dialog.first.setValue(.16)
    dialog.layer.setValue(.12)
    assert dialog.first.value()==.16 and dialog.first.isEnabled()
    dialog.same_first.setChecked(True)
    assert dialog.first.value()==.12 and not dialog.first.isEnabled()
    dialog.close();dialog.deleteLater();app.processEvents()
