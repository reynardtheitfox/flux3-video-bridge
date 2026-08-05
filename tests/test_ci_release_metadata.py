import tomllib
from pathlib import Path


def test_numeric_container_tag_is_derived_from_git_semver_tag() -> None:
    workflow = Path(".github/workflows/ci-image.yml").read_text()
    assert "type=raw,value=0.2.0" not in workflow
    assert "type=semver,pattern={{version}}" in workflow
    assert "enable=${{ startsWith(github.ref, 'refs/tags/v') }}" in workflow


def test_readme_release_and_image_tag_match_project_version() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text())
    version = project["project"]["version"]
    readme = Path("README.md").read_text()

    assert project["project"]["name"] == "marinara-hermes-media-bridge"
    assert f"Release `{version}`" in readme
    assert f"ghcr.io/reynardtheitfox/marinara-hermes-media-bridge:{version}" in readme


def test_v03_artifacts_use_expanded_project_identity() -> None:
    dockerfile = Path("Dockerfile").read_text()
    compose = Path("docker-compose.yml").read_text()
    workflow = Path(".github/workflows/ci-image.yml").read_text()

    assert "/opt/marinara-hermes-media-bridge" in dockerfile
    assert "marinara-hermes-media-bridge-entrypoint" in dockerfile
    assert "ghcr.io/reynardtheitfox/marinara-hermes-media-bridge" in workflow
    assert "marinara-hermes-media-bridge:ci" in workflow
    assert "image: ${BRIDGE_IMAGE:?" in compose
    assert "flux3-video-bridge" not in "\n".join((dockerfile, compose, workflow))


def test_compose_requires_digest_pin_and_mounts_only_image_tool_ca() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text())
    version = project["project"]["version"]
    compose = Path("docker-compose.yml").read_text()
    example = Path(".env.example").read_text()
    readme = Path("README.md").read_text()

    assert f"BRIDGE_IMAGE=ghcr.io/reynardtheitfox/marinara-hermes-media-bridge:{version}@sha256:" in example
    assert "REPLACE_WITH_VERIFIED_RELEASE_DIGEST" in example
    assert "IMAGE_TOOL_CA_HOST_PATH=" in example
    assert "${IMAGE_TOOL_CA_HOST_PATH:?" in compose
    assert ":/run/secrets/hermes-image-tool-ca.crt:ro" in compose
    assert "server.key" not in compose
    assert (
        "ghcr.io/reynardtheitfox/flux3-video-bridge:0.2.4@"
        "sha256:63fd431e4c69d996be02f45d6d6b1161a8ed42bf9bb19e0338ec896e7d3d57d3"
    ) in readme


def test_readme_has_composeman_migration_and_rollback_runbook() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text())
    version = project["project"]["version"]
    readme = Path("README.md").read_text()

    assert "## ComposeMan migration runbook" in readme
    assert "## ComposeMan rollback runbook" in readme
    assert "Export and securely retain the current ComposeMan YAML and environment" in readme
    assert f"record the exact v{version} `tag@sha256:` coordinate" in readme
    assert "Set only `BRIDGE_IMAGE`" in readme
    assert "disable the `image_tool_api` plugin only after no bridge references it" in readme
    assert '"active_jobs":0' in readme
    assert "Rollback succeeds only when" in readme
    assert "Rollback fails closed" in readme


def test_bridge_distribution_excludes_companion_plugin_package() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text())
    package_find = project["tool"]["setuptools"]["packages"]["find"]

    assert package_find["include"] == ["app*"]
    assert "plugins*" in package_find["exclude"]
    assert "tests*" in package_find["exclude"]


def test_container_runtime_installs_every_project_dependency() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text())
    dockerfile = Path("Dockerfile").read_text()

    for dependency in project["project"]["dependencies"]:
        assert dependency in dockerfile


def test_ci_audit_cannot_mask_export_failure_and_checks_committed_tree() -> None:
    workflow = Path(".github/workflows/ci-image.yml").read_text()

    assert "--output-file /tmp/runtime-requirements.txt" in workflow
    assert "uvx pip-audit -r /tmp/runtime-requirements.txt" in workflow
    assert "requirements-txt |" not in workflow
    assert "uv build" in workflow
    assert "uvx bandit -q -r app" in workflow
    assert "uvx bandit -q -r image_tool_api" in workflow
    assert "git diff-tree --check --root -m HEAD" in workflow
    assert "git diff --check" not in workflow
    assert "fetch-depth: 2" in workflow


def test_release_image_is_loaded_and_runtime_verified_before_registry_login() -> None:
    workflow = Path(".github/workflows/ci-image.yml").read_text()

    build = workflow.index("- name: Build validation image")
    verify = workflow.index("- name: Verify pinned runtime contract")
    login = workflow.index("- uses: docker/login-action@v3")

    assert build < verify < login
    assert "load: true" in workflow[build:verify]
    assert "if: github.event_name == 'pull_request'" not in workflow[build:login]


def test_ci_publishes_only_explicit_version_tags() -> None:
    workflow = Path(".github/workflows/ci-image.yml").read_text()

    release_condition = "if: startsWith(github.ref, 'refs/tags/v')"
    assert workflow.count(release_condition) >= 3
    assert "^v(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)$" in workflow
    assert "type=ref,event=tag" not in workflow
    assert "type=raw,value=latest" not in workflow
