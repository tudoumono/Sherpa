"""Elasticsearch 連携の部品（共有 KB のみ・資料フォルダ単位の索引）。接続・索引の管理・断片の組み立て・送信・検索を下位モジュールに分けて持つ。
ベクトル＋BM25 を REST（urllib）で扱う。ES 未起動でも落ちない（best-effort）。個人文書は共有 index に書かない。
索引対象は `corpus_docs.world_documents` の文書（設計書／テキスト／ソース＋Office 派生 MD）。doc_id＝rel_path、`scopes`（祖先フォルダ prefix 群）で範囲フィルタする。
Office／PDF は `{rel}.rag.md`（RAG 正本）をアンカー分割した本文を索引ソースにする（`{rel}.rag_chunks.jsonl` は citation／locator を運ぶ証跡。`build.index_world`／`row_groups._validate_rag_chunks` 参照）。
使う側は下位モジュールを import して属性で読む（`from sherpa.es import search`）。
設計: docs/design/rag.md「ES 索引の構成」
"""

__all__ = ["base", "build", "checkpoints", "doc_chunks", "doc_replace", "embed_cache", "embed_early", "embed_keep", "freshness", "indices", "missing_vectors", "partial",
           "rag_chunks", "reading", "search"]
