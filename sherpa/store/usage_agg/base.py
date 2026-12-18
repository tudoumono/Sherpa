"""利用統計の期間（JST の暦日・半開区間）の解釈と、集計が使う DB 接続の置き場所。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..db import _connect, _ensure  # noqa: F401


_JST = timezone(timedelta(hours=9))


def _usage_period_bounds(days: int):
    """JST の「(今日 − (days−1)) の日初」〜「明日の日初（排他的上限）」を期間として返す。
    daily・users・totals・audit 由来の全集計が同じ境界を使い、期間は半開区間 `[start_ts, end_exclusive_ts)` に固定する。アプリサーバの UTC 時刻から計算するため DB セッションの timezone に依存しない。
    returns (start_ts, start_date, end_date, end_exclusive_ts):
      start_ts          = 期間下限（timestamptz・JST 00:00:00・inclusive）
      start_date        = 期間下限の JST 暦日（date）
      end_date          = 「今日」の JST 暦日（date）
      end_exclusive_ts  = 期間上限（timestamptz・「明日」の JST 00:00:00・exclusive）
    """
    today_jst = datetime.now(timezone.utc).astimezone(_JST).date()
    start_date = today_jst - timedelta(days=days - 1)
    start_ts = datetime(start_date.year, start_date.month, start_date.day, tzinfo=_JST)
    tomorrow_jst = today_jst + timedelta(days=1)
    end_exclusive_ts = datetime(tomorrow_jst.year, tomorrow_jst.month, tomorrow_jst.day, tzinfo=_JST)
    return start_ts, start_date, today_jst, end_exclusive_ts


class UsagePeriodError(ValueError):
    """`from`/`to` による期間指定が規則に反するときに送出する（呼び出し側が 422 へ写す）。"""


# `from`/`to` で指定できる期間の上限（日数・API の `days` と同じ365日）。
_USAGE_PERIOD_MAX_DAYS = 365


def _parse_period_bound(value, field: str) -> datetime:
    """ISO 8601 の日時文字列を解釈する。UTC オフセット必須（`+09:00`・`Z` 等・オフセット無しは JST か UTC か決められない）。"""
    if not isinstance(value, str) or not value.strip():
        raise UsagePeriodError(f"{field} は ISO 8601 の日時（オフセット付き）で指定してください")
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        raise UsagePeriodError(f"{field} は ISO 8601 の日時（オフセット付き）で指定してください") from None
    if dt.tzinfo is None:
        raise UsagePeriodError(f"{field} にはタイムゾーンオフセット（例: +09:00）が必要です")
    return dt


def _usage_period(days=None, *, time_from=None, time_to=None):
    """集計期間を決めて `(start_ts, end_exclusive_ts, period)` を返す。
    既定は `days`（JST 暦日・`_usage_period_bounds` と同じ境界）。`time_from`/`time_to`（ISO 8601・オフセット必須）を渡すと `[from, to)` をそのまま境界に使う。
    - `from`/`to` は両方必須（片方だけはエラー）。
    - 区間は半開 `[from, to)` で `from` < `to`。
    - 期間の長さは最大 `_USAGE_PERIOD_MAX_DAYS` 日。
    `days` との排他は呼び出し側が判定する。`period` は JST 暦日の `start`/`end`/`days`（`end` は含む終了日）を保ち、実際に使った半開区間（`from`/`to`・ISO 8601・オフセット付き）を必ず加える。
    """
    if time_from is None and time_to is None:
        start_ts, start_date, end_date, end_exclusive_ts = _usage_period_bounds(days)
        return start_ts, end_exclusive_ts, {
            "start": start_date.isoformat(), "end": end_date.isoformat(), "days": days,
            "from": start_ts.isoformat(), "to": end_exclusive_ts.isoformat()}
    if time_from is None or time_to is None:
        raise UsagePeriodError("from と to は両方指定してください")
    start_ts = _parse_period_bound(time_from, "from")
    end_exclusive_ts = _parse_period_bound(time_to, "to")
    if start_ts >= end_exclusive_ts:
        raise UsagePeriodError("from は to より前の日時で指定してください")
    if end_exclusive_ts - start_ts > timedelta(days=_USAGE_PERIOD_MAX_DAYS):
        raise UsagePeriodError(f"期間は最大 {_USAGE_PERIOD_MAX_DAYS} 日です")
    start_date = start_ts.astimezone(_JST).date()
    # `to` は排他的上限のため、暦日表示の終端は区間に含まれる最後の瞬間の JST 暦日。
    end_date = (end_exclusive_ts - timedelta(microseconds=1)).astimezone(_JST).date()
    return start_ts, end_exclusive_ts, {
        "start": start_date.isoformat(), "end": end_date.isoformat(),
        "days": (end_date - start_date).days + 1,
        "from": start_ts.isoformat(), "to": end_exclusive_ts.isoformat()}
