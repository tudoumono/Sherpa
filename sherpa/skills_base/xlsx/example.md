# 一覧と集計

authoring から実行する例。行は列順のリストまたは全列名をキーとする辞書。空欄は None、未確認は理由を記す。件数は重複を含む明細行数。別途、対象IDを調査台帳と突き合わせる。

```python
import sys
from datetime import date
sys.path.insert(0, ".agents/skills/xlsx/scripts")
import ledger

book = ledger.create(
    ["番号", "受付日", "割合", "金額", "原票の記載"],
    [["001", date(2025, 4, 1), 0.25, 2500, "=1+1"]],
    formats={"割合": "0.0%", "金額": "#,##0"}, total="金額",
)
ledger.save(book, "受付一覧.xlsx")
```

合計不要なら total を省く。合計対象は数値のみ。転記は create に渡し、意図した計算だけ別シート等に直接設定する（例 `book.create_sheet("計算")["A1"] = "=SUM(明細!D2:D2)"`）。数式の再計算は行わない。大量行はメモリに全セルを保持するこの例を避け、write_only=True と WriteOnlyCell の data_type="s"（転記文字列のみ）、固定幅、読み直しの read_only=True を使う。
