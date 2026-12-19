#!/usr/bin/env python3
"""スライス完了ゲート（`make gate-slice`）。変更ファイルから該当テストスイートを自動選択して
実行する。選択ロジック（`select_tests`）は git を叩かない純粋関数として分離してあり、単体テスト
（`tests/unit/test_gate_slice.py`）が直接呼び出す。

対象範囲: `git merge-base <base> HEAD` から `HEAD` までの差分（コミット済み）＋作業ツリーの
未コミット変更（staged・unstaged・新規未追跡ファイルを含む）。

選択規則の正典は `docs/20-開発ハーネス.md` §5。「対象なしで成功」にはしない（影響範囲が分からない変更は
全件へ昇格する）。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import gate_run  # noqa: E402 (木の根を sys.path に載せた後で import する)
from scripts.gate_refs import RefIndex, changed_fixtures, has_slow_tests  # noqa: E402
from scripts.gate_table import CRITICAL_FILES, GOLDEN_TESTS_OF, GUARD_FILES  # noqa: E402

# --- (a) 対応表: ファイルパスのパターン → テストパスのパターン -------------------------------
_RE_TOP_LEVEL = re.compile(r"^sherpa/([^/]+)\.py$")
_RE_SUBPACKAGE = re.compile(r"^sherpa/([^/]+)/([^/]+)\.py$")
_RE_PROVIDERS_CODEX = re.compile(r"^sherpa/providers/codex/")
_RE_ROUTERS = re.compile(r"^sherpa/(?:routers/|(ext)/)([^/]+)\.py$")
_RE_WEB_CHAT = re.compile(r"^web/chat/")
_RE_WEB_PAGE = re.compile(r"^web/([^/]+)\.[^/.]+$")
_RE_TESTS = re.compile(r"^tests/")
# 大きさ・依存の向きの検査（scripts/check_sizes.py）とその規則・基準は、自分の単体テストを選ぶ。
_SIZE_CHECK_FILES = {
    "scripts/check_sizes.py",
    "scripts/arch_rules.toml",
    "scripts/size_baseline.txt",
}
# 人が読む文書。ほかの場所の .md（同梱のスキル・架空の資料）は、動きや試験の入力になるものとして扱う。
_RE_DOCS = re.compile(r"^(docs/|\.claude/|[^/]+$)|(^|/)README\.md$", re.IGNORECASE)
_RE_ANY_MD = re.compile(r"\.md$", re.IGNORECASE)
# tests/<dir>/conftest.py はそのスイート全件、tests/conftest.py（とそれが使うヘルパ）は全件昇格。ほかの共通ヘルパと
# 期待値（goldens）は、使っている試験を逆引きで選び、見つからないときだけスイート全件へ広げる。
_RE_SUBDIR_CONFTEST = re.compile(r"^tests/([^/]+)/conftest\.py$")
_RE_SUBDIR_HELPER = re.compile(r"^tests/([^/]+)/_[^/]+\.py$")
_RE_ROOT_CONFTEST = re.compile(r"^tests/conftest\.py$")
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
# 試験の動かし方・依存の版・試験の選び方そのもの。どの試験にも効きうる（Makefile と .env.example は、読んでいる試験を逆引きで選ぶ）。
_INFRA_FILES = {"pyproject.toml", "scripts/gate_slice.py", "scripts/gate_refs.py", "scripts/gate_run.py",
                "scripts/gate_table.py", "scripts/gate_merge.py"}
_INFRA_GLOB_RE = re.compile(r"^(requirements|constraints)[^/]*\.txt$")

# world 系（取り込み・スコープ・グラフ投入）の変更は integration 領域必須スイートの対象。
_WORLD_AREA_FILES = {
    "sherpa/world_admin_service.py",
    "sherpa/worlds.py",
    "sherpa/scope.py",
}
_RE_INGEST = re.compile(r"^sherpa/ingest/")

# DB の保存形式。どの画面・取り込みの読み書きにも効くので、API と結合の試験の全件を足す。
_RE_STORAGE = re.compile(r"^sherpa/store/(db|schema_\w+)\.py$")

# 実物のサービスやブラウザを使う重いスイート。製品のファイルの変更では、そのファイルとの関係が直接のもの（その名前を使う・
# その URL を呼ぶ）だけを選ぶ。共通の部品や試験の準備を通るだけの試験は、合流のゲートの領域のスイートで流す。
_HEAVY_SUITES = ("tests/api/", "tests/integration/", "tests/e2e/")
# これより多くの router が使う部品は「共通の部品」とみなし、router の URL の試験へは広げない。
_FEW_ROUTERS = 2


def _is_router(file: str) -> bool:
    """URL を受けるモジュール（画面の API と外部連携 API）の置き場か。"""
    return file.startswith(("sherpa/routers/", "sherpa/ext/"))


_RETIREMENT_WORDS_RE = re.compile(r"退役|撤去")

@dataclass
class SelectionResult:
    selected: list[str]
    escalated: bool
    escalation_reasons: list[str]
    areas: set[str]
    retirement_violation: bool = False
    retirement_reason: str | None = None
    # 変更ファイルごとの選択理由タグ（診断出力用。a=対応表・b=参照の逆引き・c=未知の場所・d=共通フィクスチャ・e=部品の逆引き・
    # f=利用側の逆引き・g=残る参照の無い削除・h=同じ置き場の試験・i=まだ使われていない新しい資料・
    # j=変えた fixture を使う試験）。
    file_reasons: dict[str, list[str]] = field(default_factory=dict)
    # 参照の逆引きの対象から外れたファイル（構文エラー・repo_root 相対）。
    import_scan_syntax_errors: list[str] = field(default_factory=list)
    # `selected` のうち、念のため広げただけのディレクトリ。印 slow は、ほかの規則で選んだファイルの分だけ流す。
    not_slow_dirs: list[str] = field(default_factory=list)
    # 念のため広げた分を除いた、変更に関係する試験。
    related: list[str] = field(default_factory=list)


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
    数えない・例: router 変更に無条件で足す contract）／"extra"（"glob" と同じだが当たり判定に数えない）／"self"（repo_root 相対のパス・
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
        candidates.append(("glob", "api/test_" + "_".join(p for p in m.groups() if p) + "*.py"))

    if _is_router(file):
        matched = True
        # ルートの表・並び・認証の除外は、どの router の変更でも確かめる。
        candidates += [("area_dir", "contract"), ("extra", "unit/test_api_surface.py"), ("extra", "unit/test_app_route_order.py")]

    if file in GUARD_FILES:
        candidates += [("area_dir", "api"), ("area_dir", "contract")]

    if _RE_STORAGE.match(file):
        candidates += [("area_dir", "api"), ("area_dir", "integration")]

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

    if file in _SIZE_CHECK_FILES:
        matched = True
        candidates.append(("glob", "unit/test_check_sizes.py"))

    if file == "scripts/graph_golden.py":
        matched = True
        candidates.append(("glob", "unit/test_world_graph_golden.py"))

    if file == "scripts/derived_golden.py":
        matched = True
        candidates.append(("glob", "unit/test_derived_golden.py"))

    for place, tests in GOLDEN_TESTS_OF.items():
        if file == place or (place.endswith("/") and file.startswith(place)):
            matched = True
            candidates.extend(("glob", test) for test in tests)

    if _RE_TESTS.match(file):
        matched = True
        # 自身だけを選ぶ「self」規則は test_*.py に限る（conftest.py・goldens・共通ヘルパは
        # 上の dir 候補か、select_tests 側の共通フィクスチャ全件昇格で扱う）。
        if Path(file).name.startswith("test_"):
            candidates.append(("self", file))

    if file.startswith("docs/") or _RE_ANY_MD.search(file):
        matched = True
        candidates.append(("glob" if _RE_DOCS.search(file) else "extra", "unit/test_docs_gates.py"))

    return matched, candidates


def _expand_candidates(candidates: list[tuple[str, str]], repo_root: Path) -> list[str]:
    tests_root = repo_root / "tests"
    out: list[str] = []
    for kind, value in candidates:
        if kind in ("glob", "extra"):
            out += [_relpath(p, repo_root) for p in sorted(tests_root.glob(value)) if p.is_file()] if tests_root.exists() else []
        elif kind in ("dir", "area_dir"):
            out += [f"tests/{value}"] if (tests_root / value).is_dir() else []
        elif kind == "self" and (repo_root / value).is_file():
            out.append(value)
    return out


# 部品へ分けたモジュール → 入口（`module_entrance` で名前を置き場所へ回す）。テストが入口の名前で import していれば、
# 部品の中の変更でもそのテストを選ぶ。
_ENTRANCE_OF_PARTS = {"sherpa/startup/": "sherpa/api.py", "sherpa/ingest/graph/": "sherpa/ingest/world_graph.py"}

# ファイル名を「例」や一覧として書いているだけで、そのファイルを使ってはいないもの。
_NOT_USERS = {
    "tests/unit/test_gate_slice.py", "tests/unit/test_gate_refs.py", "tests/unit/_function_golden_cases_select_tests.py",
    "scripts/gate_slice.py", "scripts/gate_refs.py", "scripts/gate_table.py", "scripts/gate_merge.py",
    "scripts/export_public.sh", "scripts/arch_rules.toml",
    "Makefile", ".gitignore", ".dockerignore", ".gitattributes",
}
# 開発者だけが使う測定の道具と評価データ。製品・運用スクリプトから使われない限り、同じ置き場の試験で足りる。
_DEV_ONLY_DIRS = ("scripts/bench/", "eval/")
# フォルダごと読まれる資料（架空の資料・評価データ・期待値・製品に同梱する Python 以外のファイル）。
_RE_DATA = re.compile(r"^(fixtures/|eval/|tests/fixtures/|tests/[^/]+/goldens/|sherpa/.*\.(?!py$)\w+$)")
_MAX_HOPS = 4


def _is_test_file(path: str) -> bool:
    return path.startswith("tests/") and Path(path).name.startswith("test_") and path.endswith(".py")


@dataclass
class _TestUsers:
    """参照元を試験まで広げた結果。`conftests` は共通の準備（conftest.py）を経由して当たったもの。"""
    tests: set[str] = field(default_factory=set)
    conftests: set[str] = field(default_factory=set)
    others: set[str] = field(default_factory=set)    # 試験でない参照元


def _expand_users(users: set[str], refs: RefIndex) -> _TestUsers:
    """参照元の集まりを試験・conftest・そのほかに分ける。試験の共通ヘルパと、補助関数を貸している試験ファイルは、
    それを使う試験へ広げる（`test_x_slow.py` が `test_x.py` の補助を通して製品を使う形）。"""
    out, seen, todo = _TestUsers(), set(), sorted(users)
    while todo:
        path = todo.pop()
        if path in seen or path in _NOT_USERS:
            continue
        seen.add(path)
        if _is_test_file(path):
            out.tests.add(path)
            todo.extend(u for u in refs.users_of(path) if _is_test_file(u))
        elif path.endswith("/conftest.py") and path.startswith("tests/"):
            out.conftests.add(path)
        elif path.startswith("tests/"):
            todo.extend(refs.users_of(path))
        else:
            out.others.add(path)
    return out


def _nearest_tests(others: set[str], refs: RefIndex, wanted: str = "tests/", hops: int = _MAX_HOPS) -> set[str]:
    """試験でない利用側を 1 段ずつ（`hops` 段まで）たどり、`wanted` の試験に最初に当たった段の試験を全部返す。"""
    seen: set[str] = set()
    for _ in range(hops):
        level = {u for f in others - seen for u in refs.users_of(f)}
        seen |= others
        hit = _expand_users(level, refs)
        found = {t for t in hit.tests if t.startswith(wanted)}
        if found:
            return found
        others = hit.others - seen
        if not others:
            break
    return set()


def _components(repo_root: Path) -> list[str]:
    """依存の検査の規則（`scripts/arch_rules.toml`）に書いた部品（パッケージ名）。"""
    try:
        rules = tomllib.loads((repo_root / "scripts" / "arch_rules.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    return sorted(rules.get("components", {}))


def _component_users(file: str, refs: RefIndex, components: list[str]) -> set[str]:
    """部品の中のファイルなら、その部品のどれかのモジュールを使っているファイル（部品でなければ空）。"""
    if not file.endswith(".py"):
        return set()
    dotted = file[: -len(".py")].replace("/", ".").removesuffix(".__init__")
    hits = [c for c in components if dotted == c or dotted.startswith(c + ".")]
    return refs.users_of(max(hits, key=len).replace(".", "/") + "/__init__.py") if hits else set()


_SUITE_AREAS = {"e2e": "e2e", "integration": "integration", "api": "api"}


def _compute_areas(changed_files: list[str], selected: list[str] | tuple[str, ...] = ()) -> set[str]:
    """変更ファイルの置き場所からの領域に、選んだ試験（と、関係が間接なので外した試験）の所属スイート（api/integration/e2e）を足す。
    後者が無いと、`store/` などの変更で選んだ結合・API の試験をマージのゲートが流さない。"""
    areas: set[str] = {_SUITE_AREAS[s] for s in map(_suite_of, selected) if s in _SUITE_AREAS}
    for f in changed_files:
        if f.startswith("web/"):
            areas.add("e2e")
        if f in _WORLD_AREA_FILES or _RE_INGEST.match(f) or f.startswith("sherpa/es/"):
            areas.add("integration")
        if _is_router(f):
            areas.add("api")
    return areas


def slow_files(repo_root: Path, selected: list[str]) -> list[str]:
    """選んだ単体・契約のテスト（ファイル・ディレクトリ）のうち、印 slow の付いたテストを持つファイル。"""
    out: list[str] = []
    for sel in selected:
        if _suite_of(sel) not in ("unit", "contract"):
            continue
        path = repo_root / sel
        files = sorted(path.rglob("test_*.py")) if path.is_dir() else [path]
        out += [_relpath(f, repo_root) for f in files if has_slow_tests(f)]
    return out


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
    broad: set[str] = field(default_factory=set)        # 念のため広げたディレクトリ（印 slow は関係する分だけ）
    fixture_suites: set[str] = field(default_factory=set)   # 共通の準備（conftest.py）が変更ファイルを使っているスイート
    prepared: set[str] = field(default_factory=set)     # 準備用のヘルパが変更ファイルを使っているだけの、重いスイートの試験
    left_to_merge: set[str] = field(default_factory=set)    # 関係が間接なので外した、重いスイートの試験（合流のゲートの領域になる）
    set_aside: set[str] = field(default_factory=set)    # 今見ている変更ファイルについて外した分
    near: set[str] = field(default_factory=set)         # 今見ている変更ファイルの、利用側から選んだ試験
    critical: bool = False                              # 今見ている変更ファイルが、重い試験を後回しにしないものか
    file_reasons: dict[str, list[str]] = field(default_factory=dict)
    unknown_files: list[str] = field(default_factory=list)
    shared_fixture_files: list[str] = field(default_factory=list)
    registry_init_files: list[str] = field(default_factory=list)
    config_key_files: list[str] = field(default_factory=list)
    infra_files: list[str] = field(default_factory=list)

    def add(self, found: _TestUsers) -> None:
        """製品側のファイルの参照元を足す。conftest.py に当たっても、そのスイート全件へは広げない
        （共通の準備が壊れればどの試験でも落ちるので、スイートごとに 1 本流れれば分かる）。"""
        self.selected |= found.tests
        self.fixture_suites |= {_suite_of(c) if c.count("/") > 1 else "unit" for c in found.conftests}

    def without_indirect(self, tests: set[str], direct: set[str] = frozenset()) -> set[str]:
        """`tests` から、重いスイートの試験のうち変更ファイルを直接は使っていないもの（`direct` に無いもの）を除き、
        除いた分を合流のゲートの領域として覚える。重要なファイルの変更では除かない。"""
        away = set() if self.critical else {t for t in tests - direct if t.startswith(_HEAVY_SUITES)}
        self.left_to_merge |= away
        self.set_aside |= away
        return tests - away


def _named_fixture_tests(f: str, names: set[str], picked: _Picked, refs: RefIndex) -> str:
    """conftest.py の変更が、名前で呼ばれる fixture `names` だけのとき、それを使う試験を選ぶ。"""
    place = f.rpartition("/")[0] + "/"
    found = _expand_users({u for u in refs.files_naming(names) if u.startswith(place) and u != f}, refs)
    picked.selected |= found.tests | {c.rpartition("/")[0] for c in found.conftests}
    picked.fixture_suites.add(_suite_of(f) if f.count("/") > 1 else "unit")
    return "j:変えた fixture を使う試験"


def _test_support_users(f: str, picked: _Picked, found: _TestUsers) -> str | None:
    """試験の共通ヘルパ・conftest.py の変更。全体に効くものは全件昇格、スイートの conftest.py が使うものはそのスイート全件を選ぶ。
    ここで決まれば理由のタグ、ほかの規則に任せるなら None。"""
    if _RE_ROOT_CONFTEST.match(f) or "tests/conftest.py" in found.conftests:
        picked.shared_fixture_files.append(f)
        return "d:共通フィクスチャ"
    picked.selected |= found.tests | {c.rpartition("/")[0] for c in found.conftests}
    return "b:参照の逆引き" if found.conftests else None


def _classify_changed_file(
    f: str, picked: _Picked, refs: RefIndex, repo_root: Path, components: list[str], gone: bool, new: bool,
    fixtures: set[str] | None = None,
) -> None:
    """変更ファイル 1 件の試験を選び、影響範囲が分からなければ昇格の種類を `picked` に足す。
    `fixtures` は、conftest.py の変更が名前で呼ばれる fixture だけのときの、その名前（ほかも変わっていれば None）。"""
    reasons: list[str] = []
    picked.file_reasons[f] = reasons
    picked.set_aside, picked.near, picked.critical = set(), set(), f in CRITICAL_FILES
    if fixtures is not None:
        reasons.append(_named_fixture_tests(f, fixtures, picked, refs))
        return

    # ① 対応表。無条件で足す候補（router → contract・文書でない .md → 文書の検査）は、ファイル固有の試験がある証拠には数えない。
    candidates = _structural_candidates(f)[1]
    own = set(_expand_candidates([c for c in candidates if c[0] not in ("area_dir", "extra")], repo_root))
    picked.selected |= own | set(_expand_candidates([c for c in candidates if c[0] == "extra"], repo_root))
    picked.broad |= set(_expand_candidates([c for c in candidates if c[0] == "area_dir"], repo_root))
    if own:
        reasons.append("a:対応表")

    # ② 参照の逆引き。資料・期待値は、入っているフォルダを名指ししている側も見る。
    users = refs.users_of(f)
    for parts, entrance in _ENTRANCE_OF_PARTS.items():
        if f.startswith(parts):
            users |= refs.users_of(entrance)
    if _is_router(f):
        users |= _url_tests({f}, refs)
    if _RE_DATA.match(f):
        users |= refs.folder_users_of(f) | refs.scanners_of(f, whole_tree=False)
    found = _expand_users(users, refs)
    if _RE_DATA.match(f):
        found.tests |= _nearest_tests(found.others, refs)
    product = f.startswith("sherpa/")
    if product:
        picked.prepared |= {t for t in found.tests - users if t.startswith(_HEAVY_SUITES)}
        found.tests = picked.without_indirect(found.tests, users)
    if f.startswith("tests/") and f.endswith(".py") and not _is_test_file(f):
        tag = _test_support_users(f, picked, found)
        if tag:
            reasons.append(tag)
            return
    else:
        picked.add(found)
    if found.tests or found.conftests:
        reasons.append("b:参照の逆引き")

    # ③ 選ぶ試験を足すだけのもの（当たっても、ファイル固有の試験がある証拠には数えない）。
    inside = _expand_users(_component_users(f, refs, components), refs).tests
    if inside:
        reasons.append("e:部品の逆引き")
    routers = {u for u in users if _is_router(u)} if product else set()
    through = _expand_users(_url_tests(routers, refs), refs).tests
    picked.selected |= picked.without_indirect(inside, users) if product else inside
    picked.selected |= through if len(routers) <= _FEW_ROUTERS else picked.without_indirect(through, users)
    picked.selected |= _expand_users(refs.scanners_of(f), refs).tests

    # ④ 固有の試験が無いときは、利用側の試験 → 置き場の試験 → 全件へ昇格、の順に広げる。
    near = _tests_when_no_own(f, own | found.tests, found.others, refs, picked)
    if near:
        reasons.append(near)
    elif not own and not found.tests:   # conftest.py からの参照だけでは、固有の試験がある証拠に数えない
        if gone and not found.others:
            reasons.append("g:残る参照の無い削除")
        elif new and _RE_DATA.match(f) and not found.others:
            reasons.append("i:まだ使われていない新しい資料")     # 使い始める試験があれば、その試験も同じ差分に入っている
        else:
            picked.unknown_files.append(f)
            reasons.append("c:未知の場所")

    if product and not any(t.startswith(("tests/unit/", "tests/contract/")) for t in own | found.tests | picked.near):
        picked.selected |= picked.set_aside     # 単体・契約で確かめられないファイルは、重いスイートの間接の試験も流す

    name = Path(f).name
    if (name == "__init__.py" and not gone and not refs.is_door(f)) or "registry" in name.lower().removesuffix(".py").split("_"):
        picked.registry_init_files.append(f)
    if f in _CONFIG_KEY_FILES:
        picked.config_key_files.append(f)
    if f in _INFRA_FILES or _INFRA_GLOB_RE.match(name):
        picked.infra_files.append(f)


def _whole_suite(suite: str, refs: RefIndex, picked: _Picked) -> str | None:
    """スイート全件を選ぶ。無いスイートなら None（呼び出し側が全件へ昇格させる）。"""
    if not (refs.root / "tests" / suite).is_dir():
        return None
    picked.selected.add(f"tests/{suite}")
    return "h:同じ置き場の試験"


def _url_tests(routers: set[str], refs: RefIndex) -> set[str]:
    """`routers` の URL を呼んでいる試験。画面の試験は API を偽物にするので、URL が出てきても数えない。"""
    return {u for r in routers for u in refs.callers_of_routes(r) if u.startswith("tests/") and not u.startswith("tests/e2e/")}


def _tests_when_no_own(f: str, own: set[str], others: set[str], refs: RefIndex, picked: _Picked) -> str | None:
    """ファイル固有の試験だけでは足りない変更に、利用側か置き場の試験を足す。足したら理由のタグ、足せなければ None。"""
    if f.startswith("web/"):
        if any(t.startswith("tests/e2e") for t in own):
            return None
        near = _nearest_tests(others, refs, "tests/e2e/")
        picked.selected |= near
        return "f:利用側の逆引き" if near else _whole_suite("e2e", refs, picked)
    if f.startswith("scripts/") and own:
        # 読み込んで使うスクリプトの部品は、固有の試験があっても、使っている側のスクリプトの試験まで流す。
        down = _expand_users({u for s in others for u in refs.users_of(s)}, refs).tests - own
        picked.selected |= down
        return "f:利用側の逆引き" if down else None
    if _is_router(f) and not any(t.startswith("tests/api") for t in own):
        return _whole_suite("api", refs, picked)
    if own and f.startswith("sherpa/"):
        # 固有の試験があっても、直接の利用側の試験まで流す。名前を出し直すだけの入口は、名前ごとの逆引きで見ているので除く。
        doors = {u for u in others if u.endswith("/__init__.py") and refs.is_door(u)}
        near = picked.near = picked.without_indirect(_nearest_tests(others - doors, refs, hops=1) - own)
        picked.selected |= near
        return "f:利用側の逆引き" if near else None
    if own:
        return None
    near = _nearest_tests(others, refs)
    if near:
        # 単体・契約で確かめられるなら、重いスイートへは広げない。重いスイートにしか無ければ、それを流す。
        picked.near = picked.without_indirect(near) if f.startswith("sherpa/") else near
        picked.selected |= picked.near
        return "f:利用側の逆引き"
    suite = _RE_SUBDIR_HELPER.match(f) or _RE_GOLDENS.match(f)
    if suite:
        return _whole_suite(suite.group(1), refs, picked)
    if f.startswith(_DEV_ONLY_DIRS) and all(u.startswith(_DEV_ONLY_DIRS) for u in others):
        near = _expand_users(refs.folder_users_of(f), refs).tests
        picked.selected |= near
        return "h:同じ置き場の試験" if near else None
    return None


def _escalation_reasons(picked: _Picked) -> tuple[list[str], list[str]]:
    """全件へ昇格する理由の文。1 つ目は影響範囲が分からないもの（印 slow も全部流す）、
    2 つ目は使っている側は分かるが、登録や設定を通じて広く効くもの（印 slow は関係する分だけ）。"""
    def line(title: str, files: list[str]) -> list[str]:
        return [f"{title}: " + ", ".join(sorted(set(files)))] if files else []

    unknown = (
        line("対応表にも参照の逆引きにも実在するテストが無い変更ファイル", picked.unknown_files)
        + line("共通フィクスチャ（tests/conftest.py と、それが使うヘルパ）の変更", picked.shared_fixture_files)
        + line("試験の動かし方・依存の版・試験の選び方の変更", picked.infra_files)
    )
    wide = (
        line("登録の処理を持つファイル（registry・__init__.py）の変更", picked.registry_init_files)
        + line("動的登録・設定キー定義ファイルの変更", picked.config_key_files)
    )
    if picked.file_reasons and not picked.selected and not unknown and not wide:
        unknown.append("選択された pytest 対象が0件（変更ファイルは1件以上あります）")
    return unknown, wide


def _add_fixture_smoke(picked: _Picked, repo_root: Path) -> None:
    """共通の準備やヘルパが変更ファイルを使っているスイートから 1 本も選ばれていなければ、1 本を足す（準備が動くことの確かめ）。"""
    have = {_suite_of(s) for s in picked.selected | picked.broad}
    for suite in {_suite_of(t) for t in picked.prepared} - have:
        picked.selected.add(min(t for t in picked.prepared if _suite_of(t) == suite))
        have.add(suite)
    for suite in picked.fixture_suites - have:
        files = sorted((repo_root / "tests" / suite).glob("test_*.py"))
        picked.selected |= {_relpath(p, repo_root) for p in files[:1]}


def _drop_covered(selected: set[str], whole: set[str]) -> set[str]:
    """`whole` のディレクトリに含まれるファイルを除く。"""
    return {s for s in selected if not any(s != d and s.startswith(d + "/") for d in whole)}


def select_tests(
    changed_files: list[str],
    *,
    deleted_test_files: list[str],
    head_commit_message: str,
    repo_root: Path,
    deleted_test_commit_bodies: dict[str, str] | None = None,
    uncommitted_deleted_test_files: list[str] | None = None,
    removed_files: list[str] | None = None,
    added_files: list[str] | None = None,
    base_conftests: dict[str, str] | None = None,
    refs: RefIndex | None = None,
) -> SelectionResult:
    """変更ファイルから流す試験を選ぶ（git は叩かない）。`removed_files` は変更ファイルのうち、今の木に無いもの、
    `added_files` は基点に無かったもの、`base_conftests` は変えた conftest.py の基点での中身。`refs` は同じ木を読んだ索引（続けて何度も選ぶときに渡す）。"""
    repo_root = Path(repo_root)
    changed_files = sorted(set(changed_files))

    # ① テスト削除の退役判定
    deleted = sorted({f for f in deleted_test_files if f.startswith("tests/")})
    uncommitted_deleted = sorted(
        {f for f in (uncommitted_deleted_test_files or []) if f.startswith("tests/")}
    )
    retirement_violation, retirement_reason = _retirement_verdict(
        deleted, uncommitted_deleted, deleted_test_commit_bodies or {}, head_commit_message)

    # ② 変更ファイルごとの分類
    refs = refs or RefIndex(repo_root)
    picked = _Picked()
    components = _components(repo_root)
    gone = {*(removed_files or []), *deleted, *uncommitted_deleted}
    for f in sorted({*changed_files, *deleted, *uncommitted_deleted}):
        before = (base_conftests or {}).get(f)
        fixtures = changed_fixtures(before, repo_root / f) if before is not None and f not in gone else None
        _classify_changed_file(f, picked, refs, repo_root, components, f in gone, f in (added_files or []), fixtures)
    _add_fixture_smoke(picked, repo_root)

    # ③ 昇格の理由 ④ 昇格なら単体＋契約の全件を足す（ほかの規則で選んだスイートは消さない）
    unknown, wide = _escalation_reasons(picked)
    base = {"tests/unit", "tests/contract"}
    whole = base if unknown else set()
    picked.selected |= picked.broad - base      # 印 slow を分けて流すのは単体と契約だけ
    picked.broad &= base
    broad = (picked.broad | (base if wide else set())) - whole - picked.selected
    related = _drop_covered(picked.selected, {s for s in picked.selected if not s.endswith(".py")})
    selected = sorted(_drop_covered(related | whole, whole) | broad)

    escalated = bool(unknown or wide)
    areas = {"e2e", "integration", "api"} if escalated else _compute_areas(changed_files, [*selected, *picked.left_to_merge])
    if slow_files(repo_root, sorted(whole | related)):
        areas = areas | {"slow"}
    return SelectionResult(
        selected=selected,
        escalated=escalated,
        escalation_reasons=unknown + wide,
        areas=areas,
        retirement_violation=retirement_violation,
        retirement_reason=retirement_reason,
        file_reasons=picked.file_reasons,
        import_scan_syntax_errors=refs.syntax_errors,
        not_slow_dirs=sorted(broad),
        related=sorted(related),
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


def plan_pytest_commands(
    selected: list[str], not_slow_dirs: list[str] | tuple[str, ...] = (), slow_files: list[str] | tuple[str, ...] = ()
) -> list[list[str]]:
    """選択結果（`tests/<suite>/...` のファイル/ディレクトリが混在した一覧）を、スイートごとに
    分けた pytest コマンド列へ変換する純関数（git を叩かない・順序は固定＝`_SUITE_ORDER`）。
    空スイートはコマンドを出さない。`_SUITE_ORDER` に無い未知のスイート名は末尾へ1本にまとめる
    （黙って落とさない）。`not_slow_dirs` のディレクトリは印 slow を除いて流し、その中の `slow_files` の
    印 slow だけを続けて流す。
    """
    by_suite: dict[str, list[str]] = {}
    for path in selected:
        by_suite.setdefault(_suite_of(path), []).append(path)

    pytest = [sys.executable, "-m", "pytest"]
    commands: list[list[str]] = []
    # 既知の順 → それ以外のスイート（e2e_live 等）を名前順 → tests/ 外。どのスイートも落とさない
    # （落とすと「選択されたのに実行されず終了コード 0」＝対象なしで成功、になる）。
    ordered = list(_SUITE_ORDER) + sorted(
        k for k in by_suite if k not in _SUITE_ORDER and k != "(other)") + ["(other)"]
    for suite in ordered:
        paths = by_suite.get(suite, [])
        broad = [p for p in paths if p in not_slow_dirs]
        rest = sorted(_drop_covered(set(paths) - set(broad), set(broad)))
        if broad:
            commands.append([*pytest, *broad, "-m", "not slow", "-q"])
            slow = [f for f in slow_files if any(f.startswith(d + "/") for d in broad)]
            if slow:
                commands.append([*pytest, *slow, "-m", "slow", "-q"])
        if rest:
            commands.append([*pytest, *rest, "-q"])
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
            # 古い名前を指したままの参照を見つけるため、リネームは新旧の両方を数える（コピーは新しい側だけ）。
            committed_changed.extend(parts[1:3] if status.startswith("R") else parts[2:3])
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


def _conftests_at(repo_root: Path, base: str, files: list[str]) -> dict[str, str]:
    """変えた conftest.py の、基点での中身（基点に無かったものは含まない）。"""
    merge_base = _git(repo_root, "merge-base", base, "HEAD").strip()
    changed = [f for f in files if Path(f).name == "conftest.py"]
    new = set(_files_not_in(repo_root, base, changed)) if changed else set()
    return {f: _git(repo_root, "show", f"{merge_base}:{f}") for f in changed if f not in new}


def _files_not_in(repo_root: Path, base: str, files: list[str]) -> list[str]:
    """`files` のうち、基点の木に無かったもの。"""
    merge_base = _git(repo_root, "merge-base", base, "HEAD").strip()
    known = set(_git(repo_root, "ls-tree", "-r", "--name-only", merge_base).splitlines())
    return [f for f in files if f not in known]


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
        print("=== 参照の逆引きの対象外（構文エラー） ===")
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


def select_for(repo_root: Path, base: str, refs: RefIndex) -> tuple[SelectionResult, list[str]]:
    """`base` からの変更（未コミットの分を含む）に当たる試験と、変更ファイルの一覧。"""
    changed_files, deleted, bodies, uncommitted_deleted, message = _gather_git_state(repo_root, base)
    result = select_tests(
        changed_files,
        deleted_test_files=deleted,
        deleted_test_commit_bodies=bodies,
        uncommitted_deleted_test_files=uncommitted_deleted,
        head_commit_message=message,
        repo_root=repo_root,
        removed_files=[f for f in changed_files if not (repo_root / f).exists()],
        added_files=_files_not_in(repo_root, base, changed_files),
        base_conftests=_conftests_at(repo_root, base, changed_files),
        refs=refs,
    )
    return result, changed_files


def _items_of(repo_root: Path, result: SelectionResult) -> set[gate_run.Item]:
    return gate_run.expand_items(repo_root, result.selected, result.not_slow_dirs, slow_files(repo_root, result.related))


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="main", help="比較対象の ref（既定 main）")
    parser.add_argument("--since", default="", help="このコミットで最後まで流した回の結果を引き継ぎ、その後の変更に"
                        "関係する試験と前に落ちた試験だけを流す（是正の途中用）")
    parser.add_argument("--slow-only", action="store_true", help="選んだ試験のうち、単体・契約の印 slow だけを流す")
    parser.add_argument("--dry-run", action="store_true", help="選択結果だけ表示して pytest を実行しない")
    parser.add_argument("--areas-only", action="store_true",
                        help="変更領域ラベル（AREA:xxx 行）だけを出して終了する（pytest は実行しない）")
    args = parser.parse_args(argv)
    if args.since and args.slow_only:
        parser.error("--since と --slow-only は一緒に使えません")
    return args


def _carry_over(
    repo_root: Path, since: str, record: gate_run.RunRecord, items: set[gate_run.Item], commands: list[list[str]], refs: RefIndex
) -> tuple[set[gate_run.Item], list[list[str]], str]:
    """`since` の回の結果を引き継いで、流す単位とコマンドを残りだけにする。引き継げなければ元のまま。3 つ目は表示の文。"""
    later = _items_of(repo_root, select_for(repo_root, since, refs)[0]) if gate_run.is_commit(repo_root, since) else set()
    rest, refused = gate_run.items_after(repo_root, since, record, later)
    if refused:
        return items, commands, f"前の回を引き継げないので全部流します: {refused}"
    record.items = sorted(rest)
    files = len({p for p, _ in items}) - len({p for p, _ in rest})
    return rest, gate_run.commands_for(repo_root, rest, _SUITE_ORDER), f"{since} の回の結果を引き継ぎ、{files} ファイルを省きます"


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    repo_root = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())

    # ① 選ぶ
    refs = RefIndex(repo_root)
    result, changed_files = select_for(repo_root, args.base, refs)
    if args.areas_only:
        _print_report(result, changed_files, [])
        return _retirement_exit(result)
    items = _items_of(repo_root, result)
    commands = plan_pytest_commands(result.selected, result.not_slow_dirs, slow_files(repo_root, result.related))
    if args.slow_only:
        items = {(p, k) for p, k in items if k == "slow" and _suite_of(p) in ("unit", "contract")}
        commands = gate_run.commands_for(repo_root, items, _SUITE_ORDER)
    record = gate_run.new_record(repo_root, args.base, items, args.since)
    carried = ""
    if args.since:
        items, commands, carried = _carry_over(repo_root, args.since, record, items, commands, refs)
    _print_report(result, changed_files, commands)
    if result.retirement_violation:
        return _retirement_exit(result)

    # ② 流す前のまとめと確かめ
    durations = gate_run.load_durations(repo_root)
    stop, notes = gate_run.preflight(repo_root, changed_files, items)
    print("\n=== まとめ ===")
    for line in [*([carried] if carried else []), *gate_run.summary_lines(
            items, durations, result.escalation_reasons), *gate_run.reuse_lines(
            items, gate_run.reusable_run(repo_root, record), args.dry_run), *notes]:
        print(f"  {line}")
    for reason in stop:
        print(f"NG: {reason}")
    if args.dry_run or stop or not commands:
        return 4 if stop else 0

    # ③ 流して記録する
    try:
        held = gate_run.hold_worktree(repo_root)
    except gate_run.AlreadyRunning as e:
        print(f"NG: この作業場所でゲートがもう流れています: {e}")
        return 4
    with held:
        sys.stdout.flush()
        gate_run.run(repo_root, commands, record)
    print(gate_run.result_line(record, gate_run.estimate(items, durations)[0]))
    return record.returncode


def _retirement_exit(result: SelectionResult) -> int:
    if not result.retirement_violation:
        return 0
    print(f"\nNG: {result.retirement_reason}")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
