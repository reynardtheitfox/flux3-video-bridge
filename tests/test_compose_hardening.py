from pathlib import Path


def test_compose_limits_writable_filesystems() -> None:
    compose = Path("docker-compose.yml").read_text()
    workflow = Path(".github/workflows/ci-image.yml").read_text()
    assert "read_only: true" in compose
    assert "- /tmp:size=64m,mode=1777" in compose
    assert "- /opt/data:size=1m,mode=0555" in compose
    assert "/mnt/cache/appdata/hermes-agent/shared:/nous-shared:ro" in compose
    assert "/mnt/cache/appdata/hermes-agent/shared/nous-oauth:/nous-shared:ro" not in compose
    assert "test ! -w /opt/data" in workflow
