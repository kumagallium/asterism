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
from asterism import loopback_auth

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


def test_bundle_script_builds_one_oxigraph_and_uses_it_for_both_stores() -> None:
    src = _read("desktop/scripts/bundle-backend.sh")
    assert f'OXI_VERSION="v{VERSION}"' in src
    assert 'build-outer-oxigraph.sh" "$DEST/oxigraph-outer"' in src
    # 公式の Oxigraph の配布物は取得しない（pandoc など別の物の配布物は、この限りでない）
    assert "oxigraph/oxigraph/releases/download" not in src
    assert 'cp "$DEST/oxigraph-outer" "$DEST/oxigraph.tmp"' in src  # 内側用は、組んだ物の写し
    # 2 つとも、版の行に自前の組みの印がある事を確かめる
    assert "for f in oxigraph oxigraph-outer; do" in src
    assert '"oxigraph ${OXI_VERSION#v}+asterism."*)' in src
    # 当てたパッチも、許諾の置き場に入る
    assert re.search(r'third-party/oxigraph/access-token\.patch "\$DEST/licenses/oxigraph/"', src)


def test_build_script_pins_the_patch_the_tag_and_the_source() -> None:
    script = _read("desktop/scripts/build-outer-oxigraph.sh")
    patch_path = ROOT / "desktop/third-party/oxigraph/access-token.patch"

    def const(name: str) -> str:
        m = re.search(rf'^{name}="([^"]*)"', script, re.M)
        assert m is not None, name
        return m.group(1)

    # パッチを変えてスクリプトを直し忘れると、ここで落ちる
    assert const("OXI_PATCH_SHA256") == hashlib.sha256(patch_path.read_bytes()).hexdigest()
    tag = re.fullmatch(r"asterism\.(\d+)", const("OXI_BUILD_TAG"))
    assert tag is not None
    marks = re.findall(r'^\+\s*version = concat!\(env!\("CARGO_PKG_VERSION"\), "\+asterism\.(\d+)"\)', patch_path.read_text(), re.M)
    assert marks == [tag.group(1)]
    assert re.fullmatch(r"[0-9a-f]{64}", const("OXI_CRATE_SHA256"))
    urls = re.findall(r"https://[^\s\"']*crates[^\s\"']*", script)
    assert urls and all(u.startswith("https://static.crates.io/crates/oxigraph-cli/") for u in urls), urls
    assert "patch -p1 -F0" in script
    assert "unset ASTERISM_OXIGRAPH_ACCESS_TOKEN" in script
    body = re.search(r"^verify_built\(\) \{\n(.*?)\n\}", script, re.M | re.S)
    assert body is not None
    assert 'verify_no_http "$bin"' in body.group(1)
    assert 'verify_requires_token "$bin"' in body.group(1)


#: 組みの印（`--version` の `+asterism.N`）→ その印で組むパッチの SHA-256。パッチを変えたら、印を上げて
#: ここに 1 行足す（前の行は消さない）。印を上げ忘れると、手元に残った前の組み（版の行が同じ）が、
#: 既に在る物としてそのまま束に入る。
PATCH_BY_BUILD_TAG = {
    "asterism.1": "50b4d3d957c33e91aab26658f31f52a3815d3ef225ba53dfe75c767576e75bf6",
}


def test_a_changed_patch_needs_a_new_build_tag() -> None:
    script = _read("desktop/scripts/build-outer-oxigraph.sh")
    tag = re.search(r'^OXI_BUILD_TAG="([^"]*)"', script, re.M)
    pinned = re.search(r'^OXI_PATCH_SHA256="([^"]*)"', script, re.M)
    assert tag is not None and pinned is not None
    assert PATCH_BY_BUILD_TAG.get(tag.group(1)) == pinned.group(1), (
        "パッチを変えたら OXI_BUILD_TAG（スクリプトとパッチの両方）を上げ、PATCH_BY_BUILD_TAG に足す"
    )
    assert len(set(PATCH_BY_BUILD_TAG.values())) == len(PATCH_BY_BUILD_TAG)  # 同じパッチに 2 つの印は無い


def test_patch_and_python_agree_on_the_variable_and_the_minimum_length() -> None:
    patch = _read("desktop/third-party/oxigraph/access-token.patch")
    assert re.findall(r'^\+pub const ACCESS_TOKEN_ENV: &str = "(\w+)";', patch, re.M) == [loopback_auth.OXIGRAPH_TOKEN_ENV]
    assert re.findall(r"^\+const MIN_TOKEN_LEN: usize = (\d+);", patch, re.M) == [str(loopback_auth.MIN_TOKEN_LEN)]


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


def _crate_for_the_script() -> str:
    """スクリプトへ渡す ``oxigraph-cli`` の .crate の置き場。この検査のためには取得しない。

    手元に在る物（``OXIGRAPH_CLI_CRATE``・cargo の cache）を使う。``OXIGRAPH_CLI_CRATE`` が指す先に
    まだ無く、ほかにも無いときは、指定のまま渡す（スクリプトがそこへ取得して残す・CI の形）。
    """
    given = os.environ.get("OXIGRAPH_CLI_CRATE") or ""
    if given and Path(given).is_file():
        return given
    cached = sorted(Path.home().glob(f".cargo/registry/cache/*/oxigraph-cli-{VERSION}.crate"))
    if cached:
        return str(cached[0])
    if given:
        return given
    pytest.skip("oxigraph-cli の .crate が手元に無い（OXIGRAPH_CLI_CRATE・cargo の cache）。この検査は取得しない")


@needs_both
def test_cache_path_uses_a_good_cached_build_and_discards_an_official_one(tmp_path: Path) -> None:
    """組みの所（cargo・rustc）を差し替えて、cache から出す経路を確かめる。(1) 1 回目は組んで cache に置く
    (2) 2 回目は組まずに cache から使い、確かめを通す (3) cache の中身を公式の物に替えたら、確かめで捨てて
    組み直す（公式の物は置かない）。"""
    good, official = nohttp_binary(), oxigraph_binary()
    assert good and official
    version = subprocess.run([good, "--version"], capture_output=True, text=True, timeout=30).stdout
    if not version.startswith(f"oxigraph {VERSION}+asterism."):
        pytest.skip("ASTERISM_OXIGRAPH_OUTER_BIN が今の組みではない（版の行に +asterism. が無い）。組み直して渡す")
    crate = _crate_for_the_script()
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
    env["OXIGRAPH_CLI_CRATE"] = crate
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


@needs_both
def test_a_build_that_answers_without_the_token_is_not_accepted(tmp_path: Path) -> None:
    """版の行が合い、外へもつなげないが、渡された合言葉を読まない物（組んだ物を、合言葉の環境変数を
    外して起こす包みで代える）は、既に在る物として受け取らない: 実際に起こす確かめで見つけて、組み直す。"""
    good = nohttp_binary()
    assert good
    version = subprocess.run([good, "--version"], capture_output=True, text=True, timeout=30).stdout
    if not version.startswith(f"oxigraph {VERSION}+asterism."):
        pytest.skip("ASTERISM_OXIGRAPH_OUTER_BIN が今の組みではない（版の行に +asterism. が無い）。組み直して渡す")
    crate = _crate_for_the_script()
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
    out = tmp_path / "out"
    out.write_text(f'#!/bin/sh\nunset {loopback_auth.OXIGRAPH_TOKEN_ENV}\nexec "{good}" "$@"\n')
    for f in (fake / "rustc", fake / "cargo", out):
        f.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "OXIGRAPH_CLI_CRATE": crate}
    env.pop("OUTER_OXIGRAPH_CACHE_DIR", None)
    script = ROOT / "desktop/scripts/build-outer-oxigraph.sh"
    r = subprocess.run(["bash", str(script), str(out)], env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr
    # 見つけたのは、合言葉の確かめ（版の行・外への道の確かめは通る物）
    assert "verify: GET / without the token: HTTP 200 (want 401)" in r.stderr, r.stderr
    for other in ("verify: --version says", "verify: LOAD reply", "verify: SERVICE reply"):
        assert other not in r.stderr, r.stderr
    assert "the existing binary is not the expected build" in r.stderr
    assert len(count.read_text().splitlines()) == 1  # 組み直した
    assert out.read_bytes() == Path(good).read_bytes()  # 置いたのは、組んだ物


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
