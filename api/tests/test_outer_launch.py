# ruff: noqa: E501
"""外側の Oxigraph の起こし方の検査（3 つの配布の形）。

* 外側に ``--timeout-s`` を付け、``--union-default-graph`` を付けない（付けると問いの ``FROM`` が
  無視され、全部のグラフが見える）
* 3 つの配布（デスクトップ＝子プロセス 2 つ・サーバの compose・開発の compose）で、アプリが外側の
  URL を受け取る（起動時に外側が作られる）
* デスクトップは、外側の子が落ちたら見張って起こし直す
"""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest
import yaml

from asterism_api import local
from tests.outer_real import oxigraph_binary

ROOT = Path(__file__).resolve().parents[2]


def _service_args(compose: Path, name: str) -> list[str]:
    data = yaml.safe_load(compose.read_text())
    cmd = data["services"][name]["command"]
    return cmd.split() if isinstance(cmd, str) else [str(c) for c in cmd]


@pytest.mark.parametrize("name", ["compose.yaml", "compose.prod.yaml"])
def test_compose_outer_store_has_timeout_and_no_union_default_graph(name: str) -> None:
    args = _service_args(ROOT / name, "oxigraph-outer")
    assert "--timeout-s" in args
    assert "--union-default-graph" not in args
    # 内側のサービスにも付けない（付けると内側の問いの意味が変わる）
    inner = _service_args(ROOT / name, "oxigraph-inner")
    assert "--union-default-graph" not in inner


@pytest.mark.parametrize("name", ["compose.yaml", "compose.prod.yaml"])
def test_compose_api_gets_the_outer_store_url(name: str) -> None:
    data = yaml.safe_load((ROOT / name).read_text())
    api = next(s for k, s in data["services"].items() if k in ("api", "upload-api"))
    env = api["environment"]
    env = env if isinstance(env, dict) else dict(e.split("=", 1) for e in env)
    # 外側のストアそのもの（写す役が書く先）。外の部品へは渡さない（戸口の中継を渡す）
    assert env["ASTERISM_OUTER_STORE_URL"] == "http://oxigraph-outer:7878"


def test_demo_compose_builds_on_the_dev_compose_outer_store() -> None:
    text = (ROOT / "compose.demo.yaml").read_text()
    assert "union-default-graph" not in text  # 外側の起こし方は compose.yaml の物をそのまま使う
    assert "compose.yaml" in text


def test_every_launcher_avoids_union_default_graph() -> None:
    """リポジトリの中の、外側を起こす所のどれにも ``--union-default-graph`` が無い。"""
    hits: list[str] = []
    for p in ROOT.glob("compose*.yaml"):
        for ln in p.read_text().splitlines():
            if "--union-default-graph" in ln.split("#", 1)[0]:
                hits.append(f"{p.name}: {ln.strip()}")
    # local.py は、引数の文字列として書かれていないこと（説明の文は構わない）
    src = (ROOT / "api/src/asterism_api/local.py").read_text()
    for q in ('"--union-default-graph"', "'--union-default-graph'"):
        if q in src:
            hits.append(f"local.py: {q}")
    assert hits == []


def test_desktop_outer_child_argv_has_timeout_and_no_union(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    class _P:
        pid = 4242

        def poll(self) -> None:
            return None

    def fake_popen(argv: list[str], **_: object) -> _P:
        seen.append(list(argv))
        return _P()

    monkeypatch.setattr(local.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(local, "wait_oxigraph_ready", lambda *_a, **_k: True)
    url, child = local.spawn_outer_store("/bin/oxigraph", tmp_path, port=45678)
    assert url == "http://127.0.0.1:45678" and child is not None
    argv = seen[0]
    assert argv[:2] == ["/bin/oxigraph", "serve"]
    assert "--timeout-s" in argv and argv[argv.index("--timeout-s") + 1] == "60"
    assert "--union-default-graph" not in argv


@pytest.mark.skipif(oxigraph_binary() is None, reason="no oxigraph binary")
def test_supervisor_restarts_a_dead_outer_child(tmp_path: Path) -> None:
    binary = oxigraph_binary()
    assert binary is not None
    url, child = local.spawn_outer_store(binary, tmp_path)
    assert url and child is not None
    sup = local.OuterSupervisor(binary, tmp_path, url, child, interval_s=0.2)
    sup.start()
    try:
        child.kill()
        child.wait()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and sup.restarts == 0:
            time.sleep(0.2)
        assert sup.restarts == 1
        # 同じ URL で答える
        for _ in range(50):
            try:
                if httpx.get(url + "/", timeout=1).status_code < 500:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        else:
            raise AssertionError("restarted outer store does not answer")
    finally:
        sup.stop()


# ---------------------------------------------------------------------------
# 4b: 外側の読むだけの戸口（compose の形）。Docker は走らせず、構文と引数で固定する。


def _compose(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text())


def _env_of(svc: dict) -> dict[str, str]:
    env = svc.get("environment") or {}
    return env if isinstance(env, dict) else dict(e.split("=", 1) for e in env)


def _nets(svc: dict) -> set[str]:
    n = svc.get("networks") or ["default"]
    return set(n if isinstance(n, list) else n.keys())


@pytest.mark.parametrize("name,writer", [("compose.yaml", "upload-api"), ("compose.prod.yaml", "api")])
def test_the_outer_oxigraph_is_reachable_only_from_the_mirror_and_door(name: str, writer: str) -> None:
    """外側の Oxigraph は内部の網に置き、ホストのポートを公開せず、届くのは api だけ。"""
    data = _compose(name)
    svcs = data["services"]
    outer = svcs["oxigraph-outer"]
    assert "ports" not in outer
    assert data["networks"]["outer"]["internal"] is True
    assert _nets(outer) == {"outer"}
    # 内部の網に載っているのは、外側の Oxigraph と api（写す役・戸口）だけ
    on_outer = {k for k, v in svcs.items() if "outer" in _nets(v)}
    assert on_outer == {"oxigraph-outer", writer}
    # 内側のストアは外側の網に載せない（外側の Oxigraph から内側へ SERVICE で届かない）
    assert "outer" not in _nets(svcs["oxigraph-inner"])


@pytest.mark.parametrize("name", ["compose.yaml", "compose.prod.yaml"])
def test_the_old_name_is_a_read_only_relay_to_the_door(name: str) -> None:
    """今までの名前 ``oxigraph`` は、``/query`` だけを返す中継（外側の Oxigraph ではない）。"""
    svcs = _compose(name)["services"]
    relay = svcs["oxigraph"]
    assert "oxigraph/oxigraph" not in str(relay.get("image"))
    assert "nginx" in str(relay["image"])
    env = _env_of(relay)
    assert env["DOOR_HOST"].endswith(":8080")
    assert any("default.conf.template" in str(v) for v in relay["volumes"])
    # 中継は書き込みのできる volume を持たない
    assert not any(str(v).endswith(":/data") for v in relay["volumes"])
    # 外の部品は、今までの名前（中継）だけを指す（内側・外側の Oxigraph そのものを指さない）
    for k, svc in svcs.items():
        if k in ("oxigraph", "oxigraph-outer", "oxigraph-inner"):
            continue
        for key, v in _env_of(svc).items():
            if k in ("togomcp", "asterism") and "OXIGRAPH" in key:
                assert str(v) in ("oxigraph", "http://oxigraph:7878"), (k, key, v)


def test_the_relay_serves_only_query_and_never_the_store_endpoints() -> None:
    conf = (ROOT / "infra/outer-relay/default.conf.template").read_text()
    assert "location = /query" in conf
    assert "limit_except GET POST" in conf
    assert "/outer/query" in conf
    # /update・/store へは流さない（それ以外は 404）
    assert "location / {\n        return 404;" in conf
    for line in conf.splitlines():
        code = line.split("#", 1)[0]
        assert "/update" not in code and "/store" not in code


def test_external_parts_get_no_inner_or_outer_store_address() -> None:
    """外の部品（単体の MCP・togomcp）の設定に、内側の在りか・外側の更新の口が出ない（C6・C7）。"""
    for name in ("compose.yaml", "compose.prod.yaml"):
        svcs = _compose(name)["services"]
        for k in ("togomcp", "asterism"):
            if k not in svcs:
                continue
            text = yaml.safe_dump(svcs[k])
            assert "oxigraph-inner" not in text and "oxigraph-outer" not in text, (name, k)
    assert "oxigraph-inner" not in (ROOT / "data/togomcp/resources/endpoints.csv").read_text()
    assert "oxigraph-outer" not in (ROOT / "data/togomcp/resources/endpoints.csv").read_text()
