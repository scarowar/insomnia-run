import os
from pathlib import Path
import shlex
import shutil
import subprocess

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.tags import Tag
from packaging.utils import parse_wheel_filename
from packaging.version import Version
import pytest
import yaml

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]


_PYPROJECT_NAME = "pyproject.toml"
_LOCK_NAME = "uv.lock"
_PACKAGES_KEY = "package"
_CP315_TAG = "cp315"
_ABI3_TAG = "abi3"
_MANYLINUX_TAG = "manylinux"
_MANYLINUX2_PREFIX = "manylinux_2_"
_X86_64_SUFFIX = "_x86_64"
_LINUX_X86_64_PLATFORMS = frozenset(
    {
        "linux_x86_64",
        "manylinux1_x86_64",
        "manylinux2010_x86_64",
        "manylinux2014_x86_64",
    }
)
_PY315_LINUX_ENV = {
    "sys_platform": "linux",
    "platform_system": "Linux",
    "python_version": "3.15",
    "python_full_version": "3.15.0",
    "implementation_name": "cpython",
    "platform_machine": "x86_64",
}


def _matches_py315_linux(entry: dict) -> bool:
    marker = entry.get("marker")
    if not marker:
        return True
    return Marker(marker).evaluate(_PY315_LINUX_ENV)


def _wheel_filename(wheel: dict) -> str:
    return wheel["url"].rsplit("/", 1)[-1]


def _is_linux_x86_64_platform(platform: str) -> bool:
    if platform in _LINUX_X86_64_PLATFORMS:
        return True
    if platform.startswith(_MANYLINUX2_PREFIX) and platform.endswith(_X86_64_SUFFIX):
        minor = platform.removeprefix(_MANYLINUX2_PREFIX).removesuffix(_X86_64_SUFFIX)
        return minor.isdigit() and int(minor) <= 39
    return False


def _is_py315_compatible_tag(tag: Tag) -> bool:
    if tag.platform == "any":
        return tag.abi == "none" and tag.interpreter in {"py3", "py315"}
    if not _is_linux_x86_64_platform(tag.platform):
        return False
    if tag.interpreter == _CP315_TAG and tag.abi == _CP315_TAG:
        return True
    if tag.abi == _ABI3_TAG and tag.interpreter.startswith("cp3"):
        minor = tag.interpreter[3:]
        return minor.isdigit() and 2 <= int(minor) <= 15
    return False


def _is_cp315_manylinux_x86_64(filename: str) -> bool:
    _, _, _, tags = parse_wheel_filename(filename)
    return any(
        tag.interpreter == _CP315_TAG
        and tag.abi == _CP315_TAG
        and tag.platform.startswith(_MANYLINUX_TAG)
        and _is_linux_x86_64_platform(tag.platform)
        for tag in tags
    )


def _has_py315_linux_wheel(pkg: dict) -> bool:
    for wheel in pkg.get("wheels", []):
        _, _, _, tags = parse_wheel_filename(_wheel_filename(wheel))
        if any(_is_py315_compatible_tag(tag) for tag in tags):
            return True
    return False


@pytest.mark.parametrize(
    ("filename", "expect_compatible", "expect_cp315_manylinux"),
    [
        ("example-1.0-py3-none-any.whl", True, False),
        ("example-1.0-py2.py3-none-any.whl", True, False),
        ("example-1.0-cp315-cp315-manylinux2014_x86_64.whl", True, True),
        ("example-1.0-cp315-abi3.abi3t-manylinux_2_17_x86_64.whl", True, False),
        ("example-1.0-cp316-abi3-manylinux_2_17_x86_64.whl", False, False),
        ("example-1.0-cp315-cp315t-manylinux_2_17_x86_64.whl", False, False),
        ("example-1.0-cp315-abi3t-manylinux_2_17_x86_64.whl", False, False),
        ("example-1.0-cp315-cp315-macosx_11_0_arm64.whl", False, False),
    ],
)
def test_py315_wheel_tag_matching(filename, expect_compatible, expect_cp315_manylinux):
    _, _, _, tags = parse_wheel_filename(filename)
    assert any(_is_py315_compatible_tag(tag) for tag in tags) is expect_compatible
    assert _is_cp315_manylinux_x86_64(filename) is expect_cp315_manylinux


def _select_locked_package(packages: list[dict], dep: dict) -> dict:
    matches = [pkg for pkg in packages if pkg["name"] == dep["name"]]
    version = dep.get("version")
    if version is not None:
        exact = [pkg for pkg in matches if pkg["version"] == version]
        if exact:
            return exact[0]
    assert len(matches) == 1, f"Expected unique locked package for {dep!r}"
    return matches[0]


@pytest.mark.parametrize(
    ("package", "vulnerable", "patched"),
    [
        ("pymdown-extensions", "10.21.2", "11.0.1"),
        ("pymdown-extensions", "10.21.3", "11.0.1"),
        ("pymdown-extensions", "11.0.0", "11.0.1"),
        ("pytest", "9.0.2", "9.0.3"),
        ("pygments", "2.19.2", "2.20.0"),
    ],
)
def test_dependency_constraints_exclude_known_vulnerable_versions(
    package, vulnerable, patched
):
    project = tomllib.loads((ROOT / _PYPROJECT_NAME).read_text())
    requirements = [
        Requirement(entry)
        for group in project["dependency-groups"].values()
        for entry in group
        if isinstance(entry, str)
    ]
    requirement = next(item for item in requirements if item.name == package)
    assert vulnerable not in requirement.specifier
    assert patched in requirement.specifier

    lock = tomllib.loads((ROOT / _LOCK_NAME).read_text())
    locked = next(item for item in lock[_PACKAGES_KEY] if item["name"] == package)
    assert locked["version"] in requirement.specifier


def test_python_315_test_group_has_compatible_linux_wheels():
    project = tomllib.loads((ROOT / _PYPROJECT_NAME).read_text())
    test_reqs = [
        Requirement(entry)
        for entry in project["dependency-groups"]["test"]
        if isinstance(entry, str)
    ]
    pyyaml_req = next(item for item in test_reqs if item.name == "pyyaml")
    assert "6.0.3" not in pyyaml_req.specifier
    assert "6.0.4" not in pyyaml_req.specifier
    assert "6.0.5" in pyyaml_req.specifier

    lock = tomllib.loads((ROOT / _LOCK_NAME).read_text())
    packages = lock[_PACKAGES_KEY]
    root = next(pkg for pkg in packages if pkg["name"] == "insomnia-run")
    queue = [
        dep for dep in root["dev-dependencies"]["test"] if _matches_py315_linux(dep)
    ]
    selected: dict[str, dict] = {}
    while queue:
        dep = queue.pop()
        pkg = _select_locked_package(packages, dep)
        key = f"{pkg['name']}=={pkg['version']}"
        if key in selected:
            continue
        selected[key] = pkg
        for child in pkg.get("dependencies", []):
            if _matches_py315_linux(child):
                queue.append(child)

    pyyaml_pkgs = [pkg for pkg in selected.values() if pkg["name"] == "pyyaml"]
    assert len(pyyaml_pkgs) == 1
    pyyaml_pkg = pyyaml_pkgs[0]
    assert Version(pyyaml_pkg["version"]) >= Version("6.0.5")
    assert any(
        _is_cp315_manylinux_x86_64(_wheel_filename(wheel))
        for wheel in pyyaml_pkg.get("wheels", [])
    )

    missing_wheels = [
        key for key, pkg in sorted(selected.items()) if not _has_py315_linux_wheel(pkg)
    ]
    assert missing_wheels == []


def test_ci_lockfile_gate_rejects_changed_metadata_without_rewriting(tmp_path):
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("Lockfile verification requires uv")
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    step = next(
        step
        for step in workflow["jobs"]["lint"]["steps"]
        if step.get("name") == "Check lockfile freshness"
    )
    command = shlex.split(step["run"])
    assert command[0] == "uv"
    command[0] = uv
    command.append("--offline")
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    original_lock = (tmp_path / "uv.lock").read_bytes()

    def check():
        return subprocess.run(
            command,
            cwd=tmp_path,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )

    current = check()
    assert current.returncode == 0, current.stderr
    project = tmp_path / "pyproject.toml"
    project.write_text(
        project.read_text()
        + '\n[project.optional-dependencies]\nfreshness-check = ["idna==3.10"]\n'
    )
    changed = check()
    assert changed.returncode != 0
    assert (tmp_path / "uv.lock").read_bytes() == original_lock


def test_runtime_dependencies_remain_empty():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert project["project"].get("dependencies", []) == []
    assert "optional-dependencies" not in project["project"]

    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    locked_root = next(
        item for item in lock["package"] if item["name"] == "insomnia-run"
    )
    assert locked_root.get("dependencies", []) == []

    configured_uv = os.environ.get("INSOMNIA_RUN_UV_BINARY")
    if configured_uv is not None:
        uv_path = Path(configured_uv)
        if not uv_path.is_file() or not os.access(uv_path, os.X_OK):
            pytest.fail(f"INSOMNIA_RUN_UV_BINARY is not executable: {configured_uv}")
        uv = str(uv_path.resolve())
    else:
        uv = shutil.which("uv")
    if not uv:
        pytest.skip("Runtime export verification requires uv")
    exported = subprocess.run(
        [
            uv,
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-header",
            "--no-hashes",
            "--no-annotate",
            "--offline",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert exported.returncode == 0, exported.stderr
    entries = [
        line.strip()
        for line in exported.stdout.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert entries == []
