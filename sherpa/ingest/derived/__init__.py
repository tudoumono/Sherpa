"""Office（OOXML）/PDF → 決定的 Markdown 変換と、派生物（人向け MD・IR・Evidence・rag）の生成・drift 判定の部品。

OOXML を直接パースする（Office/LibreOffice 非依存）。
- .docx/.xlsx: document-ir 経由で人間向け MD にする（`human_md.render_docx`/`render_xlsx`）。
- .pptx: スライド順にテキストを出す。
- .pdf: テキスト層を抽出する（バックエンド pdfium、無ければ pypdf）。到達不可なら None＝「未対応」。
- .doc/.xls/.ppt（旧バイナリ）: 直接は扱わず、legacy_backend で OOXML へ前段変換してから OOXML 経路へ委譲する（`arms/legacy_convert/`）。
決定的（タイムスタンプ等を出さない・順序安定）。壊れたファイル/非 OOXML は例外を握って None。LLM は使わない。
使う側は下位モジュールを import して属性で読む（`from sherpa.ingest.derived import publish`）。
設計: docs/design/rag.md「人向け MD と RAG 正本の作り分け（マージの実際）」
"""

__all__ = ["arms_state", "base", "conv_cache", "convert", "evidence_build", "human_refresh", "ocr_routes", "pdf_md", "plan",
           "pptx_md", "publish", "refresh", "sigs"]
