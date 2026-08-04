from pathlib import Path


def test_numeric_container_tag_is_derived_from_git_semver_tag() -> None:
    workflow = Path(".github/workflows/ci-image.yml").read_text()
    assert "type=raw,value=0.2.0" not in workflow
    assert "type=semver,pattern={{version}}" in workflow
    assert "enable=${{ startsWith(github.ref, 'refs/tags/v') }}" in workflow
    assert "uv export --frozen --format requirements-txt | uvx pip-audit -r /dev/stdin" in workflow
