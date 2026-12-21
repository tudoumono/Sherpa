"""アプリのログファイルの保存期間と容量。"""
from __future__ import annotations

DEFAULTS = {
    "log_retention_days": 30,
    "log_error_retention_days": 90,
    "log_usage_retention_days": 30,
    "log_max_mb": 50,
    "log_total_mb": 2048,
}
LIMITS = {
    "log_retention_days": (1, 3650),
    "log_error_retention_days": (1, 3650),
    "log_usage_retention_days": (1, 3650),
    "log_max_mb": (1, 1024),
    "log_total_mb": (10, 1048576),
}


def configured(settings: dict | None) -> dict[str, int | None]:
    """保存値をログ設定だけに絞り、不正な値は未設定として返す。"""
    values = {}
    for key, (low, high) in LIMITS.items():
        value = settings.get(key) if isinstance(settings, dict) else None
        values[key] = value if type(value) is int and low <= value <= high else None
    return values


def effective(settings: dict | None) -> dict[str, int]:
    """未設定の項目に既定値を補い、分割サイズを合計上限内に収める。"""
    values = {key: val or DEFAULTS[key] for key, val in configured(settings).items()}
    values["log_max_mb"] = min(values["log_max_mb"], values["log_total_mb"])
    return values


def view(settings: dict | None) -> dict:
    saved = configured(settings)
    actual = effective(saved)
    return {key: {"configured": saved[key], "effective": actual[key], "default": default,
                  "min": LIMITS[key][0], "max": LIMITS[key][1]}
            for key, default in DEFAULTS.items()}
