# ruff: noqa: E501
"""demo-agent の子へ渡す環境は「渡す一覧」（P0 Step 4d・``asterism_api.demo_env``）。

親の環境にほかの秘密（ゲートの合言葉・鍵のファイル・``*_PASSWORD``・知らない名前）が在っても、子には
出ない。LLM の鍵と設定・プロセスが動くのに要る物は渡る。demo-agent は今までどおり起きて答える。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import httpx

from asterism_api import demo_env, local

ROOT = Path(__file__).resolve().parents[2]

SECRETS = {
    "ASTERISM_API_TOKEN": "k1",
    "ASTERISM_API_URL": "http://127.0.0.1:1",
    "ASTERISM_GATE_SECRET": "g1",
    "ASTERISM_GATE_PASSWORD": "g2",
    "ASTERISM_API_TOKEN_FILE": "/x/token",
    "ASTERISM_TOKEN": "t",
    "SOME_PASSWORD": "p",
    "AWS_SECRET_ACCESS_KEY": "a",
    "GITHUB_TOKEN": "gh",
    "TOTALLY_UNKNOWN_NAME": "u",
}
PASSED = {
    "PATH": "/usr/bin",
    "HOME": "/h",
    "LANG": "ja_JP.UTF-8",
    "LC_ALL": "C",
    "TMPDIR": "/tmp",
    "ASTERISM_LLM_KEY_ANTHROPIC": "sk-a",
    "ASTERISM_LLM_KEY_OPENAI_COMPATIBLE": "sk-o",
    "CSV2RDF_OXIGRAPH_URL": "http://127.0.0.1:2",
    "CSV2RDF_REGISTRY_ROOT": "/r",
    "ASTERISM_ASK_MODEL": "m",
    "ASTERISM_SINGLE_USER": "1",
}


def test_child_env_is_an_allow_list_not_a_deny_list() -> None:
    env = local.demo_agent_env({**SECRETS, **PASSED})
    assert env == PASSED
    for name in SECRETS:
        assert name not in env


def test_the_allow_list_never_names_a_secret_the_demo_agent_does_not_read() -> None:
    for name in ("ASTERISM_API_TOKEN", "ASTERISM_GATE_SECRET", "ASTERISM_GATE_PASSWORD", "ASTERISM_API_TOKEN_FILE"):
        assert not demo_env.passes(name)
    assert demo_env.passes("ASTERISM_LLM_KEY_GEMINI")


def test_every_env_name_demo_agent_reads_is_on_the_list() -> None:
    """demo-agent/app.py が読む名前は、全部が渡す一覧に在る（渡し漏れで動きが変わらない）。"""
    import re

    src = (ROOT / "demo-agent/app.py").read_text(encoding="utf-8")
    names = set(re.findall(r'environ\.get\(\s*"([A-Z0-9_]+)"', src)) | set(re.findall(r'getenv\("([A-Z0-9_]+)"', src))
    assert names, "no names found"
    assert all(demo_env.passes(n) for n in names), sorted(n for n in names if not demo_env.passes(n))


def test_a_spawned_child_sees_only_the_list(tmp_path: Path) -> None:
    """実際に子プロセスを同じ入れ方で起こして、子の os.environ に秘密が無い事を見る。"""
    env = local.demo_agent_env({**SECRETS, **PASSED})
    out = subprocess.run(
        [sys.executable, "-c", "import json,os;print(json.dumps(sorted(os.environ)))"],
        env=env, capture_output=True, text=True, timeout=30, check=True,
    ).stdout  # fmt: skip
    seen = set(json.loads(out))
    assert not (seen & set(SECRETS)), sorted(seen & set(SECRETS))
    assert {"ASTERISM_LLM_KEY_ANTHROPIC", "PATH"} <= seen


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_demo_agent_still_starts_and_answers_with_the_filtered_env(tmp_path: Path, real_pair) -> None:  # type: ignore[no-untyped-def]
    inner, _outer = real_pair
    parent = {**os.environ, **SECRETS}
    parent["CSV2RDF_OXIGRAPH_URL"] = inner.url
    parent["CSV2RDF_REGISTRY_ROOT"] = str(tmp_path / "registry")
    env = local.demo_agent_env(parent)
    assert "ASTERISM_GATE_SECRET" not in env
    port = _free_port()
    child = local.spawn_demo_agent(ROOT / "demo-agent", tmp_path / "demo.log", port, env)
    try:
        url = f"http://127.0.0.1:{port}"
        assert local.wait_demo_agent_ready(url, child, timeout_s=60)
        r = httpx.get(url + "/demo/schema", timeout=30)
        assert r.status_code == 200, r.text  # 内側のストアを読んで答える（配線は壊れていない）
    finally:
        child.terminate()
        child.wait(timeout=10)
