"""全文検索の反映（ES の段）の失敗を、画面に出す平文へ直す部品。"""
from __future__ import annotations

# ES 反映の失敗理由（`es.build.index_world` の error 値）→ 利用者向けの平文。未知の値は内部の
# 例外名や接続先を含みうるため原文を出さず汎用文にする。
ES_ERROR_TEXT = {
    "embedding_dim_unknown": "Ollama の埋め込みの次元が未確認です。通常の取り込みを行ってください",
    "embedding_cloud_unavailable": "検索に必要な AI に接続できませんでした",
    "embed_cache_write_failed": "一時データの保存に失敗しました（ディスクの空きを確認してください）",
    "delete_failed": "古い検索用データの入れ替えに失敗しました",
    "create_failed": "検索用データを作れませんでした（ディスクの空きを確認してください）",
    "bulk_failed": "検索用データを書き込めませんでした（ディスクの空きを確認してください）",
    "bulk_errors": "検索用データの一部を書き込めませんでした（ディスクの空きを確認してください）",
    "no_chunks": "検索に使う本文を準備できませんでした",
    "insufficient_space": "ディスクの空きが足りないため、検索の索引を作り直せませんでした。直前の索引はそのまま使えます",
    "analyzer_unavailable": "日本語の検索に使う部品（kuromoji）が使えないため、索引を作れませんでした。管理者に連絡してください",
    "clone_failed": "検索の索引を複製できませんでした（ディスクの空きを確認してください）。直前の索引はそのまま使えます",
    "verify_failed": "入れ替えた検索用データの件数が合わなかったため、切り替えませんでした。直前の索引はそのまま使えます",
    "alias_swap_failed": "検索の索引の切り替えが受け付けられませんでした。直前の索引はそのまま使えます",
    "alias_swap_unknown": "検索の索引の切り替えが終わったか確かめられませんでした。もう一度取り込むと確かめ直します。直前の索引は消していません",
    "es_overloaded": "空き・メモリが足りないため検索の索引を更新できませんでした。公開中の索引はそのままです",
    "memory_short": "空き・メモリが足りないため検索の索引を更新できませんでした。公開中の索引はそのままです",
    "fill_count_failed": "埋め込みが残っている件数を確認できませんでした",
    "fill_unavailable": "全文検索に接続できず、埋め込みの補充を実行できませんでした",
    "fill_stale": "原本または索引が変わったため、埋め込みの補充を止めました。先に資料を取り込んでください",
    "fill_incomplete": "埋め込みが残っています。接続先とモデルの設定を確認してください",
    "fill_failed": "埋め込みの補充中にエラーが発生しました",
    "count_failed": "検索の索引の件数を確かめられなかったため、更新を止めました。公開中の索引はそのままです",
    "search_failed": "入れ替える検索用データを調べられなかったため、更新を止めました。公開中の索引はそのままです",
    "meta_update_failed": "検索の索引に更新の印を書けなかったため、切り替えませんでした。公開中の索引はそのままです",
    "index_missing": "検索の索引が見つからなかったため、入れ替えませんでした",
    "index_stale": "検索の索引が今の資料と合っていなかったため、入れ替えませんでした。直前の索引はそのまま使えます",
    "embedding_failed": "検索に必要な AI の処理が終わらなかったため、入れ替えませんでした。直前の索引はそのまま使えます",
    "embedding_incomplete": "検索に必要な AI に接続できず、一部を準備できなかったため、検索の索引を入れ替えませんでした。直前の索引はそのまま使えます。接続できるようになってから、もう一度更新してください",
    "embed_model_mismatch": "検索に必要な AI の接続先が変わり、同じ名前で中身の違うモデルになっているようなので、更新を止めました。直前の索引はそのまま使えます。接続先を前に戻すか、違う名前のモデルを選んでください",
    "embed_model_unconfirmed": "前と同じ埋め込みモデルか確かめられないため、検索の索引を入れ替えませんでした。埋め込みを後回しにせず、通常の取り込みを行ってください",
    "chunk_read_failed": "資料の本文を読めなかったため、入れ替えませんでした。直前の索引はそのまま使えます",
    "es_unreachable": "検索の索引の状態を確かめられなかったため（起動の途中など）、更新を見送りました。公開中の索引はそのままです。次の更新でもう一度入れます",
}
# 公開中の索引に触れる前に打ち切られる失敗＝直前までの索引が残る（作り直しは作りかけの世代を、入れ替えは複製を捨て、
# 公開中の索引は消さない）。索引が無いかもしれない失敗（index_missing）と、ここに無い名前は「残る」と出さない。
ES_ERRORS_OLD_INDEX_KEPT = frozenset({"embedding_cloud_unavailable", "embedding_dim_unknown", "embed_cache_write_failed",
                                       "human_md_es_sig_marker_drop_failed", "insufficient_space",
                                       "alias_swap_unknown", "clone_failed", "verify_failed",
                                       "alias_swap_failed", "es_overloaded", "memory_short", "count_failed",
                                       "search_failed", "meta_update_failed", "index_stale", "embedding_failed",
                                       "chunk_read_failed", "es_unreachable", "embedding_incomplete", "embed_model_mismatch",
                                       "embed_model_unconfirmed"})


def es_index_chunks(es: dict):
    """索引全体の切れ端の数（1 ファイルの再変換の記録は `index_chunks`・ほかは `chunks`）。"""
    return es.get("index_chunks", es.get("chunks"))


def es_succeeded(es) -> bool:
    return (isinstance(es, dict) and es.get("available") is True and not es.get("error")
            and (es_index_chunks(es) or 0) > 0)


def old_index_kept(earlier) -> bool:
    """最新の失敗より前の記録（新しい順）をたどり、索引に触れる前の失敗は読み飛ばし、最初に出会った
    それ以外が「件数 > 0 の成功」のときだけ true（索引を消す・状態が不確定な記録に先に出会えば false）。"""
    for a in earlier:
        if es_succeeded(a):
            return True
        err = a.get("error") if isinstance(a, dict) else None
        if not (isinstance(err, str) and err in ES_ERRORS_OLD_INDEX_KEPT):
            return False
    return False


def es_error_text(key: str, es: dict | None = None) -> str:
    """失敗理由の平文。空き不足で足りない量が記録にあるときは「あと約 X GB」を添える。"""
    text = ES_ERROR_TEXT.get(key, "原因は管理者向けの記録を確認してください")
    short = es.get("shortfall_bytes") if isinstance(es, dict) else None
    if key == "insufficient_space" and isinstance(short, (int, float)) and short > 0:
        text = text.replace("作り直せませんでした。", f"作り直せませんでした。あと約 {short / 1024 ** 3:.1f} GB 空けてください。", 1)
    return text
