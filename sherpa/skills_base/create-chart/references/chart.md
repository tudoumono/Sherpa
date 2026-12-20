# 作図例

隔離内の authoring で実行する。日本語フォントと Agg を使い、表示用の画面は開かない。

```python
from runpy import run_path
render = run_path(".agents/skills/create-chart/scripts/chart.py")["render"]
counts = [25, 32, 29]
render("bar", ["4月", "5月", "6月"], {"申請": counts}, title="月別の申請件数",
       xlabel="受付月", ylabel="件数（件）", path="申請件数.png",
       note=f"2026年4月から6月 申請台帳の全{sum(counts)}件 欠損なし")
```

- bar は並列棒、line は折れ線、scatter は数値同士の散布図。横軸と各系列の長さを揃え、
  順序は入力側で確定する。欠測の前後は線で結ばず区間を分ける。
- hist はヒストグラム、box は箱ひげ図。横軸には空リストを渡し、系列ごとに観測値を渡す。
  件数の違いを注記する。欠損、無限大、数値文字列は事前に扱いを決める。
- Word と PowerPoint は図解の[挿入例](../../create-diagram/references/diagram.md)、
  Excel は openpyxl.drawing.image.Image をシートの add_image に渡す。
  編集を求められたら openpyxl.chart の BarChart 等に Reference で表を関連付ける。
  Marp の原稿では許可されたローカル画像だけを相対指定し、変換時の参照可否を報告する。
