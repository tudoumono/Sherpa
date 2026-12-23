"""原本直読ツールの中核の部品（純関数・開いた binary file object を受け取るだけ・書き込みなし）。
Codex（MCP 経由）と API 経路の頭脳が同じ関数で Excel／Word／PowerPoint／PDF／テキスト・コードの中身を読む。
PDF のしおり（`pdf_outline`）は中身ではなく目次の情報で、PDF に書かれた順のまま返す。
使う側は下位モジュールを import して属性で読む（`from sherpa.original_read import xlsx`）。
設計: docs/design/codex.md「MCP の道具」

呼び出し元（`agentic_search.run_tool`）が doc_id→実パスの解決（封じ込め・秘匿名除外・範囲・層）と、
検査した実パスと開いた実体の一致確認（dev/ino 突合）を済ませた後の open 済みファイルをここへ渡す。
この部品は資料フォルダ・範囲・秘匿判定・path→fd の解決を知らない。

- サイズ上限はここで一括して見る（`SHERPA_DOC_READ_MAX_BYTES`・既定 50 MiB）。xlsx／docx／pptx は zip 展開後サイズも見る
  （`SHERPA_DOC_READ_MAX_UNZIP_BYTES`・既定 200 MiB）。例外は種別だけを残し、パス・内容はエラーにもログにも出さない。
- セル／段落／ページのテキストは「伏せ字（`clean`）→切り詰め」の順で処理する（先に切ると秘密パターンが断片化して検出をすり抜ける）。
  `clean` は呼び出し元が `agentic_search._redact` を渡す（省略時は無処理）。
- `clean` があれば `redact_keys.KeyBlockRedactor(clean)`（1 呼び出しで使い捨て）でラップし、原本どおりの並び（xlsx は行優先、
  docx は段落と表の本文出現順、pptx はスライド→shape 順、pdf はページ順、file_head は全文）で切り詰めより前に適用する。
  要求範囲が途中から始まる場合も、xlsx は 1 行目から・pptx／pdf は要求範囲の `_KEY_LOOKBACK_PAGES` 前から要求範囲の終わりまで辿って
  状態を確定し、出力だけを要求範囲に絞る（範囲より前で始まる鍵ブロックの漏れを防ぐ）。
- ファイルオブジェクトの所有権: 即時 reject（サイズ超過・zip 展開超過）の時だけここが close する。読み込みに進んだ場合
  （`_cached_load`）は、キャッシュ命中で不要になった今回分だけ close し、新規ロード分は読み込んだオブジェクトに所有権が移る
  （追い出し後も明示 close しない）。
"""

DIRECT_FORMATS = frozenset({".xls", ".xlsx", ".docx", ".pptx", ".pdf"})

__all__ = ["base", "diagram", "failures", "guard", "head", "legacy_excel", "office_lines", "page_spec", "pdf_outline", "pdf_text", "slides", "word", "xlsx"]
