"""埋め込みの入力分割と応答の復号・検証・量子化。"""
from __future__ import annotations

import base64
import binascii
import math
import operator
import sys
from array import array


_BATCH = 50
_ITEM_MAX_UTF8_BYTES = 8_000
_BATCH_MAX_UTF8_BYTES = 240_000
# 検索本文契約: provider に依存しない同じ window／pooling を適用する。cache／index の互換性は algorithm ID で管理する
EMBEDDING_INPUT_ALGORITHM_ID = "utf8-window-mean-l2-v2"


# API から受けたベクトルは float32 の `array('f')` にする。0.19.5 の float32 のキャッシュ（`embed_cache.f32.sqlite3`）の BLOB はリトルエンディアンの float32。
# ES へ送る値と埋め込みキャッシュ（`embed_cache.i8.sqlite3`）の値は `quantize_vector()` で 1 次元 1 バイトに縮める。
def to_vector(values) -> array:
    """float の list／`array('f')` を float32 の `array('f')` にする（float32 に丸める）。"""
    if isinstance(values, array) and values.typecode == "f":
        return values
    return array("f", values)


def vector_to_bytes(vector) -> bytes:
    """ベクトルを float32 リトルエンディアンのバイト列にする。"""
    vec = to_vector(vector)
    if sys.byteorder == "big":
        vec = array("f", vec)
        vec.byteswap()
    return vec.tobytes()


def vector_from_bytes(raw, dimension: int) -> array | None:
    """バイト列を `array('f')` に戻す。長さが `dimension`×4 でない・有限でない値を含むものは None（キャッシュ miss）。"""
    if not isinstance(raw, (bytes, bytearray, memoryview)) or len(raw) != dimension * 4 or dimension <= 0:
        return None
    vec = array("f")
    vec.frombytes(bytes(raw))
    if sys.byteorder == "big":
        vec.byteswap()
    try:
        return vec if math.isfinite(math.fsum(vec)) else None
    except (ValueError, OverflowError):
        return None


def vector_to_json(vector) -> list:
    """数の list（float32 に丸めた値・JSON 形式の埋め込みキャッシュへ書く）。list で来たものはそのまま通す。"""
    return vector.tolist() if isinstance(vector, array) else vector


# ES へ送るベクトル（索引に入れるもの・kNN の問い）と埋め込みキャッシュの値の縮め方の名前。索引の `_meta.quant` に刻み、違えば作り直す（`es.freshness.needs_reindex`）
ES_VECTOR_QUANT = "byte_maxabs_v1"


def vector_to_es_bytes(vector) -> list | None:
    """ES の byte の dense_vector へ渡す -127〜127 の整数の list。ベクトルごとに最大の絶対値で割って 127 倍し、四捨五入する（0.5 は 0 から遠い側）。
    float は float32 に丸めてから縮める（キャッシュの float32 から縮めても、API の値から縮めても同じ結果にする）。縮めた値をもう一度通しても変わらない。
    全部 0・有限でない値・数でない値を含むものは None。
    """
    if isinstance(vector, array) and vector.typecode == "b":
        return vector.tolist() if any(vector) else None
    try:
        vec = to_vector(vector)
        if not math.isfinite(math.fsum(map(abs, vec))):
            return None
        peak = max(map(abs, vec), default=0.0)
    except (TypeError, ValueError, OverflowError):
        return None
    if peak <= 0:
        return None
    s = 127.0 / peak
    return [int(x * s + 0.5) if x >= 0 else -int(0.5 - x * s) for x in vec]


def quantize_vector(vector) -> array | None:
    """`vector_to_es_bytes` で縮めた値を `array('b')`（1 次元 1 バイト）で返す。縮められないものは None。"""
    q = vector_to_es_bytes(vector)
    return array("b", q) if q is not None else None


def quantized_from_bytes(raw, dimension: int) -> array | None:
    """1 次元 1 バイトのバイト列を `array('b')` に戻す。長さが `dimension` でない・-128 を含む・全部 0 のものは None（キャッシュ miss）。"""
    if not isinstance(raw, (bytes, bytearray, memoryview)) or len(raw) != dimension or dimension <= 0:
        return None
    vec = array("b")
    vec.frombytes(bytes(raw))
    if not any(vec) or min(vec) < -127:
        return None
    return vec


def _utf8_windows(text: str, *, max_bytes: int = _ITEM_MAX_UTF8_BYTES) -> list[str]:
    """UTF-8 文字境界を壊さず、連結すると原文へ戻る決定的な byte 上限 window。"""
    if max_bytes <= 0:
        raise ValueError("embedding item byte limit must be positive")
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]
    windows: list[str] = []
    characters: list[str] = []
    byte_count = 0
    for character in text:
        character_bytes = len(character.encode("utf-8"))
        if characters and byte_count + character_bytes > max_bytes:
            windows.append("".join(characters))
            characters = []
            byte_count = 0
        characters.append(character)
        byte_count += character_bytes
    if characters:
        windows.append("".join(characters))
    return windows


def _window_batches(texts: list[str], limit: int = _BATCH):
    """元入力 index 付き window を API の件数（`limit`）・総 UTF-8 byte 上限内にまとめる。"""
    origins: list[int] = []
    batch: list[str] = []
    batch_bytes = 0
    for input_index, text in enumerate(texts):
        for window in _utf8_windows(text):
            window_bytes = len(window.encode("utf-8"))
            if batch and (len(batch) >= limit or batch_bytes + window_bytes > _BATCH_MAX_UTF8_BYTES):
                yield origins, batch
                origins, batch, batch_bytes = [], [], 0
            origins.append(input_index)
            batch.append(window)
            batch_bytes += window_bytes
    if batch:
        yield origins, batch


def is_valid_vector(vector: object, dimension: int) -> bool:
    """dense vector として安全な、有限・非 zero の数値 list（float32 の `array('f')` を含む）だけを受理する。"""
    if not isinstance(dimension, int) or isinstance(dimension, bool) or dimension <= 0:
        return False
    if not (isinstance(vector, list) or (isinstance(vector, array) and vector.typecode == "f")) or len(vector) != dimension:
        return False
    if type(vector) is array or (type(vector) is list and all(type(v) is float for v in vector)):
        values = vector
    else:
        values = []
        for value in vector:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False
            try:
                values.append(float(value))
            except OverflowError:
                return False
    try:
        norm_squared = math.fsum(map(operator.mul, values, values))
    except (OverflowError, ValueError):
        return False
    return math.isfinite(norm_squared) and norm_squared > 0


def _mean_l2(vectors: list[list], dimension: int) -> list[float] | None:
    if not vectors or any(not is_valid_vector(vector, dimension) for vector in vectors):
        return None
    try:
        mean = [math.fsum(float(vector[index]) for vector in vectors) / len(vectors) for index in range(dimension)]
        norm_squared = math.fsum(value * value for value in mean)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(norm_squared) or norm_squared <= 0:
        return None
    norm = math.sqrt(norm_squared)
    pooled = [value / norm for value in mean]
    return pooled if is_valid_vector(pooled, dimension) else None


def _decode_embedding(value, dimension):
    """応答の embedding を返す。文字列は base64 の float32 リトルエンディアンとして `array('f')` に戻す（壊れた base64・長さが次元×4 でない・有限でない値を含むものは None）。
    list など文字列以外はそのまま返す（検証は呼び出し元）。
    """
    if not isinstance(value, str):
        return value
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    if dimension is None:  # 次元の実測・接続の確認: バイト長から求める
        if not raw or len(raw) % 4:
            return None
        dimension = len(raw) // 4
    return vector_from_bytes(raw, dimension)


def _parse_openai_embeddings(r, n: int, dimension: int | None = None) -> list | None:
    """OpenAI 応答からベクトル列を取り出す（壊れた応答は None）。各 vector の入力位置 `index` で順序を復元する。
    全件 index 無しは受信順を維持し、一部だけ欠ける応答は拒否する。embedding が base64 の文字列なら `_decode_embedding` で戻す。
    """
    try:
        data = r.get("data", [])
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            return None
        indices = [item.get("index") for item in data]
        if all(isinstance(index, int) and not isinstance(index, bool) for index in indices):
            if sorted(indices) != list(range(n)):
                return None
            data = sorted(data, key=lambda item: item["index"])
        elif any(index is not None for index in indices):
            return None
        vectors = [_decode_embedding(d["embedding"], dimension) for d in data]
    except (TypeError, KeyError, AttributeError):
        return None
    return None if any(vector is None for vector in vectors) else vectors
