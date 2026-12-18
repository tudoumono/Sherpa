"""ページ指定（"3" / "2-5" / "1,3,5"）の解決と、鍵ブロックの状態を確定する先読みの範囲。"""
from __future__ import annotations


# 鍵ブロックの状態を確定するために選択ページより前を辿る幅（xlsx は XML を先頭から流す構造のため 1 行目から辿る）
_KEY_LOOKBACK_PAGES = 50  # pptx/pdf: 選択ページの直前これだけを先読みして状態を確定する


def _scan_pages_with_lookback(nos: list[int]) -> list[int]:
    """選択ページごとに直前 `_KEY_LOOKBACK_PAGES` ページを先読み対象に加えた昇順の走査集合。"""
    scan: set[int] = set()
    for no in nos:
        scan.update(range(max(1, no - _KEY_LOOKBACK_PAGES), no + 1))
    return sorted(scan)


# ---- ページ指定のパース（"3" / "2-5" / "1,3,5"・pptx/pdf 共通）----

def _parse_page_spec(spec: str | None, total: int, max_count: int,
                     ignored: list[str] | None = None) -> tuple[list[int], bool]:
    """`spec` を 1-based ページ番号の昇順リストへ解決する（`total` 範囲外・非数値は無視）。
    `spec` 省略／空文字は先頭から `max_count` 件。戻り値 `(ページ番号一覧, truncated)`（`truncated` は `max_count` で切り詰めたか）。
    `ignored` を渡すと、無視した指定（非数値・`total` 範囲に全く掛からない部分。一部が範囲内の範囲指定は読めた分を返し積まない）の文字列をそこへ積む（呼び出し元が注記として返す）。
    範囲指定は列挙前に `[1, total]` へ切り、`max_count` を超えた時点で列挙を打ち切る（巨大な範囲指定で長時間占有させない）。
    """
    spec = (spec or "").strip()
    if not spec:
        pages = list(range(1, min(total, max_count) + 1))
        return pages, total > max_count
    seen: set[int] = set()
    result: list[int] = []
    stop = False
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if stop:
            # 件数の上限に達した後も、残りの指定は検証だけ行い、無効な指定を黙って捨てない
            if ignored is not None:
                try:
                    a, sep, b = part.partition("-")
                    lo, hi = (int(a), int(b)) if sep else (int(part), int(part))
                    if min(lo, hi) > total or max(lo, hi) < 1:
                        ignored.append(part)
                except ValueError:
                    ignored.append(part)
            continue
        if "-" in part:
            a, _sep, b = part.partition("-")
            try:
                lo, hi = int(a), int(b)
            except ValueError:
                if ignored is not None:
                    ignored.append(part)
                continue
            if lo > hi:
                lo, hi = hi, lo
            if ignored is not None and (lo > total or hi < 1):  # 一部でも範囲内なら読めた分を返し、無視には載せない
                ignored.append(part)
            lo = max(lo, 1)  # total 範囲外を列挙前に切る
            hi = min(hi, total)
            for p in range(lo, hi + 1):
                if p not in seen:
                    seen.add(p)
                    result.append(p)
                    if len(result) > max_count:
                        stop = True
                        break
        else:
            try:
                p = int(part)
            except ValueError:
                if ignored is not None:
                    ignored.append(part)
                continue
            if ignored is not None and not 1 <= p <= total:
                ignored.append(part)
            if 1 <= p <= total and p not in seen:
                seen.add(p)
                result.append(p)
                if len(result) > max_count:
                    stop = True
    result.sort()
    truncated = len(result) > max_count
    return result[:max_count], truncated


def _resolve_pages(spec: str | None, total: int, default_spec: str, default_count: int,
                   hard_max: int) -> tuple[list[int], bool, dict | None, dict]:
    """pdf／pptx 共通のページ指定の解決。戻り値 `(ページ番号, truncated, エラー, 追加の申告欄)`。
    指定が無い・既定の指定（`default_spec`）のままなら先頭 `default_count` 件で、残りがあれば `truncated`＋`pages_remaining`。
    非数値・範囲外の指定は黙って捨てず `pages_ignored` に返し、有効なページが 1 つも無ければエラーにする。
    """
    notes: dict = {}
    spec_s = (spec or "").strip()
    if not spec_s or spec_s == default_spec:
        nos, trunc = _parse_page_spec(None, total, default_count)
        if trunc:
            notes["pages_remaining"] = total - len(nos)
            notes["default_range"] = True
        return nos, trunc, None, notes
    ignored: list[str] = []
    nos, trunc = _parse_page_spec(spec_s, total, hard_max, ignored)
    if ignored:
        notes["pages_ignored"] = ignored[:20]
        if len(ignored) > 20:
            notes["pages_ignored_total"] = len(ignored)
    if trunc:
        notes["pages_capped"] = hard_max  # 1 回に返せるページ数の上限で指定の一部を返していない
    if not nos:
        return [], False, {"error": f"ページ指定が不正または範囲外です（総ページ数 {total}）"}, notes
    return nos, trunc, None, notes
