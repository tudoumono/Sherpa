"""調査ツール（索引なし grep・全文/グラフ検索・原本読取）の定義と実行環境の共通部品。
設計: docs/design/rag.md「読み取り部品の道具」
LLM に検索ツールを渡し、ripgrep_search で当たり → read_around で精読 → クエリ修正、と反復させる調べ方の土台。範囲は選択中の資料フォルダ＋scope のみ・read-only・本文テキストのみ送信。

このモジュールが持つもの: ツールの説明・引数スキーマ（MCP/簡易チャットが共有）、ツール結果のバイト予算、検索経路（grep/ES/グラフ）の可用性判定と通知文言、簡易チャット（`simple_chat.py`）が使う HTTP 送信・usage 合算の小部品。
ツールの実行は `tool_dispatch.run_tool`（読み取り部品 `parts/read/kb_tools/`）が担う。LLM 呼び出しの反復ループは Codex（MCP 経由）と簡易チャットが持ち、ここには無い。
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import llm, stop_kind; from .es import base
from . import tools_pref as tools_pref_mod
# 呼び出し元（`agentic_search.MAX_HITS` 等）が参照する読み取り部品の名前。
from .parts.read.kb_tools import base as _kb_base, doc_paths as _kb_doc_paths  # 再公開（api・chat_service・mcp_server・providers が `agentic_search.X` で参照）
MAX_HITS, MAX_HITS_ABS_MAX, READ_WINDOW, TOOL_RESULT_MAX_BYTES = _kb_base.MAX_HITS, _kb_base.MAX_HITS_ABS_MAX, _kb_base.READ_WINDOW, _kb_base.TOOL_RESULT_MAX_BYTES
_redact, _clip_utf8_bytes, GRAPH_REINGEST_ERROR_CODE = _kb_base._redact, _kb_base._clip_utf8_bytes, _kb_base.GRAPH_REINGEST_ERROR_CODE
_READ_INVALID_ARGS_ERROR_CODE, verify_doc_exists = _kb_base._READ_INVALID_ARGS_ERROR_CODE, _kb_doc_paths.verify_doc_exists

# 共有ロガー（`simple_chat.py`/`ext/*.py` 等と同じ）。
_log = logging.getLogger("sherpa")


# `READ_WINDOW` の env-parse hi 引数と同じ値。`depth_profile.scaled_ratio` の `abs_max` として使う。
READ_WINDOW_ABS_MAX = 400


# `_SECRET_RE` の PRIVATE KEY ブロックは BEGIN/END が対で揃って初めてマッチする。`original_read.head.file_head` の `max_bytes` 切断や `_finish_reader_result` のクリップで END 側が失われると、鍵の断片が外部 LLM の tool 結果へ残るため、読めた範囲に残った断片自体は伏せる。
# 状態付き伏せ字（鍵ブロックの内側かを次の要素へ持ち越す）は `redact_keys.KeyBlockRedactor` が担う（`original_read` が切り詰める前に一次適用し、下の `_redact_deep` は結果全体を辿る多層防御としてこれを再利用する）。


def _clamped_setting_int(raw, lo: int, hi: int) -> int | None:
    """system_settings の生値を整数として検証する（型不正・範囲外は None＝呼び出し側がコード既定へ倒す）。`_env_int` と同じ lo/hi 契約。"""
    if raw is None:
        return None
    try:
        iv = int(raw)
    except (TypeError, ValueError):
        return None
    return iv if lo <= iv <= hi else None


def effective_tool_result_max_bytes(system_settings: dict | None = None) -> int:
    """ツール結果 1 件あたりのバイト予算の実効値（system_settings > コード既定）。`system_settings` 省略時は `store.get_system_settings()` を呼び、読めない/未設定はコード既定 `TOOL_RESULT_MAX_BYTES` へ倒す（fail-safe）。AI の文脈窓は Slouch が制限しない（モデル・接続先では変えない）。
    """
    sysset = system_settings
    if sysset is None:
        try:
            from . import store
            sysset = store.get_system_settings()
        except Exception:
            sysset = {}
    v = _clamped_setting_int(sysset.get("agentic_budget_per_result"), 1024, 8 * 1024 * 1024)
    return v if v is not None else TOOL_RESULT_MAX_BYTES


# 親返し: es_search のヒットを doc_id で束ね、rag.md の領域（P2）を予算内で返す。検索自体は子チャンク単体のままで、ここは返す前の後処理のみ。
# 全文を読み込んでから切り詰める実装は禁止。P2 はアンカー単位のストリーミングで対象チャンクだけを集める（`_rag_md_region_text`・既存の安全弁 `_open_doc_stream`/`_stream_doc_lines`/`_READ_AROUND_FILE_CAP_BYTES` を再利用）。
# 全文（P3）段は無い（1 文書が予算を食い切り調査が打ち切られるため）。全文が要るときは AI が `read_doc` で個別に取得する。
# 表示側（`rag_parent_return.py`）は別実装で全文段を持つ。


_PARAMS_SEARCH = {"type": "object", "properties": {
    "query": {"type": "string", "description": "検索キーワード（型番・関数名・固有名詞など具体語が有効）"},
    "offset": {"type": "integer",
              "description": "ヒットの開始位置（既定0）"},
    "path_prefix": {"type": "string",
                    "description": "フォルダで絞る。検索範囲の内側だけを狭められ、範囲は広がらない"}},
    "required": ["query"]}
# es_search は offset を持たない（kNN の候補集合はページ間で固定できず、ページを跨ぐと順位の入れ替わりで重複/欠落が起きる）。上限 max_hits は管理画面の調べる深さが決める内部の値で、AI が渡せる引数ではない。
_PARAMS_ES_SEARCH = {"type": "object", "properties": {
    "query": {"type": "string", "description": "検索キーワード（型番・関数名・固有名詞など具体語が有効）"},
    "mode": {"type": "string", "enum": ["hybrid", "keyword", "vector"],
             "description": "検索方式"},
    "exact": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
              "description": "識別子の完全一致（項目ID・画面ID・帳票ID など。文字列または配列）"},
    "rerank": {"type": "boolean",
               "description": "true で hybrid の結果を質問との関連度で並べ替える（既定 false・exact とは併用不可）。結果の rerank.status が applied 以外なら元の順位"},
    "path_prefix": {"type": "string",
                    "description": "フォルダで絞る。検索範囲の内側だけを狭められ、範囲は広がらない"}},
    "required": []}
_PARAMS_LIST_DOCS = {"type": "object", "properties": {
    "path_prefix": {"type": "string",
                    "description": "フォルダで絞る"},
    "name_pattern": {"type": "string",
                     "description": "パス（フォルダ名/ファイル名どちらでも）の部分一致で絞る"},
    "doctype": {"type": "string",
               "description": "文書種別の完全一致で絞る"},
    "state": {"type": "string",
             "description": "状態の完全一致で絞る（'ready'=使える・'unreadable'=読み取れない・'unknown'=直近確認が未実施か、台帳から種類が分からない＝kind_unknown の行）"},
    "limit": {"type": "integer", "description": "一覧に含める最大件数（既定200・上限500）"},
    "offset": {"type": "integer",
              "description": "一覧の開始位置（既定0）"}},
    "required": []}
_PARAMS_FOLDER_TREE = {"type": "object", "properties": {
    "path_prefix": {"type": "string",
                    "description": "この配下のフォルダ階層だけを見る"},
    "depth": {"type": "integer", "description": "列挙するフォルダの深さ上限（既定3・1〜10にクランプ）"},
    "offset": {"type": "integer",
              "description": "フォルダ一覧の開始位置（既定0）"}},
    "required": []}
_PARAMS_NAME_LOOKUP = {"type": "object", "properties": {
    "name": {"type": "string",
             "description": "探すプログラム・部品の名前（実行される名前でも、ソースのファイル名の拡張子を除いた部分でもよい。大文字小文字・全角半角は区別しない）"},
    "kind": {"type": "string", "description": "種類で絞る"},
    "path_prefix": {"type": "string",
                    "description": "この配下の一致だけにする。選んだ範囲の内側を狭めるだけで広げない"},
    "offset": {"type": "integer",
               "description": "返す並び（matches か candidates）の開始位置（既定0）"},
    "generation": {"type": "string",
                   "description": "前の応答の generation をそのまま渡す（続きの取得時）"}},
    "required": ["name"]}
_PARAMS_READ = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "ripgrep_search が返した doc_id（資料の相対パス）"},
    "line": {"type": "integer", "description": "精読の中心行（ヒット行）"},
    # 実際の既定値（`READ_WINDOW`）を埋め込む（env で変えたときにモデルへの通知も追随する）。
    "window": {"type": "integer", "description": f"前後に読む行数（既定 {READ_WINDOW}）"}},
    "required": ["doc_id", "line"]}
_PARAMS_READ_DOC = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "list_docs の rel_path または検索結果の doc_id（フォルダを含む相対パスをそのまま使用）"},
    "start_line": {"type": "integer",
                  "description": "読み始める行（既定1）"},
    "start_char": {"type": "integer",
                  "description": "start_line の行の中の読み始める文字位置（既定0）"}},
    "required": ["doc_id"]}
_PARAMS_OUTLINE = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "list_docs の rel_path または検索結果の doc_id（フォルダを含む相対パスをそのまま使用）"}},
    "required": ["doc_id"]}
_PARAMS_ASK = {"type": "object", "properties": {
    "prompt": {"type": "string", "description": "ユーザに確認したい短い質問文"},
    "mode": {"type": "string", "enum": ["single", "multiple"],
             "description": "single=ラジオボタン、multiple=チェックボックス"},
    "options": {"type": "array", "minItems": 2, "maxItems": 8, "items": {"type": "object", "properties": {
        "id": {"type": "string", "description": "選択肢ID（省略可）"},
        "label": {"type": "string", "description": "表示ラベル"},
        "description": {"type": "string", "description": "補足説明（省略可）"}},
        "required": ["label"]}},
    "allow_free_text": {"type": "boolean", "description": "自由入力も許可するか"}},
    "required": ["prompt", "mode", "options"]}
_DESC_SEARCH = ("社内資料を全文 grep して当たりを付ける（doc_id と行番号つき）。完全一致・固有名詞に強い。"
                "ヒットの line・char を read_doc の start_line・start_char に渡すとその語から読める。"
                "text_truncated・section_truncated・file_truncated が付くヒットは途中までなので read_around か read_doc で続きを読む。"
                "truncated:true は上限到達＝母集団の一部だけ（next_offset を offset に渡して続きを取る。"
                "limit_reached:true は続きなし・空は該当なしではない）。unreadable_files・unreadable_dirs・ocr_pending_docs・ocr_partial の分は未確認。"
                "source:\"ocr\" のヒットは画像の文字で誤認識がありうる（画像が読めれば原画像を確かめ、読めなければ未確認とする）。"
                "先頭の matched_docs は当たった資料と資料ごとの当たりの数 hit_count（本文を削った資料も載る）。"
                "ocr_hits_clipped は大きさの上限で外した OCR の当たりの数（続きの offset では取れない）。")
_DESC_READ = ("ヒット箇所の周辺行だけを精読する（全文は読まない）。doc_id と line を渡す。"
             "text_truncated が付いたら本文が上限で切れている——next_line を start_line（next_char があれば start_char）に渡して read_doc で続きを読む。"
             "file_truncated は読み取りの上限（ファイル 64MiB・1 行 2MiB。line_overflowed は 1 行が長すぎた）で一部を読めていない・"
             "window_clamped は窓を上限（200 行）に丸めた・line_beyond_eof は指定した行がファイルの末尾より後ろ（total_lines が総行数）。")
_DESC_READ_DOC = ("文書を開始行から連続して読む（通読向け・全文を一度には読まない）。"
                  "doc_id と start_line（省略時1）を渡す。1回の返却行数には上限があり、"
                  "「全◯行中 X〜Y行目」を返すので、続きが必要なら次の開始行（end_line+1）を"
                  "指定して再度呼び出す（range 外の start_line はエラーで明示）。"
                  "text_truncated が付くときは行内容が大きすぎて途中で切れている——next_char があれば"
                  "end_line の行の続きを start_line=end_line・start_char=next_char で読む・"
                  "file_truncated が付くときは文書自体が大きすぎて total_lines が過小申告の可能性がある。")
_DESC_OUTLINE = ("文書の見出し構造（Markdown の #/##/### 見出し・派生MDの表/シート見出しを含む）を"
                 "行番号つきで返す。read_doc/read_around で読む箇所の当たりを付けるのに使う。"
                 "見出しが無い文書は総行数だけを返す。file_truncated が付くときは文書自体が"
                 "大きすぎて total_lines/見出し一覧が過小申告の可能性がある。"
                 "見出しが上限で切られたときは truncated:true と count（総数）が付く＝続きは取れないので、その範囲は未確認として扱う。"
                 "title_truncated が付く見出しは 300 文字で切っている（titles_truncated は一覧にそれがあること）。")
_DESC_LIST_DOCS = ("文書台帳の一覧・件数を返す（本文は読まない）。資料の数・どんな資料があるか・フォルダ構成の質問はこれで答える。"
                   "path_prefix（フォルダ）・name_pattern（パスの部分一致）・doctype・state で絞る。"
                   "docs は rel_path 昇順、count は絞り込み後の全件数。truncated:true なら next_offset を offset に渡して続きを取る。"
                   "partial の資料は名前で見つかり開けるが、意味の索引・関係には入っていない。"
                   "kind_unknown が付くときは層・種類の件数や「該当なし」は確定しない（state:'unknown' で絞って中身で確かめる）。"
                   "path_prefix の配下に取り込み後に置かれた資料は after_ingest に出る。")
_DESC_NAME_LOOKUP = ("名前の台帳から、その名前のソースの在り処を引く（本文は読まない）。プログラム・部品のソースが見つからないと答える前に必ずこれで引く。"
                     "matches は一致（rel_path・kind・source=declared/filename/build）。"
                     "一致が無いときの candidates（unconfirmed:true・digit_width:true）は確認していない候補なので、ソースを開いて確かめ、回答では「確認していない候補」と書く。"
                     "truncated:true なら next_offset と generation を渡して続きを取る（generation 不一致は offset 0 から取り直す）。"
                     "degrade_reason が name_ledger_empty のときは台帳が未作成＝ソースが無いとは言えない。"
                     "path_prefix は範囲の内側を狭めるだけ。")
# list_docs（フラット一覧）に対する tree 相当のツール。フォルダ名の意味解釈はせず、クエリ時に呼び出し元の LLM が解釈する。
_DESC_FOLDER_TREE = ("フォルダ階層を深さ（depth・既定3）つき・フォルダごとの件数つきで俯瞰する（本文は読まない）。"
                     "path_prefix で配下に絞る。truncated:true は depth を上げて掘る、folders_truncated:true は next_offset を offset に渡して続きを取る。"
                     "partial・kind_unknown が付くときは list_docs と同じ読み方（確定しない・中身で確かめる）。")
_DESC_ES = ("社内資料を日本語の全文＋ベクトルで検索する（意味の近さ・関連度順）。対象は資料（Office・PDF など）でソースは含まない（ソースは ripgrep_search）。"
            "言い回しの違う規程・障害報告などを業務用語で探す。"
            "doc_id と抜粋は候補。該当箇所を原本で確認。mode: hybrid（既定）／keyword（語の一致）／vector。"
            "項目ID・画面ID・帳票ID のような鍵付きの問いは exact で完全一致を探す（query 省略可）。"
            "keyword_match:false のヒットは語を含まない＝本文で確かめてから根拠にする。"
            "text_truncated は read_around か read_doc で続きを読む。"
            "truncated:true は取得の上限（続きは取れない）＝path_prefix・exact・mode・言い換えで探し直し、読み切れない範囲は未確認にする。"
            "excluded_hits（not_current・unreadable・withheld）と ingest_time_text は確定の根拠にする前に原本を確かめる。"
            "degrade_reason があるときの空の hits は「該当なし」ではない（es_query_failed も同じ）。")
_DESC_ASK = ("回答や検索条件を確定する前にユーザへ確認する。結果が大きく変わる曖昧さがある場合だけ使う。"
             "例: 影響分析で起点や影響先が複数候補に割れるとき、確実な波及が0件で要確認だけになったときは、"
             "対象の絞り込みを確認してよい。依頼に「確認してから進めて」とあるときは調査より先に確認する。"
             "ただし依頼に「確認ID:」が含まれる場合は前の質問への回答なので再質問しない。"
             "選択肢はラジオボタンまたはチェックボックスとして表示される。")
_DESC_GRAPH = ("関係グラフから、ある名前の関連部品（コピー・呼び出し・参照・言及の近傍）を、辺の種類と向き（from→to）つきの経路で返す。"
               "COPIES／INVOKES／ACCESSES／CONTAINS／BUILT_FROM だけの経路は構造的な依存で根拠にしてよい（影響は矢印をさかのぼる）。"
               "DOCUMENTS・CORRESPONDS_TO を含む経路や unverified の辺は候補＝原本で確認する。"
               "Executable の BUILT_FROM の先が材料のソース。truncated:true は next_offset を offset に渡して続きを取る（next_offset が無ければ未確認）。"
               "coverage.complete が false なら近傍が空でも「なし」と言えない。"
               "unresolved は接続先を決められなかった参照＝原本で確かめる。too_broad が返ったら by_folder・by_kind を見て path_prefix か kind で絞って聞き直す。"
               "変更の影響先は graph_resolve → graph_impact を使う（同名の別ノードを混ぜない）。"
               "各近傍の edges は構造の辺、mentions は資料がその名前に触れている位置（言及の辺）。")
_PARAMS_GRAPH = {"type": "object", "properties": {
    "name": {"type": "string", "description": "関連をたどる起点の名前（プログラム名/データ項目名など・具体名）"},
    "path_prefix": {"type": "string",
                    "description": "フォルダで絞る。選んだ範囲の内側だけを狭められ、範囲は広がらない"},
    "kind": {"type": "string", "description": "起点を種類で絞る（Module／Copybook／Batch／DataItem／Table／Document／Config／Dataset／Executable）"},
    "offset": {"type": "integer",
              "description": "近傍の開始位置（既定0）"}},
    "required": ["name"]}
# plain で公開するグラフの説明。standard 用の説明は plain で公開しないツールの使用を指示するため使わない。es_search は plain では出さない。
_DESC_GRAPH_PLAIN = (
    "関係グラフから、ある名前（プログラム/コピーブック/ジョブ/データ項目/テーブルなど）の関連部品"
    "（コピー・呼び出し・参照・関連文書（言及）の近傍）を、辺ごとの種類と向き（from→to）付きの経路で返す。"
    "COPIES／INVOKES／ACCESSES／CONTAINS／BUILT_FROM だけの経路は構造的な依存＝根拠にしてよい（影響は矢印をさかのぼる: "
    "A →COPIES→ B は B を変えると A が影響を受ける）。DOCUMENTS（言及）・CORRESPONDS_TO（同名の対応）や "
    "`unverified` の辺を含む経路は候補＝原本で確認する。種類 Executable は呼ばれる実行名で、BUILT_FROM の先が材料のソース"
    "（実行名は材料のソースとビルドの定義の行を根拠に書く）。名前は完全一致で引く（シェルで正確な名前を見つけてから"
    "渡す）。名前に当てはまる起点が多すぎる（既定 50 件超）ときは、関係をたどらずに too_broad（anchors・by_folder・by_kind の件数）を"
    "返す＝path_prefix（フォルダ）か kind（種類）で絞って聞き直す。近傍が上限で切られたときは truncated:true・count（総数）・next_offset が付く＝同じ条件に offset=next_offset を付けて呼び直すと続きが取れる。truncated:true で next_offset が無いときは続きが取れない＝その範囲は未確認として扱う。"
    "coverage.complete が false のとき（時間切れ・件数の上限・文書探索の打ち切り・カード数の上限）は、近傍が空でも"
    "「近傍なし」とは言えない＝未確認（理由は coverage.limits[].kind）。"
)
_PARAMS_GRAPH_PLAIN = _PARAMS_GRAPH
_DESC_GRAPH_RESOLVE = ("関係グラフから、名前（の一部）・種別・所属パスに合う起点の候補を並べる。同名の別ノードは別々の候補（canonical_id・kind・path・name・match）で返す。"
                       "影響を調べる前に正しい起点を選んで canonical_id を graph_impact へ渡す（選べなければ曖昧なまま進めない）。"
                       "count が null や coverage.complete が false のときは path・kind・path_prefix で絞って呼び直す（空でも「該当なし」と言えない）。")
_PARAMS_GRAPH_RESOLVE = {"type": "object", "properties": {
    "name": {"type": "string", "description": "名前の一部（大文字小文字を区別しない・修飾名も対象）"},
    "kind": {"type": "string", "description": "種別で絞る（Module／Copybook／Batch／DataItem／Table／Document／Config／Dataset／Executable）"},
    "path": {"type": "string", "description": "所属パスの一部で絞る"},
    "limit": {"type": "integer", "description": "返す候補の最大数（既定 20・最大 50）"},
    "path_prefix": {"type": "string",
                    "description": "フォルダで絞る。選んだ範囲の内側だけを狭められ、範囲は広がらない"}}}
_DESC_GRAPH_IMPACT = ("起点の canonical_id（graph_resolve で選んだもの）から、構造の依存（COPIES／CONTAINS／INVOKES／ACCESSES／BUILT_FROM）だけを矢印の逆向きにたどり、起点を変えたときの影響先を返す。"
                      "各影響先は canonical_id・kind・path・distance・trace・route（結果の edges の番号の並び）・head（ファイルの先頭の数行で役割の確定ではない）を持つ。"
                      "edges は辺の種類・向き・参照元の doc と line・根拠で同じ辺は 1 回だけ、どの route にも無い行はほかの経路。"
                      "DOCUMENTS（言及）は影響に数えず related_documents（資料ごとの行・mentions＝指している影響先）に、データの流れで届く先は flow_candidates（確証ではなく確かめる候補・flow_depth で段数）に別に返す。"
                      "confirm が conditional のつながりは条件つきと書く。unresolved がある場合は影響先が欠けている可能性＝未確認。"
                      "depth（既定5）・path_prefix で範囲を決める。結果はページで返る: transfer.next_offset が null でない間は同じ条件に offset と応答の generation を付けて呼び直し、受け取った件数の合計が total になるまで続ける（先頭だけで全部と言わない）。"
                      "一覧は evidence_limit=0 で最後まで取り、根拠が要る対象だけ上げて取り直す。"
                      "part は impact／flow／related_documents。generation 不一致（graph_generation_mismatch など）は offset 0 から取り直す。"
                      "transfer.complete は今回の転送の完了。初回の transfer.other_parts の続きも各 part で取る。探索の exploration.complete が false なら転送完了で影響先が空でも「影響なし」と言えない（depth を上げるか path_prefix で狭める）。"
                      "item_slimmed は大きすぎて軽くした印で、omitted は要素ごと外した（名前も出さない）。")
_PARAMS_GRAPH_IMPACT = {"type": "object", "properties": {
    "canonical_id": {"type": "string", "description": "起点の識別子（graph_resolve の candidates[].canonical_id）"},
    "depth": {"type": "integer", "description": "たどる深さの上限（既定 5・最大 64）"},
    "limit": {"type": "integer", "description": "1 ページに載せる件数の上限（既定 50・最大 200）"},
    "offset": {"type": "integer", "description": "続きの位置（既定 0）"},
    "part": {"type": "string", "enum": ["impact", "flow", "related_documents"],
             "description": "ページ送りする対象（既定 impact＝影響先・flow＝流れの候補・related_documents＝関連資料）"},
    "generation": {"type": "string", "description": "続きの呼び出しで、前の応答の generation をそのまま渡す（取り込みの世代と条件の確認用）"},
    "evidence_limit": {"type": "integer", "description": "辺ごとに返す根拠（sources）の最大件数（既定 3・0〜10）"},
    "flow_depth": {"type": "integer", "description": "データの流れの候補をたどる段数（既定 3・最大 10・0 でたどらない）"},
    "path_prefix": {"type": "string",
                    "description": "フォルダで絞る。選んだ範囲の内側だけを狭められ、範囲は広がらない"}},
    "required": ["canonical_id"]}
_PARAMS_GLOB = {"type": "object", "properties": {
    "pattern": {"type": "string",
               "description": ("ファイル名/パスのワイルドカードパターン")},
    "offset": {"type": "integer", "description": "続きの位置（既定 0）"},
    "generation": {"type": "string", "description": "続き（offset が 1 以上）の呼び出しで、前の応答の generation をそのまま渡す（一覧が入れ替わっていないことの確認用）"},
    "path_prefix": {"type": "string",
                    "description": "フォルダで絞る。検索範囲の内側だけを狭められ、範囲は広がらない"}},
    "required": ["pattern"]}
_DESC_GLOB = ("ファイル名・フォルダ名のパターンで範囲内のファイルを列挙する（パスのみ・大文字小文字は区別しない）。"
              "count は総件数。1 ページ 200 件・昇順で、next_offset が null でないときは同じ pattern に offset=next_offset と応答の generation を付けてnull になるまで続ける（先頭ページだけで全件と言わない。"
              "generation 不一致は付けずに offset 0 から）。『x/**』は x 自体にも一致する。"
              "partial_paths・kind_unknown の読み方は list_docs と同じ。")
# grep と同格の素朴な決定的ツール。2 文書の RAG 正本（.rag.md）の unified diff を返すだけで、レコード同定・業務キー対応付け・要約は呼び出し元の LLM が diff を読んで行う。
_DESC_COMPARE = ("2 つの文書の rag.md を突き合わせて unified diff を返す（文字列比較のみ・説明は呼び出し側）。"
                 "left_doc_id／right_doc_id を指定するか、source_doc_id と target_generation（トップフォルダ名）で対応文書を自動発見する。"
                 "決まらないときは needs_disambiguation と candidates（利用者に確認して呼び直す）、rag.md の無い文書は unsupported。"
                 "truncated:true は続きが取れない＝その範囲は未確認。"
                 "期（年度など）のあるソース・文書を 1 つ前の時点で有効だった版と比べるときは path を渡す（against_periods で期 2 つを指定可）。"
                 "その期に置いていないファイルも、その期のパスで渡せる（state: same_file＝前の期の版を引き継いだ・deleted＝変更一覧に削除の行がある・"
                 "undeclared_absent＝置いていないだけで削除は確かめていない）。")
_PARAMS_COMPARE = {"type": "object", "properties": {
    "left_doc_id": {"type": "string", "description": "比較する片方の doc_id（省略時は right_doc_id も無視される）"},
    "right_doc_id": {"type": "string", "description": "比較するもう片方の doc_id（left_doc_id とセットで指定）"},
    "source_doc_id": {"type": "string", "description": "対応文書を自動発見する起点の doc_id（left_doc_id/right_doc_id 省略時）"},
    "target_generation": {"type": "string",
                          "description": "比べたい世代"},
    "path": {"type": "string", "description": "期の中の原本の doc_id か、その期に置いていないファイルのその期のパス（相手は期の対応表で決める）"},
    "against_periods": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 2,
                        "description": "比べる相手の期と基準の期の名前（省略時は path の 1 つ前の時点）"}},
    "required": []}

# 原本読取ツール。Codex（MCP 経由）と API 経路の頭脳が同じ関数（`sherpa/original_read/`）で原本の中身を読む。毎回 Python を書かせず、トークンと実行時間を削り、再現性を上げる（突合・集計など定型外の作業だけ Python に任せる）。
_DESC_XLSX_SHEETS = ("Excel（.xlsx）原本のシート一覧と大きさを返す（原本を直接読む）。xlsx_range で読む範囲を絞る前に使う。"
                     "hidden:true は非表示シート。dims_estimated は大きさが推定。"
                     "truncated:true は残りのシートが未確認。")
_PARAMS_XLSX_SHEETS = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（拡張子 .xlsx）"}},
    "required": ["doc_id"]}
_DESC_XLSX_RANGE = ("Excel（.xlsx）原本のセル範囲を表で返す（原本を直接読む）。range 省略時は先頭から max_rows×max_cols（既定200行×50列）。"
                    "truncated・byte_clipped・cols_clipped のときは next_range・next_cols_range を range に渡して続きを読む。"
                    "値は保存された値。表示が違うセルは display、非表示の行・列は hidden_rows・hidden_cols、結合は merged（左上だけ値）。"
                    "数式で値が無いセルは「値なし（数式）」。引用はシート名とセル範囲（例 'Sheet1!B3:D10'）で示す。")
_PARAMS_XLSX_RANGE = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（拡張子 .xlsx）"},
    "sheet": {"type": "string", "description": "シート名（xlsx_sheets が返す name）"},
    "range": {"type": "string", "description": "セル範囲"},
    "diagram": {"type": "boolean", "description": "文字で足りない場合だけ true。range 内の図形・接続・矢印と参照可能な原画像を確認。"},
    "max_rows": {"type": "integer", "description": "返す最大行数（既定200・上限5000）"},
    "max_cols": {"type": "integer", "description": "返す最大列数（既定50・上限1000）"}},
    "required": ["doc_id", "sheet"]}
_DESC_DOCX_PARAGRAPHS = ("Word（.docx）原本の段落と表を返す（原本を直接読む）。start・count（既定200）で段落を、table_start・table_row_start で表（1回20表・各50行）をページングする。"
                         "最初の窓だけヘッダー・フッター・テキストボックス・脚注と、読めない図の件数（unread_objects）が付く。"
                         "row_truncated・*_unread・extras_clipped は未確認の印。"
                         "引用は段落番号（i）・見出し・表番号と行で示す。")
_PARAMS_DOCX_PARAGRAPHS = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（拡張子 .docx）"},
    "start": {"type": "integer", "description": "読み始める段落インデックス（既定0）"},
    "count": {"type": "integer", "description": "読む段落数（既定200）"},
    "table_start": {"type": "integer", "description": "表の開始インデックス（既定0・1回20表）"},
    "table_row_start": {"type": "integer", "description": "各表の開始行（既定0・1回50行）"}},
    "required": ["doc_id"]}
_DESC_PPTX_SLIDES = ("PowerPoint（.pptx）原本のスライドのテキスト・表・ノートを返す（原本を直接読む）。"
                     "pages（'3'・'2-5'・既定 '1-10'・1回20枚まで）で指定する。残りは truncated と pages_remaining、読めない画像は unread_shapes、不正な指定は pages_ignored。"
                     "引用はスライド番号（no）で示す。")
_PARAMS_PPTX_SLIDES = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（拡張子 .pptx）"},
    "diagram": {"type": "boolean", "description": "文字で足りない場合だけ true。pages 内の図形・接続・矢印と参照可能な原画像を確認。"},
    "pages": {"type": "string", "description": "スライド指定"}},
    "required": ["doc_id"]}
_DESC_PDF_PAGES = ("PDF 原本のページのテキスト（文字層だけ）を返す（原本を直接読む）。pages（'3'・'2-5'・既定 '1-5'・1回10ページまで）で指定する。"
                   "図・画像の中の文字や矢印の向きは読めない。view_pages は候補。文字で足りない図だけ画像で見る＝pdf_page_image でページを画像にして確かめる。"
                   "text_truncated は next_text_offset を text_offset に（ページを 1 つだけ指定）。"
                   "no_text_layer は本文を読めていない。残りは truncated と pages_remaining。"
                   "引用はページ番号（no）で示す。")
_PARAMS_PDF_PAGES = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（拡張子 .pdf）"},
    "pages": {"type": "string", "description": "ページ指定"},
    "text_offset": {"type": "integer", "description": "ページを1つだけ指定したとき、その本文の何文字目から返すか（text_truncated の next_text_offset の値）"}},
    "required": ["doc_id"]}
_DESC_PDF_PAGE_IMAGE = ("PDF 原本の 1 ページ（または region=[x0,y0,x1,y1]・相対座標 0〜1 の領域）を画像（PNG）にし、その絶対パス path を返す。"
                        "図・フロー・スキャンのページを確かめるのに使う（pdf_pages は文字層だけ）。"
                        "page は物理ページ番号（1 始まり）、dpi は既定 150・最大 200。path は tools.view_image({path}) で開き image(r.image_url) で見る。"
                        "section_reached:true が付いたら続けるかを自分で決め、続けないときは画像で見ていないページ（not_viewed）を回答に書く。"
                        "開けないときは読めないと書き、推定で補わない。")
_PARAMS_PDF_PAGE_IMAGE = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（拡張子 .pdf）"},
    "page": {"type": "integer", "description": "物理ページ番号（1 始まり・1 回 1 ページ）"},
    "region": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
               "description": "拡大する領域 [x0, y0, x1, y1]（ページ内の相対座標 0〜1・左上が原点）"},
    "dpi": {"type": "integer", "description": "解像度（既定 150・最大 200）"}},
    "required": ["doc_id", "page"]}
_DESC_PDF_PAGE_OCR = ("PDF 原本の 1 ページを OCR で読む（スキャン・画像の中の文字向け）。文字で足りれば不要。返す文字は AI 画像観測で確定値ではない。"
                      "ocr_no_target は OCR の対象外（文字層は pdf_pages）。"
                      "tool_busy・error_code のときは「該当なし」の根拠にしない。")
_PARAMS_PDF_PAGE_OCR = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（拡張子 .pdf）"},
    "page": {"type": "integer", "description": "物理ページ番号（1 始まり・1 回 1 ページ）"}},
    "required": ["doc_id", "page"]}
_DESC_PDF_BOOKMARKS = ("PDF 原本のしおり（目次）を順に返す（ページの中身は読まない）。ページの多い PDF で見るページを決める手がかりに使う。"
                       "has_bookmarks:false はしおり無し。truncated:true は next_offset を offset に渡して続きを取る。"
                       "しおりは本文ではないので根拠にするときはそのページを読む。")
_PARAMS_PDF_BOOKMARKS = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（拡張子 .pdf）"},
    "offset": {"type": "integer", "description": "何件目から返すか（truncated の next_offset の値）"}},
    "required": ["doc_id"]}
_DESC_PDF_THUMBNAILS = ("PDF 原本の複数ページを縮小一覧の 1 枚の画像（PNG）にし、その絶対パス path を返す。"
                        "見るページを決める手がかりに使う（小さな文字は読めない）。pages（'13-24'）で指定、残りは pages_remaining と next_pages。"
                        "path は tools.view_image({path}) で開く。")
_PARAMS_PDF_THUMBNAILS = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（拡張子 .pdf）"},
    "pages": {"type": "string", "description": "並べるページの指定"}},
    "required": ["doc_id"]}
_DESC_FILE_HEAD = ("テキスト・コード原本の先頭バイトをそのまま返す（原本を直接読む・派生ではない・"
                  "Office/PDF は対象外。利用可能な形式別読取ツールを使う）。"
                  "max_bytes（既定65536）まで読み、上限で切れていたら truncated:true。")
_PARAMS_FILE_HEAD = {"type": "object", "properties": {
    "doc_id": {"type": "string", "description": "資料フォルダからの相対パス（テキスト・コード）"},
    "max_bytes": {"type": "integer", "description": "読む最大バイト数（既定65536）"}},
    "required": ["doc_id"]}

# 個人ファイルの道具（本人の個人ファイルだけ・個人ファイルを使うターンだけ公開する）。実装は `parts/read/personal.py`。
_DESC_PERSONAL_SEARCH = ("利用者本人の個人ファイル（アップロードしたファイル）を語で探す。terms の語のどれかを含む箇所を"
                         "大文字小文字を区別せずに返す（共有資料は探さない）。"
                         "テキストは行、Excel はシートとセル、Word は段落（paragraph）か表の行、PowerPoint はスライド、PDF はページの位置と、"
                         "前後の数行を返す。id（例 'personal:メモ.txt'）を渡すとそのファイルだけを探す。"
                         "hits[].id と loc をそのまま personal_read に渡して続きを読む。"
                         "truncated:true は件数・大きさ・時間の上限で途中までしか返していない（語を絞るか id で絞る）。"
                         "unreadable_files は読めなかったファイルの件数、partial_files は上限で一部しか探せなかったファイル（その分は未確認）。")
_PARAMS_PERSONAL_SEARCH = {"type": "object", "properties": {
    "terms": {"type": "array", "minItems": 1, "maxItems": 10, "items": {"type": "string"},
              "description": "探す語（1〜10 個・どれかを含む箇所を返す）"},
    "id": {"type": "string", "description": "探すファイルを 1 つに絞るときの id（personal: で始まる）"}},
    "required": ["terms"]}
_DESC_PERSONAL_READ = ("利用者本人の個人ファイルを 1 つ読む（原本を直接読む）。id は personal: で始まる"
                       "（personal_search の hits[].id か、依頼に添えた個人ファイルの一覧の名前に personal: を付けたもの）。"
                       "テキストは start_line から最大 200 行（続きは end_line+1）。"
                       "Excel は sheet を省くとシート一覧、sheet（と range・max_rows・max_cols）でセル範囲。"
                       "Word は start・count で段落、PowerPoint は pages でスライド、"
                       "PDF は pages（と text_offset）でページ。切り詰められた範囲は続きを確認する。"
                       "回答で個人ファイルに触れるときは名前で示す（『参照した資料:』には書かない・Slouch が個人ファイルの欄に出す）。")
_PARAMS_PERSONAL_READ = {"type": "object", "properties": {
    "id": {"type": "string", "description": "個人ファイルの id（personal: で始まる）"},
    "start_line": {"type": "integer", "description": "テキストの読み始める行（既定1）"},
    "sheet": {"type": "string", "description": "Excel のシート名（省くとシート一覧）"},
    "range": {"type": "string", "description": "Excel のセル範囲"},
    "max_rows": {"type": "integer", "description": "Excel の返す最大行数（既定200）"},
    "max_cols": {"type": "integer", "description": "Excel の返す最大列数（既定50）"},
    "start": {"type": "integer", "description": "Word の読み始める段落（既定0）"},
    "count": {"type": "integer", "description": "Word の読む段落数（既定200）"},
    "table_start": {"type": "integer", "description": "Word の表の開始インデックス（既定0）"},
    "table_row_start": {"type": "integer", "description": "Word の各表の開始行（既定0）"},
    "pages": {"type": "string", "description": "PowerPoint のスライド・PDF のページの指定"},
    "text_offset": {"type": "integer", "description": "PDF でページを1つだけ指定したときの本文の開始文字位置（next_text_offset の値）"}},
    "required": ["id"]}

# `graph_neighbors`（`lens_service.neighbor_cards`）が内部で捕捉した障害の固定コード（本文・例外メッセージは持たない）。`_record_tool_result_error_code` が拾って `InvestigationState` へ反映する。
_GRAPH_NEIGHBORS_RECOVERABLE_ERROR_CODE = "graph_unavailable"
# グラフが使えないまま調べ続けたターンの通知（平文・専門用語ゼロ・資料名や本文を含まない）。
# 3 状態（入口で使えない＝未構築/OFF/不達／世代が古い／調査の途中で接続できなくなった）は、利用者の次の一手が違うため別の文言にする。API 経路・Codex 経路・非 agentic（`chat_finalize._finalize`）が同じ文言を共有する。
_GRAPH_DEGRADED_BLOCKED = "blocked"
# world にグラフが未構築（`:Entity{world_id}` が 0 件）。障害ではないため統計フラグは立てず、通知文言のみ。
GRAPH_EMPTY_CODE = "graph_empty"
GRAPH_DEGRADED_NOTICES = {
    _GRAPH_DEGRADED_BLOCKED: "関係のつながりをたどる検索が使えないため、資料とソースを直接調べて回答します。",
    GRAPH_REINGEST_ERROR_CODE: ("関係のつながりの情報が古いため今回は使わず、資料とソースを直接調べて"
                                "回答します（管理者に『今すぐ更新』を依頼してください）。"),
    # 入口で不達だったターンと調査の途中で切れたターンで同じ文言を使う（利用者にとってはどちらも「つながりを見に行けなかった」）。
    _GRAPH_NEIGHBORS_RECOVERABLE_ERROR_CODE: ("関係のつながりをたどる検索に接続できなかったため、"
                                              "資料とソースを直接調べた結果で回答します。"),
    GRAPH_EMPTY_CODE: ("関係のつながりの情報がまだ作られていないため、資料とソースを直接調べて"
                       "回答します（管理者に『今すぐ更新』を依頼してください）。"),
}


def graph_degraded_notice(code: str | None) -> str:
    """縮退コード（閉集合）に対応する通知文言。未知・None は空文字（通知しない）。"""
    return GRAPH_DEGRADED_NOTICES.get(code or "", "")


# 思考ノード（agents.py に依存しない＝循環回避）

_seq = [0]


def _nid() -> str:
    _seq[0] += 1
    return f"as-{_seq[0]}"


def _clip(s, n: int) -> str:
    return str(s or "").strip()[:n]


def unknown_args(args, params: dict, prefix: str = "") -> list:
    """道具の型（`params["properties"]`）に無い引数名。配列の中のオブジェクトも型に沿って見る（`options[].lable` の形）。MCP の入口と、親側の質問の捕捉が同じ検査を使う。"""
    if not isinstance(args, dict):
        return []
    props = params.get("properties", {})
    bad = [prefix + k for k in args if k not in props]
    for k, v in args.items():
        sub = props.get(k) or {}
        if sub.get("type") == "object":
            bad += unknown_args(v, sub, f"{prefix}{k}.")
        elif sub.get("type") == "array" and isinstance(v, list) and (sub.get("items") or {}).get("type") == "object":
            for el in v:
                bad += unknown_args(el, sub["items"], f"{prefix}{k}[].")
    return sorted(set(bad))


def _question_from_args(args: dict) -> dict:
    """ask_user の tool args をフロントに出せる安全な質問イベントへ丸める。"""
    args = args or {}
    mode = args.get("mode") if args.get("mode") in ("single", "multiple") else "single"
    prompt = _clip(args.get("prompt"), 300) or "確認したいことがあります。"
    options = []
    for i, opt in enumerate((args.get("options") or [])[:8]):
        if not isinstance(opt, dict):
            continue
        label = _clip(opt.get("label"), 120)
        if not label:
            continue
        oid = _clip(opt.get("id") or opt.get("value") or label, 80) or f"opt-{i + 1}"
        options.append({"id": oid, "label": label, "description": _clip(opt.get("description"), 180)})
    if len(options) < 2:
        options = [{"id": "yes", "label": "はい", "description": ""},
                   {"id": "no", "label": "いいえ", "description": ""}]
    return {"type": "question", "interaction_id": _nid(), "mode": mode, "prompt": prompt,
            "options": options, "allow_free_text": bool(args.get("allow_free_text"))}


# search_truncated（利用統計「打ち切りの内訳」対象）: 検索系ツールが母集団の一部しか返さなかった呼び出し。`result["truncated"]` をそのまま数える（計測のみ・制限は変えない）。
_SEARCH_TRUNCATED_TOOLS = frozenset({
    "ripgrep_search", "es_search", "glob_search", "graph_neighbors", "graph_resolve", "graph_impact",
    "list_docs", "doc_outline", "name_lookup", "personal_search"})
# tool_result_clipped（同）: 1 件あたりのバイト予算で本文が切り詰められた呼び出し。判定キーは `text_truncated`（read_around/read_doc の逐次クリップ・ripgrep_search/es_search のヒット単位クリップ）と `byte_clipped`（`_finish_reader_result` の原本読取ツール・compare_documents の diff・doc_outline の見出し）。読取ツールの `truncated` は行数/ページ数の上限でも立つため使わない。
# ripgrep_search/es_search/doc_outline は `search_truncated` と `tool_result_clipped` が独立に起こりうる。graph_neighbors/list_docs は `search_truncated` のみで数える。
_BYTE_CLIP_TOOLS = frozenset({
    "read_around", "read_doc", "xlsx_sheets", "xlsx_range", "docx_paragraphs", "pptx_slides",
    "pdf_pages", "file_head", "compare_documents", "doc_outline", "ripgrep_search", "es_search", "name_lookup", "glob_search",
    "personal_read", "pdf_page_ocr", "pdf_bookmarks"})


def _post(url: str, headers: dict, body: dict, timeout: int = 90) -> dict:
    """HTTP POST(JSON)→JSON（共通層へ委譲・単発・リトライなし）。テストはこの関数を差し替える。
    同一プロバイダ内の限定リトライ（429・5xx・接続断のみ・別プロバイダへは切り替えない）は、呼び出し元（`openai_style` の `_send`）が本関数を物理送信のたびに 1 回ずつ呼んで組み立てる（呼び出し予算・usage 計測・stop_event・OpenAI 送信ガードの内側で「1 物理送信=1 消費」にするため）。
    """
    return llm.post_json(url, headers, body, timeout)


# トークン使用量の合算（ツールループの全ターン分）。生トークンだけを合算し、provider/model の付与は呼び元が行う。`final` イベントに `usage` を載せる（無ければ None）。
# `cache_write_tokens` は 0 から足し始め、1 回でもプロバイダが返さなければ None（不明）に倒して以後 None のまま（0 に丸めない）。
def _new_usage_acc() -> dict:
    return {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0,
            "cache_write_tokens": 0}


def _usage_or_none(acc: dict):
    return acc if any(acc.values()) else None


def _n(v) -> int:
    try:
        return max(int(v or 0), 0)
    except (ValueError, TypeError):
        return 0


def _acc_openai_usage(acc: dict, resp: dict, ollama: bool) -> None:
    u = (resp or {}).get("usage") or {}
    if ollama and not u:  # Ollama /api/chat（stream=false）はトップレベルの eval_count 系
        acc["input_tokens"] += _n(resp.get("prompt_eval_count"))
        acc["output_tokens"] += _n(resp.get("eval_count"))
        acc["cache_write_tokens"] = None
        return
    pd = u.get("prompt_tokens_details") or {}
    from . import metering
    acc["cache_write_tokens"] = metering.sum_cache_write(
        acc["cache_write_tokens"], metering.cache_write_from_usage(u, pd, u.get("input_tokens_details")))
    cd = u.get("completion_tokens_details") or {}
    acc["input_tokens"] += _n(u.get("prompt_tokens"))
    acc["cached_input_tokens"] += _n(pd.get("cached_tokens"))
    acc["output_tokens"] += _n(u.get("completion_tokens"))
    acc["reasoning_output_tokens"] += _n(cd.get("reasoning_tokens"))


# `es.base.available()` の接続タイムアウトと同じ桁数に揃える。不達時に lock を握ったまま待つ時間の上限でもあるため短く抑える（秒）。
_GRAPH_AVAILABLE_TIMEOUT = 1.0


def _graph_available() -> bool:
    """関係グラフ(Neo4j)ツール `graph_neighbors` を AI に提示するか。`es.base.available()` と対称に実接続を確認する（URI の有無だけでは Neo4j 未起動でも常に True になる・`health._ping_neo4j` と同じ接続確認）。"""
    try:
        from neo4j import GraphDatabase

        from .ingest import world_neo4j
        env = world_neo4j._env()
        with GraphDatabase.driver(env["uri"], auth=(env["user"], env["pw"]),
                                  connection_timeout=_GRAPH_AVAILABLE_TIMEOUT,
                                  connection_acquisition_timeout=_GRAPH_AVAILABLE_TIMEOUT) as driver:
            driver.verify_connectivity()
        return True
    except Exception:
        return False


_TOOLS_AVAILABILITY_TTL = 20.0
_tools_availability_locks = {key: threading.Lock() for key in ("fulltext", "graph")}
_tools_availability_cache: dict = {}


def _probe_tool(name, probe, force, call_start):
    """同じ経路への同時問い合わせは、待機中に完了した確認結果を共有する。"""
    with _tools_availability_locks[name]:
        cached = _tools_availability_cache.get(name)
        if not force and cached is not None:
            at, value = cached
            if at >= call_start or time.monotonic() - at < _TOOLS_AVAILABILITY_TTL:
                return value
        value = probe()
        _tools_availability_cache[name] = (time.monotonic(), value)
        return value


def tool_availability(force: bool = False, *, tools: dict | None = None) -> dict:
    """明示 OFF の経路には接続せず、残りの経路の可用性を受付と実行で共有する。"""
    start = time.monotonic()
    result = {"grep": True, "fulltext": False, "graph": False}
    probes = {name: probe for name, probe in (("fulltext", base.available), ("graph", _graph_available))
              if (tools or {}).get(name) is not False}
    if not force:
        for name in list(probes):
            cached = _tools_availability_cache.get(name)
            if cached is not None and start - cached[0] < _TOOLS_AVAILABILITY_TTL:
                result[name] = cached[1]
                del probes[name]
    if len(probes) == 2:
        with ThreadPoolExecutor(max_workers=1) as pool:
            es = pool.submit(_probe_tool, "fulltext", probes["fulltext"], force, start)
            result["graph"] = _probe_tool("graph", probes["graph"], force, start)
            result["fulltext"] = es.result()
    else:
        for name, probe in probes.items():
            result[name] = _probe_tool(name, probe, force, start)
    return result


def unavailable_explicit_tools(tools_raw: dict | None, availability: dict | None = None) -> list:
    """`tools_raw`（HTTP 入口の生値）のうち、明示的に `True` を指定したが実接続で到達不可なツール名（`tools_pref.TOOLS_PREF_KEYS` の正準順）。空リストは問題なし（省略/False のキーは可用分だけ黙って使う）。HTTP 入口（`routers/chat.py`）がこれで 422（ツール名つき）を返す。
    `availability`（省略可）: ターン先頭で 1 回計算した `tool_availability()` の snapshot。`routers/chat.py::_validate_tools_availability` は 422 判定と実行本体へ同じ snapshot を渡す（別々に呼ぶと TTL 境界で可用性が食い違い、明示 `graph:true` が 422 を素通りした直後にグラフが黙って無効化される）。
    """
    if not tools_raw:
        return []
    avail = availability if availability is not None else tool_availability()
    return [k for k in tools_pref_mod.TOOLS_PREF_KEYS
            if tools_raw.get(k) is True and not avail.get(k, True)]


# 調査予算（ターン数／呼び出し予算／1 応答あたりの調べる操作の回数）到達で打ち切られた 3 値。`providers/base.py::_agentic_run` が一般的な失敗から分離し、固定文言の headline と既存 Evidence Packet を最終 envelope に載せる根拠にする。値は `stop_kind._BUDGET_STOP_REASONS` が唯一の真実源（`web/chat/render.js::BUDGET_EXHAUSTED_STOP_REASONS` は表示側の別実装）。
_BUDGET_EXHAUSTED_STOP_REASONS = stop_kind._BUDGET_STOP_REASONS
def _openai_style_text(msg: dict) -> str:
    """OpenAI/Ollama 方言の `message` から表示すべき本文を取り出す。
    OpenAI の refusal 応答は `content=null`・`refusal="<理由>"`・`finish_reason="stop"` の形（エラーではない）。`content` が空/欠落なら `refusal` へフォールバックし、無ければ空文字列。
    """
    return (msg.get("content") or msg.get("refusal") or "").strip()


