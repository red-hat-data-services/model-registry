#!/usr/bin/env python3
"""Check that pinned requirements are enough for a hermetic, sdist-only pip build.

Konflux prefetches every pin in the requirement files with ``allow_binary: false``
and then runs ``pip install`` with no network access. pip builds every package from
source, so each build backend (and its runtime dependencies, recursively) must also be
pinned. If one is missing, the build fails after a long Konflux run. This check walks
the same dependency closure using PyPI metadata and sdist ``pyproject.toml`` files,
without building anything.

Usage:
    python scripts/check_hermetic_build_deps.py \
        --pool requirements.txt requirements-downstream.txt requirements-build.txt \
        --install requirements-downstream.txt

Archives are only read in memory; nothing from them is extracted or executed.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from packaging.markers import Marker, default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version

# Platforms listed under build-platforms in the Konflux pipeline.
DEFAULT_PLATFORMS = ("x86_64", "aarch64", "ppc64le", "s390x")
DEFAULT_PYTHON = "3.12"
# What pip uses when an sdist has no [build-system] table.
LEGACY_BUILD_REQUIRES = ("setuptools>=40.8.0",)
PYPI = "https://pypi.org"


@dataclass(frozen=True)
class PackageInfo:
    """Facts about one pinned name==version that matter for a from-source install."""

    has_sdist: bool
    requires_python: str | None
    requires_dist: tuple[str, ...]
    build_requires: tuple[str, ...]
    warnings: tuple[str, ...] = ()


class MetadataSource(Protocol):
    def get(self, name: NormalizedName, version: Version) -> PackageInfo: ...


@dataclass
class Pool:
    """Versions available offline, keyed by normalized name (a name can be pinned twice)."""

    versions: dict[NormalizedName, set[Version]] = field(default_factory=dict)
    origin: dict[tuple[NormalizedName, Version], str] = field(default_factory=dict)

    def add(self, name: NormalizedName, version: Version, origin: str) -> None:
        self.versions.setdefault(name, set()).add(version)
        self.origin.setdefault((name, version), origin)


def parse_requirements_file(path: Path, seen: set[Path] | None = None) -> list[tuple[Requirement, str]]:
    """Return (requirement, source file name) pairs, following ``-r`` includes."""
    seen = seen if seen is not None else set()
    path = path.resolve()
    if path in seen:
        return []
    seen.add(path)
    out: list[tuple[Requirement, str]] = []
    for raw in path.read_text().splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-r ", "--requirement ")):
            out.extend(parse_requirements_file(path.parent / line.split(None, 1)[1], seen))
            continue
        if line.startswith("-"):
            continue  # other pip options (index urls, hashes on their own line, ...)
        line = line.split(" --hash", 1)[0].rstrip(" \\")
        out.append((Requirement(line), path.name))
    return out


def pinned_version(req: Requirement) -> Version | None:
    specs = list(req.specifier)
    if len(specs) == 1 and specs[0].operator in ("==", "===") and "*" not in specs[0].version:
        return Version(specs[0].version)
    return None


def build_pool(files: list[Path]) -> tuple[Pool, list[str]]:
    pool, errors = Pool(), []
    for path in files:
        for req, origin in parse_requirements_file(path):
            version = pinned_version(req)
            if version is None:
                errors.append(f"{origin}: '{req}' is not pinned with ==; hermetic prefetch needs exact pins")
                continue
            pool.add(canonicalize_name(req.name), version, origin)
    return pool, errors


def marker_env(machine: str, python: str, extra: str = "") -> dict[str, str]:
    env = dict(default_environment())
    env.update(
        python_version=python,
        python_full_version=f"{python}.0",
        platform_machine=machine,
        sys_platform="linux",
        platform_system="Linux",
        os_name="posix",
        implementation_name="cpython",
        platform_python_implementation="CPython",
        extra=extra,
    )
    return env


def marker_applies(marker: Marker | None, machine: str, python: str, extras: frozenset[str]) -> bool:
    if marker is None:
        return True
    return any(marker.evaluate(marker_env(machine, python, extra)) for extra in (extras or {""}))


@dataclass(frozen=True)
class Problem:
    message: str
    chain: tuple[str, ...]


def check_closure(
    roots: list[tuple[Requirement, str]],
    pool: Pool,
    source: MetadataSource,
    machine: str,
    python: str = DEFAULT_PYTHON,
) -> tuple[list[Problem], list[str]]:
    """Walk runtime + build dependencies from ``roots`` the way pip would offline."""
    problems: list[Problem] = []
    warnings: list[str] = []
    py = Version(python + ".0")
    queue: deque[tuple[Requirement, tuple[str, ...]]] = deque((req, (origin,)) for req, origin in roots)
    visited_extras: set[tuple[NormalizedName, Version, str]] = set()
    visited_build: set[tuple[NormalizedName, Version]] = set()

    while queue:
        req, chain = queue.popleft()
        if not marker_applies(req.marker, machine, python, frozenset()):
            continue
        name = canonicalize_name(req.name)
        here = (*chain, str(req).split(";")[0].strip())
        candidates = []
        for version in sorted(pool.versions.get(name, ()), reverse=True):
            if not req.specifier.contains(version, prereleases=True):
                continue
            info = source.get(name, version)
            if not info.has_sdist:
                continue  # prefetch would already fail; reported separately
            if info.requires_python and not SpecifierSet(info.requires_python).contains(py, prereleases=True):
                continue
            candidates.append((version, info))
        if not candidates:
            pinned = sorted(pool.versions.get(name, ()))
            detail = f"pinned: {', '.join(map(str, pinned))}" if pinned else "not pinned in any requirement file"
            problems.append(Problem(f"'{str(req).split(';')[0].strip()}' cannot be satisfied ({detail})", here))
            continue
        # pip picks the newest available version that satisfies the requirement.
        version, info = candidates[0]
        node = f"{name}=={version}"
        here = (*chain, node + (f"[{','.join(sorted(req.extras))}]" if req.extras else ""))

        for extra in {""} | {canonicalize_name(e) for e in req.extras}:
            if (name, version, extra) in visited_extras:
                continue
            visited_extras.add((name, version, extra))
            for dep in info.requires_dist:
                dep_req = Requirement(dep)
                env = marker_env(machine, python, extra)
                if dep_req.marker is None:
                    if extra:
                        continue  # already queued for the base package
                elif not dep_req.marker.evaluate(env) or (
                    extra and dep_req.marker.evaluate(marker_env(machine, python))
                ):
                    continue
                queue.append((dep_req, here))

        if (name, version) not in visited_build:
            visited_build.add((name, version))
            warnings.extend(f"{node}: {w}" for w in info.warnings)
            for dep in info.build_requires:
                queue.append((Requirement(dep), (*here, "(build)")))

    return problems, warnings


# --- PyPI-backed metadata -------------------------------------------------------------


def _fetch(url: str, attempts: int = 4) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "hermetic-build-deps-check"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as err:
            if err.code < 500 or attempt == attempts:
                raise
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            if attempt == attempts:
                raise
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def setup_requires_from_setup_py(source: bytes) -> list[str] | None:
    """Literal ``setup_requires=[...]`` from setup.py, parsed (never executed). None if not literal."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "setup_requires":
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                return None
            return [value] if isinstance(value, str) else list(value)
    return []


def _read_member(data: bytes, filename: str, wanted: tuple[str, ...]) -> dict[str, bytes]:
    """Read selected top-level files (``<root>/<name>``) from an sdist without extracting it."""
    found: dict[str, bytes] = {}

    def keep(member_name: str) -> str | None:
        parts = member_name.split("/")
        return parts[1] if len(parts) == 2 and parts[1] in wanted else None

    if filename.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for member in archive.namelist():
                if (key := keep(member)) and key not in found:
                    found[key] = archive.read(member)
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
            for member in archive:
                if member.isfile() and (key := keep(member.name)) and key not in found:
                    extracted = archive.extractfile(member)
                    if extracted is not None:
                        found[key] = extracted.read()
    return found


def build_requires_from_sdist(files: dict[str, bytes]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Static build requirements of an sdist, plus warnings for things we cannot see statically."""
    warnings: list[str] = []
    requires: list[str] = []
    pyproject = tomllib.loads(files["pyproject.toml"].decode()) if "pyproject.toml" in files else {}
    build_system = pyproject.get("build-system")
    if build_system is None:
        requires.extend(LEGACY_BUILD_REQUIRES)
    else:
        requires.extend(build_system.get("requires", []))

    backend = (build_system or {}).get("build-backend", "setuptools.build_meta:__legacy__")
    if backend.startswith("hatchling"):
        # hatchling returns build hook dependencies from get_requires_for_build_wheel.
        build = pyproject.get("tool", {}).get("hatch", {}).get("build", {})
        hook_tables = [build.get("hooks", {})]
        hook_tables += [t.get("hooks", {}) for t in build.get("targets", {}).values() if isinstance(t, dict)]
        for hooks in hook_tables:
            for hook in hooks.values():
                if isinstance(hook, dict):
                    requires.extend(hook.get("dependencies", []))
    elif backend.startswith("setuptools"):
        if "setup.cfg" in files:
            cfg = ConfigParser()
            cfg.read_string(files["setup.cfg"].decode(errors="replace"))
            raw = cfg.get("options", "setup_requires", fallback="")
            requires.extend(line.strip() for line in raw.replace(";", "\n").splitlines() if line.strip())
        if b"setup_requires" in files.get("setup.py", b""):
            literal = setup_requires_from_setup_py(files["setup.py"])
            if literal is None:
                warnings.append("setup.py computes setup_requires dynamically; those build deps are not checked")
            else:
                requires.extend(literal)
    return tuple(requires), tuple(warnings)


class PyPISource:
    """Fetches metadata for pinned versions from PyPI, with an optional on-disk cache."""

    def __init__(self, cache_dir: Path | None = None, base_url: str = PYPI):
        self.cache_dir = cache_dir
        self.base_url = base_url.rstrip("/")
        self._memo: dict[tuple[NormalizedName, Version], PackageInfo] = {}

    def _cache_path(self, name: NormalizedName, version: Version) -> Path | None:
        return self.cache_dir / f"{name}-{version}.json" if self.cache_dir else None

    def get(self, name: NormalizedName, version: Version) -> PackageInfo:
        key = (name, version)
        if key in self._memo:
            return self._memo[key]
        cache = self._cache_path(name, version)
        if cache and cache.exists():
            data = json.loads(cache.read_text())
            info = PackageInfo(
                has_sdist=data["has_sdist"],
                requires_python=data["requires_python"],
                requires_dist=tuple(data["requires_dist"]),
                build_requires=tuple(data["build_requires"]),
                warnings=tuple(data["warnings"]),
            )
        else:
            info = self._load(name, version)
            if cache:
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(info.__dict__ | {"requires_dist": list(info.requires_dist)}))
        self._memo[key] = info
        return info

    def _load(self, name: NormalizedName, version: Version) -> PackageInfo:
        try:
            meta = json.loads(_fetch(f"{self.base_url}/pypi/{name}/{version}/json"))
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return PackageInfo(False, None, (), (), (f"{name}=={version} not found on PyPI",))
            raise
        sdists = [u for u in meta["urls"] if u["packagetype"] == "sdist" and not u.get("yanked")]
        if not sdists:
            return PackageInfo(False, meta["info"].get("requires_python"), (), ())
        sdist = sdists[0]
        files = _read_member(_fetch(sdist["url"]), sdist["filename"], ("pyproject.toml", "setup.cfg", "setup.py"))
        build_requires, warnings = build_requires_from_sdist(files)
        requires_dist = tuple(meta["info"].get("requires_dist") or ())
        return PackageInfo(True, meta["info"].get("requires_python") or None, requires_dist, build_requires, warnings)

    def prefetch(self, pool: Pool, workers: int = 16) -> None:
        keys = [(n, v) for n, versions in pool.versions.items() for v in versions]
        with ThreadPoolExecutor(max_workers=workers) as executor:
            list(executor.map(lambda k: self.get(*k), keys))


# --- CLI ------------------------------------------------------------------------------


def run(
    pool_files: list[Path], install_files: list[Path], source: MetadataSource, platforms: list[str], python: str
) -> int:
    pool, errors = build_pool(pool_files)
    if isinstance(source, PyPISource):
        source.prefetch(pool)

    for (name, version), origin in sorted(pool.origin.items()):
        if not source.get(name, version).has_sdist:
            errors.append(f"{origin}: {name}=={version} has no sdist on PyPI (allow_binary is false)")

    roots = [item for path in install_files for item in parse_requirements_file(path)]
    by_message: dict[str, tuple[tuple[str, ...], list[str]]] = {}
    all_warnings: set[str] = set()
    for machine in platforms:
        problems, warnings = check_closure(roots, pool, source, machine, python)
        all_warnings.update(warnings)
        for problem in problems:
            by_message.setdefault(problem.message, (problem.chain, []))[1].append(machine)

    for warning in sorted(all_warnings):
        print(f"warning: {warning}")
    for error in errors:
        print(f"error: {error}")
    for message, (chain, machines) in by_message.items():
        print(f"error: {message}")
        print(f"       platforms: {', '.join(machines)}")
        print(f"       via: {' -> '.join(chain)}")

    if errors or by_message:
        print(
            "\nThe hermetic Konflux build would fail. Add the missing pins, usually by regenerating "
            "requirements-build.txt:\n  pybuild-deps compile --output-file=requirements-build.txt "
            "requirements-downstream.txt"
        )
        return 1
    print(f"OK: {len(pool.origin)} pins cover the runtime and build closure on {', '.join(platforms)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--pool",
        nargs="+",
        type=Path,
        default=[Path("requirements.txt"), Path("requirements-downstream.txt"), Path("requirements-build.txt")],
        help="requirement files prefetched by Konflux (prefetch-input requirements_files)",
    )
    parser.add_argument(
        "--install",
        nargs="+",
        type=Path,
        default=[Path("requirements-downstream.txt")],
        help="requirement files the Dockerfile installs with pip",
    )
    parser.add_argument(
        "--platform",
        dest="platforms",
        action="append",
        help=f"platform_machine values to check (default: {', '.join(DEFAULT_PLATFORMS)})",
    )
    parser.add_argument("--python", default=DEFAULT_PYTHON, help="Python version in the build image")
    parser.add_argument("--cache-dir", type=Path, help="cache PyPI-derived metadata here")
    args = parser.parse_args(argv)
    try:
        return run(
            args.pool, args.install, PyPISource(args.cache_dir), args.platforms or list(DEFAULT_PLATFORMS), args.python
        )
    except InvalidRequirement as err:
        print(f"error: {err}")
        return 2
    except urllib.error.URLError as err:
        print(f"error: could not reach PyPI ({err}); this is a network problem, not a dependency problem")
        return 2


if __name__ == "__main__":
    sys.exit(main())
