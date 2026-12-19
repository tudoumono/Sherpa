"""グラフ接続の設定を解決する。"""
import os


def default_neo4j_uri() -> str:
    """Neo4j 接続 URI。`NEO4J_URI` の明示が最優先、無ければ compose の公開ポート変数 `SHERPA_NEO4J_BOLT_PORT` に追随する。"""
    uri = os.environ.get("NEO4J_URI")
    if uri:
        return uri
    return f"bolt://localhost:{os.environ.get('SHERPA_NEO4J_BOLT_PORT') or '7687'}"


def _env():
    return dict(
        uri=default_neo4j_uri(),
        user=os.environ.get("NEO4J_USER", "neo4j"),
        pw=os.environ.get("NEO4J_PASSWORD", "sherpa_dev"),
    )
