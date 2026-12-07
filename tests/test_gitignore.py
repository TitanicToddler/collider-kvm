import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

IMAGE_EXTENSIONS = ("png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff")
VIDEO_EXTENSIONS = ("mp4", "mov", "webm")


@pytest.fixture(scope="module")
def ignored_paths(
    tmp_path_factory: pytest.TempPathFactory,
) -> Callable[[list[str]], set[str]]:
    root = tmp_path_factory.mktemp("gitignore")
    repo = root / "repo"
    home = root / "home"
    template = root / "template"
    home.mkdir()
    template.mkdir()
    empty_config = root / "empty-config"
    empty_excludes = root / "empty-excludes"
    empty_config.touch()
    empty_excludes.touch()
    # Do not inherit Git settings, including environment-based config injection.
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": str(empty_config),
        "GIT_CONFIG_GLOBAL": str(empty_config),
        "LC_ALL": "C",
    }
    subprocess.run(
        ["git", "init", "--quiet", f"--template={template}", str(repo)],
        env=env,
        check=True,
    )
    for name, value in (
        ("core.ignorecase", "false"),
        ("core.excludesFile", str(empty_excludes)),
    ):
        subprocess.run(
            ["git", "config", "--local", name, value],
            cwd=repo,
            env=env,
            check=True,
        )
    info = repo / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "exclude").write_text("", encoding="utf-8")
    (repo / ".gitignore").write_text(
        (Path(__file__).resolve().parents[1] / ".gitignore").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )

    def check(paths: list[str]) -> set[str]:
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", "--stdin"],
            cwd=repo,
            env=env,
            input="\n".join(paths) + "\n",
            capture_output=True,
            text=True,
        )
        assert result.returncode in (0, 1), result.stderr
        return set(result.stdout.splitlines())

    return check


def _case_variants(extension: str) -> tuple[str, str, str]:
    return extension, extension.upper(), extension[0].upper() + extension[1:]


@pytest.mark.parametrize("extension", IMAGE_EXTENSIONS + VIDEO_EXTENSIONS)
def test_capture_extensions_are_ignored_in_every_case(
    ignored_paths: Callable[[list[str]], set[str]], extension: str
) -> None:
    captures = [
        f"{prefix}capture.{variant}"
        for variant in _case_variants(extension)
        for prefix in ("", "nested/", "nested/deeper/")
    ]
    assert ignored_paths(captures) == set(captures)


@pytest.mark.parametrize("extension", IMAGE_EXTENSIONS)
def test_reviewed_documentation_images_are_trackable_in_every_case(
    ignored_paths: Callable[[list[str]], set[str]], extension: str
) -> None:
    images = [
        f"docs/assets/{prefix}image.{variant}"
        for variant in _case_variants(extension)
        for prefix in ("", "nested/", "nested/deeper/")
    ]
    assert ignored_paths(images) == set()


@pytest.mark.parametrize("extension", VIDEO_EXTENSIONS)
def test_documentation_videos_remain_ignored_in_every_case(
    ignored_paths: Callable[[list[str]], set[str]], extension: str
) -> None:
    videos = [
        f"docs/assets/{prefix}capture.{variant}"
        for variant in _case_variants(extension)
        for prefix in ("", "nested/")
    ]
    assert ignored_paths(videos) == set(videos)


@pytest.mark.parametrize("extension", IMAGE_EXTENSIONS)
def test_private_directories_override_documentation_image_exception(
    ignored_paths: Callable[[list[str]], set[str]], extension: str
) -> None:
    private_images = [
        f"docs/assets/nested/{private_dir}/capture.{variant}"
        for variant in _case_variants(extension)
        for private_dir in (
            ".screenshots",
            "screenshots",
            "recordings",
            "runs",
            "artifacts",
            ".state",
        )
    ]
    assert ignored_paths(private_images) == set(private_images)


def test_setup_template_and_source_remain_trackable(
    ignored_paths: Callable[[list[str]], set[str]],
) -> None:
    assert (
        ignored_paths(
            [".env.example", "src/collider_kvm/__init__.py", "docs/assets/README.md"]
        )
        == set()
    )
