import os
import shutil
import subprocess
import tarfile
import zipfile
from email import message_from_bytes
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENVIRONMENT = dict(os.environ)
SKILL = (ROOT / "skills" / "callboard" / "SKILL.md").read_bytes()
LICENSE = (ROOT / "LICENSE").read_bytes()

pytestmark = pytest.mark.packaging


@pytest.fixture(scope="module")
def dist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("dist")
    uv = shutil.which("uv", path=ENVIRONMENT.get("PATH"))
    assert uv is not None
    built = subprocess.run(
        [uv, "build", "--out-dir", str(out), str(ROOT)],
        env=ENVIRONMENT,
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert built.returncode == 0, built.stderr
    return out


def test_the_wheel_bundles_the_skill(dist: Path) -> None:
    (wheel,) = dist.glob("callboard-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        assert archive.read("callboard/_skills/callboard/SKILL.md") == SKILL
        assert "callboard/cli/__init__.py" in archive.namelist()


def test_base_wheel_keeps_admission_and_no_runtime_dependencies(dist: Path) -> None:
    (wheel,) = dist.glob("callboard-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        assert "callboard/security.py" in archive.namelist()
        (metadata,) = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        assert message_from_bytes(archive.read(metadata)).get_all("Requires-Dist") is None


def test_the_sdist_carries_the_skill_and_the_docs(dist: Path) -> None:
    (sdist,) = dist.glob("callboard-*.tar.gz")
    with tarfile.open(sdist) as archive:
        names = {name.split("/", 1)[1] for name in archive.getnames() if "/" in name}
    assert {
        "skills/callboard/SKILL.md",
        "docs/user/getting-started.md",
        "README.md",
        "helpers/camlock/pyproject.toml",
        "helpers/camlock/LICENSE",
        "helpers/camlock/src/callboard_camlock/cli.py",
    } <= names


def test_helper_wheel_builds_from_the_base_source_archive(dist: Path, tmp_path: Path) -> None:
    (sdist,) = dist.glob("callboard-*.tar.gz")
    with tarfile.open(sdist) as archive:
        archive.extractall(tmp_path, filter="data")
    (source,) = tmp_path.iterdir()
    uv = shutil.which("uv", path=ENVIRONMENT.get("PATH"))
    assert uv is not None
    out = tmp_path / "dist"
    built = subprocess.run(
        [uv, "build", "--out-dir", str(out), str(source / "helpers" / "camlock")],
        env=ENVIRONMENT,
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert built.returncode == 0, built.stderr
    (wheel,) = out.glob("callboard_camlock-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        assert "callboard_camlock/cli.py" in archive.namelist()
        (metadata,) = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        parsed = message_from_bytes(archive.read(metadata))
        assert parsed.get_all("Requires-Dist") == ["camlock[keyring]<1,>=0.2.0"]
        assert parsed.get_all("License-File") == ["LICENSE"]
        (license_file,) = [
            name for name in archive.namelist() if name.endswith("/licenses/LICENSE")
        ]
        assert archive.read(license_file) == LICENSE
        (entry_points,) = [name for name in archive.namelist() if name.endswith("entry_points.txt")]
        assert b"callboard-camlock = callboard_camlock.cli:main" in archive.read(entry_points)
    (helper_sdist,) = out.glob("callboard_camlock-*.tar.gz")
    with tarfile.open(helper_sdist) as archive:
        (license_path,) = [name for name in archive.getnames() if name.endswith("/LICENSE")]
        extracted = archive.extractfile(license_path)
        assert extracted is not None
        with extracted:
            assert extracted.read() == LICENSE
