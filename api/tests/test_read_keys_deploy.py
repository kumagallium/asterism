# ruff: noqa: E501
"""読み口の鍵: 配り方（compose・caddy・開発の鍵）が契約どおりである事の固定（P0 Step 4c・C13・C16・C17）。

Docker は走らせない。構文（YAML が読める）と設定の中身を検査する。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str) -> dict[str, Any]:
    data = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict) and "services" in data
    return data


def _env(service: dict[str, Any]) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        out = {}
        for item in env:
            k, _, v = str(item).partition("=")
            out[k] = v
        return out
    return {k: str(v) for k, v in env.items()}


@pytest.mark.parametrize(
    "name", ["compose.yaml", "compose.prod.yaml", "compose.demo.yaml", "compose.mcp-front.yaml"]
)
def test_compose_files_parse(name: str) -> None:
    _load(name)


# --------------------------------------------------------------------------- 開発（C13）


def test_dev_compose_gives_the_api_a_development_key() -> None:
    api = _load("compose.yaml")["services"]["upload-api"]
    value = _env(api)["ASTERISM_API_TOKEN"]
    # 既定値（compose の ${VAR:-既定}）は、明らかに開発用の固定の値
    m = re.fullmatch(r"\$\{ASTERISM_API_TOKEN:-([^}]+)\}", value)
    assert m, value
    assert m.group(1) == "local-dev"


def test_dev_compose_publishes_the_api_on_loopback_only() -> None:
    api = _load("compose.yaml")["services"]["upload-api"]
    assert all(str(p).startswith("127.0.0.1:") for p in api["ports"])


def test_dev_compose_does_not_publish_the_inner_store() -> None:
    assert "ports" not in _load("compose.yaml")["services"]["oxigraph-inner"]


def test_inner_port_override_publishes_the_inner_store_on_loopback_only() -> None:
    services = _load("compose.inner-port.yaml")["services"]
    assert set(services) == {"oxigraph-inner"}
    assert services["oxigraph-inner"] == {"ports": ["127.0.0.1:7878:7878"]}


def test_vite_proxy_adds_the_same_development_key() -> None:
    src = (ROOT / "ui" / "vite.config.ts").read_text(encoding="utf-8")
    assert "process.env.ASTERISM_API_TOKEN ?? 'local-dev'" in src
    # 4 つの proxy 先すべてが、鍵を足す設定を使う（素の文字列の先は残さない）
    for path in ("/api", "/jobs", "/describe", "/demo"):
        assert re.search(rf"'{path}': toApi,", src), path
    assert "'X-Asterism-Token': DEV_API_TOKEN" in src


# --------------------------------------------------------------------------- デモ（C17）


def test_demo_agent_has_no_host_port_in_the_demo_compose() -> None:
    demo = _load("compose.demo.yaml")["services"]
    assert "ports" not in demo["demo-agent"], "demo-agent のポートに直に届く形を残さない"


def test_demo_compose_routes_demo_through_the_api_relay() -> None:
    api = _load("compose.demo.yaml")["services"]["upload-api"]
    assert _env(api)["ASTERISM_DEMO_RELAY_URL"] == "http://demo-agent:8090"
    assert "demo-agent" in (api.get("depends_on") or [])


def test_no_compose_publishes_the_demo_agent_port() -> None:
    for name in (
        "compose.yaml",
        "compose.prod.yaml",
        "compose.demo.yaml",
        "compose.mcp-front.yaml",
    ):
        for svc_name, svc in _load(name)["services"].items():
            for p in svc.get("ports") or []:
                assert "8090" not in str(p), (name, svc_name, p)


# --------------------------------------------------------------------------- サーバ（C16・C17）


def test_prod_demo_agent_is_not_on_the_caddy_network() -> None:
    prod = _load("compose.prod.yaml")["services"]
    assert prod["demo-agent"]["networks"] == ["data"]
    assert "web" in prod["caddy"]["networks"]
    assert "data" not in prod["caddy"]["networks"]  # caddy は demo-agent に届かない
    assert _env(prod["api"])["ASTERISM_DEMO_RELAY_URL"] == "http://demo-agent:8090"
    assert "data" in prod["api"]["networks"]


def test_prod_caddy_sends_demo_through_the_api_with_the_key() -> None:
    caddy = (ROOT / "infra" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    code = "\n".join(line for line in caddy.splitlines() if not line.strip().startswith("#"))
    assert "demo-agent" not in code, "caddy が demo-agent へ直に流している"
    m = re.search(
        r"@api path ([^\n]+)\n\s*reverse_proxy @api api:8080 \{\s*header_up X-Asterism-Token \{\$ASTERISM_API_TOKEN\}",
        code,
    )
    assert m, "/api の経路が鍵を足していない"
    assert "/demo/*" in m.group(1).split()
    # 認証の前に通す節（鍵なしで残る口）には /demo も /api も入らない
    before_gate = code.split("forward_auth")[0]
    assert "/demo" not in before_gate and "/api" not in before_gate


def test_prod_env_example_says_the_key_is_required() -> None:
    text = (ROOT / "asterism.env.example").read_text(encoding="utf-8")
    assert re.search(r"^ASTERISM_API_TOKEN=\s*$", text, re.M)
    assert "REFUSES TO START" in text
    assert "未設定なら" not in text.split("ASTERISM_API_TOKEN")[0][-400:]


def test_only_the_dev_compose_allows_the_dev_key() -> None:
    assert _env(_load("compose.yaml")["services"]["upload-api"])["ASTERISM_ALLOW_DEV_KEY"] == "1"
    for name in ("compose.prod.yaml", "compose.demo.yaml", "compose.mcp-front.yaml"):
        for svc in _load(name)["services"].values():
            assert "ASTERISM_ALLOW_DEV_KEY" not in _env(svc), name
    text = (ROOT / "asterism.env.example").read_text(encoding="utf-8")
    assert not re.search(r"^ASTERISM_ALLOW_DEV_KEY=", text, re.M)
