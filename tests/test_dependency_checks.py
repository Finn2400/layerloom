"""Dependency declarations, the lock file and the install check must agree."""
from __future__ import annotations

from pathlib import Path
import re

import pytest

from layerloom import doctor


ROOT = Path(__file__).resolve().parents[1]
IMPORT_NAMES = {"mapbox-earcut": "mapbox_earcut", "pillow": "PIL"}


def _projects():
    tomllib = pytest.importorskip("tomllib")
    lock_path = ROOT / "uv.lock"
    if not lock_path.is_file():
        pytest.skip("source checkout only")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    locked = next(item for item in lock["package"] if item["name"] == "layerloom")
    return project, lock, locked


def test_lock_file_records_the_declared_dependency_limits():
    """``uv sync --locked`` refuses to install when these two lists differ."""
    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet

    project, _lock, locked = _projects()
    groups = {"": project["dependencies"], **project["optional-dependencies"]}
    declared = sorted((extra, re.sub(r"[-_.]+", "-", r.name).lower(), str(r.specifier))
                      for extra, values in groups.items() for r in map(Requirement, values))
    recorded = sorted(("".join(re.findall(r"extra == '([^']+)'", item.get("marker", ""))),
                       item["name"], str(SpecifierSet(item.get("specifier", ""))))
                      for item in locked["metadata"]["requires-dist"])
    assert declared == recorded


@pytest.mark.parametrize("name, broken", [
    ("manifold3d", "4.0.0"),  # Lacks FillRule, which every extruded layer needs.
    ("PyQt5", "5.15.12"),     # Crashes as soon as a window opens.
])
def test_known_broken_versions_are_shut_out(name, broken):
    from packaging.requirements import Requirement

    project, lock, _locked = _projects()
    values = project["dependencies"] + project["optional-dependencies"]["gui"]
    requirement = next(r for r in map(Requirement, values) if r.name == name)
    versions = [item["version"] for item in lock["package"] if item["name"] == name.lower()]
    assert versions and all(requirement.specifier.contains(version) for version in versions)
    assert not requirement.specifier.contains(broken)


def test_install_check_imports_every_core_dependency():
    from packaging.requirements import Requirement

    project, _lock, _locked = _projects()
    declared = {re.sub(r"[-_.]+", "-", Requirement(value).name).lower() for value in project["dependencies"]}
    assert {IMPORT_NAMES.get(name, name) for name in declared} == set(doctor.CORE_IMPORTS)


def test_install_check_reports_a_missing_numba(monkeypatch, capsys):
    real = doctor.importlib.import_module

    def missing(name, *args):
        if name == "numba":
            raise ModuleNotFoundError("No module named 'numba'")
        return real(name, *args)

    monkeypatch.setattr(doctor.importlib, "import_module", missing)
    assert doctor._check_imports(doctor.CORE_IMPORTS, label="Core imports") == 1
    assert "[FAIL] numba" in capsys.readouterr().out
