# ruff: noqa: E501
"""``demo-agent`` に渡してよい環境変数の一覧（**渡す一覧**。除く一覧ではない）。

デスクトップの子（``local.demo_agent_env``）と、サーバの compose（``compose*.yaml`` の ``demo-agent``）は、
同じ一覧を元にする（``api/tests/test_compose_secrets.py`` が compose の側を、
``tests/test_demo_usage_relay.py`` が子の側を、この一覧で固定する）。

一覧にした名前は、``demo-agent/app.py`` と、それが import する ``asterism``（ingest）・``asterism_step0``
の ``os.environ``／``getenv`` を洗って決めた。api の鍵（``ASTERISM_API_TOKEN``）・ゲートの合言葉
（``ASTERISM_GATE_*``）・鍵のファイル（``ASTERISM_API_TOKEN_FILE``）・``*_PASSWORD`` など、``demo-agent`` が
読まない物は含まない（親の環境にあっても渡らない）。

loopback の口の合言葉（``ASTERISM_DOOR_TOKEN``・``ASTERISM_PEER_TOKENS``）は、この一覧に入れない。
親の環境からは写さず、デスクトップの子を起こす所（``local.demo_agent_env``）が、起動ごとの値を
明示して足す（``asterism.loopback_auth``）。compose の ``demo-agent`` には渡らない。
"""

from __future__ import annotations

from typing import Final

#: ``demo-agent``（と、それが使う ingest・step0）が読む設定の名前
CONFIG_NAMES: Final[frozenset[str]] = frozenset(
    {
        "CSV2RDF_OXIGRAPH_URL",
        "CSV2RDF_REGISTRY_ROOT",
        "ASTERISM_INNER_STORE_URL",
        "ASTERISM_SINGLE_USER",
        "ASTERISM_EXPOSE_RAW_SPARQL",
        "ASTERISM_BUNDLED_TOOLS",
        "ASTERISM_DATASETS_ROOT",
        "ASTERISM_IRI_BASE",
        "ASTERISM_DEMO_CORS_ORIGINS",
        "ASTERISM_ALLOW_PRIVATE_LLM_BASE",
        "ASTERISM_ASK_MODEL",
        "ASTERISM_OPENAI_ASK_MODEL",
        "ASTERISM_GEMINI_ASK_MODEL",
        "ASTERISM_COPILOT_ASK_MODEL",
        "ASTERISM_COPILOT_CLI",
        "ASTERISM_COPILOT_LIST_TIMEOUT_S",
        "ASTERISM_COPILOT_START_TIMEOUT_S",
        "ASTERISM_LLM_TIMEOUT_SECONDS",
        "ASTERISM_LLM_MAX_RETRIES",
        "ASTERISM_LLM_STREAM",
    }
)

#: 「答える AI」の鍵（運営者が 1 回だけ置く場合）。``ASTERISM_LLM_KEY_<提供元>``
LLM_KEY_PREFIX: Final[str] = "ASTERISM_LLM_KEY_"

#: プロセスが動くのに要る物（秘密ではない）。パス・ロケール・一時フォルダ・証明書・プロキシ・Python の設定
PROCESS_NAMES: Final[frozenset[str]] = frozenset(
    {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TEMP", "TMP", "TZ",
        "LANG", "LANGUAGE", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT",
        "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        "VIRTUAL_ENV", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
    }
)  # fmt: skip
PROCESS_PREFIXES: Final[tuple[str, ...]] = ("LC_", "PYTHON", "XDG_")


def passes(name: str) -> bool:
    """この名前は、``demo-agent`` の子へ渡してよいか。"""
    return (
        name in CONFIG_NAMES
        or name in PROCESS_NAMES
        or name.startswith(LLM_KEY_PREFIX)
        or name.startswith(PROCESS_PREFIXES)
    )
