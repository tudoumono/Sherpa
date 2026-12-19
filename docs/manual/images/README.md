# 画面キャプチャ（自動生成）

マニュアル各ページが参照する画像の置き場です。**画像は手で撮りません。**
画面が変わったら、次のコマンドで**プログラムが全画像を撮り直します**（AI もストア(Docker)も不要）。

```sh
make screenshots            # 全画像を再生成（docs/manual/images/*.png）
make screenshots ARGS="--only chat"   # 名前に chat を含むものだけ
make screenshots ARGS="--list"        # シーン一覧（画像名→再現方法）
```

しくみ: `scripts/dev/capture_screenshots.py` が、e2e テストと同じ土台
（`tests/e2e/mock_api.py` の決定的モック API ＋ `web/` の静的配信）を再利用して、
Playwright（chromium・headless）で各画面を再現し、要素またはビューポートを撮ります。
専用ポート（既定 8901・dev の 8000 と衝突しない）で動くので、開発中の起動と干渉しません。

## 画面例の更新

操作ごとの画像は `scripts/dev/manual_steps.py` の `steps` に登録します。操作直前の状態を架空データで用意し、目印を付けるボタンなどを指定してください。赤枠は撮影時だけ重ねます。画面全体の例は `scripts/dev/capture_screenshots.py` で管理します。

一覧は `make screenshots ARGS="--list"` で確認できます。再撮影後は、枠と説明が一致し、操作対象が見切れていないことを確認します。

## 全体と拡大を一組にする

操作箇所を指定すると、同じ状態から `名前-view.png`（画面全体）と `名前.png`（操作箇所）の2枚が出ます。本文では順に同じ行に並べ、前後に空行を入れます。内蔵マニュアルでの例は製品概要の「調べる」を参照してください。1枚だけの従来の画像も表示できます。
