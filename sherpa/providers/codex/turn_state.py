"""Codex の 1 ターンの状態（`CodexTurnState`）。段をまたいで読み書きする値を 1 つのオブジェクトに集める。
属性名は `_run_authoring` の元のローカル変数名と同じ（先頭の `_` も含む）。`__slots__` を持つため、綴りの誤りの代入は例外になる。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import re
import time
import uuid

from ...env_int import env_int
from .personal_tools import TurnPersonal

TOOL_USE_USED = "used"
TOOL_USE_UNUSED = "unused"
TOOL_USE_UNDETERMINED = "undetermined"


class TurnToolUse:
    """1 ターン（初回・同じターンの全 resume／自動の続き・resume 失敗後の新しいセッション）を通した道具の使用の合算。
    実行ごとの値（`_attempt_ran_tools` など）とは別に持ち、次の利用者のターンで作り直す（`CodexTurnState` と同じ寿命）。
    設計: docs/proposals/2026-10-07-調べ方と下調べの整理.md 決定 15
    """
    __slots__ = ("parent_shell_events", "parent_sherpa_events", "record_unreliable")

    def __init__(self):
        self.parent_shell_events = 0  # 親の実行の記録に現れたシェルのコマンドのイベント数
        self.parent_sherpa_events = 0  # 親の実行の記録に現れた Sherpa の道具（MCP）のイベント数
        self.record_unreliable = False  # 実行の記録を最後まで読めなかった

    def verdict(self) -> str:
        """親が使っていれば used・使っていなくても記録の欠けがあれば undetermined（「使っていない」と断定しない）・それ以外は unused。"""
        if self.parent_shell_events or self.parent_sherpa_events:
            return TOOL_USE_USED
        if self.record_unreliable:
            return TOOL_USE_UNDETERMINED
        return TOOL_USE_UNUSED


class CodexTurnState:
    __slots__ = (
        # ターンの外側（`_run_authoring` の先頭）
        "turn_uid", "_tool_use", "_call_log_dir", "_parent_mcp_tools", "call_log",
        "_tool_zero_nudged", "_tool_zero_notice",
        "_turn_t0", "_started_ns", "_plain", "users_dir", "uid", "run_dir",
        "answer", "_body", "_ending", "_body_chosen", "_limits_merged", "ran", "_codex_silent_failure", "_codex_stopped_early", "_stream_error",
        "codex_question", "codex_usage", "_agent_start_mono", "_agent_end_mono",
        "_wall_clock_limit_s", "_wall_clock_state", "_resume_fallback_happened", "_mcp_http", "_direct_fallback",
        "_graph_schema_era_error", "_mcp_error_codes", "_mcp_tool_result_clipped",
        "_mcp_search_truncated", "_mcp_tool_calls_exhausted", "_mcp_coverage_write_failed",
        "_ask_disabled", "_personal",
        "mcp_neighbors", "mcp_graph_results", "_mcp_read_docs", "_mcp_listed_docs", "_mcp_calls", "_event_type_counts",
        "_all_parent_thread_ids", "codex_created_files",
        "_created_file_rows", "_created_files_failed", "_discarded_files", "_marp_failed", "_marp_notices", "_record_notes",
        # 会話ロック・調査の記録
        "_conv_lock", "_conv_lock_acquired", "_investigation_dir", "_investigation_dir_real", "_scope_source_state",
        "_investigation_verdict", "_investigation_record_payload", "_investigation_stopped_reason",
        "_resume_count", "_ledger_style", "_plan_final",
        "_candidate_pick", "_compose_stats", "_adopted_answer", "_composed_answer",
        # 会話の継続と起動前の準備
        "_persist_session", "resume_sid", "thread_id", "_session_persistence_enabled",
        "_safe_persistent_codex_home", "_codex_home_ok", "_auto_continue_count",
        "_agent_msgs", "_agent_partial", "_latest_structured", "_structured_answers",
        "_structured_answers_valid_from", "sp", "_layer", "ws_files", "_before_ws_files",
        "_reason", "_usage_depth_extra",
        "_direct_roots", "_deny_roots", "_sensitive_deny", "_rules", "_direct_read_ok", "_tmp", "prompt", "prompt_with_history",
        "_last_message_path", "_mcp_budget_env", "codex_home", "argv_base", "popen_env",
        "_schema_on", "_late_schema", "_schema_argv", "_late_body", "_shape_attempts", "_schema_instructions_sid",
        "_schema_v2", "_schema_level_effective", "_codex_run_started_at", "_turn_started_wall",
        "_activity_settings",
        # `_attempt` ごとの状態
        "got_any_line", "attempt_returncode", "_attempt_ran_tools", "_attempt_no", "_attempt_msgs_start",
        "_stale_last_message", "_turn_failed", "_turn_failed_code",
        "_answer_notices", "_invalid_output_events", "_trimmed",
    )

    def __init__(self, ctx, *, turn_t0: float, plain: bool):
        self._started_ns = time.time_ns()
        self._turn_t0 = turn_t0  # `sherpa.usage` ログ 1 行の elapsed（このターン全体）
        # 利用者の 1 ターンの ID（MCP へ渡す）と、ターンを通した道具の使用の合算。何回目の実行かは `_attempt_no`（ターン内の通し番号）。
        self.turn_uid = uuid.uuid4().hex
        self._tool_use = TurnToolUse()
        # 道具の呼び出しの記録: プロセスごとのファイルの置き場・親の `--json` の mcp_tool_call の道具名の並び（実行ごと）・ターンの終わりにまとめた結果（`tool_call_log.MergedCallLog`）。
        self._call_log_dir = None
        self._parent_mcp_tools: dict[int, list[str]] = {}
        self.call_log = None
        self._tool_zero_nudged = False  # 道具ゼロの促しを出したか（1 ターン 1 回まで）
        self._tool_zero_notice = False  # 促した後も道具ゼロだった（注記「資料を調べずに答えています」を付ける）
        self._plain = plain  # 素の Codex モード（ターンの最初に 1 回だけ決める）
        self.users_dir = self.uid = self.run_dir = None
        self._personal = TurnPersonal()  # 個人ファイルの道具（開いてよい一覧・置き場・読んだファイル）
        self._init_answer_state()
        self._init_tool_activity(ctx)
        self._init_outputs_and_investigation()
        self._init_session()
        self._init_execution()

    def _init_answer_state(self) -> None:
        self.answer, self._body, self._ending, self._body_chosen, self._limits_merged, self.ran = None, None, None, False, False, False  # `_body` は `answer` と同じ本文の組
        # 回答の注記（文字列、または (kind, 文) の組）。仕上げで `answer.notices` へ移す。
        self._answer_notices: list = []
        # 本文から外した前置き・末尾の作業宣言（内部記録・`answer.trimmed`）。
        self._trimmed: list[dict] = []
        self._invalid_output_events = 0
        # 「CLI はあるが認証が無い」と codex exec は即座に非ゼロ終了し JSON を1行も出さない。起動前ガードで一度も起動していないケースと区別するため、if ブロック内でだけ True にする（スキップされた経路は False のまま＝既存の決定的回答フォールバック）。
        self._codex_silent_failure = False
        # 自動継続の `env["codex_stopped_early"]` 判定用フラグも既定 False（`_agent_msgs` 等は if ブロック内にしか無い）。
        self._codex_stopped_early = False
        # Popen を試みていない経路（`ws_authoring`/`run_dir` が None・shutil.which 不在等）は技術的失敗ではないため既定 False（第3分岐で参照するためここで定義する）。
        self._stream_error = False
        self.codex_question = None  # ask_user 由来の question（出たら env/_result を出さずターン終了）
        self.codex_usage = None  # turn.completed の usage（best-effort・出なければ None）
        # 利用統計 activity: Codex 専用区間の開始/終了（`time.monotonic()`）。開始は最初の `subprocess.Popen` 直前（1回だけ）、終了は直近の `proc.wait()` 直後（attempt ごとに更新）。準備や後処理を含めない。
        self._agent_start_mono: float | None = None
        self._agent_end_mono: float | None = None
        # 1ターン全体（自動継続・台帳継続を含む）の壁時計上限（既定90分・0=無制限・`SHERPA_CODEX_WALL_CLOCK_LIMIT_S`）。`_agent_start_mono` を起点にし、継続 attempt も同じ起点からの残り時間で打ち切る。
        self._wall_clock_limit_s = env_int("SHERPA_CODEX_WALL_CLOCK_LIMIT_S", 90 * 60, 0, 24 * 3600)
        self._wall_clock_state = {"hit": False}  # いずれかの attempt が上限で打ち切られたら True（attempt をまたいで保持）
        # resume 試行が失敗し新規セッションへ切り替わったら True（usage のターン差分判定に使う）。
        self._resume_fallback_happened = False

    def _init_tool_activity(self, ctx) -> None:
        self._mcp_http = None  # HTTP の窓口を選んだターンの `HttpTurn`
        self._direct_fallback = False  # 窓口に届かず、資料を直接読む形へ切り替えたか（`direct_fallback`。設定の素のモードと区別する）
        # `graph_neighbors`・`graph_resolve`・`graph_impact` の mcp_tool_call item が旧世代グラフの構造化エラー（`_graph_schema_era_from_item`）を運んできたら捕まえる。調査は止めない（Codex は grep/原本読取ツールを使える）。「縮退した」という印として、終了後の env に冒頭告知と統計フラグを載せる。
        self._graph_schema_era_error = None
        # 子（worker/evaluator）が呼び出しの記録の事実で報告した障害コード（`mcp_server._FAULT_CODES`）。
        self._mcp_error_codes: list = []
        # MCP ツール結果のバイト予算: 1件あたりのクリップ件数（呼び出しの記録の事実 `limits` の `tool_result_clipped`）。`env["limits"]` へ合流させる。
        self._mcp_tool_result_clipped = 0
        # `run_tool()` 自身の内部切り詰め（事実 `limits` の `search_truncated`）の件数。`env["limits"]["search_truncated"]` へ合流させる。
        self._mcp_search_truncated = 0
        # ツール呼び出し回数の上限到達。bool・一度立てば真のまま。`env["limits"]` へ載せる。
        self._mcp_tool_calls_exhausted = False
        # 台帳の coverage.jsonl へ書けなかった回数（呼び出しの記録の事実で報告・回答の注記に出す）。
        self._mcp_coverage_write_failed = 0
        # 確認ID 付き再送（前の質問への回答）では ask_user を無視する（再質問ループ防止）。
        self._ask_disabled = bool(re.search(r"確認ID[:：]", ctx.message or ""))
        self.mcp_neighbors: list = []  # Codex が graph_neighbors で引いた近傍（UI カードに反映）
        self.mcp_graph_results: list = []  # graph_resolve／graph_impact の結果の要約（`mcp._graph_tool_summary`・思考ノードの補足と同じ文）
        # MCP の read 系ツール（read_doc/read_around/doc_outline/compare_documents）の引数から集めた doc_id。attempt をまたいで合算し、最終 answer の「参照した資料:」の解析結果に合流させ、機械検証してから env["sources"] へ足す。
        self._mcp_read_docs: list = []
        # `xlsx_sheets`（シート一覧のみ）は上と分けて集める。sources には合流させるが、根拠ゲート（sources_verified）には数えない。
        self._mcp_listed_docs: list = []
        # MCP ツール呼び出しの並走計測（run 全体の合算値）。item id は codex exec プロセスごとに振り直されるため、id の集合（`seen`/`open`）は `_attempt` 内のローカル変数として作り直し、attempt 終了時（finally）にこの dict へ合算する。attempt は逐次実行のため、`max_in_flight` は attempt ごとの最大値の最大を取る。
        self._mcp_calls = {"total": 0, "max_in_flight": 0}
        # `codex.log` 向け: `--json` イベントの種類別件数（attempt をまたいで合算・観測専用）。
        self._event_type_counts: dict[str, int] = {}
        # 利用統計 activity: このターンで「親」として使った thread_id を時刻順に重複なく記録する（run 全体で合算）。resume が失敗して新規スレッドへフォールバックしたターンは2件になるため、`thread_id` が上書きされる前に控える。
        self._all_parent_thread_ids: list = []

    def _init_outputs_and_investigation(self) -> None:
        self.codex_created_files: list[str] = []  # 実行後に台帳登録する新規ファイルの絶対パス
        self._created_file_rows: list[dict] = []  # 台帳登録に成功した行（env["created_files"] 用）
        # move／台帳登録が1件でも失敗したら True（run_dir を消さず回収用に残し、回答本文へ注記を足す判定に使う）。
        self._created_files_failed = False
        # 資料作成の依頼でないターンに作られて保存しなかったファイルの件数／Marp の書き出しに失敗したか／調査記録を縮めた旨などの注記（回答の注記に出す）。
        self._discarded_files = 0
        self._marp_failed = False
        self._marp_notices: list[str] = []
        self._record_notes: list[str] = []
        # 会話単位ロック（`_session_persistence_enabled` のときだけ後段で実値になる）。finally が参照できるよう既定値を確定する（`_conv_lock_acquired` は自分が取得できた時だけ True）。
        self._conv_lock = None
        self._conv_lock_acquired = False
        # 調査計画書の置き場: `.tmp/investigation/` 作成前に早期 return する経路でも参照できるよう既定値を先に確定する。
        self._investigation_dir = None  # run_dir/.tmp/investigation（.tmp 作成直後に確定）
        self._scope_source_state = "unknown"  # 範囲のソースの有無（`turn_prepare._scope_source_state`）
        self._investigation_verdict = None  # 台帳の判定（作らないため常に None）
        # `_result` の env とは別項目として chat_service へ渡す調査の記録（道具の記録・計画書）。無いターンは `None`（chat_service は DB 保存をスキップする）。
        self._investigation_record_payload: dict | None = None
        self._investigation_stopped_reason = None
        # 調査の方式（json／plan_main）と、整形に使った最終の計画書。
        self._resume_count = 0
        self._ledger_style = "json"
        self._plan_final = None
        # 評価用の記録の材料（採用した候補の選び方・計画書の整形の結果・整形の前後の本文）。
        self._candidate_pick = None
        self._compose_stats = None
        self._adopted_answer = None
        self._composed_answer = None

    def _init_session(self) -> None:
        # 会話継続（Codex ネイティブ resume）と、Codex を起動しない経路でも参照する値。
        self._persist_session = False
        self.resume_sid = None
        self.thread_id = None  # 捕捉した Codex session/thread id（`_session_persistence_enabled` のときだけ env に載せる）
        self._session_persistence_enabled = False
        self._safe_persistent_codex_home = None
        self._codex_home_ok = True
        self._auto_continue_count = 0  # Codex を起動しない経路でも参照するため起動条件の外で初期化
        # agent_message は run 中に複数届く（作業宣言＋結論）。全部集めて後で結論を選ぶ（`_pick_codex_headline`）。try の外で初期化する（Popen 失敗の except 経路でも使うため）。
        self._agent_msgs: list[str] = []
        self._agent_partial = ""
        # 出力スキーマ有効時（`_schema_on`）だけ使う状態: `_latest_structured` は最新 attempt の最終出力の検証結果（合格した dict・不合格/欠落は None）。`_structured_answers` は attempt をまたいで合格した dict を積む。
        self._latest_structured: dict | None = None
        self._structured_answers: list[dict] = []
        # 台帳ゲートの回答候補・主張の対象範囲。境界より前の本文も部分回答として保持する。
        self._structured_answers_valid_from = 0

    def _init_execution(self) -> None:
        # 起動前の準備（`_run_authoring` が起動条件を満たしたあとに確定する値）。
        self.sp = None
        self._layer = None
        self.ws_files = None
        self._before_ws_files: set = set()
        self._reason = None  # codex exec へ渡す推論レベル
        self._usage_depth_extra = None
        self._direct_roots = None
        self._deny_roots = None
        self._sensitive_deny = self._rules = None  # _rules＝依頼の準備で読んだ管理者の除外の規則（読めなかったときは None）
        self._direct_read_ok = False
        self._tmp = None
        self.prompt = None
        self.prompt_with_history = None
        self._last_message_path = None
        self._mcp_budget_env: dict[str, str] = {}
        self.codex_home = None
        self.argv_base = None
        self.popen_env = None
        self._schema_on, self._late_schema, self._schema_argv, self._late_body, self._shape_attempts = False, False, [], (None, None), set()
        self._schema_instructions_sid = None
        self._schema_v2 = False
        self._schema_level_effective = 0
        self._codex_run_started_at = None
        self._turn_started_wall = None
        self._activity_settings = None
        # `_attempt` ごとの状態。自動継続がツール未実行のまま宣言だけを繰り返すのを打ち切るための `_attempt_ran_tools` は attempt 開始ごとに False へ戻す。
        self.got_any_line = False  # resume 試行で1行も --json イベントを受け取れなければ resume 失敗とみなす
        self.attempt_returncode = None  # fallback 判定用
        self._attempt_ran_tools = False
        # item id は codex exec プロセスごとに振り直されるため、継続 attempt が同じ id を使うとノードを上書きして履歴が消える。2回目以降の attempt の node id 接頭辞に使う連番（初回=1・以降 +1）。
        self._attempt_no = 0
        # `_needs_continuation`／`codex_stopped_early` の判定を最新 attempt の message だけに絞る境界（この attempt 開始時点の `_agent_msgs` の長さ）。`_pick_codex_headline` は `_agent_msgs` 全件を見る。
        self._attempt_msgs_start = 0
        # attempt 開始時に消せなかった前 attempt の `-o` 本文（吸収で読み飛ばす対象・無ければ None）。
        self._stale_last_message = None
        # トップレベル `turn.failed`／`error` イベントを見た attempt かどうか。診断コード（`error.code`）だけ控え、本文はログにも利用者向け文言にも貼らない。
        self._turn_failed = False
        self._turn_failed_code = None
