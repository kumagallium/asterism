# ruff: noqa: E501, RUF001
"""compose の各サービスへ渡す秘密は「サービスごとの渡してよい一覧」（P0 Step 4d）。

`env_file` で丸ごと渡す形は、渡してよい物が「全部の設定」のサービス（api）以外では落とす。秘密の名前は
`asterism.env.example` から拾う。一覧に無い秘密が渡る設定（サービスを足した・名前を足した）は落ちる。
demo-agent の環境の名前は、デスクトップの子と同じ一覧（`asterism_api.demo_env`）に収まる。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from asterism_api import demo_env

ROOT = Path(__file__).resolve().parents[2]
COMPOSES = sorted(p.name for p in ROOT.glob("compose*.yaml"))


def _secret_names() -> set[str]:
    names: set[str] = set()
    for line in (ROOT / "asterism.env.example").read_text().splitlines():
        m = re.match(r"^#?\s*([A-Z][A-Z0-9_]*)=", line)
        if m and re.search(r"(KEY|TOKEN|PASSWORD|SECRET|HASH)", m.group(1)) and "ALLOW" not in m.group(1):
            names.add(m.group(1))
    names |= {"ASTERISM_API_TOKEN", "ASTERISM_GATE_PASSWORD", "ASTERISM_GATE_SECRET"}
    return names


SECRETS = _secret_names()
LLM = {n for n in SECRETS if n.startswith("ASTERISM_LLM_KEY_")}

#: サービスごとの、渡してよい秘密（(compose, サービス) → 名前の集合）。無い物は「1 つも渡さない」。
ALLOWED: dict[tuple[str, str], set[str]] = {
    ("compose.prod.yaml", "api"): {"ASTERISM_API_TOKEN"} | LLM,
    ("compose.prod.yaml", "authgate"): {"ASTERISM_GATE_PASSWORD", "ASTERISM_GATE_SECRET"},
    ("compose.prod.yaml", "caddy"): {"ASTERISM_API_TOKEN"},
    ("compose.prod.yaml", "demo-agent"): set(LLM),
    ("compose.yaml", "upload-api"): {"ASTERISM_API_TOKEN"},
}
#: `env_file` で asterism.env を丸ごと渡してよいサービス（渡してよい物が「全部の設定」）。ここでも、
#: 渡してはいけない秘密は `environment` で空にして上書きする（environment は env_file に勝つ）
ENV_FILE_OK: set[tuple[str, str]] = {("compose.prod.yaml", "api")}


def _env_map(svc: dict[str, Any]) -> dict[str, Any]:
    env = svc.get("environment") or {}
    if isinstance(env, list):
        out: dict[str, Any] = {}
        for item in env:
            k, _, v = str(item).partition("=")
            out[k] = v if "=" in str(item) else None
        return out
    return dict(env)


def _passed(compose: str, name: str, svc: dict[str, Any]) -> set[str]:
    env = _env_map(svc)
    passed: set[str] = set()
    if svc.get("env_file"):
        assert (compose, name) in ENV_FILE_OK, (
            f"{compose}:{name} は env_file で丸ごと渡している（渡してよい物が『全部』のサービスだけ許す）"
        )
        passed |= set(SECRETS)
    for k, v in env.items():
        if k in SECRETS or k.startswith("ASTERISM_LLM_KEY_"):
            if v == "" or v == '""':
                passed.discard(k)  # 空にして上書き＝渡さない
            else:
                passed.add(k)
    return passed


@pytest.mark.parametrize("compose", COMPOSES)
def test_every_service_gets_only_its_allowed_secrets(compose: str) -> None:
    data = yaml.safe_load((ROOT / compose).read_text())
    for name, svc in (data.get("services") or {}).items():
        got = _passed(compose, name, svc or {})
        allowed = ALLOWED.get((compose, name), set())
        extra = got - allowed
        assert not extra, f"{compose}:{name} に、渡してよい一覧に無い秘密が渡る: {sorted(extra)}"


def test_the_table_of_services_and_secrets_is_as_documented() -> None:
    """表（サービス × 秘密）。文書（ADR §16.11）と同じ。"""
    table = {
        "api": {"API_TOKEN", "LLM 鍵"},
        "authgate": {"GATE_PASSWORD", "GATE_SECRET"},
        "caddy": {"API_TOKEN"},
        "demo-agent": {"LLM 鍵"},
        "docling・oxigraph*": set(),
    }
    data = yaml.safe_load((ROOT / "compose.prod.yaml").read_text())
    for name, svc in data["services"].items():
        got = _passed("compose.prod.yaml", name, svc)
        kinds = {"LLM 鍵" if g.startswith("ASTERISM_LLM_KEY_") else g.removeprefix("ASTERISM_") for g in got}
        want = table.get(name, table["docling・oxigraph*"])
        assert kinds == want, (name, kinds, want)


def test_a_new_service_with_a_secret_or_a_whole_env_file_fails(tmp_path: Path) -> None:
    """検査そのものが落ちる事（一覧に無い秘密・env_file の丸ごとを見逃さない）。"""
    bad = {"env_file": ["asterism.env"]}
    with pytest.raises(AssertionError):
        _passed("compose.prod.yaml", "demo-agent", bad)
    svc = {"environment": {"ASTERISM_GATE_SECRET": "x"}}
    assert "ASTERISM_GATE_SECRET" in _passed("compose.prod.yaml", "demo-agent", svc)
    svc2 = {"environment": ["ASTERISM_GATE_SECRET"]}  # 値の無い行＝環境から渡す
    assert "ASTERISM_GATE_SECRET" in _passed("compose.prod.yaml", "api", svc2)


def test_demo_agent_environment_names_fit_the_shared_allow_list() -> None:
    data = yaml.safe_load((ROOT / "compose.prod.yaml").read_text())
    names = set(_env_map(data["services"]["demo-agent"]))
    # api の鍵と api の在りか（空）は、空で上書きする名前（渡さない）。それ以外は渡す一覧に在る
    blanked = {"ASTERISM_API_TOKEN", "ASTERISM_API_URL"}
    assert all(demo_env.passes(n) for n in names - blanked), sorted(n for n in names - blanked if not demo_env.passes(n))
    for n in blanked & names:
        assert _env_map(data["services"]["demo-agent"])[n] in ("", '""')


def test_every_pass_through_name_of_compose_prod_is_in_asterism_env_example() -> None:
    """値の無い行（環境から渡す）の名前は、asterism.env.example に説明が在る。"""
    ex = (ROOT / "asterism.env.example").read_text()
    data = yaml.safe_load((ROOT / "compose.prod.yaml").read_text())
    for name, svc in data["services"].items():
        for k, v in _env_map(svc).items():
            if v is None and name != "demo-agent":
                assert k in ex, (name, k)


#: compose.prod.yaml を動かすコマンドが書いてある文書・スクリプト（`--env-file asterism.env` を付けた形だけ許す）
RUN_COMMAND_FILES = (
    "docs/architecture/production-deployment.md",
    "docs/architecture/oxigraph-upgrade.md",
    "docs/architecture/crucible-registration.md",
    "docs/architecture/proposal-confirmation-model.md",
    "README.md",
    "scripts/init-secrets.sh",
    "compose.prod.yaml",
    "asterism.env.example",
)


def test_run_commands_pass_env_file() -> None:
    """各サービスが名前で受け取る値は `--env-file asterism.env` から来る。`ps`・`restart`・`down` は付けなくても通る
    ので、付け忘れに気づけない。compose.prod.yaml を動かす書き方は、どの文書・案内でも `--env-file` つき。"""
    for rel in RUN_COMMAND_FILES:
        for line in (ROOT / rel).read_text().splitlines():
            if "docker compose" in line and "compose.prod.yaml" in line:
                assert "--env-file asterism.env" in line, (rel, line)
    # exec の例は非対話でも通る（-T）
    adr = (ROOT / "docs/architecture/proposal-confirmation-model.md").read_text()
    for line in adr.splitlines():
        if "compose.prod.yaml" in line and " exec " in line:
            assert " exec -T " in line, line


def test_bare_compose_commands_in_the_prod_guide_are_gone() -> None:
    doc = (ROOT / "docs/architecture/production-deployment.md").read_text()
    for line in doc.splitlines():
        if line.strip().startswith("docker compose") or "`docker compose " in line:
            assert "--env-file asterism.env" in line or "docker compose up" in line and "Crucible" in line or "crucible" in line.lower(), line
