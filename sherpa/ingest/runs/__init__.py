"""資料フォルダの取り込みの回（全体の取り込み・変更検知つきの更新・1 ファイルの変換し直し）を動かす部品（ライブ鏡）。

資料フォルダを1回スキャンし、台帳とグラフ（Neo4j）を現状に一致させる単一の経路:
① スキャン→アーカイブの展開先の差分同期→② 派生 MD→③ グラフ構築（`world_graph.build_world`）→④ 資料フォルダ単位のグラフ世代切替（`world_neo4j.load_world`）→
⑤ 台帳書込（`store.replace_documents`・グラフの置換が成功してから）→⑥ ES 索引→⑦ 仕上げ→ `ingest_runs` の終端記録。
使う側は下位モジュールを import して属性で読む（`from sherpa.ingest.runs import full_run`）。
設計: docs/design/rag.md「全体の流れ」
"""

__all__ = ["change_sync", "failed_list", "full_run", "graph_reflect", "ocr_catchup", "rag_rewrite", "reconvert_one", "stage_progress"]
