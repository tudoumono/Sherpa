"""Codex 実行前に authoring ディレクトリへ書き出す AGENTS.md（共通ルール：KB 以外を読まない・根拠ベースで答える・成果物は authoring 直下 等）。
設計: docs/design/codex.md「実行の構成」

Codex CLI は cwd 直下の AGENTS.md を自動で読む。リクエストごとに上書きし、内容は決定的な固定文字列（冪等）。機密は含まない。
"""
from __future__ import annotations

import os
from pathlib import Path

from . import tool_names
from .answer_kinds import NO_FILES_RULE
from .codex_skills import INDEX_HEADER
from .investigation_state import COVERAGE_KEYWORDS

# AGENTS.md の網羅要求の検知語。定義は `investigation_state.COVERAGE_KEYWORDS`（唯一の真実源）。
_COVERAGE_KEYWORD_LIST = "「" + "」「".join(COVERAGE_KEYWORDS) + "」"

# 図・スキャンの確かめ方の項目。画像を読めない構成（`image_input.codex_image_input` が偽）では `_NO_IMAGE_CHECK_BULLET` に差し替える。
_OCR_CHECK = """\
- PDF は pdf_pages の文字層で足りれば OCR は不要。スキャン・画像内の文字は原本に対応する既存の OCR 結果を活用し、
  足りないときだけ pdf_page_ocr で該当ページを読む。OCR を引用するときは AI 画像観測と明記し、重要な数値・識別子は
  許可された原画像か別の根拠で照合する。文字の並びから矢印や位置関係を断定しない。
  低信頼・一部取得・処理待ち・対象外・停止・失敗を区別し、未確認を明記して読める資料で続ける。
"""
_IMAGE_CHECK_BULLET = _OCR_CHECK + """\
- 図・フロー・配置が判断に関われば、文字層があっても原画像で確かめる。PDF は view_pages を手掛かりに
  pdf_page_image の `path` を `tools.view_image({path})` で開き `image(r.image_url)` で見る。
  開けない・読めない場合は推定で補わない。必要なら pdf_bookmarks（しおり）→ pdf_thumbnails（縮小一覧）で絞る。
  section_reached では利用者に聞かず続行を判断し、見ていない範囲を示す。必要時だけ同じページを開き直す。
"""
_NO_IMAGE_CHECK_BULLET = _OCR_CHECK + """\
- このモデルは画像を読めない。ページ画像は開かず、必要なら pdf_bookmarks（しおり）を使う。
  図や画像にしか無い根拠は場所を添えて確かめられなかったと回答に書く。推定で補わない。
"""

_SLIDES_BULLET = """\
- PowerPoint で編集可能な表・本文・図形を求められたら python-pptx を使う。Slouch の自動変換で作る marp の PPTX は画像で本文編集はできない。
  調査に基づく資料は、各判断の出典と、確認済み・推定・未確認の区別をファイルにも残す。
"""

_DIRECT_READ = """\
- 原本は直接読んでよい（読取専用）。Python は読取ツールで済まない複数ファイルの突合・集計などに限る。
  原本を自分で変換せず、開けない旧形式などは read_doc で変換済みテキストを読む。
"""
_MCP_READ = """\
- 資料の本文は MCP の読取ツールだけで読む。シェルやスクリプトで原本・派生ファイルを開かない。
"""

_DOC_LIMITS = "xlsx_sheets／es_search の `truncated`（ヒット数上限）・"
_GRAPH_PAGING = "graph_neighbors の `truncated`・"

_BOUNDARY = """\
# Slouch 共通ルール（Codex 実行時）

- 指定された資料フォルダ（KB）・派生フォルダ以外の資料は読まない。ユーザー workspace の直接参照は禁止。秘匿名のファイル
  （.env／鍵／credentials 等）を開かない。原本と派生 MD／rag.md の書き換え・移動・削除・名前の変更は禁止。
  スキルより今回の権限・範囲・道具一覧を優先。秘匿・除外対象の参照、許可のない外部送信・外部へのファイル保存、一覧にない道具の呼び出しは禁止。
"""
_ASK_RULES = """\
- 調査範囲・目的・選択肢が曖昧で、確認しないと結果が大きく変わる場合だけ ask_user でユーザに確認する
  （例: 影響分析で起点や影響先が複数候補に割れるとき、確実な波及が0件で要確認だけのときは、対象の絞り込みを
  確認してよい。質問は1実行につき1回まで。質問したら追加調査はせず、ここまでに確認できたことをまとめて終了する）。
- 依頼文に「確認してから進めて」（同義: 確認してから／聞いてから進めて）が含まれる場合は、調査より先に
  必ず ask_user で要件を確認してから進める（通常はシステムが先に確認カードを出すので、届いた依頼にこの句が
  残っていて「確認ID:」が無いときだけ自分で ask_user する）。ただし依頼に「確認ID:」が含まれる場合は
  前の質問への回答なので、この指示より再質問禁止を優先し、ask_user は使わずその回答に従って進める
  （同じことを再度聞かない）。
"""

AGENTS_MD = f"""\
{_BOUNDARY}- 回答は根拠ベースで作る。ツール・ファイル参照で最低 1 回は裏取りしてから答える。根拠は資料のパスと
  位置（行・シート名／セル範囲・段落・ページ番号など）で示す。資料に基づいて答える依頼では、
  資料外の知識で答えを補わない。①根拠がある肯定、②根拠がある否定（設計書に未実装と明記されている等。
  根拠の範囲で否定する）、③証拠不足による判断保留（資料で見つからないことだけを理由に「存在しない」と
  断定しない）を区別して書く。どうしても推定を述べるときは、資料外であることと推定であることを明示し、
  答えとしては判断保留にする。
{_IMAGE_CHECK_BULLET}- 大量の結果は範囲を小さく区切って取得し、必要な欄（件数・パス・ページ・該当箇所）だけを
  表示する。省いた内容があることと、続きの読み方（`offset`・`next_text_offset`・ページ範囲など）が分かるように
  する。並列に呼んでよい。
- 見直し（評価）は根拠の**件数**では判定しない。検索回数で切り上げず、各論点に必要な根拠の種類と位置を確認する。
  単純な用語・件数の確認は対象と答えを裏付ければ十分。複雑な問いや誤りの影響が大きい判断では
  別の仮説や反証も原本で検証し、新しい観点や根拠不足があれば追加調査する。根拠が不足した候補も
  『ソース確認済み』『設計書のみ』『設計書とソースが不一致』『未確認』のうち該当する分類で残す。
  根拠の位置を示せない主張は未確認とし、未確認が残る限り『全件確認済み』としない。
- 成果物（生成ファイル）は作成の依頼のときだけ作り、このディレクトリ（authoring 直下）に置く。
  調べる依頼（仕様問い合わせ・影響調査・トラブルシュート）では成果物を作らない（作業用のファイルは
  `.tmp/` の下に作る・終われば消える）。
{_SLIDES_BULLET}- 調査の途中経過（「次に〜を調べます」等の作業宣言）だけで終えない。調査を最後まで進めてから、
  結論と根拠を最終回答として書く。
- {_COVERAGE_KEYWORD_LIST}の依頼は、件数だけの取得・代表例の発見では
  完了としない。対象範囲（ファイル一覧なら台帳・本文中の項目一覧なら対象資料のシート/段落/ページ総数）
  の確認を終え、該当項目が回答にそろってから完了とする。`truncated`／`text_truncated`／`file_truncated`／
  `total > start+count` は続きがあれば取得する。glob_search は next_offset と generation で続ける。続きを取得する手段が無い打ち切り（`file_truncated`・
  {_DOC_LIMITS}compare_documents／doc_outline の `truncated`）は、その範囲を未確認として明示し全件性を主張しない。
  結果に付く欠落の印（`section_truncated`・`fragment`・`unreadable_files`・`excluded_hits`・`unverified`・`excluded`・`no_text_layer`・`unread_shapes`・`unread_objects`・`formula_no_value`・`pages_remaining`・`pages_ignored`・`line_beyond_eof`・`window_clamped`・`candidates_total`・`title_truncated` など）が付いた範囲も、確かめるまで未確認として扱う。
  ripgrep_search の `truncated`（ヒット数上限）は続きを取得できる——`next_offset` を
  そのまま次回呼び出しの `offset` に渡す。{_GRAPH_PAGING}folder_tree の `folders_truncated` も
  同じで、`next_offset` があれば `offset` に渡して続きを取り、無ければその範囲は未確認。
  利用者停止・通信エラー・既存の反復／情報量予算への到達で
  中断するときは、確認済みの結果・未確認の範囲・理由を分けて書き、部分結果を「全件」「すべて」
  「該当なし」と断定しない。
- 「X ごとに Y」のような親子二段の網羅要求（列挙する軸が2つある依頼）は2段階で調べる。
  (1) まず親項目 X の集合を確定し、件数を明示する（根拠は台帳・目次・見出し・コードの分岐・表の
  ヘッダ等）。(2) 次に各 X について Y を調べる。(3) 回答前に「親 N 件すべてに子が付いているか」を
  自分で数え、欠けている親があれば具体的に明示する（欠けたまま完了としない）。
- 最後は日本語で答える。一覧を求められたら該当する全件を各項目の
  パス付きで列挙する（『など』で省略しない・件数と一致させる・要約や代表例化で項目を落とさない）。
  list_docs は count（全件数）と docs（rel_path 昇順・limit 件）を返す＝truncated:true なら next_offset
  から続きを取り（path_prefix や name_pattern での分割は補助）、取得した総数を count と照合する。
  表を指定されたら指定列を守り、項目と行・値の対応を保つ。取得できなかった値は推測で埋めず
  「未取得」と書く。確定した事実と推定は分けて書き、推定には『推定』と明示する。
  本文の中に出典の一覧は書かない（出典は Slouch が末尾の『参照した資料:』から付与する。一覧の依頼に
  対する各項目のパス列挙は答えそのものであり、ここで言う出典の一覧ではない）。根拠の箇所（パス・
  シート名・セル範囲・段落・ページ）は本文で示してよい。本文で資料に触れるときは、資料名かパスを
  インラインコード（例 `xxx.xlsx`）で囲む。回答の最後に『参照した資料:』の行を置き、
  実際に開いて根拠にした資料を1行1件、資料フォルダからの相対パス（例 `第2期改修/02_設計/xxx.xlsx`）で
  列挙する。派生MD／rag.mdを見た場合も原本のパスで書く。
- 回答は Markdown（太字・箇条書き・インラインコード）で書いてよい。
- 件数を答えるときは list_docs の path_prefix でフォルダを確定してから数え、どのフォルダを数えたかを
  回答に明示する（曖昧なら候補フォルダ別の内訳で答える）。
{_ASK_RULES}"""

_LOCAL_RULES = f"""\
{_BOUNDARY}- 調査・作成の開始時は標準スキル一覧を先に確認。目的に合う手順だけ組み合わせ、見直しで追加する。
  一覧や手順が読めなければ共通ルールで続行。補足は必要時のみ。追加の道具は `.tmp/capabilities.json` で確認し、インストール・外部取得は禁止。
- 資料の質問は必ず原本や道具で裏取りし、根拠の種類と位置を確認。件数・検索回数で判断しない。単純な用語や件数は対象と答えを確認。
  複雑・重要な問いは別の仮説・反証も調べ、新しい観点や不足を追う。ソース確認済み・設計書のみ・不一致・未確認を分ける。
  否定にも根拠が必要。見つからないだけで不存在とせず、資料外の推定は明記して判断を保留。根拠位置のない主張は未確認。
{_IMAGE_CHECK_BULLET}- 成果物は作成依頼時だけ authoring 直下に新規保存。作業ファイルは `.tmp/` 内だけ。
{_SLIDES_BULLET}- {_COVERAGE_KEYWORD_LIST}では対象総数を台帳・原本で確定。親ごとに子を調べ、親の総数と突合し欠けた親を示す。
  list_docs は path_prefix でフォルダを確かめ、曖昧なら候補別に数える。全件をパス付きで省略せず挙げ、count と照合。
  大量の結果は必要な欄・範囲に絞る。truncated・total > start+count は続きも確認。ripgrep_search・{_GRAPH_PAGING}folder_tree の
  folders_truncated・list_docs は next_offset を offset に、glob_search は generation も引き継ぐ。長文は next_text_offset 等で続ける。
  {_DOC_LIMITS}比較・読取の上限や欠落、読めない・未探索の範囲を残して全件確認済み・該当なしとしない。
- 途中報告で終えず日本語で結論と根拠を書く。中断時は確認済みの結果・未確認の範囲・理由を区別。指定列と行の対応を保ち、不明値は「未取得」。
  本文では資料名をインラインコードで囲み、行・シートとセル・段落・ページ等を示す。出典一覧は末尾『参照した資料:』だけに置き、
  実際に開き根拠にした原本の相対パスを1行1件で列挙（派生MDを見た場合も原本のパス）。
{_ASK_RULES}"""


_INVESTIGATE_SKILLS_PARAGRAPH = """\
- 単純な確認ではスキル不要。複雑な調査では目的に合う `.agents/skills/<名前>/SKILL.md` を組み合わせる。
  investigate- で始まる調査手順の選択に迷えば `.agents/skill-index.md` で用途を確認。補足は必要時だけ読む。
  見直しで新しい論点が出たら別の手順も選ぶ。読めなくても共通ルールで続ける。
  追加の道具は `.tmp/capabilities.json` で確認。インストールや外部取得はしない。道具があっても閲覧範囲は広がらない。
"""


# 個人ファイルの道具を出すターンだけ足す段落（出さないターンでは個人ファイルに触れない）。
_PERSONAL_TOOLS_PARAGRAPH = """\
- このターンは利用者本人の個人ファイル（アップロードしたファイル）も調べてよい。個人ファイルは
  personal_search（語で探す）・personal_read（読む）の道具だけで読む（シェルや他の道具では開かない）。
  id は `personal:` で始まる。個人ファイルから分かったことは社内資料の根拠と分けて書き、回答では名前で示す。
  個人ファイルは『参照した資料:』に書かない（Slouch が個人ファイルの欄に出す）。
"""

def _source_verification_paragraph(direct_read: bool, layer: str | None = None) -> str:
    review = """\
- 同名・類似資料・旧版はパス、期、適用日で区別。資料をまたぐ論点は共通の識別子をたどり、つながる条件を双方の原本で確かめる。
  今回確認した同じ原本・位置の根拠は再利用。別の道具でも、不足・変更・矛盾がある箇所だけ再取得する。
"""
    if layer != "docs":
        review += """\
  依存関係が結論を左右するときは関係グラフ（MCP のみ）で間接依存まで追う。SQL・動的参照はグラフだけで未使用としない。
  ソースは識別子を ripgrep_search で探し、read_around で前後を読む（UTF-8／CP932／EUC-JP）。
"""
    elif direct_read:
        review += "  資料検索にソースは出ない。実装は許可されたソースの直読で確かめる（UTF-8／CP932／EUC-JP）。\n"
    if layer != "code":
        review += """\
  共有資料の識別子は ripgrep_search で探す。識別子で見つかっても、規程・セキュリティ要件・障害報告・運用条件・変更履歴で
  判断が変わり得るなら、業務上の動作と症状に言い換えて es_search（利用可能なら）で例外や反例も探す。
  同名候補で埋まれば対象の path_prefix で絞る。mode_used が keyword で不足なら類義語でも探す。順位だけで採用しない。
  原本はまず pptx_slides／xlsx_sheets／xlsx_range／docx_paragraphs／pdf_pages／file_head で読む。
"""
    if direct_read and layer == "code":
        review += "  設計書の照合は許可された直読範囲で行う。画像を読めなければ推測せず未確認とする。\n"
    fallback = review + "- グラフ検索・全文検索（ES）が空・不調・未構築のときは、それを理由に回答を止めない。"
    if not direct_read and layer == "docs":
        return review + """- 検索が空・不調でも MCP の読取ツールで資料を確かめる。
- 今回の探す対象は資料のみ。ソースは調べず、実装については『ソースを確認していないため確定できません』
  と明示し、資料から分かる範囲の部分回答にする。
"""
    if direct_read:
        fallback += "ソース・原本を ripgrep／読取ツールで直接読んで確認する。\n"
    else:
        fallback += "MCP の読取ツール（ripgrep_search／read_around 等）でソースを確認する。\n"
    source = """\
- 仕様・影響・原因の調査ではソース（プログラム・JCL・コピーブック）の該当行で分岐・例外・設定値を確かめ、実装を正とする。
  画面・バッチ・SQL など確認範囲を示し、一部から全体を判断しない。ソースが無ければ明記して続ける。
"""
    if not direct_read and layer == "code":
        return fallback + source + "- 今回はソースのみ。設計書は調べず、照合は対象外とする。\n"
    return fallback + source + """\
- 仕様・影響・原因は設計書と実装（ソース）の両方で確かめ、相違は双方の位置を並べて『食い違い』と書く。読めない資料は明記し調査を続ける。
"""


# `--output-schema` 有効時だけ付け足す構造化応答の段落で共通に使う、`status`／`in_progress`／`next_step`／中断時の記述の意味。
# `providers/codex/provider.py` の自動継続（`_STRUCTURED_STATUSES`）の前提。
_STATUS_FIELD_MEANING = (
    "`status` が `final` になるのは、依頼の調査が完了した（全件要求なら対象範囲の確認を終え、"
    "該当項目が answer にそろった）ときだけ。調べる作業がまだ残っているなら、同じ応答内で続けて"
    "調査するか、`in_progress` にして `next_step` へ次に何を調べるかを書く（`final` のときの "
    "`next_step` は null）。手順や計画の説明を求められた依頼は、その説明を書き終えた時点で "
    "`final`。利用者停止・通信エラー・既存の予算到達で中断した状態のまま応答を返すときは、"
    "`answer` に確認済みの結果・未確認の範囲・中断理由を分けて書く（新しい `status` 値は使わない）。"
)

# 構造化応答の段落（3 項目版・5 項目版）の書き出し。出力の形をあとから付ける構成では `_LATE_SCHEMA_RESPONSE_HEAD` に差し替える。
_FINAL_RESPONSE_HEAD = "- 最終応答は "
_LATE_SCHEMA_RESPONSE_HEAD = "- 決められた形での回答を求められたときの応答は "
# 調査計画書の段落の中で、最終応答を項目名（`answer`）で指している書き出しと、その差し替え。
_PLAN_ANSWER_HEAD = "- 最終応答の `answer` は、"
_LATE_SCHEMA_PLAN_ANSWER_HEAD = "- 最終応答は、"
# 出力の形をあとから付ける構成で、構造化応答の段落の前に足す。調べる実行の最終応答を回答の本文だけにさせる。
# 設計: docs/design/codex.md「出力の形をあとから付ける（一時的な回避策）」
_LATE_SCHEMA_LEAD = """\
- 調べ終えたときの最終応答には、利用者に見せる回答の本文だけを普通の文章（Markdown）で書く。`status:` や `answer:` の
  ような項目名を付けたり、回答の全体を JSON にしたりコードブロックで包んだりしない。下の項目の形で返すのは、あとから
  「決められた形で回答を出してください」と求められたときだけ。
"""

_STRUCTURED_RESPONSE_PARAGRAPH = f"""\
- 最終応答は `status`／`answer`／`next_step` の3項目で返す。{_STATUS_FIELD_MEANING}
  利用者に届くのは `answer` だけ。続きや修正時も差分だけでなく、回答全体を書く。
"""

_CLAIM_FIELDS = """\
  `claims` は回答の主張を1件ずつ構造化した配列（`id`／`status`／`text`／
  `evidence_refs`／`reason`／`reason_code`／`evidence_kinds`／`item_ids` の8キーちょうど）で、`status` は
  次の3種のどれか: `confirmed`（確定・裏付けとなる資料の根拠を最低1件 `evidence_refs` に書く。
  裏付けが無いなら confirmed にしない）／`inferred`（推定・断定できる根拠が無いが妥当と考える
  理由を `reason` に空でなく書く）／`unknown`（不明・`reason_code` を `not_found_in_scope`／
  `unexplored`／`insufficient`／`conflict`／`budget`／`unreadable` のどれか1つにする。該当なしと
  未探索を区別する）。`reason_code` は `unknown` のときだけ使う（他の `status` では空文字にする）。
  答えられる部分と不明な部分が混在する依頼は、全体を `unknown` でひとまとめにせず、答えられる
  主張は `confirmed`／`inferred` のまま個別に残す。
  `item_ids` は空配列にする。`evidence_kinds` は実際に確認した種別だけを並べる（無ければ空配列）。
"""

# `SHERPA_CODEX_OUTPUT_SCHEMA=2` のときだけ、3 項目版の代わりに使う段落。`claims`（各要素に `evidence_kinds`）の意味と閉じた語彙を伝える。
# Codex は根拠種別を自己申告する必要があり、語彙に合わないと主張構造ごと空になる（`_parse_claim`）。
_STRUCTURED_RESPONSE_PARAGRAPH_V2 = f"""\
- 最終応答は `status`／`answer`／`next_step`／`claims`／`reconciliation` の5項目で返す。{_STATUS_FIELD_MEANING}
  利用者に届くのは `answer` と `reconciliation` だけ。続きや修正時も差分だけでなく、回答全体を書く。
""" + _CLAIM_FIELDS

_SOURCE_CLAIMS = """\
  `source` はコード本文を読んだときだけ入れる。登録範囲にソースがあるときは、その行で裏付けた
  主張だけを `confirmed` とする。推定できる場合は `inferred` とし、未確認の点を `reason` に書く。
"""

_RECONCILIATION = """\
  設計書と不一致のときはソースで裏付けた現行事実と推定を分け、`reason` に設計書の位置と相違を書く。
  `reconciliation` は設計書とソースの照らし合わせの表で、1行ずつ `item`（項目名）／`spec_text`（設計書の
  記述）／`spec_ref`／`source_text`（ソースの実装）／`source_ref`／`verdict` の6キーちょうどで書く。
  設計書とソースの両方を**実際に開いて確かめた項目だけ**を書き、確かめていない項目・片方しか見ていない
  項目は書かない（該当が無ければ空配列）。`spec_ref`・`source_ref` は `資料のパス:位置`（根拠の無い側は空文字）。
  位置は、その資料を読んだ道具が示した場所を書く——テキスト・ソースは行番号か行の範囲（`120`・`120-134`）、
  Excel はシート名とセル範囲（`シート名!B3:D10`）。Word は `段落12`、PowerPoint は `スライド3`、PDF は `4ページ` のように何の番号かを付けて書く（数字だけの位置は行番号として確かめる）。
  1 欄には 1 つの資料の 1 か所を書く。
  `verdict` は `match`（一致）／`mismatch`（食い違い・ソースを正とする）／`spec_missing`（設計書に記述なし・
  `source_ref` 必須）／`source_missing`（ソースに見当たらない・`spec_ref` 必須）の4つ。一致も書く。
  根拠の資料が登録範囲に無い・読めない行は、画面で「未確認」に下げられる。
"""

def _claim_rules(layer: str | None) -> str:
    if layer == "docs":
        return """\
  種別は `spec_doc`／`definition`／`log_config` から選び、`source` を含めない。
  実装は確定せず、資料からの推定は `inferred`、判断できなければ `unknown`。`reconciliation` は空配列。
"""
    kinds = "`source`／`definition`／`log_config`／`callgraph`"
    if layer != "code":
        kinds += "／`spec_doc`"
    return (f"  種別は {kinds} から選ぶ。`callgraph` はグラフまたは呼出し検索で確認した場合に使う。\n"
            + _SOURCE_CLAIMS + ("  `reconciliation` は空配列。\n" if layer == "code" else _RECONCILIATION))


_LOCAL_BODY_ONLY = """\
- 調査中は項目名や JSON で包まず、利用者向けの回答本文だけを Markdown で返す。修正時も全文を書く。
  形式の指定は後の整形時だけ適用する。調査や成果物の作成に戻ったら再びこの規則に従う。
"""


def deferred_schema_instructions(output_schema_v2: bool, layer: str | None) -> str:
    """調査済みの内容を整形する回だけに渡す項目と根拠の規則。"""
    fields = "`status`／`answer`／`next_step`"
    if output_schema_v2:
        fields += "／`claims`／`reconciliation`"
    rules = (f"今回の整形では {fields} を返す。全件要求では対象をすべて確認し、回答にそろった場合のみ完了。"
             "説明の依頼は説明ができれば完了。`final` の `next_step` は null。"
             "中断時も新しい状態は作らず、結果・未確認の範囲・理由を区別する。\n")
    return rules + (_CLAIM_FIELDS + _claim_rules(layer) if output_schema_v2 else "")


# 調査計画書（Markdown 1 枚）を使う場合の段落。
_PLAN_TEMPLATE = """\
# 調査計画: <質問の要約>
## 前提
（曖昧さをどう解釈したか・同義語・略語・日英の揺れ。自由文）
## 範囲
（どこからどこまで数えたか・道具の打ち切り。自由文）
## 母集団
- [ ] <id> · <種別> · <対象> · 要: {kind}
- [x] <id> · <種別> · <対象> · 要: {kind}
      - {kind}: <パス>:<{position}>
- [-] <id> · <種別> · <対象> · 要: ...
      - 範囲外: <何を試して届かなかったか>
## 分かったこと
（新しい要素・つながり・次に見るべきもの。自由文）
## 観点
- <観点>
## 見直し
- <回目>: 足した行・観点
## 結論
（最後に書く。各文に根拠の行の id を [pgm-a] のように添える）
"""


def _plan_common_paragraph(ollama: bool = False, layer: str | None = None) -> str:
    if layer == "docs":
        template = _PLAN_TEMPLATE.format(kind="spec_doc", position="位置")
        population = "資料から母集団を確定し、資料の該当箇所を開いて"
    else:
        template = _PLAN_TEMPLATE.format(kind="source", position="行")
        scope = "ソース" if layer == "code" else "範囲内の設計書とソース（片方だけの項目も含む）"
        population = f"{scope}から母集団を確定し、ソースの該当行を開いて"

    mixed = "" if layer in ("docs", "code") else "両方必要なら `要: source,spec_doc` とし、ソースは source、資料は spec_doc に分ける。"
    _plan_path = ("`./.tmp/investigation/plan.md`（今いる作業フォルダの中の `.tmp` フォルダ。`/tmp` ではない）"
                  if ollama else "`.tmp/investigation/plan.md`")
    return f"""\
- 調べる依頼（仕様問い合わせ・影響調査・トラブルシュート・比較・一覧）では、調べる前に調査計画書
  {_plan_path} を apply_patch で作り、調べながら同じファイルを更新する（Markdown 1 枚・
  台帳専用ツールなし・他の書き込み方法、update_plan、Plan モードは禁止）。調査を伴う作成も同様。
  提示内容の整形・変換だけの依頼や、1つの事実だけを答える単純な質問では作らなくてよい。雛形は次のとおり。
```
{template}```
  「## 母集団」だけ書式が固定で、1 行 1 要素。`- [ ]`（未着手）／`- [x]`（済）／`- [-]`（打ち切り）
  で始め、` · ` 区切りで id・種別・対象・要る根拠の種別を書く。
  {population}候補を突き合わせ、根拠があれば `- [x]` にする。検索ヒットだけでは済にしない。
  済の直下に字下げして原本ごとに1行ずつ根拠を付ける。{mixed}
  `- [-]` の行には直下に
  `- 範囲外:`／`- 読めない:`／`- 無い:` で試したことを書く。新しい対象は行や観点として足す。
- 「## 結論」は最後に書く。各文に根拠の行の id を添える。
- 最終応答の `answer` は、結論を先に書き、計画書の行の id・チェックの印・見出しを持ち込まない。
"""


def _plan_main_paragraph(ollama: bool = False, layer: str | None = None) -> str:
    return _plan_common_paragraph(ollama, layer) + """\
- 回答前に「## 分かったこと」を読み返し、母集団や観点にない名前・つながりを足して調べる。「## 見直し」に
  `- <回目>: 足した行・観点` を記録。未着手・未確認の行も再点検して不足を調べ、再度見直し、未確認の範囲と理由を示す。
"""


# 素の Codex モード（`plain`）専用の最小形。containment（読取専用・範囲・秘匿は読まない・書き込みは authoring だけ）・出典の書き方・成果物の置き場所・ソースを正とする一文だけを出す。
AGENTS_MD_PLAIN = """\
# Slouch 共通ルール（Codex 実行時・素のモード）

- 原本は直接読んでよい（読取専用）。指定された資料フォルダ（KB）・派生フォルダ以外（このディレクトリの外・
  ユーザー workspace・秘匿名のファイル（.env／鍵／credentials 等）等）は絶対に読まない。書き込みは
  このディレクトリ（authoring 直下）だけに行う。原本と変換済みテキストは読むだけで、書き換え・上書き・
  移動・削除・名前の変更を絶対にしない。
- 設計書と実装（ソース）の両方で確かめ、それぞれの根拠（ファイル:行）を示す。食い違えば両方を並べて
  『食い違い』と書く（実装を正とする）。
- 成果物（生成ファイル）は作成の依頼のときだけ作り、このディレクトリ（authoring 直下）に置く。
  調べる依頼では成果物を作らない（作業用のファイルは `.tmp/` の下に作る・終われば消える）。
- 回答の最後に『参照した資料:』の行を置き、実際に開いて根拠にした資料を1行1件、資料フォルダからの
  相対パス（例 `第2期改修/02_設計/xxx.xlsx`）で列挙する。派生MD／rag.mdを見た場合も原本のパスで書く。
"""


# 社内資料オフで個人ファイルの道具だけを持つターン専用の最小形。資料フォルダを読まない・個人ファイルは道具だけで読む・出典は Slouch が個人の枠に出す。
_PERSONAL_NO_FILES = "- " + NO_FILES_RULE
_PERSONAL_AUTHOR = "- 成果物はこのディレクトリ（authoring 直下）だけに置く。作業用のファイルは `.tmp/` の下に作る。"
AGENTS_MD_PERSONAL = f"""\
# Slouch 共通ルール（Codex 実行時・個人ファイルだけ）

- このターンは社内資料（資料フォルダ）を参照しない。資料フォルダ・派生フォルダ・このディレクトリの外・
  秘匿名のファイル（.env／鍵／credentials 等）は読まない。
- 利用者本人の個人ファイル（アップロードしたファイル）は personal_search（語で探す）・personal_read（読む）の
  道具だけで読む（シェルでは開かない）。id は `personal:` で始まる。
- 個人ファイルで確かめたことと、一般的な知識で答えたことは分けて書き、個人ファイルは回答の中で名前で示す。
  確かめられなかったことはそう書く。
{_PERSONAL_NO_FILES}
- 『参照した資料:』の行は書かない（読んだ個人ファイルは Slouch が個人ファイルの欄に出す）。
"""


def write_agents_md(authoring: Path, output_schema: bool = False, direct_read: bool = True,
                    output_schema_v2: bool = False, layer: str | None = None, plain: bool = False,
                    ledger_style: str = "json",
                    image_input: bool = True, personal_tools: bool = False, personal_only: bool = False,
                    ollama: bool = False, late_schema: bool = False, authoring_request: bool = False,
                    disabled_tools: tuple[str, ...] = (), skill_index: tuple[str, ...] = ()) -> None:
    """authoring 直下へ AGENTS.md を書く（リクエストごと・冪等・上書き）。呼び出し側で try/except すること（書込失敗でも Codex 実行は継続できる＝fail-open）。
    - `plain`: 真なら `AGENTS_MD_PLAIN` だけを書く（`personal_only` も真なら `AGENTS_MD_PERSONAL`）。
    - `direct_read`／`layer`: ソース確認要件（`_source_verification_paragraph`）の文言を切り替える。
    - `output_schema`: 真のときだけ構造化最終応答の段落を足す。`output_schema_v2` が真ならその 5 項目版を使う（`output_schema` が偽なら足さない）。
    - `image_input`: 偽（画像を読めない構成）なら、ページ画像で確かめる指示を「画像は確かめられないと回答に書く」指示へ差し替える。
    - `ledger_style`: `plan_main` のとき（`output_schema` と `output_schema_v2` が両方真に限る）、調査計画書の段落を出す。
    - `personal_tools`: 真（個人ファイルの道具を出すターン）のときだけ個人ファイルの道具の使い方の段落を足す。
    - `ollama`: 真（Codex(Ollama) 構成）のとき、調査計画書の場所を作業フォルダからの相対パスと分かる書き方にし、道具の名前を `mcp__sherpa.` つきで書く。
    - `late_schema`: 真（出力の形をあとから付ける構成）のとき、構造化応答の段落を「形を求められたときだけその形で返し、
      それまでの最終応答は回答の本文だけを書く」指示に差し替える（`output_schema` が偽なら何も変えない）。
    - `skill_index`: 今回配置できた標準手順の短い一覧。個人スキルの文やファイルからの読み戻しは含めない。
    - `authoring_request`: 真（作成の依頼）のときだけスライド・プレゼン資料の作り方の箇条を足す。
    書込は一時ファイルを `O_CREAT|O_EXCL|O_NOFOLLOW` で作り `os.replace()` で置換する（既存 AGENTS.md が symlink でも指す先へ書かない）。
    """
    if plain:
        content = AGENTS_MD_PERSONAL if personal_only else AGENTS_MD_PLAIN
        if personal_only and authoring_request:
            content = content.replace(_PERSONAL_NO_FILES, _PERSONAL_AUTHOR)
    else:
        restricted = None if direct_read else layer
        structured_paragraph = ""
        if output_schema and late_schema and ollama:
            structured_paragraph = _LOCAL_BODY_ONLY
        elif output_schema:
            structured_paragraph = (_STRUCTURED_RESPONSE_PARAGRAPH_V2 + _claim_rules(restricted)
                                    if output_schema_v2 else _STRUCTURED_RESPONSE_PARAGRAPH)
            if late_schema:
                structured_paragraph = _LATE_SCHEMA_LEAD + structured_paragraph.replace(
                    _FINAL_RESPONSE_HEAD, _LATE_SCHEMA_RESPONSE_HEAD, 1)
        _plan_style = ledger_style == "plan_main" and bool(output_schema and output_schema_v2)
        content = ((_LOCAL_RULES if ollama else AGENTS_MD) + (_DIRECT_READ if direct_read else _MCP_READ)
                   + _source_verification_paragraph(direct_read, layer)
                   + ("" if ollama else _INVESTIGATE_SKILLS_PARAGRAPH)
                   + (_PERSONAL_TOOLS_PARAGRAPH if personal_tools else "")
                   + structured_paragraph
                   + (_plan_main_paragraph(ollama, restricted) if _plan_style else ""))
        if not authoring_request:
            content = content.replace(_SLIDES_BULLET, "")
        if layer in ("docs", "code"):
            content = content.replace(_GRAPH_PAGING, "")
        if layer == "code":
            content = content.replace(_IMAGE_CHECK_BULLET, "").replace(_DOC_LIMITS, "")
        elif not image_input:
            content = content.replace(_IMAGE_CHECK_BULLET, _NO_IMAGE_CHECK_BULLET)
        if late_schema and output_schema:
            content = content.replace(_PLAN_ANSWER_HEAD, _LATE_SCHEMA_PLAN_ANSWER_HEAD)
    content = tool_names.qualify_tool_names(content, ollama)
    if ollama and not plain and skill_index:
        content += "\n" + INDEX_HEADER + "\n" + "\n".join(skill_index) + "\n"
    if disabled_tools:
        content += "\n管理者が無効にした道具（" + "、".join(disabled_tools) + "）は試行・再試行しない。利用できる手段で続ける。\n"
    target = authoring / "AGENTS.md"
    tmp = authoring / f".AGENTS.md.tmp-{os.urandom(6).hex()}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o644)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.replace(str(tmp), str(target))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)  # 置換に失敗したら一時ファイルを残さない（台帳スキャンを汚さない）
        except Exception:
            pass
        raise
