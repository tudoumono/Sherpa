"""索引に刻む署名と、張り直しが要るかの判定（`needs_reindex`）。"""
from __future__ import annotations

from .. import embeddings, worlds
from ..ingest.analyzers import registry as analyzer_registry
from .. import es_publish
from ..store import replace_rows
from ..store.replace_rows import ReplaceRow
from . import base, indices, doc_chunks


ES_MAPPING_VERSION = "15"  # マッピング／チャンクメタの版。上げると次回 sync で全資料フォルダが自動 reindex する（`needs_reindex` 参照）
# reindex のとき埋め込みはキャッシュから再利用される。


def _arms_config_sig() -> str | None:
    """今の変換アームの構成署名（`derived.arms_state._current_arms_sig()`）。取得失敗は None（fail-safe）。
    `needs_reindex` の drift 判定に使う（アーム構成が変わっても `content_sig` は変わらないため、この署名で派生 MD の中身の古さを検知する）。
    """
    try:
        from ..ingest.derived import arms_state
        return arms_state._current_arms_sig()
    except Exception:
        return None


def _analyzer_config_sig() -> str:
    """コード解析アナライザの有効構成署名（`analyzer_registry.config_signature()`）を文字列化する。
    `needs_reindex` の drift 判定に使い、アナライザ構成の変更で `branch` が古くなった索引を `content_sig` 比較に頼らず独立に検知する。
    `_meta` は JSON 往復でタプルが配列になるため、`repr()` で文字列に固定してから保存・比較する。
    """
    return repr(analyzer_registry.config_signature())


# pending（ES がまだ現行版へ追随できていない）を表す明示センチネル（meta のフィールド欠落・旧索引の None と区別するため）
_HUMAN_MD_PENDING_SENTINEL = "pending"


def _human_md_config_sig(world: str) -> str | None:
    """人間向け MD（`human_md`）レンダラ／抽出器の今の版（世界がその版まで ES 索引に反映できているかの判定込み）。
    RAG_ES に関わらず常に評価する（rag_chunks が無効な文書は 40 行チャンクへ縮退し、その実体は `iter_world_documents(include_rag=True)` が返す `md_path`＝rag.md があればそれ、無ければ legacy `{rel}.md`）。
    pending（資料フォルダ単位のホールドバック）はセンチネル文字列を返す。次のどちらかが True の間は `_HUMAN_MD_PENDING_SENTINEL`（"pending"）を返し続ける。
    (a) `derived.human_refresh.human_md_sig_drift`＝render 側が現行版に追随できていない rel が残っている。
    (b) `derived.sigs.human_md_es_sig_drift`＝ES がこの版までの bulk 成功をまだ確定できていない（`.human_md_es_sig` マーカー）。
    bulk の成否は `worker` が確認した後に `derived.sigs.confirm_human_md_es_sig` でマーカーを確定する。pending を `None` で返すと meta 未設定の旧索引と区別できないため、センチネルを使う。
    ES meta には pending を書かず、センチネルのとき `index_world` は meta の `human_md_sig` を `None` にする（確定した版だけを meta に書く）。
    再索引は資料フォルダ単位（per-document の reindex は無い）。取得失敗（例外）は pending ではなく `None`（無闇な reindex ループを起こさない）。
    """
    try:
        from ..ingest.derived import sigs, human_refresh
        wd = worlds.world_dir(world)
        dmd = worlds.derived_md_dir(world)
        if wd and dmd.exists() and (
                human_refresh.human_md_sig_drift(wd, dmd, world=world) or sigs.human_md_es_sig_drift(dmd)):
            return _HUMAN_MD_PENDING_SENTINEL
        return sigs._current_human_md_sig()
    except Exception:
        return None


def _human_md_render_sig(world: str) -> str | None:
    """人向け MD の今の版。描き直しが追いついていない文書があれば `_HUMAN_MD_PENDING_SENTINEL`。取得失敗は None。
    ES の反映の印（`.human_md_es_sig`）は見ない（派生を作り直すたびに無くなり、ES の更新が成功した後に確定し直す印のため）。
    """
    try:
        from ..ingest.derived import sigs, human_refresh
        wd = worlds.world_dir(world)
        dmd = worlds.derived_md_dir(world)
        if wd and dmd.exists() and human_refresh.human_md_sig_drift(wd, dmd, world=world):
            return _HUMAN_MD_PENDING_SENTINEL
        return sigs._current_human_md_sig()
    except Exception:
        return None


def confirm_human_md_meta(world: str) -> bool:
    """既存索引の `_meta.human_md_sig` を確定値へ書き直す（Put Mapping API で `_meta` だけを更新する）。
    `index_world()` の `ensure_index()` は pending 中なら meta に `None` を書く。bulk 成功後に `runs.es_step.index_world_with_human_md_holdback` がマーカーを確定したら、ここで meta も現行署名へ書き直す（直さないと毎 sync 無駄な再索引を繰り返す）。
    既存の `_meta` は読み直して保持し、`human_md_sig` だけ上書きする。索引が無い・到達不可・まだ pending なら False。
    """
    sig = _human_md_config_sig(world)
    if sig is None or sig == _HUMAN_MD_PENDING_SENTINEL:
        return False
    existing = indices._index_meta(world)
    if existing is None:  # GET 失敗＝既存 meta を消して PUT しない（次回 sync が再試行）
        base._log.warning("es_index: human_md_sig 確定前の meta 取得に失敗しました（次回 sync で再試行）: world=%s", world)
        return False
    try:
        meta = dict(existing)
        meta["human_md_sig"] = sig
        base._req("PUT", f"/{base._index(world)}/_mapping", {"_meta": meta})
        return True
    except Exception:
        return False


def _confirm_content_sig(world: str, content_sig, idx: str | None = None, *, row: ReplaceRow) -> str | None:
    """bulk が全バッチ成功した後（エイリアスの付け替えの前）に、新しい物理索引 `idx` の `_meta.content_sig`・`_meta.doc_count` を 1 回の read-modify-write で書く（Put Mapping API で `_meta` だけ更新）。
    `doc_count` は ES 側の実件数（`count(world)`）で、`needs_reindex` の実件数照合に使う。content_sig と同じ書き込みにまとめ、件数取得か書き込みに失敗したら、切り替えを止めるため失敗の理由を返す。
    """
    if not content_sig:
        return None
    n = indices.count(world) if idx is None else indices.count(world, idx)
    if n is None:
        return "count_failed"
    existing = indices._index_meta(world) if idx is None else indices._index_meta(world, idx)
    if existing is None:
        return "meta_update_failed"
    try:
        meta = dict(existing)
        meta["content_sig"] = content_sig
        meta["doc_count"] = n
        meta["ingest_no"] = row.ingest_no
        meta["settings_sig"] = replace_rows.settings_sig(row, "es")
        reply = base._req("PUT", f"/{idx or base._index(world)}/_mapping", {"_meta": meta})
        return None if reply.get("acknowledged") is True else "meta_update_failed"
    except Exception:
        return "meta_update_failed"


def needs_reindex(world: str, content_sig, settings: dict | None = None) -> bool | None:
    """ES 索引の張り直しが要るか。確認不能は None（再索引もベクトル補充も見送る）。次のいずれかで True:
    空／内容署名ズレ／ソース除外の印なし／アーム構成ズレ／マッピング版ズレ／チャンク粒度ズレ／人間向け MD 版ズレ／アナライザ構成ズレ／埋め込み素性（provider／model／dim／前処理アルゴリズム版／ES へ渡す縮め方）ズレ／実件数ズレ。
    `content_sig`（ソースファイルの rel／mtime／ctime／size のみ）はアーム構成・マッピング版等の変更を検知できないため、各署名を別途比較する。索引済みメタにフィールド自体が無い旧索引は比較先が None になり、不一致＝1 回だけ再索引される。
    例外: `human_md_sig` は pending 中は比較先がセンチネルになり、pending が解消するまで毎回再索引を試みる（fail-closed）。`chunk_lines` は欠落を旧既定 `_CHUNK_LINES_DEFAULT`（40）として扱う。
    エイリアス: 索引名がエイリアスでなく実の索引（0.18 以前の形）なら True（0.19 の最初の更新で 1 回だけ作り直す）。ベクトル無しのチャンクがあることは理由にしない（`fill_missing_vectors` が足す）。
    実件数ズレ: `_meta.doc_count`（`_confirm_content_sig` が刻む）と `count(world)` が食い違えば True（資料は不変のまま ES の文書が欠けた状態の自己修復）。`doc_count` が無い旧索引ではこの条件だけ比較しない（スタンプを刻むためだけに有料の再埋め込みを走らせないため）。
    """
    kind = indices._index_kind(world)
    if kind is None:
        return None
    if kind in ("index", "none"):  # エイリアスでない（0.18 以前の実の索引）＝新しい形へ 1 回作り直す
        return True
    n = indices.count(world)
    if n is None:
        return None
    meta = indices._index_meta(world)
    if meta is None:
        return None
    if meta.get("content_sig") != content_sig:
        return True
    if not n and meta.get("doc_count") != 0:  # 空は張り直す。ただしソースだけの資料フォルダは正当に 0 件なので、張り直し済み（件数 0 を刻んだ）なら毎回は張り直さない
        return True
    drift = version_drift(world, meta, settings)
    if drift is not None:
        return None if drift == "unconfirmed" else True
    doc_count = meta.get("doc_count")
    return doc_count is not None and n != doc_count


def version_drift(world: str, meta: dict, settings: dict | None = None, *, render_only: bool = False) -> str | None:
    """索引の `_meta` に刻んだ版の印のうち、今と違う最初のものの名前。全部同じなら None。
    印＝ソース除外・マッピング版・チャンク粒度・アーム構成・人向け MD の版・アナライザ構成・埋め込み素性。
    `render_only` なら人向け MD の版は描き直しの版だけで比べ（`_human_md_render_sig`）、アーム構成と人向け MD の版は今の版が取れないときは unconfirmed を返す。
    """
    if meta.get("source_excluded") is not True:  # ソースのチャンクが残っている旧索引
        return "source_excluded"
    if meta.get("mapping_version") != ES_MAPPING_VERSION:
        return "mapping_version"
    if meta.get("chunk_lines", doc_chunks._CHUNK_LINES_DEFAULT) != doc_chunks._CHUNK_LINES:
        return "chunk_lines"
    arms = _arms_config_sig()
    human = _human_md_render_sig(world) if render_only else _human_md_config_sig(world)
    if arms is None or human is None:
        return "unconfirmed"
    if meta.get("arms_sig") != arms:
        return "arms_sig"
    if meta.get("human_md_sig") != human:
        return "human_md_sig"
    if meta.get("analyzer_config_sig") != _analyzer_config_sig():
        return "analyzer_config_sig"
    if not es_publish.embed_feature_matches(embeddings.cfg(base._settings(settings)), meta):
        return "embed"
    return None
