# 図の作成例

隔離内の authoring で実行する。ノードは短い名称、接続は開始・終了の番号（0始まり）、
関係や条件、確認状態の順。ラベルに使えない記号は短い別名に替え、元の表記との対応は図外に残す。

```python
from runpy import run_path
diagram = run_path(".agents/skills/create-diagram/scripts/diagram.py")
nodes = ["申請画面", "受付処理", "申請台帳"]
edges = [(0, 1, "申請", "確認済み"), (1, 2, "登録", "確認済み")]
diagram["render"]("sequence", nodes, edges, "申請の流れ.png")
```

- dot は Graphviz の依存関係図・構成図・ジョブネット、sequence は Mermaid CLI（mmdc）の
  シーケンス図、flow は処理フロー用。状態遷移なら状態をノード、条件を辺とする。
  ERの概略はエンティティをノード、関係名と多重度を辺に記す。厳密な表記が必要なら図形で作成する。
- 実線は確認済み。DOT では破線は推定、点線は未確認。Mermaid では破線に判定名を添える。
  一図の上限は60要素・120接続。実際に読める大きさを優先する。
- 編集元が必要なら同じ引数で `diagram["source"]("sequence", nodes, edges)` を呼び、
  戻り値だけを新規テキストとして保存する。外部からの入力を追記しない。
  配布はPNGを基本とし、能動的な要素を持つSVGやHTMLをブラウザで開かない。
- Word は `doc.add_picture("申請の流れ.png", width=Mm(145))`（docx.shared の Mm）、
  PowerPoint は `slide.shapes.add_picture("申請の流れ.png", Inches(1), Inches(1.5), width=Inches(6))`
  （pptx.util の Inches）。縦横比と余白を確認する。編集可能なPowerPointなら python-pptx の
  add_shape と add_connector で構成する。
