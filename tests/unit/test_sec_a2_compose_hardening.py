"""SEC-A2 P2-3：docker-compose.dev.yml 暴露面缩减 + dev-only 声明（静态断言）。

Docker 不可用时（本机 docker 命令不存在），用静态断言锁定三项性质：

1. 三个已发布端口（6380 / 5433 / 8081）只绑定 127.0.0.1（loopback）；
2. Postgres 无默认回退口令，必须显式提供（``${POSTGRES_PASSWORD:?}``）；
3. compose 与 README 均声明该文件为 dev-only、不用于生产。
"""

from __future__ import annotations

from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _compose() -> dict:
    return yaml.safe_load(
        (PROJECT_ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8")
    )


def _service_ports(service_name: str) -> list[str]:
    return list(_compose()["services"][service_name]["ports"])


def test_published_ports_are_bound_to_loopback_only() -> None:
    assert _service_ports("redis") == ["127.0.0.1:${REDIS_PORT:-6380}:6379"]
    assert _service_ports("postgres") == ["127.0.0.1:${POSTGRES_PORT:-5433}:5432"]
    assert _service_ports("gateway") == ["127.0.0.1:${GATEWAY_PORT:-8081}:8080"]


def test_postgres_has_no_default_fallback_password() -> None:
    environment = _compose()["services"]["postgres"]["environment"]
    password = environment["POSTGRES_PASSWORD"]

    assert password == "${POSTGRES_PASSWORD:?}"
    assert "gateway" not in password, "不得再提供默认回退口令"


def test_compose_file_is_marked_dev_only() -> None:
    text = (PROJECT_ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8")
    assert "dev-only" in text.lower()
    assert "not for production" in text.lower()


def test_readme_marks_dev_compose_as_dev_only() -> None:
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "docker-compose.dev.yml" in readme
    assert "dev-only" in readme.lower()


def test_env_template_documents_required_postgres_password() -> None:
    template = (PROJECT_ROOT / ".env.template").read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD=" in template
    assert "POSTGRES_PASSWORD" in template


def test_env_template_documents_collab_verify_command() -> None:
    template = (PROJECT_ROOT / ".env.template").read_text(encoding="utf-8")
    assert "COLLAB_VERIFY_COMMAND" in template
