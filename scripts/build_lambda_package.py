"""Build the deployment package for the registration Lambda functions.

    python scripts/build_lambda_package.py --routes ROUTES_FILE --output DIRECTORY

The package is one zip holding this project's wheel, unpacked; the AWS SDK and its
dependencies at the versions and wheel hashes in `constraints/lambda-runtime.txt`, so the
functions never use the SDK the Lambda runtime provides; and the reviewed route
configuration, as `routes.json` at the package's root, where `REGISTRATION_ROUTES_FILE`
names it. A route configuration that registration would refuse is refused here.

The same inputs give the same bytes, whatever machine builds them: the project's wheel is
built from its tracked files with the build backend pinned in `constraints/lambda-build.txt`;
every wheel is unpacked as published, never installed by pip, which would write files naming
the machine's interpreter and its own version; every entry is stored uncompressed, in path
order, with a fixed time and mode; and nothing compiled is included.
The build writes the zip and a manifest beside it, `registration-lambda.json`, recording the
package's SHA-256, the route configuration's SHA-256 (the `routes_digest` every
registration records), and each bundled distribution's version. Terraform reads the
manifest and refuses a package or route configuration whose digest differs from it.

Building downloads the pinned wheels from the package index, and nothing else; it needs no
AWS credentials and contacts no AWS service.
"""

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath

REPOSITORY = Path(__file__).resolve().parents[1]
RUNTIME_LOCK = REPOSITORY / "constraints" / "lambda-runtime.txt"
BUILD_LOCK = REPOSITORY / "constraints" / "lambda-build.txt"

PACKAGE_NAME = "registration-lambda.zip"
MANIFEST_NAME = "registration-lambda.json"
ROUTES_NAME = "routes.json"
RUNTIME = "python3.11"
ARCHITECTURE = "arm64"
PYTHON_VERSION = (3, 11)

# Wheels are chosen for the function's platform, although every pinned one is pure Python.
TARGET = (
    "--platform",
    "manylinux2014_aarch64",
    "--implementation",
    "cp",
    "--python-version",
    "3.11",
    "--abi",
    "cp311",
)
FIXED_TIME = (1980, 1, 1, 0, 0, 0)
"""The earliest time a zip entry can hold, for every entry."""
FILE_MODE = 0o100644
PURE_TAGS = frozenset({"py3-none-any", "py2-none-any"})
"""The tags a pure Python wheel may carry; one for Python 2 and 3 lists both."""
EXCLUDED_PARTS = frozenset({"__pycache__"})
EXCLUDED_SUFFIXES = (".pyc", ".pyo")


class BuildError(Exception):
    """The package cannot be built as specified; nothing is written."""


def _pip(*arguments: str, env: Mapping[str, str] | None = None) -> None:
    command = [sys.executable, "-m", "pip", "--disable-pip-version-check", *arguments]
    completed = subprocess.run(command, env=env, check=False)
    if completed.returncode != 0:
        raise BuildError(f"pip {arguments[0]} failed with status {completed.returncode}")


def tracked_sources(repository: Path) -> list[str]:
    """The files the project's wheel is built from, as git tracks them, so that nothing
    untracked or left by an earlier build can enter the package."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", "pyproject.toml", "README.md", "LICENSE", "src"],
        cwd=repository,
        capture_output=True,
        check=True,
    ).stdout.decode()
    return sorted(name for name in listed.split("\0") if name)


def build_project_wheel(repository: Path, work: Path) -> Path:
    source = work / "source"
    for name in tracked_sources(repository):
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repository / name, target)
    backend = work / "backend"
    _pip(
        "install",
        "--quiet",
        "--no-deps",
        "--no-compile",
        "--only-binary",
        ":all:",
        "--require-hashes",
        "--target",
        str(backend),
        "-r",
        str(BUILD_LOCK),
    )
    wheels = work / "wheel"
    environment = {**os.environ, "PYTHONPATH": str(backend), "PYTHONDONTWRITEBYTECODE": "1"}
    _pip(
        "wheel",
        "--quiet",
        "--no-deps",
        "--no-build-isolation",
        "--wheel-dir",
        str(wheels),
        str(source),
        env=environment,
    )
    (wheel,) = wheels.glob("*.whl")
    return wheel


def unpack_wheel(wheel: Path, staging: Path) -> None:
    """Install a pure-Python wheel by unpacking it, which is all installing one does apart
    from its scripts, which a Lambda function has no use for and which are left out. Its
    metadata, its record of files included, is kept exactly as published. Any other part of
    a `.data` directory is refused."""
    with zipfile.ZipFile(wheel) as archive:
        members = []
        for name in archive.namelist():
            top, _, rest = name.partition("/")
            if not top.endswith(".data"):
                members.append(name)
            elif not rest.startswith("scripts/"):
                raise BuildError(f"{wheel.name} has {name}, which is not unpacked")
        archive.extractall(staging, members)


def install_dependencies(work: Path, staging: Path) -> None:
    """Download the pinned wheels, checking each against its hash, and unpack them."""
    downloads = work / "downloads"
    _pip(
        "download",
        "--quiet",
        "--no-deps",
        "--only-binary",
        ":all:",
        "--require-hashes",
        *TARGET,
        "--dest",
        str(downloads),
        "-r",
        str(RUNTIME_LOCK),
    )
    for wheel in sorted(downloads.glob("*.whl")):
        unpack_wheel(wheel, staging)


def _metadata(dist_info: Path, name: str) -> list[tuple[str, str]]:
    fields = []
    for line in (dist_info / name).read_text("utf-8").splitlines():
        if not line.strip():
            break
        if ": " in line and not line.startswith((" ", "\t")):
            key, value = line.split(": ", 1)
            fields.append((key, value))
    return fields


def distributions(staging: Path) -> dict[str, str]:
    """Every distribution in the package by its normalized name, with its version."""
    found: dict[str, str] = {}
    for dist_info in sorted(staging.glob("*.dist-info")):
        fields = dict(_metadata(dist_info, "METADATA"))
        found[_normalize(fields["Name"])] = fields["Version"]
    return found


def check_pure(staging: Path) -> None:
    """Refuse a package holding any distribution that is not pure Python."""
    for dist_info in sorted(staging.glob("*.dist-info")):
        fields = _metadata(dist_info, "WHEEL")
        tags = {value for key, value in fields if key == "Tag"}
        purelib = dict(fields).get("Root-Is-Purelib")
        if purelib != "true" or not tags or not tags <= PURE_TAGS:
            raise BuildError(f"{dist_info.name} is not a pure Python wheel")


def check_closure(staging: Path) -> None:
    """Refuse a package missing a dependency of anything in it. Requirements that apply
    only to an extra are not needed, and none of the pinned distributions has a requirement
    with another marker."""
    present = set(distributions(staging))
    for dist_info in sorted(staging.glob("*.dist-info")):
        for key, value in _metadata(dist_info, "METADATA"):
            if key != "Requires-Dist":
                continue
            requirement, _, marker = value.partition(";")
            if "extra ==" in marker:
                continue
            if marker.strip():
                raise BuildError(f"{dist_info.name} has a requirement with a marker: {value}")
            name = _requirement_name(requirement)
            if name not in present:
                raise BuildError(f"{dist_info.name} requires {name}, which is not bundled")


def _requirement_name(requirement: str) -> str:
    name = requirement.strip()
    for separator in ("[", "<", ">", "=", "!", "~", " ", "("):
        name = name.split(separator, 1)[0]
    return _normalize(name)


def _normalize(name: str) -> str:
    return "-".join(name.lower().replace("_", "-").replace(".", "-").split("-"))


def package_entries(staging: Path) -> list[tuple[str, Path]]:
    """Every file to package, by its path in the zip, in path order."""
    entries = []
    for path in staging.rglob("*"):
        relative = PurePosixPath(path.relative_to(staging).as_posix())
        if any(part in EXCLUDED_PARTS for part in relative.parts):
            continue
        if path.is_file() and not relative.name.endswith(EXCLUDED_SUFFIXES):
            entries.append((str(relative), path))
    return sorted(entries)


def write_zip(entries: Iterable[tuple[str, Path]], destination: Path) -> None:
    """Write the entries uncompressed, each with the same time and mode, so the bytes
    depend only on the paths and contents, and not on any compression library."""
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, path in entries:
            info = zipfile.ZipInfo(name, date_time=FIXED_TIME)
            info.create_system = 3
            info.external_attr = FILE_MODE << 16
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, path.read_bytes())


def manifest(package: Path, routes: bytes, bundled: Mapping[str, str]) -> dict[str, object]:
    digest = hashlib.sha256(package.read_bytes()).digest()
    return {
        "package": package.name,
        "package_sha256": digest.hex(),
        "package_sha256_base64": base64.b64encode(digest).decode(),
        "package_size": package.stat().st_size,
        "routes_file": ROUTES_NAME,
        "routes_sha256": hashlib.sha256(routes).hexdigest(),
        "runtime": RUNTIME,
        "architecture": ARCHITECTURE,
        "distributions": dict(sorted(bundled.items())),
    }


def read_routes(path: Path) -> bytes:
    """The route configuration's bytes, refused as registration would refuse them."""
    from ai_cost_intelligence.ingestion.routes import RoutesError, load_routes

    document = path.read_bytes()
    try:
        load_routes(document)
    except RoutesError as error:
        raise BuildError(f"{path} is refused: {error}") from None
    return document


def build(routes_file: Path, output: Path) -> dict[str, object]:
    if sys.version_info[:2] != PYTHON_VERSION:
        raise BuildError("build with Python 3.11, the functions' runtime")
    routes = read_routes(routes_file)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        staging = work / "package"
        staging.mkdir()
        unpack_wheel(build_project_wheel(REPOSITORY, work), staging)
        install_dependencies(work, staging)
        (staging / ROUTES_NAME).write_bytes(routes)
        check_pure(staging)
        check_closure(staging)
        bundled = distributions(staging)
        package = work / PACKAGE_NAME
        write_zip(package_entries(staging), package)
        recorded = manifest(package, routes, bundled)
        shutil.copyfile(package, output / PACKAGE_NAME)
    text = json.dumps(recorded, indent=2, sort_keys=True) + "\n"
    (output / MANIFEST_NAME).write_text(text, "utf-8")
    return recorded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--routes", type=Path, required=True, help="the route configuration")
    parser.add_argument("--output", type=Path, required=True, help="the directory to write to")
    arguments = parser.parse_args(argv)
    try:
        recorded = build(arguments.routes, arguments.output)
    except BuildError as error:
        print(f"build_lambda_package: {error}", file=sys.stderr)
        return 1
    print(f"{recorded['package']} sha256 {recorded['package_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
