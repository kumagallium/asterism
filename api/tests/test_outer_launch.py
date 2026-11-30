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
    args = _service_args(ROOT / name, "oxigraph")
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
    assert env["ASTERISM_OUTER_STORE_URL"] == "http://oxigraph:7878"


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
