"""The Lambda deployment package's build, without downloading anything: the pinned wheels
agree with the tested versions, a wheel is unpacked as published without its scripts, the
zip's bytes depend only on its paths and contents, and a package that is not pure Python,
misses a dependency or carries a refused route configuration is refused. CI builds the
package twice from the index and compares them."""

import base64
import hashlib
import importlib.util
import os
import re
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from ai_cost_intelligence.ingestion.routes import load_routes

REPOSITORY = Path(__file__).resolve().parents[2]
EXAMPLE_ROUTES = REPOSITORY / "infra" / "terraform" / "registration" / "routes.example.json"


def _load_build() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "build_lambda_package", REPOSITORY / "scripts" / "build_lambda_package.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


build = _load_build()

PIN = re.compile(r"^([A-Za-z0-9._-]+)==(\S+) --hash=sha256:([0-9a-f]{64})$")


def _pins(path: Path) -> dict[str, str]:
    pins = {}
    for line in path.read_text("utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        match = PIN.fullmatch(line)
        assert match, f"{path.name}: not one pinned wheel per line: {line}"
        pins[build._normalize(match[1])] = match[2]
    return pins


def _constraints(path: Path) -> dict[str, str]:
    found = {}
    for line in path.read_text("utf-8").splitlines():
        if line and not line.startswith("#"):
            name, version = line.split("==")
            found[build._normalize(name)] = version
    return found


# The pinned wheels


def test_the_bundled_packages_are_the_aws_extras_tested_versions() -> None:
    runtime = _pins(build.RUNTIME_LOCK)
    tested = _constraints(REPOSITORY / "constraints" / "aws.txt")
    assert {"boto3", "botocore"} <= set(runtime)
    assert {name: tested.get(name) for name in runtime} == runtime


def test_the_build_backend_is_pinned_by_hash() -> None:
    assert set(_pins(build.BUILD_LOCK)) == {"setuptools"}


# Unpacking a wheel


RECORD = b"tool/__init__.py,sha256=abc,0\r\ntool-1.0.data/scripts/tool.py,sha256=def,9\r\n"


def _wheel(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def test_a_wheel_is_unpacked_as_published_without_its_scripts(tmp_path: Path) -> None:
    wheel = _wheel(
        tmp_path / "tool-1.0-py3-none-any.whl",
        {
            "tool/__init__.py": b"",
            "tool-1.0.data/scripts/tool.py": b"#!python\n",
            "tool-1.0.dist-info/RECORD": RECORD,
        },
    )
    staging = tmp_path / "staging"
    build.unpack_wheel(wheel, staging)
    unpacked = sorted(path.relative_to(staging).as_posix() for path in staging.rglob("*"))
    assert unpacked == [
        "tool",
        "tool-1.0.dist-info",
        "tool-1.0.dist-info/RECORD",
        "tool/__init__.py",
    ]
    assert (staging / "tool-1.0.dist-info" / "RECORD").read_bytes() == RECORD


@pytest.mark.parametrize("part", ["purelib", "platlib", "headers", "data"])
def test_any_other_part_of_a_data_directory_is_refused(tmp_path: Path, part: str) -> None:
    wheel = _wheel(
        tmp_path / "tool-1.0-py3-none-any.whl",
        {"tool/__init__.py": b"", f"tool-1.0.data/{part}/extra.py": b""},
    )
    with pytest.raises(build.BuildError, match=f"tool-1.0.data/{part}/extra.py"):
        build.unpack_wheel(wheel, tmp_path / "staging")
    assert not (tmp_path / "staging").exists()


# The zip


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


FILES = {
    "routes.json": b"{}",
    "pkg/__init__.py": b"",
    "pkg/module.py": b"VALUE = 1\n",
    "pkg/__pycache__/module.cpython-311.pyc": b"compiled",
    "pkg/stale.pyc": b"compiled",
    "pkg-1.0.dist-info/METADATA": b"Name: pkg\nVersion: 1.0\n",
}


def test_the_zip_depends_only_on_paths_and_contents(tmp_path: Path) -> None:
    first = _tree(tmp_path / "first", FILES)
    second = _tree(tmp_path / "second", dict(reversed(list(FILES.items()))))
    for path in second.rglob("*"):
        os.utime(path, (1_900_000_000, 1_900_000_000))
        if path.is_file():
            path.chmod(0o600)
    build.write_zip(build.package_entries(first), tmp_path / "first.zip")
    build.write_zip(build.package_entries(second), tmp_path / "second.zip")
    assert (tmp_path / "first.zip").read_bytes() == (tmp_path / "second.zip").read_bytes()

    with zipfile.ZipFile(tmp_path / "first.zip") as archive:
        infos = archive.infolist()
        assert [info.filename for info in infos] == [
            "pkg-1.0.dist-info/METADATA",
            "pkg/__init__.py",
            "pkg/module.py",
            "routes.json",
        ]
        assert {info.compress_type for info in infos} == {zipfile.ZIP_STORED}
        assert {info.date_time for info in infos} == {build.FIXED_TIME}
        assert {info.external_attr >> 16 for info in infos} == {0o100644}
        assert archive.read("pkg/module.py") == b"VALUE = 1\n"


def test_the_manifest_records_both_digests(tmp_path: Path) -> None:
    package = tmp_path / build.PACKAGE_NAME
    build.write_zip(build.package_entries(_tree(tmp_path / "staging", FILES)), package)
    routes = EXAMPLE_ROUTES.read_bytes()
    recorded = build.manifest(package, routes, {"boto3": "1.44.21"})

    digest = hashlib.sha256(package.read_bytes())
    assert recorded["package_sha256"] == digest.hexdigest()
    assert recorded["package_sha256_base64"] == base64.b64encode(digest.digest()).decode()
    assert recorded["routes_sha256"] == load_routes(routes).digest
    assert recorded["routes_file"] == "routes.json" and recorded["runtime"] == "python3.11"
    assert (
        recorded["architecture"] == "arm64" and recorded["package_size"] == package.stat().st_size
    )


# What the build refuses


def _dist_info(root: Path, name: str, *, wheel: str, metadata: str = "") -> None:
    folder = root / f"{name}-1.0.dist-info"
    folder.mkdir(parents=True)
    (folder / "WHEEL").write_text(wheel, "utf-8")
    (folder / "METADATA").write_text(f"Name: {name}\nVersion: 1.0\n{metadata}\nbody\n", "utf-8")


PURE = "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"


def test_a_wheel_for_python_2_and_3_is_pure(tmp_path: Path) -> None:
    _dist_info(tmp_path, "six", wheel=PURE + "Tag: py2-none-any\n")
    build.check_pure(tmp_path)


@pytest.mark.parametrize(
    "wheel",
    [
        "Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: cp311-cp311-manylinux2014_aarch64\n",
        "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: cp311-abi3-manylinux2014_aarch64\n",
        "Wheel-Version: 1.0\nRoot-Is-Purelib: true\n",
    ],
)
def test_a_wheel_that_is_not_pure_python_is_refused(tmp_path: Path, wheel: str) -> None:
    _dist_info(tmp_path, "native", wheel=wheel)
    with pytest.raises(build.BuildError, match="not a pure Python wheel"):
        build.check_pure(tmp_path)


def test_a_missing_dependency_is_refused_and_an_extras_is_not_needed(tmp_path: Path) -> None:
    _dist_info(
        tmp_path,
        "botocore",
        wheel=PURE,
        metadata='Requires-Dist: jmespath<2.0.0,>=0.7.1\nRequires-Dist: awscrt==0.38.0; extra == "crt"',
    )
    with pytest.raises(build.BuildError, match="requires jmespath"):
        build.check_closure(tmp_path)
    _dist_info(tmp_path, "jmespath", wheel=PURE)
    build.check_closure(tmp_path)


def test_a_requirement_with_another_marker_is_refused(tmp_path: Path) -> None:
    _dist_info(
        tmp_path, "pkg", wheel=PURE, metadata='Requires-Dist: tomli; python_version < "3.11"'
    )
    with pytest.raises(build.BuildError, match="marker"):
        build.check_closure(tmp_path)


def test_a_route_configuration_registration_refuses_is_refused(tmp_path: Path) -> None:
    routes = tmp_path / "routes.json"
    routes.write_bytes(b'{"schema": "registration-routes/v1", "schema": "again"}')
    with pytest.raises(build.BuildError, match="is refused"):
        build.read_routes(routes)
    assert build.read_routes(EXAMPLE_ROUTES) == EXAMPLE_ROUTES.read_bytes()


def test_the_wheel_is_built_only_from_tracked_files() -> None:
    sources = build.tracked_sources(REPOSITORY)
    assert {"pyproject.toml", "README.md", "LICENSE"} <= set(sources)
    assert "src/ai_cost_intelligence/entrypoints/aws_lambda/register_raw_object.py" in sources
    assert all(
        name in {"pyproject.toml", "README.md", "LICENSE"} or name.startswith("src/")
        for name in sources
    )
    assert not any("__pycache__" in name or name.endswith(".pyc") for name in sources)
