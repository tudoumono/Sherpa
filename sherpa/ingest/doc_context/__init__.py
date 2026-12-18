"""Evidence IR から検索用の文書・領域・record 文脈（Context IR）を決定的に組み立てる部品。

Evidence IR（原値と原本位置の証拠）は変更しない。XLSX は横方向の結合見出しで論理領域を分け、
DOCX は見出し階層と表境界、PPTX は slide と graphicFrame 境界を保つ。領域ごとに header row・header path・
業務 record key を推定し、曖昧な小表は header を断定せず ``coordinate_fallback`` へ縮退する。
Context IR が持つのは領域定義と row 単位の record metadata だけで、field 本体は renderer が Evidence element を参照する。
使う側は下位モジュールを import して属性で読む（`from sherpa.ingest.doc_context import storage`）。
設計: docs/design/rag.md「人向け MD と RAG 正本の作り分け（マージの実際）」
"""

__all__ = ["assemble", "core", "header_rows", "id_mentions", "model", "storage"]
