"""`CodexProvider`（Codex を頭脳にする exec 核）。

Codex CLI サブプロセスの起動・思考イベントへの変換・実行ごとの作業領域管理・headline/progress 判定をまとめる。
同時実行は uid 単位で直列化しない（実行ごとに専用の作業領域 `authoring/run-<乱数>` を割り当てる）。
`_run_authoring` は 1 ターンの段（準備・実行・後始末・登録・組み立て）の呼び出し順と、外側の try/finally（SSE 生成器の唯一のクリーンアップ保証）だけを持つ。段は `turn_prepare.py`・`codex_cli.py`・`codex_attempt.py`・`turn_candidates.py`・`turn_loop.py`・`turn_finish.py` の関数。
`_gather` は `_run_authoring` 内でのみ `from sherpa import agents as _facade` で遅延 import し `_facade._gather(ctx)` と実行時解決する（差し替えを効かせる・循環 import 回避）。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Iterator

from ... import answer_kinds
from ... import depth_profile as depth_profile_mod
from ... import model_catalog, tool_names
from ..base import (CODEX_CLI_MISSING_HOWTO, NO_SCOPE_MESSAGE, PERSONAL_ONLY_REFUSED, Ctx, Provider, _log, _node,
                    _refuse_run)
from ..prompts import _kb_hint_abs
from . import personal_tools
from .sandbox import (
    _codex_sandbox_enabled,
    _release_active_run_dir,
    _remove_dir_best_effort,
    _safe_run_authoring,
    _safe_workspace_authoring,
    codex_mode,
)
from .turn_finish import assemble_result, close_session, register_created_files
from .turn_loop import run_session
from .turn_prepare import enter_conversation, prepare_run
from .turn_state import CodexTurnState

# モデルの文脈窓（`model_context_window`）は Codex CLI に渡さず、CLI 自身の判断に任せる（Slouch 側で窓を判定・登録・上書きしない）。


# 資料を中心に調べる指定（investigate かつ doc_focus）のとき【質問】の前に足す一文。
_DOC_FOCUS_SENTENCE = ("設計書・資料を中心に調べて答えてください。"
                       "ソースは設計書との食い違いの確認のために読んでください（ソースの確認は省かない）。\n\n")


# 原本と変換済みテキストの保護。読み取り専用はサンドボックス（permission profile の read）が強制し、指示は多層防御として全モード・全レンズに常置する。
_READ_ONLY_SENTENCE = (
    "原本と変換済みテキストは読むだけで、書き換え・上書き・移動・削除・名前の変更を絶対にしない。"
    "Word・Excel などの原本を自分で変換しない（変換済みテキストを読む）。"
)
# 設計書と実装の両面で確かめる（全モード共通）。AGENTS.md にも同じ規律があるが、書出し失敗でも消えないようプロンプトにも常置する。
_BOTH_SIDES_SENTENCE = (
    "設計書と実装（ソース）の両方で確かめ、それぞれの根拠（ファイル:行）を示して答える。"
    "食い違えば両方を並べて『食い違い』と書く（実装を正とする）。見たソースが画面・バッチ・SQL の"
    "どれかを明記し、一部のソースだけで全体を判断しない（確かめられなかった点はそう書く）。"
)
# 作成の依頼（lens=author）以外のターンはファイルを作らせない。作っても成果物に登録せず、作業フォルダごと消す（`_run_authoring`）。
# 履歴は参考であり、最終回答はこの形を真似ず、今回の依頼への回答として書く。
_HISTORY_VOICE_NOTE = (
    "（上の会話は参考。最終回答は今回の依頼への回答として最初から書き、"
    "点検・台帳・前回の回答・答え直したことの経緯には触れない。）"
)
_NO_FILES_SENTENCE = answer_kinds.NO_FILES_SENTENCE


def _slot(i: int) -> str:
    return f"\x00{i}\x00"


class CodexProvider(Provider):
    """Codex を頭脳にするエージェント中核。
    取得（Neo4j/grep）は本物のツールで実行しつつ、Codex 自身も原文を grep/参照で裏取りする。Codex の実コマンド実行・推論・回答を `--json` から拾い、1つずつ思考ノードに流す。失敗/未導入は決定的回答にフォールバックする。
    既定 reasoning は `depth_profile.CODEX_REASONING_DEFAULT`。推論レベルは調べる深さでは変えず、管理画面の基準値で固定する（`depth_profile.codex_reasoning_for`）。
    設計: docs/design/codex.md「頭脳の選択」
    """
    label, model = "Codex", "gpt-5.5"
    provider_id = "codex"

    def __init__(self, reasoning: str | None = None, model: str | None = None,
                web_search: bool | None = None, ollama_base_url: str | None = None,
                openai_api_key: str | None = None, system_settings: dict | None = None):
        self._reason = reasoning or depth_profile_mod.CODEX_REASONING_DEFAULT
        # チャットの Codex モデルは選択可。argv `-m` に渡すため、先頭ハイフン/空白/制御文字/過大長は `model_catalog.CODEX_MODEL_NAME_RE` で弾く。
        # 未指定（None/空文字）だけを既定 "gpt-5.5" へ解決する。不正な非空値は黙って別モデルへ置換せず `InvalidModelNameError`（`ValueError` のサブクラス）を送出する（`_select_provider` がこの型だけ捕捉して `_UnwiredProvider` にする）。
        if model and not model_catalog.CODEX_MODEL_NAME_RE.fullmatch(model):
            raise model_catalog.InvalidModelNameError(f"不正な Codex モデル名です: {model!r}")
        self.model = model or "gpt-5.5"
        # ユーザーの希望（設定 codex_web_search）。実際に効くかは管理者フラグ次第（`_web_search_disabled_value` が admin 許可と AND する）。
        self._web_search = bool(web_search)
        # Codex(Ollama) 構成のとき、Codex CLI を向ける Ollama の接続先。None＝Codex(OpenAI)。`_select_provider` が SSRF ガード（`llm.assert_ollama_url_allowed`）を通してから渡す。
        self._ollama_base_url = ollama_base_url or None
        # Codex(OpenAI) 構成で接続先が既定以外（Azure 等）のときだけ `_select_provider` が渡す（それ以外は None）。カスタム model_provider は子プロセスの env からキーを読むため、この構成のときだけ `_codex_clean_env` にこの値を渡す。
        self._openai_api_key = openai_api_key or None
        # `_select_provider` が key/model 解決に使ったのと同じ system_settings スナップショット。config.toml 生成・web_search 注記へも渡す。省略時（`None`）は `llm.py` が都度読み直す。
        self._system_settings = system_settings
        # 既定は空（`run()` を経由せず `_prompt_mcp` を直接呼ぶ場合用）。`run()` 冒頭で `ctx.history` から設定し直される。
        self._history: list = []
        self._history_note = ""  # 履歴を減らした・読めなかったことの一言（`ctx.history.note`）

    def _history_block(self, with_history: bool = True) -> str:
        """直前ターンの履歴を Codex プロンプトへ前置するテキスト（会話継続）。`self._history` が空、または `with_history` が偽（resume 先の Codex セッションが履歴を持つ）なら空文字列。"""
        if not with_history or not (self._history or self._history_note):
            return ""
        lines = [f"{'ユーザー' if h.get('role') == 'user' else 'アシスタント'}: {h.get('content', '')}"
                for h in self._history]
        if self._history_note:
            lines.insert(0, self._history_note)
        return ("【直前の会話（参考・新しいものが下）】\n" + "\n".join(lines) + "\n"
                + _HISTORY_VOICE_NOTE + "\n\n")

    def _tool_names(self, text: str, slots: tuple = ()) -> str:
        """固定の文の道具の名前を、この構成でモデルに見える形で書く（`tool_names.qualify_tool_names`）。実パス（`_slot(i)` の場所へ後から埋める `slots`）・利用者の質問・履歴には使わない。"""
        text = tool_names.qualify_tool_names(text, self._ollama_base_url is not None)
        for i, value in enumerate(slots):
            text = text.replace(_slot(i), str(value))
        return text

    def _prompt_mcp(self, message, lens, world, direct_read: bool = True, layer=None,
                    with_history: bool = True, doc_focus: bool = False):
        """MCP 版プロンプト。事実を前渡しせず、Codex に MCP ツールで自律調査させる。AGENTS.md・道具の説明と重ならない、原本の保護・出典の書式・両面の確認と、影響の質問の手順だけを置く。
        `direct_read`（既定 True）: 原本直読（permission profile で KB／派生ルートを read し、コードインタープリターで直接開く）の可否。`_run_authoring` が秘匿列挙と範囲（`_scope_deny_entries`）の成否から計算して渡し、失敗した（fail-closed）ターンだけ False（MCP のみへ縮退）。
        """
        sysp = (self.system_prompt + "\n\n") if self.system_prompt else ""
        _read_block = (
            "**原本は直接読んでよい（読取専用・指定された資料フォルダと派生フォルダの中だけ・"
            "秘匿名のファイル（.env／鍵／credentials 等）は読まない）。"
            f"{_READ_ONLY_SENTENCE}**"
            # 直読した資料は MCP の結果に載らないため、回答末尾に固定書式の行を書かせ、Slouch（`citations.parse_referenced_doc_lines`）が台帳で実在確認したものだけ出典へ昇格する。
            "回答の最後に『参照した資料:』の行を置き、実際に開いて根拠にした資料を1行1件、資料フォルダからの相対パスで列挙する。"
            if direct_read else
            "**今回は原本の直接読み取りは使えない。資料の本文は MCP のツールで読む（KB 外は読まない）。**"
            f"{_READ_ONLY_SENTENCE}"
        )
        # 層（探す対象）は Codex に強制しない（直読は層に関係なく read）。限定されたターンだけ案内する。
        _layer_block = {"docs": "探す対象として資料を優先して見る。", "code": "探す対象としてソースを優先して見る。"}.get(layer, "")
        # 影響を問う質問の分解の型。症状語で検索を乱発させず、変更対象と影響先の「接続（経路）」の有無を根拠に答えさせる。
        _impact_block = (
            "**影響を問う質問は、変更対象に依存する部品を特定し、影響先を特定し、両者の接続を graph_resolve で起点を選んで"
            "（同名は path で見分ける）canonical_id を graph_impact へ渡して当たる（補助に graph_neighbors）。"
            "COPIES／INVOKES／ACCESSES／CONTAINS／BUILT_FROM だけの経路は根拠にしてよい。影響は矢印をさかのぼる"
            "（A →COPIES→ B は B を変えると A が影響を受ける）。DOCUMENTS・CORRESPONDS_TO・unverified の辺を含む近傍は候補どまり＝原本で確認する。"
            "conditional の接続は条件つきと書く。質問中の症状語をそのまま検索語にしない。**"
            if lens == "impact" else "")
        base = (
            "あなたは社内ナレッジ調査エージェントです。MCP サーバ『sherpa』の道具で、資料"
            f"（{_slot(0)}）と関係グラフを**自分で調べてください**。"
            f"{_read_block}"
            f"{_BOTH_SIDES_SENTENCE}"
            f"{_layer_block}"
            "確定した事実と推定は分けて書く（詳細は AGENTS.md）。"
            f"{_impact_block}"
        )
        _prompt = answer_kinds.kind(lens).prompt
        return (sysp + self._tool_names(base + _prompt.task, (_kb_hint_abs(world),))
                + f"{self._history_block(with_history)}"
                f"{_DOC_FOCUS_SENTENCE if doc_focus and _prompt.doc_focus else ''}{_prompt.heading}{message}")

    def _prompt_plain(self, message, lens, world, with_history: bool = True, doc_focus: bool = False):
        """素の Codex（`plain`）向けプロンプト。Slouch の調べ方の上乗せ（MCP ツール一覧・list_docs 誘導・investigate スキル誘導・台帳・影響調査の手順・原因調査の症状語の指示）は持たず、Codex 本来の調べ方（シェルで直接読む）に任せる。
        containment（範囲・秘匿は読まない）・出典書式・ask_user の使い方は AGENTS.md（`codex_agents_md.AGENTS_MD_PLAIN`）と重複しても多層防御として置く。
        """
        sysp = (self.system_prompt + "\n\n") if self.system_prompt else ""
        from ... import worlds
        base = (
            "あなたは社内ナレッジ調査エージェントです。シェル（rg・sed・cat など）で次の資料"
            "フォルダを直接読んで調べてください。\n"
            f"- 原本: {_slot(0)}\n"
            "- 変換済みテキスト（Word・Excel・PowerPoint・PDF・画像。原本の代わりにこちらを読む。どちらも"
            "原本と同じフォルダ構成・UTF-8）: "
            f"{_slot(1)}（「<元のファイル名>.rag.md」・正本）と "
            f"{_slot(2)}（「<元のファイル名>.md」）\n"
            "- ソース（.c・.bas・COBOL・JCL など）は Shift_JIS（CP932）のことが多い。日本語の語で"
            "探すときは CP932 と確認したソースに `rg -E sjis` を使う（英数字の名前はそのままで当たる）。"
            "rg が無ければ `grep -rn` を使い、探す語を `iconv -t CP932` で変換してから探す。"
            "cat／sed で中身を読むときも CP932 のファイルだけ `iconv -f CP932 -t UTF-8` を通す"
            "（UTF-8 のファイルには使わない）。EUC-JP のソースは `-E euc-jp`・`iconv -f EUC-JP` を使う。\n"
            "**指定された資料フォルダ・変換済みテキスト以外（このディレクトリの外・ユーザー"
            "workspace・秘匿名のファイル（.env／鍵／credentials 等）等）は絶対に読まない。**"
            f"{_BOTH_SIDES_SENTENCE}"
            f"{_READ_ONLY_SENTENCE}"
            "作業用のファイルは"
            "このディレクトリ直下に作らず `.tmp/` の下に作る。"
            "MCP サーバ『sherpa』の graph_neighbors（呼び出し／コピー／参照のつながり）の"
            "ツールも使ってよいが、必須ではない。"
            "利用者向けに整理して日本語で答えてください。確定した事実と推定は分けて書く。"
            # 出典の書き方は AGENTS.md（`codex_agents_md.AGENTS_MD`）と同じ文言。
            "回答の最後に『参照した資料:』の行を置き、実際に開いて根拠にした資料を1行1件、"
            "資料フォルダからの相対パス（例 `第2期改修/02_設計/xxx.xlsx`）で列挙する。"
            "Slouchがこれを出典（原本ダウンロード）に変換する。派生MD／rag.mdを見た場合も原本のパスで書く。"
            # ask_user の使い方・確認ID の再質問禁止は AGENTS.md（`codex_agents_md.AGENTS_MD`）と同じ文言。
            "調査範囲・目的・選択肢が曖昧で、確認しないと結果が大きく変わる場合だけ ask_user でユーザに確認する"
            "（例: 影響分析で起点や影響先が複数候補に割れるとき、確実な波及が0件で要確認だけになったときは、"
            "対象の絞り込みを ask_user で確認してよい）。"
            "**依頼文に「確認してから進めて」（同義: 確認してから／聞いてから進めて）が含まれる場合は、"
            "調査より先に必ず ask_user で要件を確認してから進める**"
            "（通常はシステムが先に確認カードを出すので、届いた依頼にこの句が残っていて「確認ID:」が"
            "無いときだけ自分で ask_user する）。"
            "（質問は1実行につき1回まで・質問後は追加調査をせず、ここまでに確認できたことをまとめて終了する）。"
            "**ただし依頼に「確認ID:」が含まれる場合は前の質問への回答なので、上の指示より再質問禁止を優先し、"
            "ask_user は使わずその回答に従って進める**（同じことを再度聞かない＝再質問ループ防止）。"
            "**途中経過だけの応答（「次に〜を調べます」など）で終えない。調査を最後まで進めてから、"
            "結論と根拠を最終回答として書く。**"
        )
        _prompt = answer_kinds.kind(lens).prompt
        return (sysp + self._tool_names(base + _prompt.task, (_kb_hint_abs(world, layout_hint=False),
                                                              worlds.derived_rag_dir(world), worlds.derived_md_dir(world)))
                + f"{self._history_block(with_history)}"
                f"{_DOC_FOCUS_SENTENCE if doc_focus and _prompt.doc_focus else ''}{_prompt.heading}{message}")

    def _prompt_personal(self, message, with_history: bool = True, lens="qa"):
        """社内資料オフで個人ファイルの道具だけを持つターンのプロンプト。資料フォルダの場所・調べ方は渡さない（`message` に個人ファイルの名前の一覧が付く）。"""
        sysp = (self.system_prompt + "\n\n") if self.system_prompt else ""
        base = (
            "あなたは利用者本人の個人ファイル（アップロードしたファイル）を調べて答えるアシスタントです。"
            "このターンは社内資料を参照しません。資料フォルダ・このディレクトリの外・秘匿名のファイルは読まない。"
            "個人ファイルは personal_search（語で探す）・personal_read（読む）の道具だけで読む（シェルでは開かない）。"
            "個人ファイルで確かめたことと一般的な知識で答えたことは分けて書き、確かめられなかったことはそう書く。"
            "回答に『参照した資料:』の行は書かない（読んだ個人ファイルは Slouch が個人ファイルの欄に出す）。"
            "確認しないと結果が大きく変わる場合だけ ask_user でユーザに確認する（1実行につき1回まで・"
            "依頼に「確認ID:」が含まれる場合は前の質問への回答なので ask_user は使わない）。"
            "利用者向けに整理して日本語で答えてください。"
        )
        _prompt = answer_kinds.kind(lens).prompt
        return (sysp + self._tool_names(base + _prompt.task)
                + f"{self._history_block(with_history)}{_prompt.heading}{message}")

    def uses_personal_tools(self) -> bool:
        """素の Codex 以外は個人ファイルを道具で探して読ませる（素の Codex は道具を持たないため回答前のヒットを渡す）。"""
        return codex_mode(self._system_settings) != "plain"

    def run(self, ctx: Ctx) -> Iterator[dict]:
        # 分岐前に確定させる（`_prompt_mcp` が `_run_authoring` から参照する）。
        self._history = list(ctx.history or [])
        self._history_note = str(getattr(ctx.history, "note", "") or "")
        if ctx.personal_only:  # 個人ワークスペースだけ＝個人ファイルだけの形（サンドボックス有効のときだけ。無効なら Codex を起動せず拒否する）
            if ctx.personal and _codex_sandbox_enabled():
                yield from self._run_authoring(ctx, personal_only=True); return
            yield from _refuse_run(self, ctx, PERSONAL_ONLY_REFUSED if ctx.personal else NO_SCOPE_MESSAGE); return
        yield from self._run_authoring(ctx)

    def _run_authoring(self, ctx: Ctx, personal_only: bool = False) -> Iterator[dict]:
        decision = env = None
        _turn_t0 = time.monotonic()  # `sherpa.usage` ログ 1 行の elapsed（このターン全体）
        # 素の Codex モード（`codex_mode`）はターンの最初に1回だけ決め、プロンプト・AGENTS.md・スキル配備・出力スキーマ・台帳・MCP env・codex.log 開始行・activity.settings で同じ値を使う。`standard`（既定）はこのフラグが常に偽。
        # 個人ファイルだけのターン（`personal_only`）も素の形（台帳・出力スキーマ・調べ方のスキルなし）で動かす。
        _plain = personal_only or codex_mode(self._system_settings) == "plain"
        # 選択後〜実行開始の間に CLI が消えたときは、別の検索へ切り替えず、選択時と同じ「未接続」の案内で終える。
        # `_gather`・`_UnwiredProvider` は facade 属性経由で実行時解決する（差し替えを効かせる・循環 import 回避）。
        from sherpa import agents as _facade
        if not shutil.which("codex"):
            yield from _facade._UnwiredProvider("Codex", CODEX_CLI_MISSING_HOWTO).run(ctx)
            return
        for ev in (personal_tools.gather_only(ctx) if personal_only else _facade._gather(ctx)):
            if isinstance(ev, dict) and ev.get("type") == "_env":
                decision, env = ev["decision"], ev["env"]
            else:
                yield ev
        if env is None:  # _gather が clarify question を出して停止＝確認待ち
            return

        yield _node("codex", "think", "Codex が調べる", "資料を調べています", "active")
        st = CodexTurnState(ctx, turn_t0=_turn_t0, plain=_plain)
        st._personal.only = personal_only
        codex_created_files = st.codex_created_files
        # 専用 authoring ディレクトリを cwd にする（個人アップロード files/ から分離・KB は絶対パスでプロンプトに渡す）。symlink が混入していると封じ込めが崩れるため `_safe_workspace_authoring` で symlink 拒否＋fail-closed。
        users_dir = Path(os.environ.get("SHERPA_USERS_DIR", "data/users")).resolve()
        uid = ctx.uid or "admin"
        ws_authoring = _safe_workspace_authoring(users_dir, uid)  # None＝fail-closed（Codex 起動しない）
        # 実行ごとの専用作業領域（cwd/書込 root）。None＝run dir が作れない＝fail-closed（Codex を起動しない）。
        run_dir = _safe_run_authoring(users_dir, uid)
        # 以降の段が読む作業領域のパス（`_run_authoring` の局所名と同じ値）。
        st.users_dir, st.uid, st.run_dir = users_dir, uid, run_dir
        # 台帳登録（files/ move）まで完了した後で必ず削除する（正常終了・停止・例外のいずれでも。クライアント切断の GeneratorExit でも finally は実行される）。会話ロックの解放もこの finally で行い、成果物の move／台帳登録・最終回答（`_result`）の送出までロックを保持する。
        try:
            stop = yield from enter_conversation(self, ctx, st, decision)
            if stop:
                return
            if ws_authoring is not None and run_dir is not None and st._codex_home_ok:
                stop = yield from prepare_run(self, ctx, st, decision)
                if stop:
                    return
                yield from run_session(self, ctx, st, decision, env)
                stop = yield from close_session(self, ctx, st, decision, env)
                if stop:
                    return
            # 台帳登録（authoring/ の成果物を files/ に移動して台帳登録）。files/ に移すことで既存の grep/delete/TTL 機構をそのまま使う。authoring/ に中間生成物が残らないため、次回 Codex 実行時も個人ファイルは見えない。
            spec = getattr(self, "_extension_output", None)
            if spec is not None:
                from .turn_files import register_extension_output
                register_extension_output(ctx, st, decision, spec)
            elif codex_created_files:
                register_created_files(st)
            yield from assemble_result(self, ctx, st, decision, env)
        finally:
            # 内側 `try/finally` で、run_dir 削除の途中で例外が起きても最後に必ずロックを解放する。
            try:
                if run_dir is not None:
                    _release_active_run_dir(run_dir)
                    if st._created_files_failed:
                        # 保存に失敗した成果物がある run_dir は削除せず回収用に残す（`_cleanup_stale_run_dirs` の24時間しきい値で最終的に掃除される）。
                        _log.warning(
                            "codex run dir kept for recovery due to created-file save failure: %s",
                            run_dir.name)
                    else:
                        _remove_dir_best_effort(run_dir)
            finally:
                if st._conv_lock_acquired:
                    st._conv_lock.release()
