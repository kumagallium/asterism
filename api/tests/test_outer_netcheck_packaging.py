# ruff: noqa: E501, RUF001
"""外側の Oxigraph を「HTTP クライアントなし」にする配り方の固定（P0 Step 4d・契約 §11.2）。

束ね方（デスクトップ）・Dockerfile（サーバ）・compose・CI・Tauri の殻が、**同じ版・同じ組み方**を
指し、製品の入口が ``require`` を明示して渡し、``warn`` を渡すのは開発の入口だけ、である事を
ファイルの上で固定する（Docker・cargo は走らせない。動かして確かめる手順は
``docs/architecture/oxigraph-upgrade.md`` と ADR §16）。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.outer_real import nohttp_binary, oxigraph_binary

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
        "actions/cache",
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


# -- cache（actions/cache・SHA 固定・完全一致だけ）と、cache から出す経路 ---------------------

WORKFLOWS = ("desktop-build.yml", "desktop-release.yml", "ci.yml")


@pytest.mark.parametrize("name", WORKFLOWS)
def test_actions_cache_is_pinned_by_sha_exact_key_with_five_components(name: str) -> None:
    text = _read(f".github/workflows/{name}")
    steps = [s for s in re.findall(r"- name: Cache the outer-store Oxigraph build\n(.*?)\n\n", text, re.S)]
    assert len(steps) == 1, name
    step = steps[0]
    # SHA（40 桁）で固定・版をコメントに書く
    assert re.search(r"uses: actions/cache@[0-9a-f]{40} # v\d+\.\d+\.\d+", step), step
    # 完全一致だけ（古い物を拾わない）
    assert not re.search(r"^\s*restore-keys:", text, re.M), name
    # 鍵の 5 つの成分: Oxigraph の版・Rust の版・ターゲット・features・スクリプトのハッシュ
    key = re.search(r"key: (.+)", step)
    assert key is not None
    k = key.group(1)
    assert f"oxigraph-{VERSION}" in k
    assert "rust-1.94.1" in k
    assert "runner.os" in k and "runner.arch" in k
    assert "features-geosparql+rdf-12" in k
    assert "hashFiles('desktop/scripts/build-outer-oxigraph.sh')" in k
    # 組み側へ置き場を渡す
    assert "OUTER_OXIGRAPH_CACHE_DIR: ${{ runner.temp }}/outer-oxigraph-cache" in text
    # permissions は広げない（contents の読み／リリースだけ書き）
    assert "actions: write" not in text and "id-token" not in text


def test_workflow_cache_key_matches_the_script_constants() -> None:
    script = _read("desktop/scripts/build-outer-oxigraph.sh")
    rust = re.search(r'^OUTER_RUST_VERSION="([\d.]+)"', script, re.M)
    assert rust is not None
    for name in WORKFLOWS:
        assert f"rust-{rust.group(1)}" in _read(f".github/workflows/{name}")
        assert f"toolchain: {rust.group(1)}" in _read(f".github/workflows/{name}")


needs_both = pytest.mark.skipif(
    oxigraph_binary() is None or nohttp_binary() is None,
    reason="公式の物と HTTP クライアントなしの物の両方が要る（ASTERISM_OXIGRAPH_BIN・ASTERISM_OXIGRAPH_OUTER_BIN）",
)


@needs_both
def test_cache_path_uses_a_good_cached_build_and_discards_an_official_one(tmp_path: Path) -> None:
    """組みの所（cargo・rustc）を差し替えて、cache から出す経路を確かめる。(1) 1 回目は組んで cache に置く
    (2) 2 回目は組まずに cache から使い、確かめを通す (3) cache の中身を公式の物に替えたら、確かめで捨てて
    組み直す（公式の物は置かない）。"""
    good, official = nohttp_binary(), oxigraph_binary()
    assert good and official
    fake = tmp_path / "bin"
    fake.mkdir()
    count = tmp_path / "cargo-calls"
    (fake / "rustc").write_text(
        "#!/bin/sh\n"
        'case "$1" in --version) echo "rustc 1.94.1 (test 2026-01-01)";; -vV) echo "host: test-triple";; esac\n'
    )
    (fake / "cargo").write_text(
        "#!/bin/sh\n"
        f'echo x >> "{count}"\n'
        'while [ $# -gt 0 ]; do [ "$1" = "--root" ] && root="$2"; shift; done\n'
        f'mkdir -p "$root/bin" && cp "{good}" "$root/bin/oxigraph"\n'
    )
    for f in ("rustc", "cargo"):
        (fake / f).chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "OUTER_OXIGRAPH_CACHE_DIR": str(tmp_path / "cache")}
    script = ROOT / "desktop/scripts/build-outer-oxigraph.sh"

    def run(out: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(script), str(out)], env=env, capture_output=True, text=True, timeout=180)

    def calls() -> int:
        return len(count.read_text().splitlines()) if count.exists() else 0

    def sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    r1 = run(tmp_path / "out1")
    assert r1.returncode == 0, r1.stderr
    assert calls() == 1
    cached = list((tmp_path / "cache").glob("*/oxigraph"))
    assert len(cached) == 1  # 鍵ごとの置き場に 1 つ
    r2 = run(tmp_path / "out2")
    assert r2.returncode == 0, r2.stderr
    assert calls() == 1 and "restored from cache and verified" in r2.stdout  # 組まずに使い、確かめを通した
    assert sha(tmp_path / "out2") == sha(Path(good))
    shutil.copy(official, cached[0])  # 公式の物を cache に置く（版は同じ。外へつなげる）
    r3 = run(tmp_path / "out3")
    assert r3.returncode == 0, r3.stderr
    assert "failed verification" in r3.stderr  # 確かめで捨てた
    assert calls() == 2  # 組み直した
    assert sha(tmp_path / "out3") == sha(Path(good)) != sha(Path(official))


def _cache_key(name: str) -> str:
    text = _read(f".github/workflows/{name}")
    m = re.search(r"- name: Cache the outer-store Oxigraph build\n.*?\n\s+key: ([^\n]+)", text, re.S)
    assert m is not None, name
    return m.group(1).strip()


def _expanded(key: str) -> str:
    """`${{ … }}` の式を、最悪の長さの印（64 文字）に置き換えた鍵（hashFiles は 64 桁・runner.os などはそれ以下）。"""
    return re.sub(r"\$\{\{.*?\}\}", "x" * 64, key)


@pytest.mark.parametrize("name", WORKFLOWS)
def test_cache_key_uses_only_characters_github_accepts(name: str) -> None:
    """`Key Validation Error: … cannot contain commas`（#888 の CI）。カンマなし・512 文字以内・安全な文字だけ。"""
    k = _expanded(_cache_key(name))
    assert "," not in k
    assert len(k) <= 512
    assert re.fullmatch(r"[A-Za-z0-9_.+\-]+", k), k


def test_the_three_cache_keys_are_built_the_same_way() -> None:
    keys = {name: _cache_key(name) for name in WORKFLOWS}
    assert len(set(keys.values())) == 1, keys


# Action の入力の名前（action.yml の inputs）。書き間違いは手元の実行では分からない。
CACHE_INPUTS = {"path", "key", "restore-keys", "upload-chunk-size", "enableCrossOsArchive",
                "fail-on-cache-miss", "lookup-only", "save-always"}  # fmt: skip
RUST_INPUTS = {"toolchain", "targets", "target", "components"}


@pytest.mark.parametrize("name", WORKFLOWS)
def test_action_inputs_are_real_input_names(name: str) -> None:
    wf = yaml.safe_load(_read(f".github/workflows/{name}"))
    seen = {"cache": 0, "rust": 0}
    for job in wf["jobs"].values():
        for step in job.get("steps", []):
            uses = str(step.get("uses", ""))
            given = set((step.get("with") or {}).keys())
            if uses.startswith("actions/cache@"):
                seen["cache"] += 1
                assert given <= CACHE_INPUTS and {"path", "key"} <= given, given
            if uses.startswith("dtolnay/rust-toolchain@") and "toolchain" in given:
                seen["rust"] += 1
                assert given <= RUST_INPUTS, given
    assert seen["cache"] >= 1 and seen["rust"] >= 1, (name, seen)
