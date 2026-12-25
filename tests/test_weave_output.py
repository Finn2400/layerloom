"""The finished file of the layer-based weave: exact points, no leftovers, no lost work."""
from __future__ import annotations

import errno
import os
import tempfile

import numpy as np
import pytest
import trimesh

from layerloom import publish, weave
from layerloom.export import write_basic_3mf
from layerloom.ingest import read_parts


@pytest.fixture
def cube(tmp_path):
    """A 1 mm cube that takes the layer-based weave through several colors."""
    mesh = trimesh.creation.box(extents=[1, 1, 1])
    mesh.apply_translation([100.1, 100.1, .5])
    folder = tmp_path / "models"
    folder.mkdir()
    write_basic_3mf([("cube__PAT_cmy__", mesh)], str(folder / "cube.3mf"))
    return folder / "cube.3mf"


def _weave(source, **options):
    return weave.weave_pipeline(str(source), step=.1, export_stls=False, verbose=False, first_layer_color="off", **options)


def test_points_keep_their_places(cube):
    """Reading and saving used to round to 32 bits, which moves 99.6 mm to 99.599998474."""
    points = np.concatenate([mesh.vertices for _, mesh in read_parts([_weave(cube)["output_path"]])])
    assert {points[:, 0].min(), points[:, 0].max()} == {99.6, 100.6}
    # Layers leave a gap of a thousandth of a millimeter between them.
    assert set(points[:, 2]) == {round(n / 10 + gap, 4) for n in range(10) for gap in (.0005, .0995)}


def test_layers_of_a_hollow_part_are_closed(tmp_path):
    """Slicers report open edges as errors. Layers around a hole used to have some."""
    outer, cavity = trimesh.creation.box(extents=[1, 1, 1]), trimesh.creation.box(extents=[.5, .5, .5])
    cavity.invert()
    hollow = trimesh.util.concatenate([outer, cavity])
    hollow.apply_translation([100, 100, .5])
    write_basic_3mf([("hollow__PAT_cmy__", hollow)], str(tmp_path / "hollow.3mf"))
    colors = [mesh for _, mesh in read_parts([_weave(tmp_path / "hollow.3mf")["output_path"]])]
    assert len(colors) == 3 and all(mesh.is_volume for mesh in colors)
    # The gaps between the layers take away 0.005 mm of solid and 0.005 mm of hollow height.
    assert sum(mesh.volume for mesh in colors) == pytest.approx(1 - .125 - .005 - .005 * .75, abs=1e-6)


def test_nothing_is_left_behind(cube, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    result = _weave(cube)
    assert os.path.basename(result["output_path"]) == "cube_woven.3mf"
    assert sorted(os.listdir(cube.parent)) == ["cube.3mf", "cube_woven.3mf"] and not os.listdir(scratch)


def test_a_failed_weave_keeps_the_old_file(cube, monkeypatch):
    old = cube.with_name("cube_woven.3mf")
    old.write_bytes(b"old")

    def disk_full(parts, path, **_):
        open(path, "wb").write(b"half a file")
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(weave, "write_basic_3mf", disk_full)
    with pytest.raises(OSError, match="No space"):
        _weave(cube)
    assert old.read_bytes() == b"old" and sorted(os.listdir(cube.parent)) == ["cube.3mf", "cube_woven.3mf"]


def test_a_locked_old_file_does_not_cost_the_finished_weave(cube, monkeypatch, capsys):
    output, replace = cube.parent / "results" / "woven.3mf", os.replace
    output.parent.mkdir()
    output.write_bytes(b"old")

    def locked(source, target):
        if os.fspath(target) == str(output):
            raise PermissionError(errno.EACCES, "used by another process", str(target))
        return replace(source, target)

    monkeypatch.setattr(os, "replace", locked)
    monkeypatch.setattr(publish.time, "sleep", lambda _: None)
    result = _weave(cube, output_path=str(output))
    assert result["output_path"] == str(output.with_name("woven (2).3mf"))
    assert output.read_bytes() == b"old" and len(read_parts([result["output_path"]])) == 3
    assert "woven.3mf could not be replaced" in capsys.readouterr().out
