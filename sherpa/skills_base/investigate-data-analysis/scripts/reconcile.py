"""キーと比較列を型も含めて照合し、元の行番号を返す。"""

from collections import Counter


def compare(left, right):
    index = {}
    rows = [0, 0]
    for side, records in enumerate((left, right)):
        for number, (key, *values) in enumerate(records):
            missing = key is None or (isinstance(key, str) and not key.strip())
            identity = (None, side, number) if missing else (type(key), key)
            group = index.setdefault(identity, ({}, {}))
            group[side][number] = [(type(v), v) for v in values]
            rows[side] += 1

    details = []
    counts = Counter()
    for identity, (a, b) in index.items():
        if identity[0] is None:
            status = "キー欠落"
        elif len(a) > 1 or len(b) > 1:
            status = "重複"
        elif not a or not b:
            status = "左のみ" if a else "右のみ"
        elif next(iter(a.values())) != next(iter(b.values())):
            status = "差異"
        else:
            status = "一致"
        counts[status] += 1
        details.append((status, list(a), list(b)))
    return {"rows": tuple(rows), "counts": dict(counts), "details": details}
