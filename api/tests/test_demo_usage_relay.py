# ruff: noqa: E501
"""Ask の使用量を、api の中継が返事のヘッダから読んで台帳へ記録する（P0 Step 4c）。

demo-agent は鍵を持たず、api を呼ばない。画面へ渡す返事は変えない（ヘッダは中継で落ちる・本文と状態は同じ）。
/demo/ask は流れない返事（JSON）で、流れる返事（SSE）の形は今の demo-agent に無い。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from asterism_api import usage as usage_ledger
from asterism_api.demo_relay import USAGE_HEADER, parse_usage_header
from tests.test_read_keys_local import LOOPBACK, _app, _as

ROOT = Path(__file__).resolve().parents[2]
EVENT = {
    "provider": "anthropic",
    "model_id": "claude-x",
    "input_tokens": 200,
    "output_tokens": 40,
    "cache_read_tokens": 10,
    "cache_write_tokens": 5,
}
BODY = {"answer": "ok", "citations": [], "notes": []}


class _Agent:
    def __init__(self, header: str | None, status: int = 200) -> None:
        self.header, self.status, self.seen = header, status, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        h = {USAGE_HEADER: self.header} if self.header is not None else {}
        return httpx.Response(self.status, json=BODY, headers=h)


def _run(tmp_path: Path, header: str | None, status: int = 200, path: str = "/demo/ask"):  # type: ignore[no-untyped-def]
    from tests.test_read_keys_local import _Demo

    agent = _Agent(header, status)
    demo = _Demo()
    demo.handler = agent.handler  # type: ignore[method-assign]
    app = _app(tmp_path, demo)
    root = Path(app.state.cfg.registry_root) if hasattr(app.state, "cfg") else tmp_path / "registry"
    r = _as(app, LOOPBACK, "POST", path, json={"question": "q"})
    return r, root, app


def _ledger(app: Any, tmp_path: Path) -> list[dict[str, Any]]:
    return usage_ledger.read_usage(tmp_path / "registry")


def test_one_ledger_row_for_a_json_reply_and_the_reply_is_unchanged(tmp_path: Path) -> None:
    r, _, app = _run(tmp_path, json.dumps(EVENT))
    assert r.status_code == 200 and r.json() == BODY
    assert USAGE_HEADER not in {k.lower() for k in r.headers}  # 画面へは渡さない
    (ev,) = _ledger(app, tmp_path)
    assert ev["feature"] == "ask" and ev["provider"] == "anthropic" and ev["model_id"] == "claude-x"
    assert (
        ev["input_tokens"],
        ev["output_tokens"],
        ev["cache_read_tokens"],
        ev["cache_write_tokens"],
    ) == (200, 40, 10, 5)


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "not json",
        "[1]",
        '{"provider":"a"}',
        json.dumps({**EVENT, "input_tokens": -1}),
        json.dumps({**EVENT, "input_tokens": "9"}),
        json.dumps({**EVENT, "input_tokens": True}),
        json.dumps(
            {
                **EVENT,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
            }
        ),
        json.dumps({**EVENT, "input_tokens": 10**12}),
        "x" * 5000,
        '{"provider":"a","model_id":"m","input_tokens":1',
    ],
)
def test_a_missing_or_broken_usage_never_breaks_the_reply(
    tmp_path: Path, header: str | None
) -> None:
    r, _, app = _run(tmp_path, header)
    assert r.status_code == 200 and r.json() == BODY
    assert _ledger(app, tmp_path) == []  # 記録しないだけ


def test_a_failing_ledger_never_breaks_the_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(usage_ledger, "record_usage", boom)
    r, _, _ = _run(tmp_path, json.dumps(EVENT))
    assert r.status_code == 200 and r.json() == BODY


def test_only_ask_and_only_success_are_recorded(tmp_path: Path) -> None:
    r, _, app = _run(tmp_path, json.dumps(EVENT), status=502)
    assert r.status_code == 502
    assert _ledger(app, tmp_path) == []
    r, _, app2 = _run(tmp_path / "b", json.dumps(EVENT), path="/demo/sparql")
    assert _ledger(app2, tmp_path / "b") == []


def test_the_header_parser() -> None:
    assert parse_usage_header(json.dumps(EVENT)) == EVENT
    assert parse_usage_header(None) is None


# ---- demo-agent の側 ----


def test_the_agent_code_holds_no_key_and_calls_no_api_route() -> None:
    code = "\n".join(
        line
        for line in (ROOT / "demo-agent" / "app.py").read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("#")
    )
    for banned in (
        "ASTERISM_API_TOKEN",
        "ASTERISM_API_URL",
        "/api/usage",
        "X-Asterism-Token",
        "_post_usage",
    ):
        assert banned not in code, banned


def test_the_desktop_child_environment_has_no_key() -> None:
    from asterism_api.local import demo_agent_env

    env = demo_agent_env(
        {
            "ASTERISM_API_TOKEN": "k",
            "ASTERISM_API_URL": "http://127.0.0.1:1",
            "PATH": "/bin",
            "ASTERISM_SINGLE_USER": "1",
        }
    )
    assert "ASTERISM_API_TOKEN" not in env and "ASTERISM_API_URL" not in env
    assert env == {"PATH": "/bin", "ASTERISM_SINGLE_USER": "1"}


def test_local_main_builds_the_child_env_through_the_filter() -> None:
    src = (ROOT / "api/src/asterism_api/local.py").read_text(encoding="utf-8")
    assert re.search(
        r"child_env = demo_agent_env\(\s*os\.environ, door_token=token, store_urls=\[store_url\]\s*\)",
        src,
    )
    assert re.search(r"spawn_demo_agent\([^)]*\bchild_env\s*\)", src)
    assert not re.search(r'child_env\["ASTERISM_API_(URL|TOKEN)"\]', src)


def _env(svc: dict[str, Any]) -> dict[str, str]:
    env = svc.get("environment") or {}
    if isinstance(env, list):
        return dict(str(i).split("=", 1) for i in env)
    return {k: str(v) for k, v in env.items()}


def test_no_compose_gives_demo_agent_a_key() -> None:
    for name in (
        "compose.yaml",
        "compose.prod.yaml",
        "compose.demo.yaml",
        "compose.mcp-front.yaml",
    ):
        data = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
        svc = data["services"].get("demo-agent")
        if svc is None:
            continue
        env = _env(svc)
        assert env.get("ASTERISM_API_TOKEN", "") == "", name  # 本番は env_file の鍵を空で上書き
        assert env.get("ASTERISM_API_URL", "") == "", name
    prod = yaml.safe_load((ROOT / "compose.prod.yaml").read_text(encoding="utf-8"))["services"][
        "demo-agent"
    ]
    assert "ASTERISM_API_TOKEN" in _env(prod)  # env_file に鍵が在るので、明示の空が要る
