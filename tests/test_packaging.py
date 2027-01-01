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
        "helpers/skill/pyproject.toml",
        "helpers/skill/LICENSE",
        "helpers/skill/src/callboard_skill/cli.py",
    } <= names


def _assert_helper_wheel(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        assert "callboard_camlock/cli.py" in archive.namelist()
        (metadata,) = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        parsed = message_from_bytes(archive.read(metadata))
        assert parsed.get_all("Requires-Dist") == ["camlock[keyring]<1,>=0.3.0"]
        assert parsed.get_all("License-File") == ["LICENSE"]
        (license_file,) = [
            name for name in archive.namelist() if name.endswith("/licenses/LICENSE")
        ]
        assert archive.read(license_file) == LICENSE
        (entry_points,) = [name for name in archive.namelist() if name.endswith("entry_points.txt")]
        assert b"callboard-camlock = callboard_camlock.cli:main" in archive.read(entry_points)


@pytest.fixture(scope="module")
def helper_dist(dist: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    work = tmp_path_factory.mktemp("helper")
    (sdist,) = dist.glob("callboard-*.tar.gz")
    with tarfile.open(sdist) as archive:
        archive.extractall(work, filter="data")
    (source,) = work.iterdir()
    uv = shutil.which("uv", path=ENVIRONMENT.get("PATH"))
    assert uv is not None
    out = work / "dist"
    built = subprocess.run(
        [uv, "build", "--out-dir", str(out), str(source / "helpers" / "camlock")],
        env=ENVIRONMENT,
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert built.returncode == 0, built.stderr
    return out


def test_helper_wheel_builds_from_the_base_source_archive(helper_dist: Path) -> None:
    (wheel,) = helper_dist.glob("callboard_camlock-*.whl")
    _assert_helper_wheel(wheel)
    (helper_sdist,) = helper_dist.glob("callboard_camlock-*.tar.gz")
    with tarfile.open(helper_sdist) as archive:
        (license_path,) = [name for name in archive.getnames() if name.endswith("/LICENSE")]
        extracted = archive.extractfile(license_path)
        assert extracted is not None
        with extracted:
            assert extracted.read() == LICENSE


def test_helper_source_archive_builds_an_installable_wheel(
    helper_dist: Path, tmp_path: Path
) -> None:
    (helper_sdist,) = helper_dist.glob("callboard_camlock-*.tar.gz")
    uv = shutil.which("uv", path=ENVIRONMENT.get("PATH"))
    assert uv is not None
    rebuilt = tmp_path / "wheel"
    built = subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(rebuilt), str(helper_sdist)],
        env=ENVIRONMENT,
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert built.returncode == 0, built.stderr
    (wheel,) = rebuilt.glob("callboard_camlock-*.whl")
    _assert_helper_wheel(wheel)

    env_dir = tmp_path / "venv"
    venv = subprocess.run(
        [uv, "venv", "--quiet", "--python", "3.13", str(env_dir)],
        env=ENVIRONMENT,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert venv.returncode == 0, venv.stderr
    installed = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--quiet",
            "--no-deps",
            "--python",
            str(env_dir / "bin" / "python"),
            str(wheel),
        ],
        env=ENVIRONMENT,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert installed.returncode == 0, installed.stderr
    assert (env_dir / "bin" / "callboard-camlock").is_file()
    verified = subprocess.run(
        [
            str(env_dir / "bin" / "python"),
            "-I",
            "-c",
            (
                "import importlib.metadata, importlib.util; "
                "dist = importlib.metadata.distribution('callboard-camlock'); "
                "assert dist.version; "
                "assert importlib.util.find_spec('callboard_camlock.cli') is not None; "
                "assert 'callboard-camlock' in {ep.name for ep in dist.entry_points}"
            ),
        ],
        cwd=tmp_path,
        env=ENVIRONMENT,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert verified.returncode == 0, verified.stderr


def _checked(*argv: str | Path, home: Path | None = None) -> str:
    environment = ENVIRONMENT if home is None else {"HOME": str(home), "PATH": os.defpath}
    done = subprocess.run(
        [str(word) for word in argv],
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _uv() -> str:
    uv = shutil.which("uv", path=ENVIRONMENT.get("PATH"))
    assert uv is not None
    return uv


def _environment(path: Path, *wheels: Path) -> Path:
    _checked(_uv(), "venv", "--quiet", "--python", "3.13", path)
    _checked(_uv(), "pip", "install", "--quiet", "--python", path / "bin" / "python", *wheels)
    return path


@pytest.fixture(scope="module")
def source_tree(dist: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    work = tmp_path_factory.mktemp("source")
    (sdist,) = dist.glob("callboard-*.tar.gz")
    with tarfile.open(sdist) as archive:
        archive.extractall(work, filter="data")
    (source,) = work.iterdir()
    return source


@pytest.fixture(scope="module")
def skill_wheel(source_tree: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("skill-wheel")
    _checked(_uv(), "build", "--wheel", "--out-dir", out, source_tree / "helpers" / "skill")
    (wheel,) = out.glob("callboard_skill-*.whl")
    return wheel


def test_the_skill_installer_wheel_needs_only_flyrail(skill_wheel: Path) -> None:
    with zipfile.ZipFile(skill_wheel) as archive:
        (metadata,) = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        parsed = message_from_bytes(archive.read(metadata))
        assert parsed.get_all("Requires-Dist") == ["pyflyrail<0.8,>=0.7.1"]
        assert [name for name in archive.namelist() if name.endswith("SKILL.md")] == []


def test_the_installed_skill_follows_the_callboard_beside_it(
    dist: Path, source_tree: Path, skill_wheel: Path, tmp_path: Path
) -> None:
    (wheel,) = dist.glob("callboard-*.whl")
    environment = _environment(tmp_path / "venv", wheel, skill_wheel)
    command = environment / "bin" / "callboard-skill"
    home = tmp_path / "home"
    skills = home / ".claude" / "skills"
    installed = skills / "callboard" / "SKILL.md"
    _checked(command, "install", skills, home=home)
    assert installed.read_bytes() == SKILL

    changed = SKILL + b"\nOne more line.\n"
    next_source = shutil.copytree(source_tree, tmp_path / "source")
    (next_source / "skills" / "callboard" / "SKILL.md").write_bytes(changed)
    _checked(_uv(), "build", "--wheel", "--out-dir", tmp_path / "next", next_source)
    (newer,) = (tmp_path / "next").glob("callboard-*.whl")
    python = environment / "bin" / "python"
    _checked(_uv(), "pip", "install", "--quiet", "--reinstall", "--python", python, newer)
    _checked(command, "update", skills, home=home)
    assert installed.read_bytes() == changed
    assert "  current" in _checked(command, "status", home=home)

    _checked(command, "remove", skills, home=home)
    assert not installed.parent.exists()


def test_the_installer_reads_a_homebrew_layout_it_is_pointed_at(
    dist: Path, skill_wheel: Path, tmp_path: Path
) -> None:
    (wheel,) = dist.glob("callboard-*.whl")
    libexec = _environment(tmp_path / "opt" / "callboard" / "libexec", wheel)
    command = _environment(tmp_path / "venv", skill_wheel) / "bin" / "callboard-skill"
    home = tmp_path / "home"
    skills = home / ".agents" / "skills"
    site = libexec / "lib" / "python3.13" / "site-packages"
    _checked(command, "install", skills, "--site-packages", site, home=home)
    assert (skills / "callboard" / "SKILL.md").read_bytes() == SKILL
