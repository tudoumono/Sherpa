"""Evidence IR と Context IR から、RAG 用 Markdown（rag.md）と構造 chunk を同時に生成する部品。

値や関係を LLM で言い換えず、`〈項目〉: 「値」` の key-value 形式で決定的に直列化する。
検索文章は文書・論理領域・業務 record key・field 名と値を中心にし、セル番地や bbox は citation metadata へ分離する。
record が文字数上限に収まる限り 1 chunk とし、超える場合だけ同じ record key を持つ field group へ分割する。
画像は実 asset への相対 Markdown 記法と、位置・未解釈状態の自然文を併記する。

RAG 正本は Markdown 側。各 chunk の本文直前に `<!-- chunk:{chunk_id} -->` のアンカー行を 1 行出し（`_markdown`）、
索引時（`es.row_groups._validate_rag_chunks`）はこのアンカーで Markdown を分割して ES 索引対象にする。
JSONL（`{rel}.rag_chunks.jsonl`）は citation・locator・隣接キー等の証跡サイドカー。chunk_id は
`_chunk_id_for_record` で JSONL とアンカーの双方が同じ式で計算するため、生成時点で 1:1 になる。
使う側は下位モジュールを import して属性で読む（`from sherpa.ingest.rag_render import api`）。
設計: docs/design/rag.md「チャンク化の考え方」
"""

__all__ = ["api", "base"]
