"""Codex authoring 用サンドボックス機構（permission profile による読取封じ込め・Marp/Chrome バイナリ検出・web_search ポリシー）。
`mcp.py` の `_toml_str` などを直接 import する（依存は一方向 sandbox → mcp）。
設計: docs/design/safety.md「Codex サンドボックス（permission profile）」
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import sys
import threading
import time
from pathlib import Path

from ... import path_rules
from ..base import _log
from . import fixed_input, tool_env
from .mcp_http_turn import http_server_lines
from .mcp import NETWORK_PASSTHROUGH_ENV, SHELL_ENV_POLICY_LINES, _toml_str
from .process import _masked_run_dir_path
from .sandbox_exclude import _derived_read_roots, _exclude_deny_entries, _sensitive_glob_bases, strict_for, turn_deny  # noqa: F401  除外の deny（他の部品がここから引く）


# ---- Codex authoring の permission-profile サンドボックス（読取封じ込め）----
# `-s workspace-write` は読取が FS 全開のため、permission profile（default_permissions）で読取も KB(RO)＋authoring(RW) に封じ込める。
def _codex_sandbox_enabled() -> bool:
    """既定 ON。SHERPA_CODEX_SANDBOX=0 で `-s workspace-write` にフォールバック（緊急時の逃げ道）。"""
    return os.environ.get("SHERPA_CODEX_SANDBOX", "1").strip().lower() not in ("0", "false", "no", "off", "")


# 素の Codex モード（管理画面の設定 `codex_mode`）。
# "standard"＝Sherpa の標準構成・"plain"＝台帳・出力スキーマ・検索/読取ツール一式を外し、Codex 本来の調べ方に任せる。
CODEX_MODES = ("standard", "plain")


def codex_mode(system_settings: dict | None = None) -> str:
    """`codex_mode` の実効値。未設定・想定外の保存値は "standard"。呼び出し元はすべてこの1関数の結果だけを見る。"""
    v = system_settings.get("codex_mode") if isinstance(system_settings, dict) else None
    if v in CODEX_MODES:
        return v
    if v is not None:
        _log.warning("codex_mode: unexpected stored value type=%s, falling back to standard",
                    type(v).__name__)
    return "standard"


def _kb_read_roots(world: str) -> list:
    """permission profile に read を許す KB の絶対パス（fixtures か実 world root）。

    fixtures の形で資料フォルダが無いときだけ data/kb 全体を返す。実の資料フォルダの root が決まらない
    （登録の表へ届かない・登録先が無い・解決できない）ときは data/kb 全体へ広げず送出する。
    """
    from ... import worlds
    repo_root = Path(__file__).resolve().parents[3]
    if worlds._fixtures():
        base = repo_root / "fixtures" / "corpus" / world
        if base.exists():
            return [str(base.resolve())]
        return [str((repo_root / "data" / "kb").resolve())]
    wd = worlds.world_dir(world)
    if not wd:
        raise RuntimeError(f"kb_root_unavailable:{world}")
    try:
        return [str(Path(wd).resolve())]
    except (OSError, RuntimeError) as e:
        raise RuntimeError(f"kb_root_unavailable:{world}") from e


def _kb_roots_for_deny(world: str) -> list:
    """deny に使う KB の root（`_kb_read_roots`。root が決まらなければ data/kb 全体＝deny の向きなので広くてよい）。"""
    try:
        return _kb_read_roots(world)
    except RuntimeError:
        return [str((Path(__file__).resolve().parents[3] / "data" / "kb").resolve())]


def _direct_read_roots(world: str) -> list:
    """原本直読で permission profile に read を許す絶対パスの一覧＝KB root（`_kb_read_roots`）＋存在する派生ルート（`derived_md_dir`／`derived_rag_dir`／`archives_dir`）。
    このリストに無い派生サブディレクトリは読めない。
    範囲（scope）は read root を狭めずに、`_scope_deny_entries` が経路上にない兄弟を個別 deny して表す（親フォルダの deny が子の read に勝つため）。
    """
    from ...publication import sources

    roots = list(_kb_read_roots(world))
    for d in sources.derived_roots(world) or ():
        try:
            if d.exists():
                roots.append(str(d.resolve()))
        except OSError:
            continue
    return roots


def _scope_keep(root_r: Path, sel: list) -> list:
    """`root_r` 配下に実在する選ばれた範囲（相対パス・symlink と root の外は捨てる・親子で選ばれたら親だけ）。"""
    keep: list = []
    for sp in sel:
        cand = root_r / sp
        try:
            cand.resolve().relative_to(root_r)
        except (OSError, ValueError):
            continue
        if cand.exists() and not cand.is_symlink():
            keep.append(Path(sp))
    return [k for k in keep if not any(a != k and a in k.parents for a in keep)]


def _scope_deny_entries(roots: list, scope_paths, *, max_entries: int = 2000) -> list:
    """範囲（scope）を permission profile で効かせるための deny 一覧（絶対パス）。
    各 root で、選択された scope パスの経路上にあり、かつ経路上でも選択先でもない兄弟エントリを deny にする。symlink は deny に書かない（bubblewrap が起動に失敗する）。
    選択された scope が root 配下に無い root と、未選択（空）のときの全 root は root ごと deny。deny 件数が `max_entries` を超える・走査中の OSError は `RuntimeError`（fail-closed＝直読を許可しない）。
    """
    from ...scope import is_all, normalize_scope_paths

    sel = normalize_scope_paths(scope_paths)
    if is_all(sel):  # 全体は範囲の deny なし
        return []
    out: list = []

    def _fail(reason: str) -> None:
        raise RuntimeError(f"scope_enum_failed:{reason}")

    for root_s in roots:
        try:
            root_r = Path(root_s).resolve()
        except OSError as e:
            _fail(type(e).__name__)
        keep = _scope_keep(root_r, sel)
        if not keep:
            out.append(str(root_r))  # 範囲がこの root に無い＝root ごと deny
            continue
        # 経路上のフォルダ（root, root/a, root/a/b, ...）を重複なく列挙する
        chain_dirs: list = [Path()]
        for k in keep:
            for anc in reversed(k.parents):
                if anc != Path() and anc not in chain_dirs:
                    chain_dirs.append(anc)
        for rel_dir in chain_dirs:
            d = root_r / rel_dir
            if d.is_symlink():
                _fail("symlink_dir")  # 経路上の symlink を跨ぐ deny は起動失敗になる
            try:
                entries = sorted(os.listdir(d))
            except OSError as e:
                _fail(type(e).__name__)
            for name in entries:
                rel = rel_dir / name
                if any(rel == k or rel in k.parents for k in keep):
                    continue  # 選択先そのもの、または経路上
                if (d / name).is_symlink():
                    continue
                out.append(str(d / name))
                if len(out) > max_entries:
                    _fail("max_entries_exceeded")
    return out


def _venv_root() -> Path | None:
    """app の Python 実行環境（`.venv`）の絶対パス。venv 内で動いているときだけ返し、Codex へ read で見せる（Office ライブラリを使わせる）。それ以外は None。"""
    if sys.prefix != sys.base_prefix:
        try:
            return Path(sys.prefix).resolve()  # symlink 配備でも実体パスを返す（profile は symlink を跨ぐ行で起動失敗する）
        except OSError:
            return None
    return None


# read の行に書けない文字（Codex の glob の記号）。
_READ_META = frozenset("*?[]")


def _sensitive_name_globs() -> list:
    """秘匿の判定（`text_kind.is_sensitive`）と同じデータから、秘匿名に当たるファイル名の glob を作る（大文字・小文字を問わない）。"""
    from ...ingest import text_kind
    names = sorted(text_kind._SENSITIVE_NAME_EXACT) + [p + "*" for p in text_kind._SENSITIVE_NAME_PREFIXES]
    names += ["*" + e for e in sorted(text_kind.SENSITIVE_EXT)]
    return ["".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in n) for n in names]


def _enumerate_sensitive(roots: list, *, max_hits: int = 200, max_files: int = 200_000) -> list:
    """`roots` 配下（再帰）の秘匿名ファイルを絶対パスで列挙する（fail-closed）。秘匿の定義は `text_kind.is_sensitive` に一本化。app の `.venv` も同じ関数で再帰する。
    symlink はディレクトリとして辿らない。symlink 自体が秘匿名なら、実体が `roots` 配下の通常ファイルのときだけ実体のパスを deny に入れる。戻り値は重複なし・ソート済み。
    秘匿ファイルが `max_hits`、走査が `max_files` を超える・走査中の OSError は `RuntimeError`（メッセージは種別のみ `sensitive_enum_failed:<種別>`・パスや内容はログに出さない）。呼び出し元はこれを捕捉して直読を許可しない（MCP のみへ縮退）。
    """
    from ...ingest import text_kind

    out: set = set()
    scanned = 0
    root_paths: list = []
    for r in roots:
        try:
            root_paths.append(Path(r).resolve())
        except OSError as e:
            raise RuntimeError(f"sensitive_enum_failed:{type(e).__name__}")
        if _READ_META & set(str(r) + str(root_paths[-1])):  # read の行に書けない root は直読みさせない
            raise RuntimeError("sensitive_enum_failed:read_unsafe_root")

    def _fail(reason: str) -> None:
        raise RuntimeError(f"sensitive_enum_failed:{reason}")

    def _on_walk_error(exc: OSError) -> None:
        _fail(type(exc).__name__)

    def _inside_roots(p: Path) -> bool:
        for rp in root_paths:
            try:
                p.relative_to(rp)
                return True
            except ValueError:
                continue
        return False

    for root in root_paths:
        if not root.exists():
            continue
        for dirpath, _dirnames, filenames in os.walk(root, followlinks=False, onerror=_on_walk_error):
            for name in filenames:
                scanned += 1
                if scanned > max_files:
                    _fail("max_files_exceeded")
                if not text_kind.is_sensitive(name, Path(name).suffix.lower()):
                    continue
                p = Path(dirpath) / name
                if p.is_symlink():
                    try:
                        target = p.resolve(strict=True)
                    except OSError:
                        continue  # dangling＝読めない
                    if not (target.is_file() and _inside_roots(target)):
                        continue  # root 外＝`:root=deny` で読めない
                    p = target
                out.add(str(p))
                if len(out) > max_hits:
                    _fail("max_hits_exceeded")
    return sorted(out)


def _prune_deny_paths(deny: list, read_roots: list, strict: bool = False) -> list:
    """permission profile に書く deny 行を整える。重複・read 対象（root）配下に無いもの・実在しないもの・symlink・既に deny されるフォルダ配下の deny を落とす（bubblewrap が起動に失敗するため）。
    read root そのものへの deny（直読不許可・範囲が root に無い）は残す。
    `strict`（管理者の除外の設定がある資料フォルダ）では、deny はすべて、確かめられない（EIO など）ときに黙って落とさず `RuntimeError`（直読み全体を止める。root の resolve の失敗も同じ）。
    範囲の deny に含まれる除外の対象も、ここで守られる。`strict` でない（除外の設定が無い）ときは従来どおり、無い・確かめられないものは黙って落とす。
    """
    roots: list = []
    for r in read_roots:
        try:
            roots.append(Path(r).resolve())
        except OSError as e:
            if strict:
                raise RuntimeError(f"deny_prune_failed:{type(e).__name__}") from e  # root を確かめられない: deny を落とさず直読み全体を止める
            continue
    cands: list = []
    for d in sorted(set(deny)):
        p = Path(d)
        try:
            st = path_rules.lstat_or_none(p)
        except OSError as e:
            if strict:
                raise RuntimeError(f"deny_prune_failed:{type(e).__name__}") from e  # 除外の設定がある資料フォルダの deny は黙って落とさない
            continue  # 除外の設定が無いときは従来どおり落とす
        if st is None or stat.S_ISLNK(st.st_mode):
            continue
        if not any(p == rp or rp in p.parents for rp in roots):
            continue
        cands.append(p)
    out: list = []
    for p in cands:                                       # ソート済み＝親が先に来る
        if any(kept in p.parents for kept in out):
            continue
        out.append(p)
    return [str(p) for p in out]


# 親環境に設定されているときだけ Codex へ透過する変数（プロキシ・社内 CA）。接続経路の設定であって creds ではない。大文字・小文字の両方を見る。
_CODEX_PASSTHROUGH_ENV: tuple[str, ...] = NETWORK_PASSTHROUGH_ENV


def _tool_home(tmpdir: Path) -> Path:
    home = Path(tmpdir) / "home"
    home.mkdir(parents=True, exist_ok=True)
    return home


def _codex_clean_env(codex_home: Path, tmpdir: Path, openai_api_key: str | None = None) -> dict:
    """codex exec 用の最小 env（env -i 相当）。DB/ES/KB creds を渡さない（PATH 等ランタイムのみ）。
    creds が要る MCP サブプロセスへは config ファイル(mcp_servers.sherpa.env)経由で渡す。プロキシ/CA の経路設定（`_CODEX_PASSTHROUGH_ENV`）だけ、親環境にあるときそのまま渡す。
    `openai_api_key`: 既定 None＝渡さない。Codex(OpenAI) 構成で接続先を Azure 等のカスタム provider（`env_key = "OPENAI_API_KEY"`）へ差し替えたときだけ渡す。
    app の `.venv`（`_venv_root()`）で動いているときは PATH の先頭に `<venv>/bin` を足す。
    """
    _venv = _venv_root()
    _base_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    # Codex 同梱の ripgrep（`<導入先>/**/vendor/<triple>/codex-path/rg`）を PATH に足す（サーバに rg が無くても Codex のシェルで使えるように）。
    _rg_dir = _codex_bundled_rg_dir()
    if _rg_dir is not None:
        _base_path = f"{_base_path}:{_rg_dir}"
    env = {
        "PATH": f"{_venv / 'bin'}:{_base_path}" if _venv is not None else _base_path,
        # ツールが HOME に書く設定・キャッシュを成果物の走査対象外の `.tmp/` に置く。
        "HOME": str(_tool_home(tmpdir)),
        "CODEX_HOME": str(codex_home),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TMPDIR": str(tmpdir),
    }
    from ... import proxy_bypass
    proxy_bypass.apply()  # 子へ渡す NO_PROXY に社内の宛先を足してから読む
    for name in _CODEX_PASSTHROUGH_ENV:
        value = os.environ.get(name)
        if value:  # 空文字は「未設定」と同じ＝渡さない
            env[name] = value
    if openai_api_key:  # 明示的に渡された時だけ
        env["OPENAI_API_KEY"] = openai_api_key
    return env


# ---- Marp（スライド作成スキル）レンダ用のバイナリ検出 ----
# Codex は sandbox 内で .md を書くだけ。レンダ（HTML/PDF/PPTX）は Codex 完了後に Sherpa 本体が marp_render.py 経由で marp CLI・Chromium を使う。
def _marp_bin() -> str | None:
    """marp CLI 実行ファイルの絶対パス（存在＆実行可能な時だけ）。env `SHERPA_MARP_BIN` で上書き可。未解決なら None。"""
    override = os.environ.get("SHERPA_MARP_BIN")
    if override:
        # expanduser＋絶対化して渡す（abspath＝symlink は辿らない）。
        p = Path(os.path.abspath(os.path.expanduser(override)))
        return str(p) if (p.is_file() and os.access(str(p), os.X_OK)) else None
    # `.bin/marp` は npm が張る symlink（→ marp-cli.js）。resolve せず返す。
    repo_root = Path(__file__).resolve().parents[3]
    cand = repo_root / "tools" / "marp" / "node_modules" / ".bin" / "marp"
    if cand.is_file() and os.access(str(cand), os.X_OK):
        return str(cand)
    return None


def _app_playwright_dir() -> Path:
    """アプリのフォルダの Chromium の置き場（`tools/ms-playwright`・閉域キットの導入が入れる）。"""
    return Path(__file__).resolve().parents[3] / "tools" / "ms-playwright"


def _playwright_dirs() -> list[Path]:
    """Chromium を探す置き場の順: `PLAYWRIGHT_BROWSERS_PATH` → アプリの `tools/ms-playwright` → ホームの `~/.cache/ms-playwright`（Playwright の既定）。"""
    pw_env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if pw_env:
        return [Path(os.path.expanduser(pw_env))]
    home = Path(os.environ.get("HOME") or os.path.expanduser("~"))
    dirs = [_app_playwright_dir(), home / ".cache" / "ms-playwright"]
    if sys.platform == "darwin":
        dirs.append(home / "Library/Caches/ms-playwright")
    return dirs


def _detect_chrome_path() -> str | None:
    """CHROME_PATH（PDF/PPTX レンダに必須の Chromium）。既存 env（CHROME_PATH/CHROMIUM_PATH）を尊重し、無ければ `_playwright_dirs()` の順に Playwright の chromium を探す。見つからなければ None。
    守ること: 読めない置き場（systemd の ProtectHome で見えないホームなど）は飛ばす（例外にしない）。"""
    for k in ("CHROME_PATH", "CHROMIUM_PATH"):
        v = os.environ.get(k)
        if v:
            # 絶対化＋実行ビット確認する。
            p = Path(os.path.abspath(os.path.expanduser(v)))
            if p.is_file() and os.access(str(p), os.X_OK):
                return str(p)

    def _ver(p: Path) -> int:  # chromium-1228 の数値部で最新を選ぶ
        m = re.search(r"chromium-(\d+)", str(p))
        return int(m.group(1)) if m else -1

    for pw_home in _playwright_dirs():
        try:
            cands = list(pw_home.glob("chromium-*/chrome-linux64/chrome"))
            cands += pw_home.glob("chromium-*/chrome-linux/chrome")   # Linux arm64 の Playwright の置き方
            cands += pw_home.glob("chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium")
            cands += pw_home.glob("chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")
            latest = max((c for c in cands if c.is_file() and os.access(str(c), os.X_OK)), key=_ver, default=None)
        except OSError:
            continue
        if latest:
            return str(latest)
    return None


# Codex の機能のうち、資料を Sherpa の外のサービス・画面へ渡せるもの。常に無効にする（ターンの設定・-c の両経路）。
EXTERNAL_FEATURES_OFF = ("apps", "plugins", "browser_use", "browser_use_external", "computer_use", "in_app_browser")


def external_features_c_args() -> list:
    """`EXTERNAL_FEATURES_OFF` を `-c features.X=false` の argv にする（config.toml を書かない経路用）。"""
    return [a for f in EXTERNAL_FEATURES_OFF for a in ("-c", f"features.{f}=false")]


# ---- web_search は既定 OFF。管理者が管理画面（system_settings.web_search_allowed）で許可した場合のみ、チャットごとの希望を尊重する。----
def _web_search_admin_allowed(system_settings: dict | None = None) -> bool:
    """管理者フラグ `system_settings.web_search_allowed`（既定 false）。DB 不達は安全側 `False`。`system_settings`（省略可）は呼び出し側のスナップショットをそのまま使う。"""
    if system_settings is None:
        try:
            from ... import store
            system_settings = store.get_system_settings()
        except Exception:
            return False
    return bool(system_settings.get("web_search_allowed"))


def _web_search_disabled_value(user_enabled: bool, endpoint_kind: str = "openai",
                               system_settings: dict | None = None) -> str | None:
    """config/argv へ渡す web_search の値。管理者が許可し、かつこのチャットで希望した時だけ `None`（Codex 既定に委ねる）。それ以外は常に `"disabled"`。
    `endpoint_kind`: Codex(OpenAI) 構成の実際の接続先。`"openai"`（既定）以外（Azure 等）のときは admin 許可・ユーザー設定に関わらず常に無効化する。
    `_web_search_c_args`（fallback 経路）はこの引数を渡さない。`system_settings`（省略可）は `_web_search_admin_allowed` へ転送する。
    """
    if endpoint_kind != "openai":
        return "disabled"
    if user_enabled and _web_search_admin_allowed(system_settings):
        return None
    return "disabled"


def _web_search_endpoint_note(user_enabled: bool, endpoint_kind: str,
                              system_settings: dict | None = None) -> str | None:
    """接続先が既定以外（Azure 等）のせいで web_search が強制 OFF になっている時だけ、ユーザー向けの一言を返す（それ以外は None）。条件は `_web_search_disabled_value` と二重管理しない。"""
    if endpoint_kind != "openai" and bool(user_enabled) and _web_search_admin_allowed(system_settings):
        return ("接続先が Azure OpenAI（または OpenAI 以外の互換エンドポイント）のため、"
                "現在の Slouch＋Codex 構成では Web 検索は未検証として無効にしています。")
    return None


def _web_search_c_args(user_enabled: bool, system_settings: dict | None = None) -> list:
    """fallback 経路（config.toml でなく `-c`）用の argv 追加分。`_web_search_disabled_value` と同じ判定を `-c` 引数の形で返す（disabled 相当なら `["-c", 'web_search="disabled"']`・有効相当なら `[]`）。
    `endpoint_kind` は渡さない（この経路は接続先リダイレクト未対応で既定の api.openai.com に繋がるため）。
    """
    v = _web_search_disabled_value(user_enabled, system_settings=system_settings)
    return ["-c", f"web_search={_toml_str(v)}"] if v is not None else []


def _ollama_provider_lines(ollama_base_url: str) -> list[str]:
    """Codex CLI を Ollama へ向ける設定行（`model_provider` ＋ 独自プロバイダ定義）。
    Codex は OpenAI Responses API（`POST /v1/responses`）を使う。組み込みプロバイダ id `ollama` は予約語で接続先が `localhost:11434` 固定になるため、独自 id で定義して `ollama_url` 設定を常に効かせる。
    `base`（`ollama_url`）は呼び出し側が `llm.assert_ollama_url_allowed` を通したものを渡す。
    """
    base = ollama_base_url.rstrip("/") + "/v1"
    return [
        f'model_provider = {_toml_str(_OLLAMA_PROVIDER_ID)}',
        '',
        f'[model_providers.{_OLLAMA_PROVIDER_ID}]',
        'name = "Ollama"',
        f'base_url = {_toml_str(base)}',
        'wire_api = "responses"',  # Responses API を使う
    ]


# 組み込み id（`ollama`）は予約語のため衝突しない名前を使う。
_OLLAMA_PROVIDER_ID = "sherpa-ollama"

# 組み込み id（`openai`/`ollama`/`lmstudio`）は予約語のため衝突しない名前を使う。
_OPENAI_COMPAT_PROVIDER_ID = "sherpa-openai-compat"


# `sherpa.llm` の `openai_endpoint_kind()`/`openai_base_url()` を直接呼ぶ。
def _openai_endpoint_kind(system_settings: dict | None = None) -> str:
    """`sherpa.llm.openai_endpoint_kind()`（"openai" | "azure" | "custom"）を呼ぶ。`system_settings`（省略可）は `CodexProvider` のスナップショットを渡す。"""
    from ... import llm as _llm
    return _llm.openai_endpoint_kind(system_settings)


def _openai_compat_base_url(system_settings: dict | None = None) -> str:
    """`sherpa.llm.openai_base_url()` を呼び、base URL の妥当性（`llm.assert_openai_base_url_allowed`）も検証する。
    config.toml へ書く／子プロセス env にキーを渡す直前の最終防衛線。不正なら `ValueError`（呼び出し元の既存 broad except で安全に degrade する）。呼ばれるのは接続先が既定以外のときだけ。
    """
    from ... import llm as _llm
    base = _llm.openai_base_url(system_settings)
    _llm.assert_openai_base_url_allowed(base)
    return base


def _openai_compat_provider_lines(base_url: str, *, api_version: str | None, auth_header: str) -> list[str]:
    """Codex CLI を OpenAI 互換エンドポイント（主用途は Azure OpenAI）へ向ける設定行。`_ollama_provider_lines` と同型。
    `_write_codex_authoring_config` が接続先を既定以外と判定したときだけ呼ばれる。
    `env_key` は Codex 子プロセスの環境変数からキーを読む（`auth.json` は使わない）ため、この構成のときだけ `_codex_clean_env` に `OPENAI_API_KEY` を渡す。
    既定は `Authorization: Bearer`。旧来の `api-key: <値>` ヘッダが要る環境だけ `env_http_headers`（env 変数名を書く・値そのものは書かない）で追加する。`http_headers`（静的値）は使わない。
    """
    lines = [
        f'model_provider = {_toml_str(_OPENAI_COMPAT_PROVIDER_ID)}',
        '',
        f'[model_providers.{_OPENAI_COMPAT_PROVIDER_ID}]',
        'name = "OpenAI 互換エンドポイント"',
        f'base_url = {_toml_str(base_url)}',
        'env_key = "OPENAI_API_KEY"',
        'wire_api = "responses"',
    ]
    if api_version:
        lines.append('query_params = { "api-version" = ' + _toml_str(api_version) + ' }')
    if auth_header == "api-key":
        lines.append('env_http_headers = { "api-key" = "OPENAI_API_KEY" }')
    return lines


def _codex_install_root() -> Path | None:
    """サンドボックスの中で読ませる Codex の導入先。npm 導入はパッケージの根、単体の実行ファイルはそのフォルダ。見つからなければ None。"""
    exe = shutil.which("codex")
    if not exe:
        return None
    real = Path(os.path.realpath(exe))
    if real.suffix == ".js" and real.parent.name == "bin":
        pkg = real.parent.parent
        # プラットフォーム別の実行ファイルのパッケージは pkg の下にも同じ @openai スコープ直下にも置かれうるため、スコープごと読ませる。
        return pkg.parent if pkg.parent.name == "@openai" else pkg
    # package 一式（`<root>/bin/codex`・codex-package.json・codex-path/rg・codex-resources/bwrap）は付属物ごと読めるよう `<root>` を返す。
    if real.parent.name == "bin" and (real.parent.parent / "codex-package.json").is_file():
        return real.parent.parent
    return real.parent


def _codex_link_dirs() -> list[Path]:
    """macOS で `codex` へ辿り着くまでに通る symlink（起動用の `codex`・途中のフォルダの symlink）を置いたフォルダを、辿る順に返す。
    Seatbelt は辿る途中の symlink も読めないと起動を拒むため。導入先の中にあるもの・それ自体が symlink を含むフォルダは除く。Linux（bubblewrap）は対象外。
    起動用の `codex` を置いたフォルダは今までどおり読ませる。途中のフォルダの symlink を置いたフォルダは、導入先の 2 つ上までで、`/` から 3 段以上
    深いものだけを読ませる（`/opt`・`/Applications` などの共有の場所を丸ごと読ませない）。どちらもホームのフォルダとその上は読ませない
    （読取の封じ込めを破るため。その配置では Codex が起動できないまま止まる）。
    """
    if sys.platform != "darwin":
        return []
    exe = shutil.which("codex")
    if not exe:
        return []
    root = _codex_install_root()
    home = Path.home().resolve()
    too_wide = {home, *home.parents}
    out: list[Path] = []
    path = Path(os.path.abspath(exe))
    near_root = set(list(root.parents)[:2]) if root is not None else set()
    for _hop in range(40):
        parts = path.parts
        cur = Path(parts[0])
        for i, part in enumerate(parts[1:], start=1):
            nxt = cur / part
            if nxt.is_symlink():
                launcher = _hop == 0 and i == len(parts) - 1  # 起動用の `codex` そのもの
                narrow = launcher or (cur in near_root and len(cur.parts) >= 4)
                if (narrow and cur.resolve() == cur and cur not in out and cur not in too_wide
                        and not (root is not None and (cur == root or root in cur.parents))):
                    out.append(cur)
                target = Path(os.readlink(nxt))
                path = Path(os.path.normpath((target if target.is_absolute() else cur / target).joinpath(*parts[i + 1:])))
                break
            cur = nxt
        else:
            break
    return out


def _codex_bundled_rg_dir() -> Path | None:
    """Codex の導入先に同梱された ripgrep のフォルダ（`<root>/codex-path` または `vendor/<triple>/codex-path`）。無ければ None。"""
    root = _codex_install_root()
    if root is None:
        return None
    direct = root / "codex-path" / "rg"
    if direct.is_file() and os.access(direct, os.X_OK):
        return direct.parent
    for cand in sorted(root.glob("**/vendor/*/codex-path/rg")):
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.parent
    return None


def _prepare_codex_home(codex_home: Path, ollama_base_url: str | None, link_auth: bool) -> None:
    """ターン用の CODEX_HOME を 0700 で作り、実 home の auth.json を symlink する。"""
    codex_home.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(codex_home, 0o700)  # creds を含む CODEX_HOME を同ホスト他プロセス/ユーザから守る
    except OSError:
        pass
    # Codex(OpenAI) 構成（`ollama_base_url` なし）だけ、auth.json を受け渡す直前に再確認する。止まれば auth.json の symlink も作らない（呼び出し元の既存 broad except で fail-closed）。
    if ollama_base_url is None:
        from ... import llm as _llm
        _llm.assert_openai_io_allowed()
    real_home = Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
    src = real_home / "auth.json"
    dst = codex_home / "auth.json"
    if ollama_base_url is not None:
        # 守ること: Codex(Ollama) の作業場所に Codex のログイン情報を置かない（前の質問が落ちて残った分も起動の前に消す）。
        if codex_home.resolve() != real_home.resolve():
            dst.unlink(missing_ok=True)
        return
    try:
        # `link_auth=False`（点検用）: 認証ファイルに触れない。
        if link_auth and src.exists() and not dst.exists():
            dst.symlink_to(src.resolve())
    except Exception:
        pass


def _endpoint_lines(web_search_enabled: bool, ollama_base_url: str | None,
                    system_settings: dict | None) -> list[str]:
    """config.toml の先頭（権限・web 検索・接続先・`[features]`）の行を返す。"""
    lines = [
        'default_permissions = "sherpa-authoring"',
        'approval_policy = "never"',
        'project_root_markers = []',  # 作業領域そのものを根にする（上の階層の `.git`・AGENTS.md を探しに行かない）
    ]
    # Codex(OpenAI) 構成のときだけ、実際の接続先が既定以外かを見る。
    _endpoint_kind = "openai" if ollama_base_url else _openai_endpoint_kind(system_settings)
    # web_search は Codex(Ollama) 構成では使えないため、可否判定にだけ "ollama"（openai 以外）を渡して常に無効化する。
    _web_search_endpoint_kind = "ollama" if ollama_base_url else _endpoint_kind
    _ws_value = _web_search_disabled_value(web_search_enabled, _web_search_endpoint_kind, system_settings)
    if _ws_value is not None:  # 既定は必ず disabled を明示的に書く
        lines.append(f'web_search = {_toml_str(_ws_value)}')
    if not ollama_base_url:  # Codex(OpenAI)（Azure 含む）構成だけ回答を省略させない。ローカルモデルは verbosity を持たない
        lines.append('model_verbosity = "high"')
    if ollama_base_url:  # Codex(Ollama) 構成のときだけ接続先を差し替える
        lines += _ollama_provider_lines(ollama_base_url)
    elif _endpoint_kind != "openai":  # Codex(OpenAI) 構成で接続先が Azure 等のときだけ
        from ... import llm as _llm
        # kind・base_url・auth_header・api_version はすべて同じ `system_settings` から読む。
        lines += _openai_compat_provider_lines(
            _openai_compat_base_url(system_settings),
            api_version=_llm.openai_api_version(system_settings) or None,
            auth_header=_llm.openai_auth_header_style(system_settings))
    lines += SHELL_ENV_POLICY_LINES + ['', '[features]'] + [f'{f} = false' for f in EXTERNAL_FEATURES_OFF]
    return lines


def tool_environment(*, allow_venv: bool = True) -> tool_env.ToolEnv:
    return tool_env.ToolEnv(_venv_root(), _detect_chrome_path(), allow_venv=allow_venv,
                            enabled=_codex_sandbox_enabled() and tool_env.managed_codex() is not None)


def _filesystem_lines(kb_roots: list, world: str, rules, direct_read_roots: list | None,
                      sensitive_deny: list | None, deny_roots: list | None) -> list[str]:
    """`[permissions.sherpa-authoring]` の行（読む root・deny・作業領域の書込・ネットワーク遮断）を返す。"""
    lines = [
        '',
        '[permissions.sherpa-authoring]',
        'extends = ":workspace"',
        '',
        '[permissions.sherpa-authoring.filesystem]',
        '":root" = "deny"',  # FS 全体の読取を遮断
        '":minimal" = "read"',  # /usr,/bin,libs 等 実行最小限
    ]
    # Codex はサンドボックス内で自分の実行ファイルを起動し直すため、導入先と、辿る途中の symlink を置いたフォルダ（`_codex_link_dirs`）を read にする。
    _codex_root = _codex_install_root()
    if _codex_root is not None:
        lines.append(f'{_toml_str(str(_codex_root))} = "read"')
    for _link_dir in _codex_link_dirs():
        lines.append(f'{_toml_str(str(_link_dir))} = "read"')
    # Codex は層の指定を強制せず、直読は層に関係なく read。`direct_read_roots is not None` のときは `kb_roots` の代わりにそちらを read する（空リスト `[]` は直読を許可しない）。
    _read_roots = list(kb_roots) if direct_read_roots is None else list(direct_read_roots)
    _venv = _venv_root()
    if direct_read_roots == []:
        # 直読不許可: KB root・派生 root・venv を明示 deny する（read 行の省略ではなく deny を書く）。
        _deny = list(kb_roots) + list(deny_roots or []) + ([str(_venv)] if _venv is not None else [])
        _kept: list = []
        for r in sorted(set(_deny)):  # 親が deny 済みの root は書かない
            rp = Path(r)
            if not rp.exists() or rp.is_symlink():  # 不在・symlink への deny 行は起動失敗になるため落とす
                continue
            if any(Path(k) in rp.parents for k in _kept):
                continue
            _kept.append(r)
            lines.append(f'{_toml_str(r)} = "deny"')
    else:
        _all_roots = _read_roots + ([str(_venv)] if _venv is not None else [])
        # read 行より後＝範囲外の兄弟・秘匿ファイルは個別 deny（具体パスほど優先）。整形は `_prune_deny_paths`。
        _deny_lines = _prune_deny_paths(list(sensitive_deny or []), _all_roots, strict=strict_for(world, rules))  # 除外の設定がある資料フォルダでは strict（`rules` は 1 回の依頼で読んだものを使い、読み直さない）
        _deny_set = set(_deny_lines)
        for r in _all_roots:  # root ごと deny する root には read 行を書かない
            if r not in _deny_set:
                lines.append(f'{_toml_str(r)} = "read"')
        _bases = _sensitive_glob_bases([r for r in _read_roots if r not in _deny_set], kb_roots, world)
        for b in _bases:  # ターンの間に置かれた秘匿ファイルも読ませない（実在を見ないので `_prune_deny_paths` に通さない）
            lines += [f'{_toml_str(b + "/**/" + g)} = "deny"' for g in _sensitive_name_globs()]
        for p in _deny_lines:
            lines.append(f'{_toml_str(p)} = "deny"')
    lines += [
        '',
        '[permissions.sherpa-authoring.filesystem.":workspace_roots"]',
        '"." = "write"',  # authoring（cwd）だけ読書
        '',
        '[permissions.sherpa-authoring.network]',
        'enabled = false',  # model-shell の egress 遮断
    ]
    return lines


def _mcp_server_lines(mcp_http) -> list[str]:
    """`[mcp_servers.sherpa]` の行（HTTP の窓口）を返す。窓口の鍵（`mcp_http`）が無ければ書かずに止める。"""
    if mcp_http is None:
        raise ValueError("mcp_http is required when mcp is enabled")
    return http_server_lines(mcp_http)


def _write_config_toml(codex_home: Path, lines: list[str]) -> None:
    """`config.toml` を 0600・排他で書く。"""
    cfg = codex_home / "config.toml"
    # creds を含むため 0600 で書く（O_CREAT|O_EXCL|O_NOFOLLOW）。
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    # 既存 config が居たら fail-closed（raise）。
    fd = os.open(str(cfg), flags, 0o600)
    try:
        os.write(fd, ("\n".join(lines) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _write_codex_authoring_config(codex_home: Path, kb_roots: list, reason: str,
                                  mcp: bool, world: str, scope_paths,
                                  web_search_enabled: bool = False,
                                  ask_disabled: bool = False,
                                  ollama_base_url: str | None = None,
                                  system_settings: dict | None = None,
                                  direct_read_roots: list | None = None,
                                  sensitive_deny: list | None = None,
                                  deny_roots: list | None = None,
                                  rules=None, link_auth: bool = True, mcp_http=None,
                                  tool_tmp: Path | None = None) -> None:
    """per-request CODEX_HOME に permission profile（＋任意で MCP 設定）を書く。creds は config ファイル内に閉じる（コマンドライン `-c` に出さない）。auth.json は実 home から symlink。
    `reason`・`scope_paths`・`ask_disabled`: 使わない（推論の強さは `-c` で渡し、範囲・質問の無効化は窓口の鍵の文脈が持つ）。
    `direct_read_roots`: 渡されたとき `kb_roots` の代わりにそれを read する。明示的な空リスト `[]` は「直読は許可しない（MCP のみ）」で、`None`（従来どおり `kb_roots`）と区別する。
    `sensitive_deny`: 個別 `deny` にする絶対パス（秘匿ファイルと範囲外エントリ）。read 行より後に書き、`_prune_deny_paths` で整形する。
    `deny_roots`: `direct_read_roots == []` のときに明示 deny する root。
    `rules`: 1 回の依頼で `turn_prepare` が読んだ管理者の除外の規則（deny の strict の判定に使う。省略時は読む）。
    Python 実行環境（`_venv_root()`）は venv で動いているときだけ常に read で足す。
    `mcp_http`: `mcp` が真のとき必須。`[mcp_servers.sherpa]` を HTTP の窓口の `url` と鍵を読む環境変数の名前だけで書く。
    """
    # ① CODEX_HOME の作成と認証の symlink ② 接続先・web 検索・provider の行 ③ ファイルの権限の行 ④ 道具のサーバーの行 ⑤ 固定の入力を減らす設定を足して config.toml を書く
    _prepare_codex_home(codex_home, ollama_base_url, link_auth)
    lines = _endpoint_lines(web_search_enabled, ollama_base_url, system_settings)
    fs = _filesystem_lines(kb_roots, world, rules, direct_read_roots, sensitive_deny, deny_roots)
    if tool_tmp is not None:
        tools = tool_environment(allow_venv=direct_read_roots != [])
        blocked = tools.disable(tool_env.disabled_names(system_settings))
        tools.write(tool_tmp)
        if tools.bins.get("mmdc"):
            blocked.extend(tools.disable({"mmdc"}))
        lines += ["", "[shell_environment_policy.set]"]
        lines += [f"{key} = {_toml_str(value)}" for key, value in tools.variables(tool_tmp, _codex_bundled_rg_dir()).items()]
        insert = fs.index('":minimal" = "read"') + 1
        for path in dict.fromkeys(tools.read_roots()):
            key = _toml_str(str(path))
            if not any(line.startswith(key + " = ") for line in fs):
                fs.insert(insert, f'{key} = "read"')
        for path in blocked:
            key = _toml_str(str(path))
            if not any(line.startswith(key + " = ") for line in fs):
                fs.insert(insert, f'{key} = "deny"')
    lines += fs
    if mcp:
        lines += _mcp_server_lines(mcp_http)
    _write_config_toml(codex_home, fixed_input.apply_config(lines))


def _safe_workspace_authoring(users_dir: Path, uid: str):
    """`workspace`/`authoring` の各コンポーネントを symlink 拒否＋実体が workspace 配下に収まることを確認して返す。異常時は None＝fail-closed（Codex を起動しない）。uid slug も再検証する。"""
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", uid or ""):
        return None
    base = users_dir / uid
    ws = base / "workspace"
    authoring = ws / "authoring"
    for comp in (base, ws, authoring):
        if comp.is_symlink():  # symlink 混入 → fail-closed
            return None
        if comp.exists() and not comp.is_dir():  # dir 以外が居る → fail-closed
            return None
    try:
        authoring.mkdir(parents=True, exist_ok=True)
        authoring.resolve().relative_to(ws.resolve())  # 最終確認: 実体が workspace 配下
    except (OSError, ValueError):
        return None
    return authoring


_RUN_DIR_TTL_SECONDS = 24 * 60 * 60  # 実行ごとの作業領域の掃除しきい値（クラッシュ等で残存した場合のみ対象）

# 稼働中の run dir は mtime に関わらず掃除対象から除外する。`_safe_run_authoring` が登録し、`CodexProvider._run_authoring` の finally が解除する。
_ACTIVE_RUN_DIRS: set = set()
_ACTIVE_RUN_DIRS_GUARD = threading.Lock()


def _register_active_run_dir(run_dir: Path) -> None:
    with _ACTIVE_RUN_DIRS_GUARD:
        _ACTIVE_RUN_DIRS.add(run_dir)


def _release_active_run_dir(run_dir: Path) -> None:
    """実行終了時（`_run_authoring` の finally）に呼ぶ。未登録・二重解除でも例外にしない。"""
    with _ACTIVE_RUN_DIRS_GUARD:
        _ACTIVE_RUN_DIRS.discard(run_dir)


def _chmod_if_not_symlink(path) -> None:
    """symlink には絶対に chmod しない（リンク先の権限を変えないため）。`follow_symlinks=False` が使えない環境では chmod 自体を諦める。"""
    try:
        if os.path.islink(path):
            return
    except OSError:
        return
    try:
        os.chmod(path, stat.S_IRWXU, follow_symlinks=False)
    except NotImplementedError:
        pass
    except OSError:
        pass


def _restore_removable_permissions(root: Path) -> None:
    """`root` 配下（root 自身を含む）の非 symlink ディレクトリだけ、削除に必要な権限（書込＋実行）へ戻す。ファイルには chmod しない（run_dir 外とハードリンク共有している場合があるため）。
    `root` 自身は `os.walk` の前に chmod する（読めないと配下を列挙できないため）。
    """
    _chmod_if_not_symlink(str(root))
    for dirpath, dirnames, _filenames in os.walk(str(root), topdown=True, followlinks=False):
        # os.walk は symlink ディレクトリに入らないが dirnames に残るため、chmod 対象から外す。
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for name in dirnames:
            _chmod_if_not_symlink(os.path.join(dirpath, name))


def _remove_dir_best_effort(root: Path) -> None:
    """`root` を削除する（best-effort）。失敗したら非 symlink エントリの権限を戻して1回だけ再試行する。それでも残れば相対パスと例外型・errno だけを warning に記録する（フルパスは出さない・呼び出し元は止めない）。"""
    try:
        shutil.rmtree(str(root))
        return
    except OSError:
        pass
    _restore_removable_permissions(root)

    def _onexc(func, path, exc):
        _log.warning("run dir cleanup left an entry: %s type=%s errno=%s",
                    _masked_run_dir_path(path, root), type(exc).__name__, getattr(exc, "errno", None))

    shutil.rmtree(str(root), onexc=_onexc)


def _cleanup_stale_run_dirs(authoring: Path) -> None:
    """`authoring/` 直下の `run-*` のうち mtime が古く、かつ稼働中でないものを best-effort で削除する。稼働中（`_ACTIVE_RUN_DIRS` 登録済み）と symlink は対象外。それ以外（AGENTS.md・`.codexhome-*` 等）には触れない。"""
    try:
        entries = list(authoring.iterdir())
    except OSError:
        return
    now = time.time()
    with _ACTIVE_RUN_DIRS_GUARD:
        active_snapshot = set(_ACTIVE_RUN_DIRS)
    for p in entries:
        if p.is_symlink() or not p.name.startswith("run-") or not p.is_dir():
            continue
        if p in active_snapshot:
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError as e:
            # `p` は絶対パスのため、相対名と例外の型・errno だけを記録する（フルパス・例外の文字列は出さない）。
            _log.warning("stale codex run dir cleanup failed for %s: type=%s errno=%s",
                        p.name, type(e).__name__, getattr(e, "errno", None))
            continue
        if now - mtime <= _RUN_DIR_TTL_SECONDS:
            continue
        _remove_dir_best_effort(p)


def _safe_run_authoring(users_dir: Path, uid: str) -> "Path | None":
    """実行ごとに専用の作業領域（`authoring/run-<乱数>`）を作る。同一 uid の複数実行が交差しない。
    `_safe_workspace_authoring` と同じ封じ込め（uid 形式・symlink 拒否・非 dir 拒否・実体が workspace 配下）を満たした `authoring/` の下に、乱数名のディレクトリを `mkdir(exist_ok=False)` で作り、実体が workspace 配下であることを再確認して返す。異常時は None＝fail-closed。
    成功時は `_register_active_run_dir` で稼働中集合へ登録する（呼び出し側は終了時に `_release_active_run_dir` で解除する）。期限切れ（かつ非稼働）の `run-*` を best-effort で掃除する。
    """
    authoring = _safe_workspace_authoring(users_dir, uid)
    if authoring is None:
        return None
    _cleanup_stale_run_dirs(authoring)
    ws = users_dir / uid / "workspace"
    run_dir = authoring / f"run-{os.urandom(6).hex()}"
    try:
        run_dir.mkdir(exist_ok=False)
        run_dir.resolve().relative_to(ws.resolve())  # 最終確認: 実体が workspace 配下
    except (OSError, ValueError):
        return None
    _register_active_run_dir(run_dir)
    return run_dir


def _safe_codex_sessions_home(users_dir: Path, uid: str, conversation_id) -> "Path | None":
    """会話ごとの永続 CODEX_HOME（`workspace/.codex-sessions/{cid}`）の安全確認。`_safe_workspace_authoring` と同じ契約（symlink 混入・非ディレクトリ・workspace 外逸脱は None＝fail-closed）。
    `{cid}` は固定パスで symlink 事前設置の標的になりやすいため、`.codex-sessions` とその下の `{cid}` を個別に検証する。
    """
    ws = users_dir / uid / "workspace"
    try:
        cid_str = str(int(conversation_id))
    except (TypeError, ValueError):
        return None
    sessions_root = ws / ".codex-sessions"
    codex_home = sessions_root / cid_str
    for comp in (sessions_root, codex_home):
        if comp.is_symlink():  # symlink 混入 → fail-closed
            return None
        if comp.exists() and not comp.is_dir():  # dir 以外が居る → fail-closed
            return None
    try:
        codex_home.mkdir(parents=True, exist_ok=True)
        codex_home.resolve().relative_to(ws.resolve())  # 最終確認: 実体が workspace 配下
    except (OSError, ValueError):
        return None
    return codex_home
