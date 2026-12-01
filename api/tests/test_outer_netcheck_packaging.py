# ruff: noqa: E501
"""外側の Oxigraph を「HTTP クライアントなし」にする配り方の固定（P0 Step 4d・契約 §11.2）。

束ね方（デスクトップ）・Dockerfile（サーバ）・compose・CI・Tauri の殻が、**同じ版・同じ組み方**を
指し、製品の入口が ``require`` を明示して渡し、``warn`` を渡すのは開発の入口だけ、である事を
ファイルの上で固定する（Docker・cargo は走らせない。動かして確かめる手順は
``docs/architecture/oxigraph-upgrade.md`` と ADR §16）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
VERSION = "0.5.13"


def _read(rel: str) -> str:
    return (ROOT / rel).read_text()


def test_build_script_pins_version_locked_and_no_default_features() -> None:
    src = _read("desktop/scripts/build-outer-oxigraph.sh")
    assert f'OXI_CRATE_VERSION="{VERSION}"' in src
    assert 'OXI_FEATURES="geosparql,rdf-12"' in src
    assert "--locked" in src and "--no-default-features" in src
    features = next(ln for ln in src.splitlines() if ln.startswith("OXI_FEATURES="))
    assert "http-client" not in features  # 機能名 http-client を features に入れていない
    # 組んだ物を実際に起こして、外へつなげないかを確かめてから置く
    assert "verify_no_http" in src and "HTTP client is not available" in src


def test_dockerfile_matches_the_script() -> None:
    d = _read("infra/oxigraph-outer/Dockerfile")
    assert f"ARG OXIGRAPH_CLI_VERSION={VERSION}" in d
    assert "--locked" in d and "--no-default-features" in d and "--features geosparql,rdf-12" in d
    assert d.count("\nFROM ") + d.startswith("FROM ") == 2  # 多段（組む段・動かすだけの段）
    assert 'ENTRYPOINT ["/usr/local/bin/oxigraph"]' in d  # 公式の image と同じ形（compose の command がそのまま効く）
    # 版を固定（浮く tag を使わない）
    for m in re.finditer(r"^ARG (RUST_IMAGE|RUNTIME_IMAGE)=(\S+)", d, re.M):
        assert "@sha256:" in m.group(2), m.group(0)


def test_bundle_script_builds_the_outer_binary_and_keeps_the_inner_official() -> None:
    src = _read("desktop/scripts/bundle-backend.sh")
    assert f'OXI_VERSION="v{VERSION}"' in src  # 内側は今までどおり公式の物・同じ版
    assert 'build-outer-oxigraph.sh" "$DEST/oxigraph-outer"' in src
    assert "releases/download/${OXI_VERSION}" in src


def test_tauri_shell_demands_the_policy_and_passes_the_binary() -> None:
    lib = _read("desktop/src-tauri/src/lib.rs")
    assert '"ASTERISM_OXIGRAPH_OUTER_BIN".into()' in lib and 'p("oxigraph-outer")' in lib
    assert re.search(r'"ASTERISM_OUTER_NET_POLICY"\.into\(\),\s*"require"\.into\(\)', lib)
    assert not re.search(r'"ASTERISM_OUTER_NET_POLICY"\.into\(\),\s*"warn"', lib)  # 製品の殻は warn を渡さない
    # Tauri の resources は backend/ ごと（新しい物も入る）
    conf = _read("desktop/src-tauri/tauri.conf.json")
    assert '"resources": ["backend"]' in conf


@pytest.mark.parametrize("name", ["compose.yaml", "compose.prod.yaml"])
def test_compose_pins_the_inner_store_and_builds_the_outer_one(name: str) -> None:
    data = yaml.safe_load(_read(name))
    svc = data["services"]
    var = "${OXIGRAPH_VERSION:-" + VERSION + "}"  # 版は 1 か所（変数）で決まる
    assert svc["oxigraph-inner"]["image"] == f"ghcr.io/oxigraph/oxigraph:{var}"
    outer = svc["oxigraph-outer"]
    assert outer["build"]["context"] == "infra/oxigraph-outer"
    assert outer["build"]["args"]["OXIGRAPH_CLI_VERSION"] == var
    assert outer["image"] == f"asterism-oxigraph-outer:{var}"
    assert "ghcr.io/oxigraph" not in outer["image"]
    # 外側は内部の網だけ（api 以外の道が無い）
    nets = outer.get("networks")
    assert nets == ["outer"] and data["networks"]["outer"]["internal"] is True
    api = svc.get("api") or svc["upload-api"]
    env = api["environment"]
    env = env if isinstance(env, dict) else dict(e.split("=", 1) for e in env)
    assert env["ASTERISM_OUTER_NET_POLICY"] == "require"


def test_no_compose_uses_a_floating_oxigraph_tag_or_warn() -> None:
    for p in ROOT.glob("compose*.yaml"):
        text = p.read_text()
        for line in text.splitlines():
            code = line.split("#", 1)[0]
            if "ghcr.io/oxigraph/oxigraph" in code:
                assert re.search(r"oxigraph:\$\{OXIGRAPH_VERSION:-\d+\.\d+\.\d+\}$", code.strip()), (p.name, line)
            assert not re.search(r"ASTERISM_OUTER_NET_POLICY\S*\s*[:=]\s*[\"']?warn", code), (p.name, line)
    env_example = _read("asterism.env.example")
    assert not re.search(r"^ASTERISM_OUTER_NET_POLICY=warn", env_example, re.M)


def test_only_dev_entries_hand_out_warn() -> None:
    """``warn`` を渡す所＝開発の入口だけ。製品の入口（compose・殻・CI のスモーク）には無い。"""
    hits: list[str] = []
    for rel in (
        "compose.yaml",
        "compose.prod.yaml",
        "compose.demo.yaml",
        "compose.mcp-front.yaml",
        "desktop/src-tauri/src/lib.rs",
        ".github/workflows/desktop-build.yml",
        ".github/workflows/desktop-release.yml",
        "infra/dewy/dewy-asterism-api.service",
    ):
        path = ROOT / rel
        if not path.exists():
            continue
        for ln in path.read_text().splitlines():
            code = ln.split("#", 1)[0]
            if rel.endswith(".rs"):
                if re.search(r'OUTER_NET_POLICY"\.into\(\),\s*"warn"', code):
                    hits.append(f"{rel}: {ln.strip()}")
                continue
            if "OUTER_NET_POLICY" in code and "warn" in code.lower():
                hits.append(f"{rel}: {ln.strip()}")
    assert hits == []
    assert 'ASTERISM_OUTER_NET_POLICY="${ASTERISM_OUTER_NET_POLICY:-warn}"' in _read("scripts/run_local_substrate_stack.sh")


def test_ci_smoke_boots_the_bundle_with_the_outer_binary_and_requires_it_to_open() -> None:
    wf = _read(".github/workflows/desktop-build.yml")
    assert 'ASTERISM_OXIGRAPH_OUTER_BIN="$B/oxigraph-outer"' in wf
    assert "ASTERISM_OUTER_NET_POLICY=require" in wf
    assert '"outer_store":"ok"' in wf
    # 新しい Action を足していない（既存の物だけ）
    uses = set(re.findall(r"uses:\s*(\S+)", wf))
    assert {u.split("@")[0] for u in uses} == {
        "actions/checkout",
        "dtolnay/rust-toolchain",
        "actions/setup-node",
        "astral-sh/setup-uv",
        "tauri-apps/tauri-action",
        "actions/upload-artifact",
    }


def test_signing_script_signs_every_executable_under_resources() -> None:
    """oxigraph-outer は実行できる Mach-O なので、既存の深い署名の走査（`-perm +111`）に載る。"""
    src = _read("desktop/scripts/sign-notarize-macos.sh")
    assert '-perm +111' in src and 'find "$APP/Contents/Resources"' in src


def test_every_oxigraph_version_is_the_same_everywhere() -> None:
    """内側（compose）・外側（Dockerfile・compose の引数）・デスクトップの束ね・外側用の組みの版は同じ。
    上げるときにそろえ忘れると、ここで落ちる（docs/architecture/oxigraph-upgrade.md）。"""
    found: dict[str, set[str]] = {}
    for name in ("compose.yaml", "compose.prod.yaml"):
        found[name] = set(re.findall(r"\$\{OXIGRAPH_VERSION:-([\d.]+)\}", _read(name)))
        # 変数の外に、版の数字を直に書いていない
        for line in _read(name).splitlines():
            code = line.split("#", 1)[0]
            if "oxigraph" in code and "image:" in code:
                assert "OXIGRAPH_VERSION" in code, (name, line)
    found["Dockerfile"] = set(re.findall(r"^ARG OXIGRAPH_CLI_VERSION=([\d.]+)", _read("infra/oxigraph-outer/Dockerfile"), re.M))
    found["build-outer"] = set(re.findall(r'^OXI_CRATE_VERSION="([\d.]+)"', _read("desktop/scripts/build-outer-oxigraph.sh"), re.M))
    found["bundle"] = set(re.findall(r'^OXI_VERSION="v([\d.]+)"', _read("desktop/scripts/bundle-backend.sh"), re.M))
    ci = set(re.findall(r'OXI_VERSION="v([\d.]+)"', _read(".github/workflows/ci.yml")))
    found["ci"] = ci
    allv = {v for vs in found.values() for v in vs}
    assert all(len(vs) == 1 for vs in found.values()), found
    assert allv == {VERSION}, found
