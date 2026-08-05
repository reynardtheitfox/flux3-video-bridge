from __future__ import annotations

import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MONOREPO_ROOT = PROJECT_ROOT.parents[1]


def test_plugin_has_no_third_party_runtime_dependencies() -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())
    assert project["project"]["dependencies"] == []


def test_manifest_name_matches_registered_platform_for_lazy_loading() -> None:
    from image_tool_api.adapter import PLATFORM_NAME

    for manifest_path in (
        PROJECT_ROOT / "plugin.yaml",
        PROJECT_ROOT / "image_tool_api" / "plugin.yaml",
    ):
        manifest = manifest_path.read_text(encoding="utf-8")
        manifest_name = next(
            line.removeprefix("name:").strip()
            for line in manifest.splitlines()
            if line.startswith("name:")
        )
        assert manifest_name == f"{PLATFORM_NAME}-platform"


def test_release_artifacts_include_plugin_manifest(tmp_path: Path) -> None:
    subprocess.run(
        ["uv", "build", "--out-dir", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )

    wheel = next(tmp_path.glob("*.whl"))
    source_archive = next(tmp_path.glob("*.tar.gz"))
    with zipfile.ZipFile(wheel) as archive:
        assert "image_tool_api/plugin.yaml" in archive.namelist()
    with tarfile.open(source_archive, "r:gz") as archive:
        assert any(name.endswith("/image_tool_api/plugin.yaml") for name in archive.getnames())


def test_installation_docs_use_repository_subdirectory_installer() -> None:
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "reynardtheitfox/marinara-hermes-media-bridge/plugins/image-tool-api" in readme
    assert "--enable" in readme
    assert "https://192.168.8.218:8646" in readme
    assert "192.168.8.82/32" in readme
    assert "tls_cert" in readme
    assert "tls_key" in readme


def test_root_ci_builds_and_audits_plugin_without_masking_export_failure() -> None:
    workflow = (MONOREPO_ROOT / ".github" / "workflows" / "ci-image.yml").read_text(
        encoding="utf-8"
    )
    assert "plugins/image-tool-api" in workflow
    assert "uv export --frozen --no-dev --no-emit-project" in workflow
    assert "--output-file /tmp/plugin-runtime-requirements.txt" in workflow
    assert "uvx pip-audit -r /tmp/plugin-runtime-requirements.txt" in workflow
    assert "uv build" in workflow
    assert "git diff-tree --check --root -m HEAD" in workflow
    assert "git diff --check" not in workflow
    piped_export = "uv export --frozen --no-dev --no-emit-project --format requirements-txt |"
    assert piped_export not in workflow
