# 集計手段の選択

隔離内の `.tmp/capabilities.json` を確認し、許可された読取結果だけを処理する。
データをコマンドや式に展開しない。例の入力は作業用の抽出済みデータ。用途に合う手段を選ぶ。

- JSON の対象列だけを取り出すなら `jq -c '.items[] | {id, amount}' .tmp/items.json`。
  欠落と null を分けるときは先に `has("amount")` を確認する。
- CSV の区分別件数なら `mlr --csv count -g category .tmp/items.csv`。
- Excel と CSV の複合条件なら pandas の read_excel（dtype=object）、read_csv（dtype=str）で
  keep_default_na=False を指定する。数値セルの表示上のゼロ埋めは別に原本で確認する。
  キー重複を除外してから merge の how="outer", indicator=True, validate="one_to_one" で照合できる。

単一キーと比較列の厳密な突合には [補助コード](../scripts/reconcile.py) が使える。
各行はキー、比較列の順。出典は入力順に別途保持する。

```python
from runpy import run_path
compare = run_path(".agents/skills/investigate-data-analysis/scripts/reconcile.py")["compare"]
result = compare([("001", 10), ("002", 5)], [("001", 10), ("003", 5)])
assert result["rows"] == (2, 2)
assert result["counts"] == {"一致": 1, "左のみ": 1, "右のみ": 1}
```

details は判定、左行番号群、右行番号群の順（0始まり）。counts は判定ごとのキー数で、キー欠落だけは行数。
重複は左右いずれかに複数行があるキーをまとめる。片側だけの重複は反対側の行番号群が空になる。
