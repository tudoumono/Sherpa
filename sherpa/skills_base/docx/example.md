# 文書の組み立て

authoring から実行する例。最後の数値リストは列幅の比。1ページに収まらない行は事前に分ける。

```python
import sys
sys.path.insert(0, ".agents/skills/docx/scripts")
import report

doc = report.create("返金上限の変更影響")
doc.add_heading("画面の判定", 1)
doc.add_paragraph("本人確認済みの5万円だけが承認に変わる。")
report.table(doc, ["対象", "根拠"], [["画面", "RefundPortal.java 3行目"]], [1, 3])
report.save(doc, "返金上限の変更影響.docx")
```

用途別の章立て例。長い資料には見出しを利用した目次も検討する。

- 仕様調査　結論、範囲、実装と設計の差、根拠、未確認事項
- 影響調査　変更点、直接・間接影響、経路、確認事項と出典
- 障害調査　事象、原因と裏付け、別の可能性、対処案、未確認事項
- 操作手順　前提、手順、完了の確認、注意事項、問題発生時の対処
