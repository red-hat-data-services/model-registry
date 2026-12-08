"""Offline tests for scripts/check_hermetic_build_deps.py (no network access)."""

import importlib.util
import sys
from pathlib import Path

import pytest
from packaging.utils import canonicalize_name
from packaging.version import Version

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_hermetic_build_deps.py"
_spec = importlib.util.spec_from_file_location("check_hermetic_build_deps", _SCRIPT)
hbd = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = hbd
_spec.loader.exec_module(hbd)


class FakeSource:
    def __init__(self, packages):
        self.packages = {(canonicalize_name(n), Version(v)): info for (n, v), info in packages.items()}

    def get(self, name, version):
        return self.packages[(name, version)]


def info(requires_dist=(), build_requires=(), has_sdist=True, requires_python=None):
    return hbd.PackageInfo(has_sdist, requires_python, tuple(requires_dist), tuple(build_requires))


@pytest.fixture
def write(tmp_path):
    def _write(name, text):
        path = tmp_path / name
        path.write_text(text)
        return path

    return _write


# Mirrors the Dec 2026 rhoai-2.25 failure: filelock 4.3.0 added python-sbom[hatch] as a build dependency.
FILELOCK_430 = {
    ("filelock", "4.3.0"): info(build_requires=["hatchling>=1.29", "python-sbom[hatch]>=0.1.2"]),
    ("hatchling", "1.33.0"): info(requires_dist=["packaging>=24.2"], build_requires=["packaging"]),
    ("packaging", "26.3"): info(build_requires=["flit_core>=3.3"]),
    ("flit-core", "3.12.0"): info(),
    ("python-sbom", "0.5.0"): info(
        requires_dist=["packageurl-python>=0.11.1", 'hatchling>=1.28; extra == "hatch"'],
        build_requires=["hatchling"],
    ),
    ("packageurl-python", "0.17.0"): info(build_requires=["setuptools"]),
    ("setuptools", "84.2.1"): info(),
}


def test_missing_build_dependency_is_reported(write):
    reqs = write("requirements.txt", 'filelock==4.3.0 ; python_version >= "3.11"\n')
    build = write("requirements-build.txt", "hatchling==1.33.0\npackaging==26.3\nflit-core==3.12.0\n")
    pool, errors = hbd.build_pool([reqs, build])
    problems, _ = hbd.check_closure(hbd.parse_requirements_file(reqs), pool, FakeSource(FILELOCK_430), "x86_64")

    assert not errors
    assert [p.message for p in problems] == [
        "'python-sbom[hatch]>=0.1.2' cannot be satisfied (not pinned in any requirement file)"
    ]
    assert problems[0].chain == ("requirements.txt", "filelock==4.3.0", "(build)", "python-sbom[hatch]>=0.1.2")


def test_build_dependency_runtime_deps_and_extras_are_followed(write):
    reqs = write("requirements.txt", "filelock==4.3.0\n")
    # python-sbom is pinned, but its runtime dependency packageurl-python is not.
    build = write(
        "requirements-build.txt",
        "hatchling==1.33.0\npackaging==26.3\nflit-core==3.12.0\npython-sbom==0.5.0\nsetuptools==84.2.1\n",
    )
    pool, _ = hbd.build_pool([reqs, build])
    problems, _ = hbd.check_closure(hbd.parse_requirements_file(reqs), pool, FakeSource(FILELOCK_430), "x86_64")
    assert [p.message for p in problems] == [
        "'packageurl-python>=0.11.1' cannot be satisfied (not pinned in any requirement file)"
    ]

    build.write_text(build.read_text() + "packageurl-python==0.17.0\n")
    pool, _ = hbd.build_pool([reqs, build])
    problems, _ = hbd.check_closure(hbd.parse_requirements_file(reqs), pool, FakeSource(FILELOCK_430), "x86_64")
    assert problems == []


def test_version_outside_specifier_is_reported(write):
    reqs = write("requirements.txt", "filelock==4.3.0\n")
    build = write(
        "requirements-build.txt",
        "hatchling==1.20.0\npackaging==26.3\nflit-core==3.12.0\npython-sbom==0.5.0\n"
        "packageurl-python==0.17.0\nsetuptools==84.2.1\n",
    )
    packages = dict(FILELOCK_430) | {("hatchling", "1.20.0"): info()}
    pool, _ = hbd.build_pool([reqs, build])
    problems, _ = hbd.check_closure(hbd.parse_requirements_file(reqs), pool, FakeSource(packages), "x86_64")
    assert problems and problems[0].message == "'hatchling>=1.29' cannot be satisfied (pinned: 1.20.0)"


def test_markers_are_evaluated_per_platform(write):
    reqs = write(
        "requirements.txt",
        'hf-xet==1.6.0 ; platform_machine == "x86_64" or platform_machine == "aarch64"\n'
        'colorama==0.4.6 ; platform_system == "Windows"\n',
    )
    packages = {("hf-xet", "1.6.0"): info(build_requires=["maturin>=1.7"])}
    pool, _ = hbd.build_pool([reqs])
    roots = hbd.parse_requirements_file(reqs)

    x86_problems, _ = hbd.check_closure(roots, pool, FakeSource(packages), "x86_64")
    s390x_problems, _ = hbd.check_closure(roots, pool, FakeSource(packages), "s390x")
    assert [p.message for p in x86_problems] == [
        "'maturin>=1.7' cannot be satisfied (not pinned in any requirement file)"
    ]
    assert s390x_problems == []


def test_requires_python_excludes_candidate(write):
    reqs = write("requirements.txt", "tool==2.0\n")
    pool, _ = hbd.build_pool([reqs])
    packages = {("tool", "2.0"): info(requires_python=">=3.13")}
    problems, _ = hbd.check_closure(hbd.parse_requirements_file(reqs), pool, FakeSource(packages), "x86_64", "3.12")
    assert problems and "pinned: 2.0" in problems[0].message


def test_unpinned_and_included_requirement_files(write):
    write("requirements.txt", "a==1.0\n")
    downstream = write("requirements-downstream.txt", "# comment\n-r requirements.txt\nb>=2\n")
    pool, errors = hbd.build_pool([downstream])
    assert set(pool.versions) == {"a"}
    assert errors == ["requirements-downstream.txt: 'b>=2' is not pinned with ==; hermetic prefetch needs exact pins"]


@pytest.mark.parametrize(
    ("files", "expected_requires", "expected_warnings"),
    [
        ({}, ("setuptools>=40.8.0",), ()),
        (
            {
                "pyproject.toml": b'[build-system]\nrequires = ["flit_core>=3.2"]\nbuild-backend = "flit_core.buildapi"\n'
            },
            ("flit_core>=3.2",),
            (),
        ),
        (
            {
                "pyproject.toml": b'[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
                b'[tool.hatch.build.hooks.vcs]\ndependencies = ["hatch-vcs"]\n'
            },
            ("hatchling", "hatch-vcs"),
            (),
        ),
        (
            {"setup.py": b'from setuptools import setup\nsetup(name="x", setup_requires=["calver"])\n'},
            ("setuptools>=40.8.0", "calver"),
            (),
        ),
        (
            {"setup.py": b'from setuptools import setup\nsetup(name="x", setup_requires=compute())\n'},
            ("setuptools>=40.8.0",),
            ("setup.py computes setup_requires dynamically; those build deps are not checked",),
        ),
        (
            {"setup.cfg": b"[options]\nsetup_requires =\n    setuptools_scm\n"},
            ("setuptools>=40.8.0", "setuptools_scm"),
            (),
        ),
    ],
)
def test_build_requires_from_sdist(files, expected_requires, expected_warnings):
    assert hbd.build_requires_from_sdist(files) == (expected_requires, expected_warnings)
