"""Parts without a closed surface are woven as well as possible, and the user hears about it."""
from __future__ import annotations

import numpy as np
import trimesh

from layerloom import weave
from layerloom.export import write_basic_3mf
from layerloom.ingest import read_parts
from layerloom.open_parts import open_parts_in_log, open_parts_warning


def _box(x, *, size=(4, 4, 2), lid=True):
    box = trimesh.creation.box(extents=size)
    if not lid:
        box.update_faces(box.face_normals[:, 2] < .5)
    box.apply_translation([x, 100, 1])
    return box


def _weave(folder, capsys, parts):
    """The parts that the log marks, and what the user is told at the end."""
    write_basic_3mf(list(parts.items()), str(folder / "model.3mf"))
    capsys.readouterr()
    result = weave.weave_pipeline(str(folder / "model.3mf"), step=.2, export_stls=False, verbose=False)
    said = capsys.readouterr()
    assert read_parts([result["output_path"]]) and "[done] Weave complete" in said.out
    return open_parts_in_log(said.out), said.err


def test_boxes_without_a_lid_are_woven_and_named(tmp_path, capsys):
    """Their height is a whole number of layers, so their layers look fine: only the parts themselves show it."""
    marked, told = _weave(tmp_path, capsys, {
        "base__PAT_cmy__": _box(100), "cup__PAT_cmy__": _box(110, lid=False), "one color__PAT_c__": _box(120, lid=False),
        "kept as it is__NOWEAVE__": _box(130, lid=False)})
    assert marked == ["cup__PAT_cmy__", "one color__PAT_c__"]
    assert told == f"[surface warning] {open_parts_warning(marked)}\n"


def test_closed_parts_are_not_mentioned(tmp_path, capsys):
    corners = _box(110).triangles.reshape(-1, 3)
    inside_out, cavity, neighbor = _box(120), _box(130, size=(2, 2, 1)), _box(144)
    inside_out.invert()
    cavity.invert()
    neighbor.apply_translation([0, 4, 0])
    assert _weave(tmp_path, capsys, {
        "plain__PAT_cmy__": _box(100),
        "triangles that share no corners__PAT_cmy__":
            trimesh.Trimesh(corners, np.arange(len(corners)).reshape(-1, 3), process=False),
        "inside out__PAT_cmy__": inside_out,
        "hollow__PAT_cmy__": trimesh.util.concatenate([_box(130), cavity]),
        "touching along an edge__PAT_cmy__": trimesh.util.concatenate([_box(140), neighbor]),
    }) == ([], "")


def test_the_message_is_plain_and_short():
    assert open_parts_warning(["lid__ID_3____PAT_cmy__"]) == (
        "1 part does not have a closed surface: “lid”. Some of its layers may print with gaps or extra material. "
        "For a better print, repair the model first, for example in a CAD program, then weave it again.")

    def start(*labels):
        return open_parts_warning(list(labels)).split(" layers may")[0]

    # Copies of a part have the same name for the user. The log tells them apart.
    copies = [f"left__wheel__ID_{number}____PAT_cm____3dmodel_{number}__inst_00{number}" for number in (1, 2)]
    assert start(*copies, "lid") == "3 parts do not have a closed surface: “left__wheel” and “lid”. Some of their"
    assert start("a", "b", "c", "d") == "4 parts do not have a closed surface: “a”, “b”, “c” and “d”. Some of their"
    assert start(*"abcdefg") == "7 parts do not have a closed surface: “a”, “b”, “c” and 4 more. Some of their"
    assert start("__ID_7____PAT_y__") == "1 part does not have a closed surface: “unnamed part”. Some of its"
    assert start("bracket_" * 30 + "upper_left") == (
        "1 part does not have a closed surface: “bracket_bracket_bracket_…cket_upper_left”. Some of its")
