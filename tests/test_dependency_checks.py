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


def test_lock_file_records_the_declared_core_dependency_limits():
    """``uv sync --locked`` refuses to install when these two lists differ."""
    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet

    project, _lock, locked = _projects()
    declared = sorted((re.sub(r"[-_.]+", "-", r.name).lower(), str(r.specifier))
                      for r in map(Requirement, project["dependencies"]))
    recorded = sorted((item["name"], str(SpecifierSet(item.get("specifier", ""))))
                      for item in locked["metadata"]["requires-dist"]
                      if "extra ==" not in item.get("marker", ""))
    assert declared == recorded


def test_locked_manifold_version_is_inside_the_declared_limit():
    from packaging.requirements import Requirement

    project, lock, _locked = _projects()
    requirement = next(r for r in map(Requirement, project["dependencies"]) if r.name == "manifold3d")
    versions = [item["version"] for item in lock["package"] if item["name"] == "manifold3d"]
    assert versions and all(requirement.specifier.contains(version) for version in versions)
    # 4.0 removed FillRule, which every extruded layer needs.
    assert not requirement.specifier.contains("4.0.0")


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
