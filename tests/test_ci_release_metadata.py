import tomllib
from pathlib import Path


def test_numeric_container_tag_is_derived_from_git_semver_tag() -> None:
    workflow = Path(".github/workflows/ci-image.yml").read_text()
    assert "type=raw,value=0.2.0" not in workflow
    assert "type=semver,pattern={{version}}" in workflow
    assert "enable=${{ startsWith(github.ref, 'refs/tags/v') }}" in workflow


def test_readme_release_and_image_tag_match_project_version() -> None:
    version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
    readme = Path("README.md").read_text()

    assert f"Release `{version}`" in readme
    assert f"ghcr.io/reynardtheitfox/flux3-video-bridge:{version}" in readme


def test_container_runtime_installs_every_project_dependency() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text())
    dockerfile = Path("Dockerfile").read_text()

    for dependency in project["project"]["dependencies"]:
        assert dependency in dockerfile


def test_ci_audit_cannot_mask_export_failure_and_checks_diff() -> None:
    workflow = Path(".github/workflows/ci-image.yml").read_text()

    assert "--output-file /tmp/runtime-requirements.txt" in workflow
    assert "uvx pip-audit -r /tmp/runtime-requirements.txt" in workflow
    assert "requirements-txt |" not in workflow
    assert "git diff --check" in workflow
