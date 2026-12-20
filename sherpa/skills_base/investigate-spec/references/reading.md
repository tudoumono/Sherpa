# 条件が見えないときの確認点

利用できる道具だけを使い、結論に必要な範囲を確認する。

## Excel

- シートの `hidden`・`very_hidden`、範囲の `sheet_hidden`・`hidden_rows`・`hidden_cols` を確認。結合範囲 `merged` は左上の値を見出しと照合する。
- `rows` の実値と `display` の表示値を区別。未適用の `display_format`、数式の保存値なし（`formula_no_value`）、各検査の `unavailable` をゼロや空欄と決めない。
- `next_range` は下、`next_cols_range` は右。両方あるときは片方で終えず、続きの各範囲でも再確認する。`display_clipped` は範囲を狭めて再確認し、`cells_clipped` で欠けた文字は推測しない。

## Word

- 段落の `start`・`count` と表の取得は別。最初は開始位置をすべて 0 にして脚注・文末脚注、ヘッダー・フッター、テキストボックスを確認する。
- `total_tables` に対して21表目からは `table_start=20`。各表の `total_rows` と取得行を照合し、51行目からは対象表の `i` を `table_start` に指定し `table_row_start=50`。次の表群の先頭行に戻るときは行指定を 0 に戻す。
- 入れ子の表はセル内の行も読む。`nested_tables_clipped` や `unread_objects` が残るとき、条件がないとは断定しない。

## PowerPoint・PDF

- スライドの本文・グループ内の図形、表、ノートを照合。`pages_remaining` や省略があれば番号で続きを取る。`unread_shapes` の図は許可された画像で確認できない限り未確認。
- PDF の長いページはその1ページを指定し、`next_text_offset` を `text_offset` に渡す。本文の条件と図の分岐を照合し、OCR の型番・金額の誤読に注意。`low_confidence_lines` は採用外の行数、`inputs.done` が `total` 未満なら一部取得。

## ソース

`read_doc` の `next_char` は `start_line=end_line` と `start_char=next_char` で同じ行の続きを読む。
UTF-8・CP932・EUC-JP の判定に疑いがあれば識別子や周囲と照合する。`file_truncated` があれば、返された範囲だけでファイル全体の有無を判断しない。
