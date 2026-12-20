# 編集可能な説明資料

authoring から実行する例。表と本文を別のページにし、長ければ項目単位で自動分割する。1項目が長すぎる場合は要点を分ける。

```python
import sys
sys.path.insert(0, ".agents/skills/pptx/scripts")
import slides

deck = slides.create("返金上限の変更", "5万円の扱いを確認する")
slides.points(deck, "本人確認の条件は維持する", ["未確認なら金額を問わず拒否"],
              source="RefundPolicy.java 3行目", notes="本人確認済みの場合だけ金額を比較します。")
slides.table(deck, "本人確認済みの画面申請", ["金額", "現行", "変更後"],
             [["50,000円", "拒否", "承認"]], source="RefundPolicy.java 4行目")
slides.save(deck, "返金上限の変更.pptx")
```

図解は白紙ページ（deck.slide_layouts[6]）を追加し、編集可能な図形を配置する。検査は文字付き図形と表の外接矩形が対象。意図した重なりだけ save の allow_overlap に {(ページ番号, shape.shape_id)} で指定する（ページは1始まり）。写真中心・特殊な版面には独自の検査を使う。
