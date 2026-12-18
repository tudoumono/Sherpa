#!/usr/bin/env python3
"""スライス完了ゲート（`make gate-slice`）。変更ファイルから該当テストスイートを自動選択して
実行する。選択ロジック（`select_tests`）は git を叩かない純粋関数として分離してあり、単体テスト
（`tests/unit/test_gate_slice.py`）が直接呼び出す。

対象範囲: `git merge-base <base> HEAD` から `HEAD` までの差分（コミット済み）＋作業ツリーの
未コミット変更（staged・unstaged・新規未追跡ファイルを含む）。

選択規則の正典は `docs/20-開発ハーネス.md` §5。「対象なしで成功」にはしない（選択できない変更は
全件へ昇格する）。
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# --- (a) 対応表: ファイルパスのパターン → テストパスのパターン -------------------------------
_RE_TOP_LEVEL = re.compile(r"^sherpa/([^/]+)\.py$")
_RE_SUBPACKAGE = re.compile(r"^sherpa/([^/]+)/([^/]+)\.py$")
_RE_PROVIDERS_CODEX = re.compile(r"^sherpa/providers/codex/")
_RE_ROUTERS = re.compile(r"^sherpa/routers/([^/]+)\.py$")
_RE_WEB_CHAT = re.compile(r"^web/chat/")
_RE_WEB_PAGE = re.compile(r"^web/([^/]+)\.[^/.]+$")
_RE_TESTS = re.compile(r"^tests/")
# 大きさ・依存の向きの検査（scripts/check_sizes.py）とその規則・基準は、自分の単体テストを選ぶ。
_SIZE_CHECK_FILES = {
    "scripts/check_sizes.py",
    "scripts/arch_rules.toml",
    "scripts/size_baseline.txt",
}
_RE_DOCS = re.compile(r"^docs/")
_RE_ANY_MD = re.compile(r"\.md$", re.IGNORECASE)
# conftest・共通ヘルパ・goldens はディレクトリ単位のテスト共通土台（そのディレクトリの
# スイート全件へ）。tests/<dir>/conftest.py・tests/<dir>/_*.py はそのディレクトリのテストから
# 参照されうる共通ヘルパのため dir 候補にする。tests/ 直下の conftest.py と tests/_*.py は
# 全ディレクトリから参照されうるため、個別の対応表候補ではなく select_tests 側で
# 「共通フィクスチャ」として全件昇格を扱う。
_RE_SUBDIR_CONFTEST = re.compile(r"^tests/([^/]+)/conftest\.py$")
_RE_SUBDIR_HELPER = re.compile(r"^tests/([^/]+)/_[^/]+\.py$")
_RE_ROOT_CONFTEST = re.compile(r"^tests/conftest\.py$")
_RE_TOP_HELPER = re.compile(r"^tests/_[^/]+\.py$")
_RE_GOLDENS = re.compile(r"^tests/([^/]+)/goldens/")

# (c) 動的登録・設定キー定義ファイル（registry/__init__.py 以外の分）。
_CONFIG_KEY_FILES = {
    "sherpa/ingest/derived/arms_state.py",   # SHERPA_ARMS 変換アームレジストリ
    "sherpa/ingest/derived/guards.py",       # 変換の前の上限（SHERPA_OFFICE_FILE_CAP_BYTES ほか）
    "sherpa/routers/system.py",         # SettingsReq（個人設定キー定義）
    "sherpa/routers/extras/settings.py",  # SystemSettingsReq（全体設定キー定義）
    "sherpa/store/settings.py",         # _SETTINGS_DEFAULT（個人設定の既定値表）
    "sherpa/startup/env_seed.py",       # env の初回の投入（資格情報・接続先のキー）
    "sherpa/startup/env_seed_prefs.py",  # env の初回の投入（調べる深さ・運用設定・個人設定の頭脳のキー）
}
_INFRA_FILES = {".env.example", "pyproject.toml", "Makefile"}
_INFRA_GLOB_RE = re.compile(r"^requirements[^/]*\.txt$")

# world 系（取り込み・スコープ・グラフ投入）の変更は integration 領域必須スイートの対象。
_WORLD_AREA_FILES = {
    "sherpa/world_admin_service.py",
    "sherpa/worlds.py",
    "sherpa/scope.py",
}
_RE_INGEST = re.compile(r"^sherpa/ingest/")

_RETIREMENT_WORDS_RE = re.compile(r"退役|撤去")

# 出力の固定の道具と、固定する本体（"/" で終わるものは部品の置き場）→ 出力の固定・公開名の一覧の試験。
_RENDER_GOLDEN_TESTS = ("unit/test_render_golden.py",)
_CONTEXT_GOLDEN_TESTS = ("unit/test_context_golden.py", "unit/test_render_golden.py")
_USAGE_GOLDEN_TESTS = ("unit/test_usage_sql_golden.py", "api/test_usage_*.py")
_DOC_READ_GOLDEN_TESTS = ("unit/test_doc_read_golden.py", "unit/test_doc_readers.py",
                          "unit/test_doc_reader_fixes.py", "unit/test_mcp_tool_deadline.py", "unit/test_pdf_page_image.py")
_DOCTOR_GOLDEN_TESTS = ("unit/test_doctor_golden.py", "unit/test_doctor_checks.py",
                        "unit/test_collect_diagnostics.py", "unit/test_required_tools.py", "unit/test_embed_dim_paths.py",
                        "contract/test_doctor_integration.py")
_API_MODELS_GOLDEN_TESTS = ("unit/test_api_models_golden.py", "contract/test_openapi_contract.py", "api/test_mock_api_contract.py")
_SYSTEM_EXTRAS_GOLDEN_TESTS = ("unit/test_system_extras_golden.py", "unit/test_extras_parts_boundary.py",
                               "unit/test_docs_gates.py", "contract/test_openapi_contract.py",
                               "api/test_admin_settings_invalid_provider.py", "api/test_system_settings.py")
_READ_TOOLS_GOLDEN_TESTS = ("unit/test_read_tools_golden.py", "unit/test_kb_tools_parts_boundary.py",
                            "unit/test_agentic_search.py", "unit/test_doc_readers.py", "unit/test_doc_reader_fixes.py",
                            "unit/test_personal_file_tools.py", "unit/test_mcp_server.py", "unit/test_codex_citations.py",
                            "unit/test_tool_call_log.py", "unit/test_graph_tools.py", "unit/test_es_reading.py",
                            "unit/test_read_parts_boundary.py")
_STARTUP_GOLDEN_TESTS = ("unit/test_startup_golden.py", "unit/test_api_surface.py", "unit/test_startup_parts_boundary.py",
                         "unit/test_auth_defaults.py", "unit/test_codex_session_retention_sweep.py",
                         "unit/test_chat_run_journal.py", "unit/test_ext_api_logging.py",
                         "api/test_lifespan.py", "api/test_workspace_ttl.py", "api/test_announcements.py",
                         "api/test_conversation_delete_sessions.py", "api/test_system_settings.py",
                         "api/test_usage_turn_metrics.py")
_WORLDS_ROUTER_GOLDEN_TESTS = ("unit/test_worlds_router_golden.py", "unit/test_world_admin_parts_boundary.py", "unit/test_api_surface.py",
                               "contract/test_openapi_contract.py")
_UPGRADE_TESTS = ("unit/test_upgrade_routes.py", "unit/test_upgrade_external.py", "unit/test_upgrade_ready.py", "unit/test_upgrade_code_check.py",
                  "unit/test_upgrade_before.py", "unit/test_upgrade_embed_keep.py", "integration/test_upgrade_check_db.py")
_GOLDEN_TESTS_OF = {
    "scripts/render_golden.py": ("unit/test_render_golden.py",),
    "sherpa/ingest/rag_render/": _RENDER_GOLDEN_TESTS,
    "scripts/context_golden.py": ("unit/test_context_golden.py",),
    "sherpa/ingest/doc_context/": _CONTEXT_GOLDEN_TESTS,
    "scripts/usage_golden.py": ("unit/test_usage_sql_golden.py", "api/test_usage_golden.py"),
    "sherpa/store/usage_agg/": _USAGE_GOLDEN_TESTS,
    "scripts/doc_read_golden.py": ("unit/test_doc_read_golden.py",),
    "sherpa/original_read/": _DOC_READ_GOLDEN_TESTS,
    "scripts/doctor_golden.py": ("unit/test_doctor_golden.py",),
    "scripts/doctor_checks.py": _DOCTOR_GOLDEN_TESTS,
    "scripts/doctor_parts/": _DOCTOR_GOLDEN_TESTS,
    "scripts/upgrade_check.py": _UPGRADE_TESTS,
    "scripts/upgrade_parts/": _UPGRADE_TESTS,
    "scripts/api_models_golden.py": ("unit/test_api_models_golden.py",),
    "sherpa/api_models/": _API_MODELS_GOLDEN_TESTS,
    "scripts/system_extras_golden.py": ("unit/test_system_extras_golden.py",),
    "sherpa/routers/extras/": _SYSTEM_EXTRAS_GOLDEN_TESTS,
    "sherpa/parts/read/kb_tools/": _READ_TOOLS_GOLDEN_TESTS,
    "sherpa/grep_tool.py": ("unit/test_read_tools_golden.py",),
    "scripts/startup_golden.py": ("unit/test_startup_golden.py",),
    "sherpa/api.py": _STARTUP_GOLDEN_TESTS,
    "sherpa/startup/": _STARTUP_GOLDEN_TESTS,
    "scripts/worlds_router_golden.py": ("unit/test_worlds_router_golden.py",),
    "sherpa/routers/world_admin/": _WORLDS_ROUTER_GOLDEN_TESTS,
    "scripts/function_golden.py": ("unit/test_function_golden.py",),
    "sherpa/store/turn_metrics.py": ("unit/test_function_golden.py",),
    "sherpa/folder_tree.py": ("unit/test_function_golden.py",),
    "sherpa/corpus_docs.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/activity.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/ocr_router.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/ocr_engine.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/ocr_input.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/ocr_worker.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/world_neo4j.py": ("unit/test_function_golden.py",),
    "sherpa/graph_tools.py": ("unit/test_function_golden.py",),
    "sherpa/ingest/arms/ooxml_arm.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/turn_finish.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/codex_attempt.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/turn_loop.py": ("unit/test_function_golden.py",),
    "sherpa/providers/codex/turn_prepare.py": ("unit/test_function_golden.py",),
}


@dataclass
class SelectionResult:
    selected: list[str]
    escalated: bool
    escalation_reasons: list[str]
    areas: set[str]
    retirement_violation: bool = False
    retirement_reason: str | None = None
    # 変更ファイルごとの選択理由タグ（診断出力用。a=対応表・b=import逆引き・c=未知の場所・d=共通フィクスチャ・e=部品の逆引き）。
    file_reasons: dict[str, list[str]] = field(default_factory=dict)
    # import 逆引きの走査対象から外れたテストファイル（構文エラー・repo_root 相対）。
    import_scan_syntax_errors: list[str] = field(default_factory=list)


def _relpath(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _structural_candidates(file: str) -> tuple[bool, list[tuple[str, str]]]:
    """`file` が対応表のどれかに構造的に一致するか、と選択候補（種別・値）の一覧を返す。

    候補の種別: "glob"（tests_root 相対の glob パターン）／"dir"（tests_root 相対のディレクトリ名・
    ディレクトリ全体を選ぶ・ファイル単位の当たり判定にも数える）／"area_dir"（"dir" と同じく
    ディレクトリ全体を選ぶが、無条件で足す「領域候補」のためファイル単位の当たり判定には
    数えない・例: router 変更に無条件で足す contract）／"self"（repo_root 相対のパス・
    そのファイル自身を選ぶ）。
    """
    matched = False
    candidates: list[tuple[str, str]] = []

    m = _RE_TOP_LEVEL.match(file)
    if m:
        matched = True
        mod = m.group(1)
        candidates.append(("glob", f"unit/test_{mod}*.py"))
        candidates.append(("glob", f"api/test_{mod}*.py"))

    m = _RE_SUBPACKAGE.match(file)
    if m:
        matched = True
        pkg, mod = m.group(1), m.group(2)
        candidates.append(("glob", f"unit/test_{pkg}_{mod}*.py"))
        candidates.append(("glob", f"unit/test_{mod}*.py"))

    if _RE_PROVIDERS_CODEX.match(file):
        matched = True
        candidates.append(("glob", "unit/test_codex_*.py"))
        candidates.append(("glob", "unit/test_agents_*.py"))

    m = _RE_ROUTERS.match(file)
    if m:
        matched = True
        r = m.group(1)
        candidates.append(("glob", f"api/test_{r}*.py"))
        # "area_dir": 全 router 変更に無条件で contract 全件を実行対象へ加える「領域候補」。
        # "dir"（conftest・共通ヘルパ由来）とは違い、このルータ固有のテストが実在するかの
        # ファイル単位の当たり判定には数えない（無条件のため、当たり判定に混ぜるとテストの
        # 無いルータ変更が「未知の場所」として昇格すべき場面をすり抜けてしまう）。
        candidates.append(("area_dir", "contract"))

    if _RE_WEB_CHAT.match(file):
        matched = True
        candidates.append(("glob", "e2e/test_chat_*.py"))

    m = _RE_WEB_PAGE.match(file)
    if m:
        matched = True
        page = m.group(1)
        candidates.append(("glob", f"e2e/test_{page}*.py"))

    m = _RE_SUBDIR_CONFTEST.match(file)
    if m:
        matched = True
        candidates.append(("dir", m.group(1)))

    m = _RE_SUBDIR_HELPER.match(file)
    if m:
        matched = True
        candidates.append(("dir", m.group(1)))

    m = _RE_GOLDENS.match(file)
    if m:
        matched = True
        candidates.append(("dir", m.group(1)))

    if file in _SIZE_CHECK_FILES:
        matched = True
        candidates.append(("glob", "unit/test_check_sizes.py"))

    if file == "scripts/graph_golden.py":
        matched = True
        candidates.append(("glob", "unit/test_world_graph_golden.py"))

    if file == "scripts/derived_golden.py":
        matched = True
        candidates.append(("glob", "unit/test_derived_golden.py"))

    for place, tests in _GOLDEN_TESTS_OF.items():
        if file == place or (place.endswith("/") and file.startswith(place)):
            matched = True
            candidates.extend(("glob", test) for test in tests)

    if _RE_TESTS.match(file):
        matched = True
        # 自身だけを選ぶ「self」規則は test_*.py に限る（conftest.py・goldens・共通ヘルパは
        # 上の dir 候補か、select_tests 側の共通フィクスチャ全件昇格で扱う）。
        if Path(file).name.startswith("test_"):
            candidates.append(("self", file))

    if _RE_DOCS.match(file) or _RE_ANY_MD.search(file):
        matched = True
        candidates.append(("glob", "unit/test_docs_gates.py"))

    return matched, candidates


def _expand_candidates(
    candidates: list[tuple[str, str]], tests_root: Path, repo_root: Path
) -> list[str]:
    out: list[str] = []
    for kind, value in candidates:
        if kind == "glob":
            if not tests_root.exists():
                continue
            for p in sorted(tests_root.glob(value)):
                if p.is_file():
                    out.append(_relpath(p, repo_root))
        elif kind in ("dir", "area_dir"):
            d = tests_root / value
            if d.is_dir():
                out.append(_relpath(d, repo_root))
        elif kind == "self":
            p = repo_root / value
            if p.is_file():
                out.append(_relpath(p, repo_root))
    return out


def _load_test_file_asts(
    tests_root: Path, repo_root: Path
) -> tuple[dict[Path, ast.Module], list[str]]:
    """テストファイルを1回だけ ast.parse し、以後の import 逆引きはこのキャッシュを使い回す。
    構文エラーのファイルは走査対象から外し、repo_root 相対パスで理由に出す（黙って落とさない）。
    """
    trees: dict[Path, ast.Module] = {}
    syntax_error_files: list[str] = []
    if not tests_root.exists():
        return trees, syntax_error_files
    for p in sorted(tests_root.rglob("*.py")):
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        try:
            trees[p] = ast.parse(text)
        except SyntaxError:
            syntax_error_files.append(_relpath(p, repo_root))
    return trees, syntax_error_files


def _module_dotted(file: str) -> str:
    return file[: -len(".py")].replace("/", ".")


def _ast_references_module(tree: ast.Module, dotted: str) -> bool:
    """`import <dotted>` / `from <parent> import <last>` / `from <dotted> import ...` の
    いずれかで `dotted` を参照しているかを AST で判定する（複数行・括弧付き import も対象）。"""
    parent, _, last = dotted.rpartition(".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == dotted for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # 相対 import（`from . import x`）は対象外（dotted は常に絶対パス）
                continue
            mod = node.module or ""
            if mod == dotted:
                return True
            if parent and mod == parent and any(
                alias.name in (last, "*") for alias in node.names
            ):
                return True
    return False


# 部品へ分けたモジュール → 入口（`module_entrance` で名前を置き場所へ回す）。テストが入口の名前で import していれば、
# 部品の中の変更でもそのテストを選ぶ。
_ENTRANCE_OF_PARTS = {"sherpa.startup.": "sherpa.api"}


def _import_matches(dotted: str, test_asts: dict[Path, ast.Module]) -> list[Path]:
    """`dotted` を import しているテスト。テストどうしはファイル名だけ（`from test_x import ...`）でも引き合う。"""
    names = [dotted, dotted.rpartition(".")[2]] if dotted.startswith("tests.") else [dotted]
    names += [entrance for prefix, entrance in _ENTRANCE_OF_PARTS.items() if dotted.startswith(prefix)]
    return [path for path, tree in test_asts.items() if any(_ast_references_module(tree, n) for n in names)]


def _components(repo_root: Path) -> list[str]:
    """依存の検査の規則（`scripts/arch_rules.toml`）に書いた部品（パッケージ名）。"""
    try:
        rules = tomllib.loads((repo_root / "scripts" / "arch_rules.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    return sorted(rules.get("components", {}))


def _component_of(dotted: str, components: list[str]) -> str | None:
    hits = [c for c in components if dotted == c or dotted.startswith(c + ".")]
    return max(hits, key=len) if hits else None


def _imports_inside(tree: ast.Module, component: str) -> bool:
    """部品 `component` のどれかのモジュール（部品そのものを含む）を import しているか。"""
    def inside(name: str) -> bool:
        return name == component or name.startswith(component + ".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(inside(a.name) for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and not node.level and node.module and (
                inside(node.module) or any(inside(f"{node.module}.{a.name}") for a in node.names)):
            return True
    return False


def _component_matches(file: str, test_asts: dict[Path, ast.Module], components: list[str]) -> list[Path]:
    """部品の中のファイルなら、その部品のどれかのモジュールを import しているテスト（部品でなければ空）。"""
    if not file.endswith(".py"):
        return []
    dotted = _module_dotted(file).removesuffix(".__init__")
    component = _component_of(dotted, components)
    if component is None:
        return []
    return [path for path, tree in test_asts.items() if _imports_inside(tree, component)]


_SUITE_AREAS = {"e2e": "e2e", "integration": "integration", "api": "api"}


def _compute_areas(changed_files: list[str], selected: list[str] | tuple[str, ...] = ()) -> set[str]:
    """変更ファイルの置き場所からの領域に、選んだ試験の所属スイート（api/integration/e2e）を足す。
    後者が無いと、`store/` などの変更で選んだ結合・API の試験をマージのゲートが流さない。"""
    areas: set[str] = {_SUITE_AREAS[s] for s in map(_suite_of, selected) if s in _SUITE_AREAS}
    for f in changed_files:
        if f.startswith("web/"):
            areas.add("e2e")
        if f in _WORLD_AREA_FILES or _RE_INGEST.match(f) or f.startswith("sherpa/es/"):
            areas.add("integration")
        if f.startswith("sherpa/routers/"):
            areas.add("api")
    return areas


_SLOW_MARK = "pytest.mark.slow"


def _slow_area(repo_root: Path, selected: list[str]) -> set[str]:
    """選んだ単体・契約のテスト（ファイル・ディレクトリ）に印 slow の付いたテストがあれば、領域 slow。"""
    for sel in selected:
        if _suite_of(sel) not in ("unit", "contract"):
            continue
        path = repo_root / sel
        files = sorted(path.rglob("test_*.py")) if path.is_dir() else [path]
        for f in files:
            try:
                if _SLOW_MARK in f.read_text(encoding="utf-8"):
                    return {"slow"}
            except OSError:
                continue
    return set()


def _retirement_verdict(
    deleted: list[str], uncommitted_deleted: list[str], bodies: dict[str, str], head_commit_message: str
) -> tuple[bool, str | None]:
    """テスト削除の退役判定。`(違反か, 理由の文)` を返す。

    コミット済み削除はパスごとの削除コミット本文（呼び出し側が
    `git log --diff-filter=D <merge_base>..HEAD -- <path>` で集めた、削除コミットに
    限定した本文）を見る。渡されていないパスは
    後方互換のため head_commit_message にフォールバックする。未コミットの削除には削除
    コミット自体が存在しないため、無条件で「理由不明」扱いにする（コミットしてから通す）。
    """
    no_reason_committed = [
        f for f in deleted
        if not _RETIREMENT_WORDS_RE.search(bodies.get(f, head_commit_message) or "")
    ]

    retirement_violation = bool(no_reason_committed) or bool(uncommitted_deleted)
    retirement_reason: str | None = None
    if retirement_violation:
        reason_parts: list[str] = []
        if no_reason_committed:
            reason_parts.append(
                "削除コミットの本文に「退役」「撤去」のいずれも含まれません: "
                + ", ".join(no_reason_committed)
            )
        if uncommitted_deleted:
            reason_parts.append(
                "未コミットの削除は削除コミットが無く理由を確認できません"
                "（コミットしてから通してください）: " + ", ".join(uncommitted_deleted)
            )
        retirement_reason = " / ".join(reason_parts)
    return retirement_violation, retirement_reason


@dataclass
class _Picked:
    """変更ファイルを 1 件ずつ分類した溜め（選んだ試験・ファイルごとの理由・昇格の種類ごとのファイル）。"""
    selected: set[str] = field(default_factory=set)
    file_reasons: dict[str, list[str]] = field(default_factory=dict)
    unknown_files: list[str] = field(default_factory=list)
    shared_fixture_files: list[str] = field(default_factory=list)
    escalation_reasons_extra: list[str] = field(default_factory=list)
    registry_init_files: list[str] = field(default_factory=list)
    config_key_files: list[str] = field(default_factory=list)
    infra_files: list[str] = field(default_factory=list)


def _add_importers(picked: _Picked, paths: list[str]) -> None:
    """逆引きで拾ったテストを選ぶ。共通ヘルパ（tests/_*.py・tests/<dir>/_*.py・conftest.py）は単独では
    収集 0 件＝終了コード 5 になるので、その利用側（tests/ 直下なら全件・サブディレクトリならそのディレクトリ全件）へ広げる。"""
    for ip in paths:
        if _RE_TOP_HELPER.match(ip) or _RE_ROOT_CONFTEST.match(ip):
            picked.selected.update({"tests/unit", "tests/contract"})
            picked.escalation_reasons_extra.append(f"逆引きが共通フィクスチャ {ip} に当たった")
        elif _RE_SUBDIR_HELPER.match(ip) or (ip.endswith("/conftest.py") and ip.startswith("tests/")):
            picked.selected.add("/".join(ip.split("/")[:2]))
        else:
            picked.selected.add(ip)


def _classify_changed_file(
    f: str, picked: _Picked, test_asts: dict[Path, ast.Module], tests_root: Path, repo_root: Path,
    components: list[str] = (),
) -> None:
    """変更ファイル 1 件の試験を対応表と import 逆引きで選び、昇格の種類を `picked` に足す。"""
    reasons: list[str] = []

    _structural_match, candidates = _structural_candidates(f)
    expanded = _expand_candidates(candidates, tests_root, repo_root)
    if expanded:
        reasons.append("a:対応表")
        picked.selected.update(expanded)

    # ファイル単位の当たり判定は "area_dir"（無条件の領域候補・例: router→contract）を
    # 除いた候補だけで見る。無条件候補はどの変更ファイルでも常に実在するため、当たり判定に
    # 混ぜるとファイル固有のテストが無い変更（ファイル単位の昇格）を隠してしまう。
    file_hit_candidates = [c for c in candidates if c[0] != "area_dir"]
    file_hit_expanded = _expand_candidates(file_hit_candidates, tests_root, repo_root)

    import_match_paths: list[str] = []
    if f.startswith(("sherpa/", "tests/")) and f.endswith(".py"):
        dotted = _module_dotted(f)
        import_match_paths = [
            _relpath(p, repo_root) for p in _import_matches(dotted, test_asts)
        ]
    if import_match_paths:
        reasons.append("b:import逆引き")
        _add_importers(picked, import_match_paths)
    # 部品の単位の逆引きは選ぶ試験を足すだけ（下の「未知の場所」の判定には数えない）。
    component_paths = [_relpath(p, repo_root) for p in _component_matches(f, test_asts, components)]
    if component_paths:
        reasons.append("e:部品の逆引き")
        _add_importers(picked, component_paths)

    # ファイル単位の昇格判定: このファイル自身が対応表（無条件の領域候補を除く）からも
    # import 逆引きからも実在するテストを1件も出していなければ、他の変更ファイルの選択
    # 結果に関わらず「未知の場所」として数える（別ファイルの成功で隠さない）。
    # tests/conftest.py・tests/_*.py（共通フィクスチャ）はここでは扱わず、専用の全件
    # 昇格理由に回す。
    if _RE_ROOT_CONFTEST.match(f) or _RE_TOP_HELPER.match(f):
        picked.shared_fixture_files.append(f)
        reasons.append("d:共通フィクスチャ")
    elif not file_hit_expanded and not import_match_paths:
        picked.unknown_files.append(f)
        reasons.append("c:未知の場所")

    name = Path(f).name
    if name == "__init__.py" or "registry" in name.lower():
        picked.registry_init_files.append(f)
    if f in _CONFIG_KEY_FILES:
        picked.config_key_files.append(f)
    if f in _INFRA_FILES or _INFRA_GLOB_RE.match(name):
        picked.infra_files.append(f)

    picked.file_reasons[f] = reasons or ["(該当なし)"]


def _escalation_reasons(
    picked: _Picked, deleted: list[str], uncommitted_deleted: list[str], changed_files: list[str]
) -> list[str]:
    """全件へ昇格する理由の文を、決まった順（逆引きの共通フィクスチャ → 未知 → 共通 → registry → 設定 → infra → 削除 → 0 件）で並べる。"""
    escalation_reasons: list[str] = list(picked.escalation_reasons_extra)
    if picked.unknown_files:
        escalation_reasons.append(
            "対応表にも import 逆引きにも実在するテストが無い変更ファイル: "
            + ", ".join(picked.unknown_files)
        )
    if picked.shared_fixture_files:
        escalation_reasons.append(
            "共通フィクスチャ（tests/conftest.py・tests/_*.py）の変更: "
            + ", ".join(sorted(set(picked.shared_fixture_files)))
        )
    if picked.registry_init_files:
        escalation_reasons.append(
            "registry/__init__.py の変更: " + ", ".join(sorted(set(picked.registry_init_files)))
        )
    if picked.config_key_files:
        escalation_reasons.append(
            "動的登録・設定キー定義ファイルの変更: " + ", ".join(sorted(set(picked.config_key_files)))
        )
    if picked.infra_files:
        escalation_reasons.append(
            ".env.example/pyproject.toml/Makefile/requirements*.txt の変更: "
            + ", ".join(sorted(set(picked.infra_files)))
        )
    # テスト削除は独立した昇格条件（退役の理由が明記されていても、削除の影響範囲を
    # 確認するため全件へ昇格する）。
    all_deleted = sorted(set(deleted) | set(uncommitted_deleted))
    if all_deleted:
        escalation_reasons.append(
            "テストファイルの削除（理由の有無に関わらず全件へ昇格）: " + ", ".join(all_deleted)
        )
    if changed_files and not picked.selected and not escalation_reasons:
        escalation_reasons.append("選択された pytest 対象が0件（変更ファイルは1件以上あります）")
    return escalation_reasons


def select_tests(
    changed_files: list[str],
    *,
    deleted_test_files: list[str],
    head_commit_message: str,
    repo_root: Path,
    tests_root: Path | None = None,
    deleted_test_commit_bodies: dict[str, str] | None = None,
    uncommitted_deleted_test_files: list[str] | None = None,
) -> SelectionResult:
    """変更ファイルから流す試験を選ぶ（git は叩かない）。"""
    repo_root = Path(repo_root)
    tests_root = Path(tests_root) if tests_root is not None else repo_root / "tests"

    changed_files = sorted(set(changed_files))

    # ① テスト削除の退役判定
    deleted = sorted({f for f in deleted_test_files if f.startswith("tests/")})
    uncommitted_deleted = sorted(
        {f for f in (uncommitted_deleted_test_files or []) if f.startswith("tests/")}
    )
    bodies = deleted_test_commit_bodies or {}
    retirement_violation, retirement_reason = _retirement_verdict(
        deleted, uncommitted_deleted, bodies, head_commit_message)

    test_asts, import_scan_syntax_errors = _load_test_file_asts(tests_root, repo_root)

    # ② 変更ファイルごとの分類
    picked = _Picked()
    components = _components(repo_root)
    for f in changed_files:
        _classify_changed_file(f, picked, test_asts, tests_root, repo_root, components)
    selected = picked.selected

    # ③ 昇格の理由 ④ 昇格なら単体＋契約の全件を足す
    escalation_reasons = _escalation_reasons(picked, deleted, uncommitted_deleted, changed_files)

    escalated = bool(escalation_reasons)

    if escalated:
        # 昇格は「単体＋契約の全件」を選択に加えるだけで、対応表・import 逆引きで既に
        # 選ばれたスイート（e2e/api/integration 等）は消さない。
        final_selected = sorted(selected | {"tests/unit", "tests/contract"})
        areas = {"e2e", "integration", "api"}
    else:
        final_selected = sorted(selected)
        areas = _compute_areas(changed_files, final_selected)

    return SelectionResult(
        selected=final_selected,
        escalated=escalated,
        escalation_reasons=escalation_reasons,
        areas=areas | _slow_area(repo_root, final_selected),
        retirement_violation=retirement_violation,
        retirement_reason=retirement_reason,
        file_reasons=picked.file_reasons,
        import_scan_syntax_errors=import_scan_syntax_errors,
    )


# tests/ 直下の第1階層＝スイート。同名テストファイルが異なるスイートに共存すると、1つの pytest
# プロセスに両方渡した時点で ImportPathMismatchError（収集エラー）で止まる（テストファイル名は
# スイートを跨いで一意にする規約＝api 側は `_api` 接尾辞）。スイートごとに別プロセスへ分けて
# 順次実行するのは、DB を使うスイートの env 変更を混ぜないため。順序は固定
# （docs/20-開発ハーネス.md の段階表に登場する順）。
_SUITE_ORDER = ["unit", "contract", "api", "integration", "e2e"]


def _suite_of(path: str) -> str:
    parts = path.split("/")
    if len(parts) >= 2 and parts[0] == "tests":
        return parts[1]
    return "(other)"


def plan_pytest_commands(selected: list[str]) -> list[list[str]]:
    """選択結果（`tests/<suite>/...` のファイル/ディレクトリが混在した一覧）を、スイートごとに
    分けた pytest コマンド列へ変換する純関数（git を叩かない・順序は固定＝`_SUITE_ORDER`）。
    空スイートはコマンドを出さない。`_SUITE_ORDER` に無い未知のスイート名は末尾へ1本にまとめる
    （黙って落とさない）。
    """
    by_suite: dict[str, list[str]] = {}
    for path in selected:
        by_suite.setdefault(_suite_of(path), []).append(path)

    commands: list[list[str]] = []
    # 既知の順 → それ以外のスイート（e2e_live 等）を名前順 → tests/ 外。どのスイートも落とさない
    # （落とすと「選択されたのに実行されず終了コード 0」＝対象なしで成功、になる）。
    ordered = list(_SUITE_ORDER) + sorted(
        k for k in by_suite if k not in _SUITE_ORDER and k != "(other)") + ["(other)"]
    for suite in ordered:
        paths = by_suite.get(suite)
        if paths:
            commands.append([sys.executable, "-m", "pytest", *paths, "-q"])
    return commands


# --- CLI（git 呼び出し・pytest 起動。選択ロジックの外側） ------------------------------------


def _git(repo_root: Path, *args: str) -> str:
    # core.quotePath=false: 非 ASCII ファイル名を八進エスケープの引用形式（"\343\201\202..."）
    # ではなく素の UTF-8 で返させる。引用形式のままだと対応表・import 逆引きの正規表現が
    # 一致せず、日本語ファイル名の変更が軒並み「未知の場所」に化けてしまう。
    return subprocess.check_output(
        ["git", "-c", "core.quotePath=false", *args], cwd=repo_root, text=True
    )


def _parse_porcelain_status_line(line: str) -> tuple[list[str], list[str]]:
    """`git status --porcelain` の1行を (changed に足すパス, deleted に足すパス) へ変換する
    純関数（git を叩かない）。X/Y いずれかが `R`（リネーム）なら新旧パス両方を changed に
    加え、さらに Y 側が `D`（例: `RD` = 索引はリネーム済みだが作業ツリーで移動先が削除された）
    なら移動先パスを未コミット削除として扱う（リネーム自体は削除ではないが、リネーム後に
    移動先が消えているケースを見落とさない）。
    """
    x, y = line[0], line[1]
    rest = line[3:]
    if x == "R" or y == "R":
        old, _, new = rest.partition(" -> ")
        changed = [new, old]
        deleted = [new] if y == "D" else []
        return changed, deleted
    changed = [rest]
    deleted = [rest] if (x == "D" or y == "D") else []
    return changed, deleted


def _gather_git_state(
    repo_root: Path, base: str
) -> tuple[list[str], list[str], dict[str, str], list[str], str]:
    merge_base = _git(repo_root, "merge-base", base, "HEAD").strip()

    committed_changed: list[str] = []
    committed_deleted: list[str] = []
    diff_out = _git(repo_root, "diff", "--name-status", merge_base, "HEAD")
    for line in diff_out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("R") or status.startswith("C"):
            new = parts[2]
            committed_changed.append(new)
            # リネームは削除ではない（退役判定の対象外・純粋な "D" ステータスのみ数える）。
        else:
            path = parts[1]
            committed_changed.append(path)
            if status == "D":
                committed_deleted.append(path)

    head_commit_message = _git(repo_root, "log", "-1", "--format=%B", "HEAD")

    wt_changed: list[str] = []
    wt_deleted: list[str] = []
    status_out = _git(repo_root, "status", "--porcelain")
    for line in status_out.splitlines():
        if not line:
            continue
        changed, deleted = _parse_porcelain_status_line(line)
        wt_changed.extend(changed)
        wt_deleted.extend(deleted)

    changed_files = sorted(set(committed_changed) | set(wt_changed))
    deleted_test_files = sorted({p for p in committed_deleted if p.startswith("tests/")})
    uncommitted_deleted_test_files = sorted({p for p in wt_deleted if p.startswith("tests/")})

    # 削除パスごとの削除コミット本文（範囲内に複数コミットがあれば連結）。退役判定を
    # 「HEAD の本文」ではなく「実際にそのパスを削除したコミットの本文」に対応付ける。
    # --diff-filter=D で削除コミットだけに絞る（同じパスへの変更コミットの本文が
    # 紛れ込むと、無関係な語で退役判定をすり抜け得るため）。
    deleted_test_commit_bodies: dict[str, str] = {
        p: _git(
            repo_root, "log", "--diff-filter=D", "--format=%B", f"{merge_base}..HEAD", "--", p
        )
        for p in deleted_test_files
    }

    return (
        changed_files,
        deleted_test_files,
        deleted_test_commit_bodies,
        uncommitted_deleted_test_files,
        head_commit_message,
    )


def _print_report(
    result: SelectionResult, changed_files: list[str], commands: list[list[str]]
) -> None:
    print("=== 変更ファイル ===")
    if changed_files:
        for f in changed_files:
            reasons = ",".join(result.file_reasons.get(f, []))
            print(f"  {f}  [{reasons}]")
    else:
        print("  (なし)")
    print()

    if result.escalated:
        print("=== 全件へ昇格（理由） ===")
        for r in result.escalation_reasons:
            print(f"  - {r}")
        print()

    if result.import_scan_syntax_errors:
        print("=== import 逆引き対象外（構文エラー） ===")
        for f in result.import_scan_syntax_errors:
            print(f"  {f}")
        print()

    print("=== 実行する pytest 対象 ===")
    for s in result.selected:
        print(f"  {s}")
    print()

    print("=== 実行予定の pytest コマンド（スイート別・順次実行） ===")
    if commands:
        for cmd in commands:
            print("  " + " ".join(cmd))
    else:
        print("  (なし)")
    print()

    print("=== 変更領域（--areas-only 用） ===")
    for area in sorted(result.areas):
        print(f"AREA:{area}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="main", help="比較対象の ref（既定 main）")
    parser.add_argument(
        "--dry-run", action="store_true", help="選択結果だけ表示して pytest を実行しない"
    )
    parser.add_argument(
        "--areas-only",
        action="store_true",
        help="変更領域ラベル（AREA:xxx 行）だけを出して終了する（pytest は実行しない）",
    )
    args = parser.parse_args(argv)

    repo_root = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    (
        changed_files,
        deleted_test_files,
        deleted_test_commit_bodies,
        uncommitted_deleted_test_files,
        head_commit_message,
    ) = _gather_git_state(repo_root, args.base)
    result = select_tests(
        changed_files,
        deleted_test_files=deleted_test_files,
        deleted_test_commit_bodies=deleted_test_commit_bodies,
        uncommitted_deleted_test_files=uncommitted_deleted_test_files,
        head_commit_message=head_commit_message,
        repo_root=repo_root,
    )

    commands = plan_pytest_commands(result.selected)
    _print_report(result, changed_files, commands)

    if result.retirement_violation:
        print()
        print(f"NG: {result.retirement_reason}")
        return 3

    if args.areas_only or args.dry_run:
        return 0

    env = os.environ.copy()
    env["SHERPA_USE_FIXTURES"] = "1"
    # スイートごとに別プロセスで順次実行する（同名テストファイルが異なるスイートに共存すると
    # 1プロセスに混ぜた時点で ImportPathMismatchError になるため）。最初に出た非ゼロを最終
    # 終了コードとして保持しつつ、後続スイートも実行して結果を全部表示する。
    final_returncode = 0
    for cmd in commands:
        proc = subprocess.run(cmd, cwd=repo_root, env=env)
        if proc.returncode != 0 and final_returncode == 0:
            final_returncode = proc.returncode
    return final_returncode


if __name__ == "__main__":
    raise SystemExit(main())
