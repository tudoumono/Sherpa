"""標準調査のツール選択を補う。引数と実行処理は全モデルで共通。"""
from __future__ import annotations

from . import tool_names

PROFILE_ENV = "SHERPA_MCP_PROMPT_PROFILE"

# 各組は判断基準（GPT-6）、次の操作（ローカル）、共通の結果の読み方。
_GUIDES = {
    "list_docs": (
        "資料の母集団と件数を確定する台帳。本文の根拠は別に確認。",
        "資料一覧は path_prefix で絞り、docs の件数を count と照合。本文は別に読む。",
        "count は総数。truncated は next_offset → offset。partial は意味索引・関係に未収録。"
        "kind_unknown は state=unknown で中身を確認するまで種類や不存在を断定しない。after_ingest は取り込み後の追加。"),
    "folder_tree": (
        "探索範囲の選定に使う階層別件数。本文は含まない。",
        "フォルダを探す。path_prefix と depth で対象を絞り、資料一覧は list_docs で確認。",
        "truncated は depth を上げる。folders_truncated は next_offset → offset。partial・kind_unknown に注意。"),
    "glob_search": (
        "名前のパターンでパスだけ列挙。内容検索には不向き。",
        "ファイル名を pattern で探し、見つけたパスの本文を読む。",
        "大小文字を区別しない。x/** は x にも一致。count は総数。next_offset が null まで offset と generation で続行。"
        "世代不一致なら先頭から。partial_paths・kind_unknown は list_docs 同様に未確認。"),
    "name_lookup": (
        "宣言名・ファイル名・ビルド定義から実装の所在を特定。不在とする前に必ず照会。",
        "プログラム名を name に指定。見つからないと答える前に必ず引き、matches のソースを開く。",
        "candidates は未確認候補。name_ledger_empty は台帳未作成。truncated は next_offset → offset と generation を渡す。世代不一致は先頭から。"),
    "ripgrep_search": (
        "識別子や固有名の文字列検索。宣言・参照・条件分岐を本文で区別する。",
        "query に識別子を入れて検索。doc_id と line で read_around、長い行は read_doc に line・char を start_line・start_char として渡す。",
        "matched_docs は資料別件数。truncated は next_offset → offset。limit_reached は続きなし。"
        "text_truncated・section_truncated・file_truncated は部分結果。unreadable_files・unreadable_dirs・ocr_pending_docs・ocr_partial・ocr_hits_clipped は未確認。OCR は誤認識に注意。"),
    "es_search": (
        "規程・障害報告・設計など資料の全文と意味検索。実装と異なる用語、制約や反例を探す。",
        "資料を query で検索。実装の用語を業務語に言い換え、規程や過去の障害も探す。doc_id で本文を開く。",
        "ソースは対象外。mode は hybrid／keyword／vector。ID は exact（query 省略可）。keyword_match:false は語の一致なし。"
        "text_truncated は read_doc で確認。truncated は続きなし、path_prefix や条件を絞る。excluded_hits・ingest_time_text は原本確認。degrade_reason・es_query_failed の空結果から不在を断定しない。"),
    "doc_outline": (
        "長文の見出しと行番号から確認箇所を絞る。見出しだけで判断しない。",
        "doc_id で見出しを探し、その行を read_around で読む。",
        "見出しなしなら総行数のみ。file_truncated は総行数も不完全。truncated は続きなし。title_truncated は見出しの省略。"),
    "read_doc": (
        "連続した行の確認。長文は根拠の行から必要な区間を読む。",
        "doc_id と start_line で本文を読む。",
        "通常の続きは end_line+1。text_truncated で next_char があれば start_line=end_line・start_char=next_char。file_truncated では total_lines は下限。"),
    "read_around": (
        "ヒット前後の条件・例外を少量の行で検証する。",
        "検索結果の doc_id と line を渡す。window を狭く始め、前後の条件も確認。",
        "text_truncated は read_doc に next_line → start_line、next_char → start_char。file_truncated・line_overflowed は未読あり。window_clamped は窓制限、line_beyond_eof は末尾超過。"),
    "file_head": (
        "テキスト・コード原本の先頭確認専用。冒頭だけで役割を断定しない。",
        "テキスト・コード原本の先頭を max_bytes で絞って読む。実装箇所は read_around で確認。",
        "Office・PDF は対象外。truncated は先頭のみ。"),
    "graph_neighbors": (
        "別の観点や関連資料の発見に使う近傍。影響先の確定には graph_resolve → graph_impact。",
        "name で近傍を探す。edges の向きと mentions の資料を確認。影響調査は graph_resolve → graph_impact。",
        "DOCUMENTS・CORRESPONDS_TO・unverified は候補のみ。原本で確認。too_broad は path_prefix・kind で絞る。"
        "truncated は next_offset → offset。続きなし・coverage.complete=false・unresolved は未確認。"),
    "graph_resolve": (
        "影響調査の起点候補。同名を path・kind で区別し、曖昧なまま選ばない。",
        "name で起点候補を探し、path と kind で一致を確認する。",
        "選んだ canonical_id を graph_impact へ。count=null・coverage.complete=false は path_prefix 等で再検索。不在を断定しない。"),
    "graph_impact": (
        "構造上の依存を逆向きに追う。変更対象から影響先への経路と例外条件を原本で検証。",
        "graph_resolve の canonical_id を渡す。矢印を逆にたどり、route から edges の doc と line を開く。",
        "一覧は evidence_limit=0、根拠が要る対象だけ増やす。route は edges の番号。head は先頭のみ。conditional は条件付き。"
        "part は impact／flow／related_documents。flow_candidates と資料の言及は候補であり影響確定ではない。"
        "転送は transfer.complete。transfer.next_offset と初回の transfer.other_parts の続きも各 part で同条件の offset・generation を渡し total と照合。世代不一致は先頭から。"
        "探索は exploration.complete。false なら転送済みでも影響なしと断定不可。unresolved・item_slimmed・omitted は未確認。必要なら depth・path_prefix を調整。"),
    "xlsx_sheets": (
        "Excel 原本の対象シートと大きさを確認する。",
        "Excel 原本でシート名を選び、xlsx_range で必要な表だけ読む。",
        "hidden は非表示。dims_estimated は推定。truncated は未確認シートあり。"),
    "xlsx_range": (
        "Excel 原本で値と表示・式・結合を照合し、シートとセル範囲を示す。",
        "Excel 原本は sheet と range を小さく指定。引用にシート名とセル範囲を添える。",
        "truncated・byte_clipped・cols_clipped は next_range・next_cols_range を range に渡す。display は表示、hidden_rows・hidden_cols は非表示、merged は左上だけ値。数式の保存値なしに注意。"),
    "docx_paragraphs": (
        "Word 原本の段落や表を検証。引用は段落 i・見出し・表番号と行で示す。",
        "Word 原本は start・count で段落、table_start・table_row_start で表を分けて読み、位置を示す。",
        "初回窓にヘッダー・脚注など。unread_objects・row_truncated・*_unread・extras_clipped は未確認。"),
    "pptx_slides": (
        "PowerPoint 原本の本文・表・ノートを照合。根拠にスライド番号 no を示す。",
        "PowerPoint はコードを書かず pages（例 2-4）で原本の本文・表・ノートを読む。番号 no を引用。",
        "1回20枚まで。truncated・pages_remaining は続きあり。unread_shapes は未読、pages_ignored は指定を確認。"),
}

# 比較・確認・画像・個人領域は既存の条件付きの説明を引き継ぐ。
_HINTS = {
    "compare_documents": ("差分は検証の候補。両方の該当箇所を確かめる。", "先に対象の期とパスを決め、差分の前後を読む。"),
    "pdf_pages": ("引用するページの文字層を検証。", "pages で少数ずつ読む。"),
    "pdf_bookmarks": ("長文の候補ページを絞る。", "目次で対象を絞って pdf_pages を呼ぶ。"),
    "pdf_thumbnails": ("図の所在を絞る。", "縮小一覧でページを選び pdf_page_image で確認。"),
    "pdf_page_image": ("図の接続や配置の検証用。", "必要な page と region に限定する。"),
    "pdf_page_ocr": ("文字層のない箇所の手掛かり。", "スキャンの該当ページだけ読む。"),
    "ask_user": ("回答を左右する曖昧さが対象。", "確認IDの有無を先に確認。"),
    "personal_search": ("本人の選択した資料内で候補を絞る。", "terms を少数指定し hits の位置を確認。"),
    "personal_read": ("本人の選択した資料での裏取り用。", "対象の id と読みたい位置を指定する。"),
}


def descriptions(defs: list[dict], *, gpt6: bool, local: bool, standard: bool) -> list[dict]:
    """公開する定義だけに適用し、他のターンと共有する原型を変えない。"""
    result = []
    for entry in defs:
        name = entry["name"]
        desc = entry["description"]
        if standard and (local or gpt6):
            if name in _GUIDES:
                goal, steps, details = _GUIDES[name]
                desc = (steps if local else goal) + details
            elif name in _HINTS:
                desc = _HINTS[name][int(local)] + desc
        if name == "list_docs":
            desc += "読むときは各 rel_path を省略せず doc_id に渡す。"
            if any(d["name"] == "docx_paragraphs" for d in defs):
                desc += "Word の段落と表は docx_paragraphs で原本を確認。"
        entry = _without_unassigned_rerank(entry) if name == "es_search" else entry
        result.append(tool_names.qualify_descriptions({**entry, "description": desc}, local))
    return result


def _without_unassigned_rerank(entry: dict) -> dict:
    """再ランキングのモデルが割り当てられていなければ、使えない引数を一覧に出さない。"""
    from . import rerank
    if rerank.assigned():
        return entry
    schema = entry["inputSchema"]
    properties = {k: v for k, v in schema["properties"].items() if k != "rerank"}
    return {**entry, "inputSchema": {**schema, "properties": properties}}
