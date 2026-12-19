# scripts/bench — 性能測定と新旧の比較

実験の報告は `docs/reports/2026-10-15-検索速度と検索漏れの根本改善.md`（検索側）と `docs/reports/2026-10-15-データ構築と情報表現の再検証.md`（構築側）。ここにあるのは再現用の道具で、本番コードは変えない。

| 道具 | 何をするか |
|---|---|
| `analyzer_diff.py` | 同じ資料に対して、変更前後の構造解析の結果を比較する。 |
| `rag_size_compare.py` | 指定した版と作業中の版で、検索用の文書と断片の容量を比較する。 |
| `eval_ocr_tuning.sh` | OCR モデルと oneDNN 設定を変えて処理時間を測る。 |
| `gen_corpus.py` | 依存グラフが既知の合成コーパス（COBOL／コピーブック／JCL／設計書 MD・架空名のみ）と、影響範囲の正解 `gold.json` を作る。`--seed` 固定で決定的。 |
| `bench_grep.py` | `grep_search`（rg で候補を絞る本番経路）／素の `rg`／台帳走査（`documents_for`・`world_rel_set`）の wall と CPU を比べる。`profile` を付けると cProfile を出す。ファイル分類のキャッシュは `<corpus の親>/derived-<label>/bench/search_cache/` に残る（消すと冷えた状態、2 回目以降が温かい状態）。 |
| `impact_eval.py` | 影響範囲の解き方の比較。キーワード検索（rg）／静的グラフの逆向き閉包／両者の和を `gold.json` と突き合わせ Recall・Precision・時間を出す。 |
| `proto_grep_rg.py` | 試作: rg で候補を取り必要件数で止める grep。CP932 は非 ASCII の検索語のときだけ 2 回目を走らせる。 |
| `proto_impact_pack.py` | 試作: 影響範囲の「根拠パック」（影響先ごとに COPY/CALL/EXEC 文の path:line を機械的に付けて 1 回で返す・台帳 item の自動生成）。 |
| `preserve_check.py` | 原本（xlsx/docx/pptx）の値が rag.md のチャンク・人向け MD にどれだけ残るか（値の保持率・行のまとまり）を数える。 |
| `proto_term_bridge.py` | 試作: 設計書の表から「業務語（日本語）↔ 識別子」の橋を `identifier_mentions` から作り、日本語の問いを識別子→グラフ閉包へ落とす。 |
| `proto_dataflow.py` | 試作: COBOL/JCL から READS/WRITES（SELECT…ASSIGN ＋ DD DSN）・FLOWS_TO（MOVE/COMPUTE）を規則で抜き、ファイル経由のプログラム間の流れを追う。 |
| `bench_dataflow.py` | 本番の `build_world` で構築時間・ファイル数・流れの辺数を計測する。`python scripts/bench/bench_dataflow.py <corpus> --out <結果.json>`。平均 100 ms／ファイルを超えると終了コード 1。 |
| `ledger_eval.py` | 実 API で台帳 A/B/C を比較し、回答・活動記録・計画書・時間内訳・採点を保存する。手順は末尾。 |
| `mcp_compare.py` | `ledger_eval.py` の出力 2 つ（道具のサーバーの動きを変える前と後）を、質問ごとの道具の呼び出しの数え方と回答の本文で並べる（読み取りだけ・判定はしない）。末尾の節を参照。 |
| `prepare_self_corpus.py` | Slouch 自身のソースと設計書（コミット固定）から、台帳評価の `self` 系統の資料フォルダ・manifest・正解を機械的に作る（Codex・API 不使用）。末尾の節を参照。 |
| `cpu_sampler.py` | 1 ターンの間、どのプロセスが CPU を使っているかを `/proc` から 1 秒ごとに記録する。 |
| `gen_office_corpus.py` | 取り込みの負荷を測る架空の資料一式（docx・xlsx・pptx〔一部に画像を多数〕・文字の層のある PDF〔数百ページの大きいものを少し〕・文字の層の無い PDF・PNG・JPEG・ソース〔`gen_corpus.py` を流用〕・テキスト・旧形式〔soffice があるときだけ〕）を、件数・配合・seed から決定的に作る。末尾の節を参照。 |
| `search_eval.py`・`search_eval_ingest.py` | 検索の比べ。評価セット `eval/search-v1` の問いを ES（BM25／BM25＋ベクトル）と grep に流し、正解の資料が上位 5／10／20 件に入る割合を問いの種類ごとに出す。2 つの結果の差も並べる。末尾の節を参照。 |
| `codex_resume_probe.py` | 偽のモデル（Responses の SSE）と偽の道具のサーバーで、固定版の Codex CLI が ① 道具の呼び出しの途中で止めた後の `codex exec resume` ② `content` 2 件の道具の結果 ③ 誤り（`isError`）の道具の結果をモデルへどう渡すかを確かめる。有料の API は呼ばない。`python3 scripts/bench/codex_resume_probe.py --codex <codex の実行ファイル> [--out <記録の置き場>]`。3 つとも期待どおりなら終了コード 0。 |

`scripts/reports/turn_timeline.py` は本番の会話記録（`.codex-sessions/<会話番号>/`）から、実行（attempt）ごとのモデル応答待ち・MCP 道具の時間・往復回数・再送トークンを出す（DB 不要・本文は出さない）。

## 再現手順（4 コア・16GB で約 15 分）

```bash
B=/tmp/sherpa-bench; mkdir -p $B
python3 scripts/bench/gen_corpus.py --out $B/corpora/S --programs 300  --copybooks 60   --jobs 60   --docs 200
python3 scripts/bench/gen_corpus.py --out $B/corpora/M --programs 3000 --copybooks 400  --jobs 500  --docs 2000
python3 scripts/bench/gen_corpus.py --out $B/corpora/L --programs 12000 --copybooks 1500 --jobs 2000 --docs 8000
python3 scripts/bench/bench_grep.py $B/corpora/M M $B profile
python3 scripts/bench/impact_eval.py $B/corpora/M M $B
python3 scripts/bench/proto_grep_rg.py $B/corpora/L "CP0007-ITEM-01" "消費税率" "WS-COUNT"
```

本番環境で 30 分の内訳を取るには（読み取りだけ）:

```bash
# 1 ターン分の内訳（attempt ごとのモデル待ち・道具の時間・往復回数・再送トークン）
python3 scripts/reports/turn_timeline.py data/users/<uid>/workspace/.codex-sessions/<会話番号>
# 質問を送る前に起動し、どのプロセスが CPU を使っているかを記録する
python3 scripts/bench/cpu_sampler.py --seconds 2400 --out /tmp/cpu.jsonl
```

本文を含まない匿名の計測だけを持ち出したいとき（1 ファイルを置いて流す・標準ライブラリだけ・DB 不要）:

```bash
python3 scripts/bench/turn_metrics_anon.py data/users/<uid>/workspace/.codex-sessions/<会話番号> --table
python3 scripts/bench/turn_metrics_anon.py --all data/users --since 2026-12-15T09:00   # JSON（既定）
```

attempt ごとに壁時計・最初の道具／本文までの時間・往復ごとの待ちとトークン・道具名ごとの回数と時間・同じ引数の繰り返し・
シェルのプログラム名・圧縮・キャッシュ失効の目安・エラーの種類・30 秒以上の記録の隙間を出す。質問・資料名・回答・検索語・引数・パスは出ない（会話 ID はハッシュ・`--show-ids` のときだけ番号）。

## 評価セットの固定（S5）— テストとして固定した

2026-10-15 の報告 §1 発見 5「正解付きの評価セットが無い」への対応。道具（`gen_corpus.py`）の合成コーパスを**テスト時に生成**し、影響範囲の 40 問を gold と突き合わせる。生成物はリポジトリに入れない（`--seed 7` で決定的＝gold も毎回同じ）。採点の本体は `eval_gate.py`（テストと手元実行が共有。手元では `python3 scripts/bench/eval_gate.py [--scale S|T]`）。

| 何を | 規模 | どこで走るか | しきい値 |
|---|---|---|---|
| 静的グラフ閉包（`world_graph.build_world` の JSON から逆向きに閉包・Neo4j 無し）を gold と照合 | 合成コーパス S（300 プログラム・60 コピーブック・60 ジョブ・200 文書・40 問） | `tests/contract/test_impact_eval_gate.py`。`pytest tests/contract` のほか、CI の `make gate-ci`・手元の `make gate-merge`（単体＋契約）に含まれる | Recall 1.000・Precision 1.000（全 40 問で一致） |
| S2 の BFS 経路（`world_impact`＋`world_related_documents`）を同じ 40 問で採点 | 同じ S | `tests/integration/test_impact_bfs_eval.py`（要 Neo4j）。`gate-merge` で `AREA:integration` が出たときに走る | 深さ 30 で 1.000／1.000。既定の深さ（10）では余計 0・漏れた問いは必ず `depth_truncated` |

- 規模は S のまま。生成 0.2 秒＋`build_world` 約 2.5 秒＋採点で、契約テスト 5 本が約 3 秒（目安の 30 秒以内）なので縮めていない。M 以上は桁が違うので固定しない。
- 起点は項目名（無ければコピーブック）、影響先は COPIES/CONTAINS/INVOKES/ACCESSES の逆向き閉包、設計書は DOCUMENTS で指す文書。gold の正否は生成器が決める（AI が書いた正解ではない）。
- S の最長の依存鎖は 13 段あり、本番の既定の深さ `IMPACT_MAX_DEPTH`（10）より深い。そのため Neo4j 側は深さ 30 で正解一致を見て、既定の深さでは「余計を出さない・漏れたら `depth_truncated` を立てる」を見る（既定の深さでは 40 問中 20 問で漏れる）。

### 落ちたときの読み方

出力は問いごとに「起点（コピーブック / 項目）」・Recall・Precision と、**漏れ**（gold にあって結果に無い）・**余計**（結果にあって gold に無い）を、プログラム／ジョブ／設計書に分けて架空名で並べる（先頭 10 問・種類ごと 12 件まで）。

- 漏れが多い・同じ種類のプログラム／ジョブが全問で漏れる → 閉包が辺の種類を落としている（解析器がその辺を出さない等）。深い問いだけ漏れる → 逆向きの深さを切っている。設計書だけ漏れる → DOCUMENTS が付かない。
- 余計が出る → 辺の過剰解決（同名の取り違え・コメント中の名前を依存に数えた等）。
- `test_gold_is_meaningful` が落ちる → `gen_corpus.py` を変えた。意図した変更なら件数の下限を見直す。

### 退行の検知の確かめ方（2026-10-16 に実施済み）

一時的に閉包を壊して赤になることを確認し、元に戻す（`git checkout <ファイル>`）。

1. 解析器の辺を 1 種類落とす（Neo4j 無し）: `sherpa/ingest/world_graph.py` の `build_world` の末尾 `return list(nodes.values()), edges, flags` を、`INVOKES` の辺を除いた `edges` を返す形にする。`pytest tests/contract/test_impact_eval_gate.py` で `test_static_closure_matches_gold_exactly` が赤（Recall 0.228・40 問とも漏れ）。
2. 実 Neo4j の BFS 側で辺の種類を落とす: `sherpa/ingest/world_neo4j.py` の `_IMPACT_REL` から `INVOKES` を外す。`pytest tests/integration/test_impact_bfs_eval.py` が 2 本とも赤（Recall 0.228）。

採点関数だけの検知は `test_dropping_an_edge_kind_turns_the_score_red`（INVOKES／COPIES を落としたグラフで Recall < 1）が常時見ている。

### v1 に対する「人が確かめた 10 問」を足す場所

合成コーパスの gold は生成器由来で、実物の揺れ（固有の書き方・表記ゆれ）は測れない。`fixtures/corpus/v1` に対して人が根拠を確かめた 10 問は、`tests/contract/test_impact_eval_v1_human.py` として足す（問い・起点・期待する影響先は fixtures 側の JSON に人が書き、`eval_gate.score_question` と `format_report` で同じ形式の差分を出す）。AI が作った答えをそのまま正解にしない。まだ無い。

## 台帳 3 構成を実 API で比べる

`ledger_eval.py` は専用 Compose project `sherpa-ledger-eval` の Postgres/ES/Neo4j と、ホストの Slouch API を使う。
API・取り込みワーカー・回答のワーカー（`python -m sherpa.answer_worker`）は、同じ環境変数でランナーが自分で起こす。回答を実行するのは
回答のワーカーなので、起こした回答のワーカーが心拍の表（`ingest_workers`・役割 `answer`）に載るまで待ち（上限 60 秒）、載らなければ質問を流す前に止まる
（居ないまま送ると `POST /chat/turns` が 503 になる）。ログは `runtime/api-<構成>.log`・`runtime/ingest-worker-<構成>.log`・
`runtime/answer-worker-<構成>.log`。利用枠の応答は、試行の間に API と回答のワーカーのログへ書かれた分から探す。
認証・設定・資料フォルダ登録/取り込み・チャットは通常の API を通す。Codex CLI は 0.162.1、モデルは
`gpt-5.6-sol`、深さは `standard`。A の見直し上限は既存の 2 回、B/C は 1 回。
埋め込み接続先を環境から継承せず、中央設定も空へ戻して DB を読み返し、`SHERPA_DISABLE_EMBED=1` と合わせて BM25 のみにする。

データは先に外部で準備する。登録ルートのトップフォルダを `code/`・`multihop/`・`jemhop/` とし、
manifest・正解・取得ログはその外に置く。`corpus_files` は登録ルート内の全ファイルを列挙する。
質問順は manifest の順番のままで、smoke は各系統の先頭 1 問、pilot は先頭 2 問を使う。

```json
{
  "seed": 7,
  "corpus_root": "/absolute/eval/datasets/converted/corpus",
  "corpus_files": ["code/src/example.cbl", "multihop/article.md", "jemhop/article.md"],
  "questions": [
    {
      "id": "code-01", "system": "code", "question": "架空の項目を変えた影響は？",
      "expected_paths": ["code/src/example.cbl"], "hop": 1, "scope_paths": ["code"]
    }
  ]
}
```

`system` は `code`/`multihop`/`jemhop`。`scope_paths` 省略時は系統名のフォルダに固定。
`answer`（参考値の文字列一致）・`null`（該当なし問題）・`type` は任意。本番は 10/15/10 問が必須。
コーパス本文の SHA-256、manifest、実装コミット、ポート等を計測条件に含め、条件違いの結果混在を拒否する。
計測 checkout は追跡対象に未コミット変更がない状態へ固定し、準備・API 起動・試行/再利用の直前と試行完了時にも
変更と HEAD の一致を確認する。未追跡ファイルには触れない。pilot 後の報告書は別 checkout で編集する。
実測した `activity.settings` の mode が `standard`、schema_level が `2`、モデル/深さ/台帳構成が指定どおりであることも検査する。

```bash
python scripts/bench/ledger_eval.py all \
  --manifest /absolute/eval/datasets/converted/manifest.json \
  --out /absolute/eval/results/YYYYMMDD-HHMM \
  --allow-schema-bootstrap
```

この 1 コマンドでストア準備→通常 API 起動→資料取り込み→smoke 9 試行→pilot 18 試行まで進む。
`pilot-estimate.json` の全試行（回す構成の数 × 問題数。今は計画書方式 C だけなので 35 試行）の見込みを報告書冒頭に記載してから本番へ進む。

```bash
python scripts/bench/ledger_eval.py run \
  --manifest /absolute/eval/datasets/converted/manifest.json \
  --out /absolute/eval/results/YYYYMMDD-HHMM --estimate-recorded
```

`prepare`/`smoke`/`pilot`/`run`/`retry`/`summarize` を個別にも指定できる。同じ条件の pilot の完答・製品の部分回答の試行は
本番で再利用し、二重計上しない。smoke は別保存。利用枠・429・CLI 終端の利用枠エラーを検知したら終了コード 3 で止まり、
その出力フォルダは `stopped.json` が残る間は新規試行を始めない。基盤障害・原因未確定が `--max-infra-streak`（既定 2）件続いたら
終了コード 4 で止まる。その他の失敗は終了コード 2。

### 試行の分類（採点から外す・残す）

`result.status=ok` や API の `codex_error_code` の空だけでは判定しない。保存回答の `completion`・`stop_kind`・通知（`notices`）、
CLI 終端の診断（親 rollout 末尾の `task_complete.error`、`server_overloaded`／`Selected model is at capacity`）、ランナーのログの
CLI 終了コードを順に見る（規則は `ledger_scoring.classify_trial`）。

| 分類 | 意味 | Recall/Precision |
|---|---|---|
| 完答(a) `complete` | 保存回答が完了で、CLI 終端にエラーなし | 入れる |
| 製品部分(b) `product_partial` | CLI は正常終了し、見直しの巻き戻し（`review_reverted`）・調査未完了などの部分回答 | 入れる（完答と別に件数を出す。「aのみ」の列もある） |
| 基盤障害(c) `infrastructure` | 容量（`server_overloaded`）・サービス失敗・CLI 異常終了・ランナー失敗・利用枠 | 入れない。時間は「障害秒」として残す |
| 停止(d) `stopped` | 親からの停止（`interrupted`）・未完のまま残った記録 | 入れない（停止秒を別に出す） |
| 原因未確定 `unverified` | 回収された部分回答だが CLI 側の証拠が無い・保存回答なし | 入れない。`--only unverified` で再試行できる |

道具の回数は CLI 外側の `activity.agents[].tools`（コード実行は `exec` に包まれる）ではなく、サーバ側の `answer.call_stats.tools` を
役割別から道具名で合算して出す。外側の回数とは加算せず、`calls` の合計と `missing=0` を照合できた試行だけを「観測が完全」として
ES回数の平均に入れる。`call_stats` が無い試行の ES回数は 0 ではなく欠測。結果の行には `server_tool_counts`・`server_tool_roles`・
`tool_observation_complete` が入る。

### 保存済みの結果を分類し直す（読み取り専用）

```bash
python scripts/bench/ledger_reclassify.py --results /absolute/eval/results/YYYYMMDD-HHMM \
  --out /absolute/eval/results/YYYYMMDD-HHMM/analysis/reclassify-YYYYMMDD
```

`--phase-dir smoke` で動作確認の分も出せる。元の `scores.jsonl`・`summary.md`・`result.json` は読むだけで、`--out` には
`classification.jsonl`・`scores.jsonl`・`summary.md`・`behavior.md`・`reclassify-meta.json` を**新規ファイルとして**書く（既存があれば停止）。
モデル・API・Docker は使わない。

### 基盤障害・停止だけを再試行する

```bash
python scripts/bench/ledger_eval.py retry \
  --manifest /absolute/eval/datasets/converted/manifest.json \
  --retry-from /absolute/eval/results/YYYYMMDD-HHMM --only infrastructure,stopped
```

`--only` の既定は `infrastructure,stopped`（`product_partial`・`unverified` も指定できる）。元の試行の記録は動かさず、
再試行は同じ質問フォルダの `retries/<試行番号>/`（2 以降）に別の試行として保存する。集計は質問ごとに**最新の有効な試行**
（完答または製品の部分回答）を使い、無ければ最新の試行の分類で数える。障害・停止の試行の時間は再試行で解消した後も
障害秒に残る。記録の無い質問は新規に走らせない（未実施ぶんは通常の `pilot`/`run` で進める）。

- `--retry-from` は出力フォルダ自体で、`--out` は省略するか同じ値にする。
- `metadata.json` の版の指紋（実装 HEAD・CLI の版とハッシュ・モデル・資料と質問の fingerprint・ポート等）が現在の条件と違うと、
  混ぜずに違う項目名を示して停止する。その場合は新しい `--out` で新規に計測する。
- 利用枠の入口: 前回の停止記録 `stopped.json` があると停止する。枠のリセットを利用者が確認したら `--clear-usage-stop` で
  別名（`stopped-<番号>.json`）へ退避して解除する。さらに、最後に観測した rollout の利用枠に到達フラグ
  （`rate_limit_reached_type`・`spend_control_reached`）があり、リセット時刻前なら停止する。使用率の高さだけでは止めない。
  各試行の後も到達フラグを見て、立っていれば次の試行を始めない。

新しい出力先の `smoke` または `pilot` に `--allow-schema-bootstrap` を付けると、prepare も自動で行う。
例えば上の `all` を `smoke` に替えた 1 コマンドで、ストア起動から API・登録/取り込み・質問・保存/採点まで進む。
承認記録が既にあれば検証して使い、承認フラグも承認記録もなければ API を起動しない。

出力は `metadata.json`、`scores.jsonl`（本番/再利用 pilot を 1 問 1 行）、`summary.md`（構成/系統/hop 別）、
`behavior.md`、`trials/<style>/<system>/<id>/` の回答/会話/活動記録/計画書/stats/時間内訳/`classification.json`（分類と根拠）、
再試行は `retries/<試行番号>/`。
本文と参照資料のパス集合を正解と比較し、非正解・架空パスも Precision の分母へ入れる。
母数 0 の Recall/Precision と欠測値は `null`、集計は項目ごとの有効件数を併記する。
見直し計数は A=台帳の見直し記録件数、B=Slouch の見直し要求数、C=計画書の見直し記録件数。
A の最終点検要求数、B の追加あり回数は別欄に残し、設定上限や実施件数と混同しない。
spawn、作業宣言の自動継続、実際の resume、入力 token、道具別回数も残す。
生 rollout の本文・認証ファイルは複製せず、既存 `turn_timeline.py` による内訳だけ保存する。

Docker を含むコマンド全体を通常の昇格経路で実行する。既定ポートは PG 15433、Neo4j 17475/17688、ES 19201、API 18072、道具のサーバー（HTTP の窓口）18765。
スキーマ適用先は `localhost:15433` の **`sherpa_ledger_eval` のみ**。`prepare` は初回作成/再起動時の API の
冪等 DDL の承認を得た後に `--allow-schema-bootstrap` を付ける。通常の `sherpa` や業務 DB は使わない。
project ラベル・ポート・DB 名・所有記録を確認し、所有記録のない DB に資料/会話があれば停止する。
ストア・評価データの削除や `down -v` は行わない。認証は既存 Codex ChatGPT ログインを使い、評価専用の
Web ログイン資格情報は `runtime/admin-private.json`（0600）に置く。端末や報告書へ内容を出さない。

### API キーで回す（ChatGPT の週の利用枠を使わない）

既定は ChatGPT ログイン・`gpt-5.6-sol`。API キーで回すときは、評価専用の `CODEX_HOME` と `--model` を渡す。

1. 費用の上限を**先に**決める。OpenAI の管理画面で、この評価専用のプロジェクト（または API キー）に月額の上限を設定する。
   予備計測（`pilot`）の `pilot-estimate.json` の `tokens`（試行ごとの新規入力・キャッシュ入力・出力と、全体の見込み）が費用の見込みの材料になる。
   本番（`run`）は、この見込みを単価に掛けて上限内に収まることを確かめてから始める。
2. 評価専用の `CODEX_HOME`（例 `$HOME/work/sherpa-eval/codex-home-api`）を作り、**利用者が自分で**
   `CODEX_HOME=<そのフォルダ> codex login --with-api-key` を実行して API キーでログインする。ランナーは認証ファイルの
   存在を確かめるだけで、中身は読まず、表示も複製もしない。個人の `~/.codex` は使わない（`--auth-mode apikey` では `--codex-home` が必須）。
3. 次のように渡す。`--model` は Codex のモデルに設定され（使えるモデルの一覧を評価 API へ入れる。製品コードは変えない）、
   実行後の `activity.settings.model` もこの値と一致することを検査する。

```bash
python scripts/bench/ledger_eval.py pilot \
  --manifest /absolute/eval/datasets/converted/manifest.json \
  --out /absolute/eval/results/YYYYMMDD-HHMM-api \
  --model gpt-5.5 --codex-home $HOME/work/sherpa-eval/codex-home-api --auth-mode apikey \
  --allow-schema-bootstrap
```

`metadata.json` の版の指紋にはモデル名と、**明示した** `--auth-mode`（`chatgpt`／`apikey`）が入る。認証ファイルの中身から判定することはない。
ChatGPT 認証の既存の出力フォルダに `--model` や `--auth-mode` を変えて続けると、指紋が違うと停止する。別の `--out` を使うこと。
`--codex-home` の場所は指紋に入れず `metadata.json` に記録だけする。

### Slouch 自身を質問セットにする（`self` 系統）

`prepare_self_corpus.py` が、Slouch のソースと設計書（コミット固定）から資料フォルダ・manifest・正解を機械的に作る
（`--out` は新しい空のフォルダ。リポジトリの外）。作ったものはランナーに `--manifest <出力>/manifest.json` で渡す。
`self` は他の 3 系統と別の manifest で評価する（問数は manifest から数える）。`needs_user_review` の付いた問い（食い違い型の正解）は、
利用者の確認が済むまで既定で評価から外れる。確認後に含めるときは `--include-unreviewed`。
一覧型は件数が多いほど Recall が下がりやすく、Python の解析器が無いためグラフはほぼ使われない（manifest の `scoring_notes`）。

### 道具のサーバーの動きを変える前後を比べる

道具のサーバー（MCP）の動き（時間切れの案内・切り詰め・同じ呼び出しの断りなど）を変えるときは、同じ質問の組を変える前と後で
本物の Codex に答えさせ、並べて比べてから入れる。

`ledger_eval.py` は API・取り込みワーカー・回答のワーカーと一緒に、自分の道具のサーバー（HTTP の窓口・`python -m sherpa.mcp_http`）を
専用ポート（`--mcp-port`・既定 18765）で起こす。`sherpa/mcp_http/endpoint.py` の `probe` が「窓口」と返すまで待ち（上限 30 秒）、
応答しなければ質問を流す前に止まる。窓口の宛先は `SHERPA_MCP_HTTP_PORT` で窓口・API・回答のワーカーへ渡し、終わりに回答のワーカー →
取り込みワーカー → API → 窓口の順に止める。ログは `runtime/mcp-<構成>.log`。`prepare` も、ストアを立てる前に窓口を一度起こして確かめてから止める
（`runtime/mcp-prepare.log`）。窓口の Python は `scripts/run-mcp.sh` と同じ順（`PYTHON_BIN` → `SHERPA_VENV` か `.venv`）で、
どれも無ければランナーと同じ Python。

道具の動きを調べるための設定は `--mcp-env SHERPA_MCP_<名前>=<値>`（繰り返し可・`SHERPA_MCP_` で始まる名前だけ。
`SHERPA_MCP_HTTP_PORT` は渡せない）で窓口・API・回答のワーカーへ渡す。渡した値は `metadata.json` の
`mcp_env`・`sherpa_env` に残り、版の指紋にも入る（違う設定の試行は同じ出力フォルダに混ぜられない）。
例: 時間切れをわざと起こすなら `--mcp-env SHERPA_MCP_TOOL_DEADLINE_SEC=2`。

各試行のフォルダには、その回答の調査の記録の `detail.calls`（調べた経路の行に `degrade_reason`・`deadline`・`outer_clipped`・
`exception_code`・`error` が付く）を、今ある API（`/conversations/<番号>/messages/<番号>/investigation?format=json`）で読んで
`calls.json` に保存する。記録が無いときは `{"absent": "<理由>"}`。

手順（出力はどれもリポジトリの外。前と後はコミットが違うので別の出力フォルダ・別の専用ストアにする）:

1. 基準を取る: 変える前のコミットを checkout し、質問を絞って `pilot` を回す（`smoke` は `smoke/` に保存されるので比べには `pilot`）。
2. 変える: 道具のサーバーの変更をコミットする。
3. もう一度取る: 変えた後のコミットで、同じ `--manifest`・`--questions`・`--mcp-env` で別の `--out`・別の専用ストアへ回す。
4. 並べる: `mcp_compare.py` で 2 つの出力を並べる。

```bash
python scripts/bench/ledger_eval.py pilot \
  --manifest /absolute/eval/datasets/converted/manifest.json \
  --out /absolute/eval/results/YYYYMMDD-mcp-base --questions code/q1,multihop/q2 \
  --project sherpa-ledger-eval-f1-a --pg-port 15467 --neo-http-port 17567 --neo-bolt-port 17787 \
  --es-port 19267 --api-port 18167 --mcp-port 18867 --allow-schema-bootstrap

python scripts/bench/mcp_compare.py --base /absolute/eval/results/YYYYMMDD-mcp-base \
  --head /absolute/eval/results/YYYYMMDD-mcp-head --out /absolute/eval/results/YYYYMMDD-mcp-compare
```

`mcp_compare.py` は `mcp-compare.md`（質問ごとの 1 行と合計の行。欄は「前 → 後 (差)」）と `mcp-answers.md`（質問ごとに前と後の回答の本文）を書く。
欄は、道具の呼び出しの数（`calls.json` の `calls`）・同じ引数の再呼び出し・断り（`error` が `duplicate_tool_call`）・期限で途中まで
（`deadline: partial`）・期限で停止（`deadline: stopped`）・外側の切り詰め（`outer_clipped`）・例外（`exception_code`）・縮退の理由ごとの数・
かかった秒・Recall・Precision。「同じ引数の再呼び出し」は Codex のセッション記録（`runtime/users/*/workspace/.codex-sessions/<会話番号>/`）の
`mcp_tool_call_end` を、道具名とキーの順をそろえた引数の JSON が同じ組で数えた 2 回目以降の数（親と下調べ役の合計。引数の中身を
解釈して同じとみなすことはしない）。質問ごとの試行は `ledger_eval.py` の集計と同じ有効な試行を使う。片方にしか無い質問は「無い」、
失敗で終わった試行は「失敗（分類）」と出して落とさない。合計の Recall・Precision は失敗でない試行の平均。良し悪しの判定は付けない。

## 取り込みの負荷を前後で比べる（`gen_office_corpus.py` と `scripts/bench/ingest_load_check.py`）

大量資料の取り込みの時間・メモリ・ディスクを、改修の前後で**同じ入力・同じ条件**で比べる。合否は付けず、表と JSON を出す。

1. 資料を作る（seed・件数・配合が同じなら同じバイト列。旧形式だけは soffice の変換なので揺れる）:
   `python scripts/bench/gen_office_corpus.py --out /abs/c10k --files 10000`
   出力は `corpus/`（トップフォルダが複数）・`manifest.json`（種類ごと・拡張子ごとの件数とバイト・既知の語 `ingestloadmark` を持つ件数・digest）・
   `files.tsv`（1 行 1 ファイル）。配合は `--mix docx=20,pdf_scan=0` のように上書きする（`--help` に既定の配合）。
2. 測る: `make ingest-load ARGS="--corpus /abs/c10k --scenario full,diff,repeat --diff-files 100"`
   - 専用の DB `sherpa_ingest_load` を作り直し、資料を作業場所へハードリンクで写して、専用の資料フォルダ `ingest-load-<id>` として API から登録する。
     取り込みワーカーは `python -m sherpa.ingest.ingest_worker` を 1 件ごとに起こし直す（`run-ingest-worker.sh` と同じ・`nice 10`）。
   - 場面: `full`＝初回の全体・`diff`＝`--diff-files` 件を書き換えて「更新」・`repeat`＝何も変えずに「更新」。`full` が無ければ先頭に足す。
   - 埋め込みは偽物（本文の SHAKE-256 から作る 1536 次元・外へ出ない）。`--embed none` で埋め込みなし。本物のモデル・外部の API は呼ばない。
   - 旧形式は全体設定 `legacy_backend` を `libreoffice` にして変換する（既定。`--legacy-backend none` で変換しない＝資料名だけの知らせ）。soffice は GUI の起動の処理を使うので、サンドボックスの外で流す。
   - 孤児の派生物の掃除は API とワーカーの中で止める（専用の DB にはほかの資料フォルダが無いので、止めないと共有の ES・Neo4j の他人の分を消す）。
   - 終わったら API の削除で資料フォルダを消し、残りの索引・グラフを直接消し、専用の DB と作業場所を消す（`--keep` で残す・`--cleanup <作業場所>` で後から消す）。
3. 前後で比べる: 凍結した作業場所（例 `git worktree add /abs/before <コミット>`）と直した後の作業場所を、同じ `--corpus` で 1 本ずつ流す
   （`--repo /abs/before`）。子のプロセスはその作業場所のコードで動く（Python は `--python`・既定はこの `.venv`）。並列数は `--env SHERPA_MD_WORKERS=4` のように渡し、条件として記録する。

出力は `--out`（既定は OS の一時領域の専用フォルダ）に `summary.json`・`summary.md`・`samples.csv`（場面・秒・項目・値）。
測るもの: 場面ごとの時間（受付から拾うまで・実行・ワーカーの終了まで）、取り込みの回の段ごとの時間（`stage_timings`）、
全文検索で既知の語（`diff` は更新の語）が当たり始める秒と全件が当たる秒、ワーカーと子（MD 化の先読み・soffice）の RSS の合計の最大と
プロセスごとの最大（ps を 1 秒ごと）、ホストの空きメモリの最小（macOS は vm_stat の free＋inactive＋speculative、Linux は MemAvailable）、
コンテナのメモリ（`docker stats` を 5 秒ごと・共有のコンテナはほかの作業の分も入る）、ディスク（派生物・埋め込みキャッシュ・ES の索引・OCR 観測・記録・一時・専用 DB を 10 秒ごとと終わりに）、
結果の完全性（台帳の資料・ES の文書と資料・既知の語で当たる資料・グラフのノード）。

測らないもの: OCR（取り込みは OCR の仕事を積むだけで、OCR のワーカーは動かさない）・Neo4j の資料フォルダごとのディスク（共有のボリューム）・
LLM 成形（既定で切）。ES・Neo4j・PostgreSQL は共有なので、ほかの作業と重なると数字が揺れる。前後の比べは同じ機械・同じ時間帯で続けて流す。

## 検索の比べ（`search_eval_ingest.py` と `search_eval.py`）

取り込みの派生物（OCR の載せ方・図形の文字の添え方）や埋め込みのモデルを変える前後で、検索の取りこぼしを同じ問いで数で比べる。
問いと資料は `eval/search-v1`（5 種類 48 問・資料 70 件。種類と形式は `eval/search-v1/README.md`）。合否は付けない。

1. 取り込む（共有の PostgreSQL・ES・Neo4j を使う。`docker compose up -d postgres elasticsearch neo4j` で起きている前提）:
   `python scripts/bench/search_eval_ingest.py ingest --workdir /abs/tmp/search-eval/base`
   - 資料一式を `<作業場所>/src` に組み（`eval/search-v1/build_corpus.py`）、`scripts/bench/ingest_load_check.py` と同じ経路
     （API で登録 → 取り込みワーカー）で、専用の DB（既定 `sherpa_search_eval`・`--db sherpa_search_eval_<名前>` で分けられる）と
     資料フォルダ `search-eval-<id>` に取り込んで残す。作業場所に `search_eval_state.json`（資料フォルダ・DB の名前・派生物の置き場・
     観測の置き場〔OCR の grep 用の平文〕・取り込みに使ったコミット・埋め込み・OCR）を書く。取り込みの時間などの表は `<作業場所>-ingest/`。
   - 埋め込みは既定で偽物（`--embed fake`・1536 次元・外へ出ない）。`--embed none` は埋め込みなし。
   - `--ocr` で OCR のワーカー（docker のイメージ `sherpa/ocr-worker`・`--ocr-models` の置き場のモデル）も動かし、OCR の仕事が終わって grep 用の平文が公開されるまで待つ
     （OCR の文字は rag.md・ES には入らない）。docker を起こすので、サンドボックスの外で流す。
   - 同じ DB には資料フォルダを 1 つしか置けない（前のを片付けるまで止まる）。前と後を並べて残すときは `--db` を分ける。
   - 改修の前のコードで取り込むときは `--repo /abs/before`（`git worktree add /abs/before <コミット>`）。
     af684b6e4 より前のコードでは、grep は OCR の平文を歩かない（`grep_search` に `ocr` 引数が無いので付けずに呼ぶ。OCR の文字は rag.md 経由で当たる）。
2. 流す: `python scripts/bench/search_eval.py run --state /abs/tmp/search-eval/base --route bm25,grep --label before --out /abs/results`
   - 経路: `bm25`＝`sherpa.es.search.search(vector=False)`・`hybrid`＝同じく `vector=True`（BM25 と kNN の RRF）・`grep`＝`sherpa.grep_tool.grep_search`
     （製品の grep の道具と同じく `ocr=True`＝OCR の平文も歩く。平文の置き場は状態のファイルの `observations` を `SHERPA_OBSERVATION_DIR` に入れて指す。
     `observations` の無い古い状態のファイルでは注意を出し、OCR の平文なしで流す）。
     ES には問いの文（画像の中の文字の問いは画像の中の語）、grep には問いの `grep` の語を渡す。ES は断片を `--k`（既定 50・`sherpa.es.search` の上限の 50 を超える値は受け付けない）件、grep は `--max-hits`（既定 50）件取り、
     資料を初めて出た順に並べて順位にする（grep は見つけた順＝順位付けは無い）。1 つの資料の断片が多いと資料が 20 件に届かないので、
     問いごとの資料の数（`docs`）と「資料が 20 件未満だった問い」の数を表に出す。
   - 出力: `<label>-<経路>.json`（設定・問いごとの順位・上位 20 件の資料・縮退の理由・集計）と `.md`（種類ごとの上位 5／10／20 の割合）。
     `chunk_terms` のある問いは、正解の資料の 1 つの断片（ES は断片の本文の全体を引き直す・grep は返った節）に語が全部そろう「箇所」の割合も出す。
   - 使うコードは既定で取り込みと同じ作業場所（`--repo` で替えられる）。
   - 縮退した問い（hybrid が BM25 だけになった・ES に届かないなど。理由は `reason`）があると、表の見出しと比べの「前・後」の行に
     「縮退 N 問（理由 件数）」を出し、終了コード 3 で終わる（結果は書く）。
3. 比べる: `python scripts/bench/search_eval.py compare --base /abs/results/before-bm25.json --head /abs/results/after-bm25.json --out /abs/results/cmp-bm25`
   - 種類ごとの割合の「前 → 後（差）」と、順位が変わった問いの一覧を `.md` と `.json` に書く。
   - 問いのファイルの sha256・資料の digest・`--k`・`--max-hits` が前と後で違うとき、どちらかの取り込みの終了コード（`ingest_rc`）が 0 でないときは、
     「警告」の行を出す（`.json` の `warnings`）。`run` は取り込みが 0 以外で終わった作業場所では流さない（終了コード 2）。
4. 片付ける: `python scripts/bench/search_eval_ingest.py cleanup --workdir /abs/tmp/search-eval/base`
   （資料フォルダの索引・グラフ・専用の DB・作業場所を消す。ほかの DB・索引には触れない）。

### ベクトルの基準の流し方（本物の埋め込み・まだ流していない）

偽の埋め込みの `hybrid` は道具が最後まで動くことの確かめだけで、数に意味は無い（ベクトルが本文と無関係）。本物で取るときは、
取り込みと検索の両方で同じ設定を使う（索引の `_meta` の提供元・モデル・次元が合わないと BM25 だけに落ちる＝`reason` に
`vector_feature_mismatch` が出る）。全体設定を JSON で渡し、登録の前に専用の DB へ書く（`--embed system`）。検索の側は同じ DB の設定を読む。

```bash
# Ollama の bge-m3（1024 次元）。接続先は手元か LAN の Ollama
echo '{"embed_provider": "ollama", "ollama_embed_url": "http://<host>:11434",
       "model_catalog": {"ollama": {"embed": {"allowed": ["bge-m3"], "default": "bge-m3"}}}}' > /abs/tmp/embed-bge-m3.json
python scripts/bench/search_eval_ingest.py ingest --workdir /abs/tmp/search-eval/bge-m3 --db sherpa_search_eval_bge \
  --embed system --system-settings /abs/tmp/embed-bge-m3.json
python scripts/bench/search_eval.py run --state /abs/tmp/search-eval/bge-m3 --route bm25,hybrid --label bge-m3 --out /abs/results

# OpenAI（text-embedding-3-small）。鍵はファイルに書かず、標準入力で渡す（`-`）
op read "op://<vault>/<item>/<field>" | python3 -c 'import json,sys; print(json.dumps({"cloud_provider": "openai", "openai_api_key": sys.stdin.read().strip()}))' \
  | python scripts/bench/search_eval_ingest.py ingest --workdir /abs/tmp/search-eval/openai --db sherpa_search_eval_openai \
      --embed system --system-settings -
python scripts/bench/search_eval.py run --state /abs/tmp/search-eval/openai --route bm25,hybrid --label openai --out /abs/results
```

- `--embed system` の経路（設定を書いて製品の埋め込みのまま取り込む）は、本物のモデルを呼ぶため、まだ流していない。
  初回は取り込みの出力（`<作業場所>-ingest/summary.md` の「ES の埋め込み」の段・索引の文書数）と、`run` の `reason` が空であることを確かめる。
- OpenAI の鍵の保存の形（中央の設定 `openai_api_key` をそのまま書けるか）は、流す前に `sherpa/store/settings.py` の書き込みで確かめる。

### 質問から回答まで（エージェントがどの道具を使ったか）の取り出し方

この道具は検索の関数を直接呼ぶだけで、エージェントが道具を選ぶところは見ない。後の段で質問から回答までを見るときは、
`ledger_eval.py` の試行のフォルダ（`trials/<構成>/<system>/<id>/`）から、使った道具の列を次の 2 つで取り出せる（調べた範囲。まだ道具にはしていない）。

- `calls.json`（`ledger_mcp.save_conversation` が回答の調査の記録 `/conversations/<番号>/messages/<番号>/investigation?format=json` の
  `detail.calls` を保存したもの）の `route`: 呼び出し順の 1 行 1 呼び出しで、`tool`（道具の名前）・`role`（親か下調べ役か）・`query`（検索語）・
  `count`・`status`・`docs`（見つかった資料と `rank`）・`mode`（hybrid／keyword／vector）・`degrade_reason` を持つ。
  `[r["tool"] for r in calls["route"]]` が使った道具の列。行は上限（`tool_call_log.ROUTE_MAX_ROWS`）で切られ、省いた数が `route_omitted` に出る。
  記録が無い試行は `{"absent": "<理由>"}`。
- Codex のセッション記録（`runtime/users/*/workspace/.codex-sessions/<会話番号>/`）の `mcp_tool_call_end`: `mcp_compare.session_repeats` と同じく
  `scripts/conversation_trace.read_threads` で親と下調べ役のスレッドを読み、`payload.invocation.tool`・`arguments` を順に並べる（切られない）。
- 回数だけなら `answer.json` の `call_stats.tools`（`ledger_scoring.observed_tools`）。順番は持たない。

画像の中の文字の問い（eval/search-v1 の `image`）で「OCR を含む grep を使ったか」を見るなら、`route` の `tool` が grep の道具
（`ripgrep_search`）で、`query` が問いの画像の中の語を含み、`docs` に正解の資料が出たかを数える。

## 質問から回答までの測定（`answer_eval.py`）

回答に時間がかかる件の内訳を手元で測る。本物のモデルで質問から回答までを流し、1 ターンの時刻・時間の内訳・道具とシェルの使い方・
正解の資料の当たりを集める。合否は付けない（表だけ）。出力（JSON・表）に本文・資料名・検索語・問いの文は書かない（問い ID と数だけ）。

1. 取り込む（共有の PostgreSQL・ES・Neo4j を使う）: `python scripts/bench/answer_eval.py ingest --workdir /abs/tmp/answer-eval/work`
   - 資料は既定で `eval/search-v1`。`--corpus` を繰り返して重ねられる（`build_corpus.py` のある評価セットはその場で組む・
     `gen_office_corpus.py` の出力〔`corpus/`＋`manifest.json`〕・素のフォルダ）。同じ相対パスが 2 つの元にあれば止まる。
   - 経路は検索の比べと同じ（`ingest_load_check.py` の API で登録 → 取り込みワーカー）。専用の DB は既定 `sherpa_answer_eval`
     （`--db sherpa_answer_eval_<名前>`）、資料フォルダは `answer-eval-<id>`。作業場所に `answer_eval_state.json` を書く。
   - 埋め込みは既定でなし（`--embed none`＝BM25 だけ）。`--embed system --system-settings <JSON>` で製品の埋め込み（例 Ollama の bge-m3）。
     画像の中の文字の問いを見るなら `--ocr`（docker を起こすのでサンドボックスの外で）。
2. 流す（Codex のサンドボックスを使うので、サンドボックスの外で）:
   ```bash
   python scripts/bench/answer_eval.py run --state /abs/tmp/answer-eval/work --model gpt-oss:20b \
     --ollama-url http://<host>:11434 --ids PH-01,ID-01 --depths quick,deep --scopes narrow,wide --repeats 1 --turn-limit 1800
   ```
   - 回答の構成（`--construct`）: `codex_ollama`（既定）・`codex_openai`（`--openai-key-env <環境変数の名前>`。
     鍵の値は標準入力で `codex login --with-api-key` に渡し、この回だけの CODEX_HOME〔`answer-run/<id>/codex-home`・0700〕に置いて、終わりに〔失敗でも〕消す。
     どの構成の run も作業場所の共有の codex-home は使わない。まだ流していない）。
     Ollama は最初に `/api/tags` でモデルの有無を確かめる。
   - `codex_openai` は費用の中継（`answer_eval_relay.py`）を必ず通す: `--budget-usd <線>`・`--question-max-usd <1 問の上限>`（どちらも必須）・
     `--max-output-tokens`（中継が要求に入れる出力の上限・既定 16000）・`--prices`（既定 `scripts/bench/openai_prices.json`・出典の URL と確かめた日付つき。
     表に無い・単価不明のモデルは流さない。製品は接続先を差し替えると `gpt-5.5` の名前のままでは送らないので、別名 `gpt-5.5-2026-04-23` を渡す）。
     - 中継は 127.0.0.1 の TLS（この回だけの CA を子の `SSL_CERT_FILE` に足す）で待ち、測定の DB の接続先（`openai_endpoint_kind=custom`・`openai_base_url`）を
       中継へ向け、中央キーにはこの回だけの合言葉を書く。本物の鍵（`--openai-key-env` の環境変数）は中継のプロセスの中だけにあり、上流
       （https の api.openai.com だけ）へ送るときに合言葉と差し替える。終わったら接続先を元に戻して合言葉を消す（中継のままのときだけ）。
       測定の DB に中央キーが既にあれば流さない。同じ測定の DB の run は 1 つだけ（その DB の advisory lock を run の終わりまで持つ＝別の作業場所からの run も排他）。
     - 中継は本文のトークン数を tiktoken の o200k_base で数える。tiktoken は製品の依存に入れず、測定のときだけ一時の環境に載せて起動する
       （プロジェクトの .venv を土台にする。読めなければ中継を起こさず止める。中継を使わない構成は tiktoken なしで動く）:
       ```bash
       OPENAI_MEASURE_KEY="$(op read 'op://<保管庫>/<項目>/credential')" uv run --no-project --with tiktoken==0.14.0 --python /abs/Sherpa/.venv/bin/python \
         python scripts/bench/answer_eval.py run --state /abs/tmp/answer-eval/work --construct codex_openai \
         --model gpt-5.5-2026-04-23 --openai-key-env OPENAI_MEASURE_KEY --budget-usd 6 --question-max-usd 2 --ids IM-01
       ```
       （手元の uv のキャッシュに tiktoken 0.14.0 と o200k の語彙があれば `--offline` でも起動できる。）
     - 要求ごとに最悪額（入力の上限＝送る JSON の本文の UTF-8 のバイト数〔1 トークンは 1 バイト以上〕・出力の上限 × 最も高い単価・Standard に固定）を押さえ、確定した費用 ＋ 通している最中の
       最悪額 ＋ この要求の最悪額 が線と 1 問の上限の両方以下のときだけ送る（超えるなら送らずに 400 を返す＝課金されない）。応答の usage で
       確定し、usage が読めない・途中で切れた・上流の 5xx は最悪額、送っていない・推論の前に断られた（400/401/403/404/429）は 0。
       転送するのは POST /v1/responses と GET /v1/models だけ（ほかのメソッドとパスは転送の前に断る）。鍵は起動時に形（空白・制御文字なし）を確かめ、
       中継の中の例外は型の名前だけを記録する（値は出さない）。usage で確定するのは上流の応答を最後まで受けたときだけで、ほかはどの失敗も最悪額。
       usage は空行で閉じた SSE のイベントのうち type が response.completed のものからだけ読む。上流の 200 以外の応答は、本文を状態の番号だけの
       決まった文に置き換えて子へ返す（応答ヘッダは許可したものだけ）。接続先を中継に向けるときは版の指定と認証ヘッダの形も消し、終わりに、
       この回が書いた値のままの欄だけを 1 つのトランザクションで元に戻す（ほかで保存された値には触らない）。
       送るのは許可した形の要求だけ（固定版の Codex 0.162.1 が Slouch の測定で送る形＝`tests/fixtures/answer_eval/codex_0.162.1_requests.json`。
       欄・入力の項目の型・道具の型〔function・custom・namespace・手元で動く tool_search〕・決まった値〔store=false・stream・Standard〕）。
       ほかの欄・型・値が 1 つでもある要求は送らない。暗号化された推論（`encrypted_content`）を含む要求は送る（2026-12-16 の利用者の決定: 架空の資料だけを
       対象に条件つきで認める。条件＝これまでの費用を含めて総額 20 ドル以内・GPT-5.5 の今回の比べは 12 ドル以内・費用が判断できなければ止める・上限を超えるおそれが
       あれば測る数を減らす）。暗号化を含む要求の入力の最悪値は バイト数 ÷ 2.16 × 2（2.16 は上の実測の最小の比＝gpt-6-luna の 5 問目。2 は余裕の係数）。
       **この比は実測の最小値であって、費用の上限の保証ではない**（公式の記述に暗号文の大きさと課金のトークン数の関係は無い）。usage の入力がこの値を超えたら中継を止める。
       暗号化を含まない要求の最悪値は従来どおり本文のバイト数。各応答の usage で確定した額を足し、次の要求の前に 確定した費用 ＋ 通している最中 ＋ この要求の最悪額 が
       線を超えるなら送らない。応答に usage が無い・読めない・途中で切れた・上流の誤りのときは、最悪額で確定して中継を止める（0 ドルとして扱わない）。
       線は 1 回の測定ごとに `--budget-usd`・`--question-max-usd` で渡す（コードに埋め込まない）。総額 20 ドルの残りと今回の枠の小さい方を `--budget-usd` に渡す
       （GPT-5.5 の比べなら 12 と「20 − これまでの費用」の小さい方）。長い入力の割り増しの判定は、o200k のトークン数 × 1.05 ＋ 2,000 の見積もりが 240,000 を超える要求を送らない形（境の 272,000 に
       12% の余裕）で、見積もりが実際より 13% 以上少ないときだけ割り増しの要求が通りうる（その要求の費用は usage で確定し、押さえは本文のバイト数で多めに取る）。
       Codex の版を上げたら、偽の上流で要求を記録し直してこの一覧を見直す。usage の入力が入力の上限を超えたら中継を止める。次の問いは 残り ≥ 1 問の上限 のときだけ始め、前の問いに終わりの出来事が
       無い・通している最中の要求が残るときは中継を止めて run を終える。鍵の環境変数は読んだらすぐこのプロセスの環境から消す。
       測定の問いは画像・ファイルを見ない前提（Codex が画像を開くと、その要求は送られずに問いが途中で終わる）。
     - 記録は作業場所の `answer-run/<id>/relay.jsonl`（要求の番号・モデル・usage の数・見積もりだけ）。結果は `cost`（run）と各ターンの `cost`。
       見積もりの上限であって請求額ではない（正確な額は OpenAI の管理画面で確かめる）。
     - **前提（測定専用の道具）**: 測定する人は 1 人・測定の間は管理者が全体設定（接続先・中央キー）を変えない・下調べ役は使わない（測定の DB に
       `codex_worker_model` を書かない）。測定の DB の設定の読み取り・切り替え・戻しの間の管理者の同時の操作と、戻しの最中の SIGTERM は、この前提で受容する。
       前提が破れたことは、開始時（中継に向けた直後に接続先・中央キーがこの回の値か）と終わり（戻す前に同じ照らし合わせ）で確かめ、違えば流さないか、
       変わった欄に触らずに NG に書く。
     - **前提だけでは防げない残り（これが残る間は有料の測定を始めない）**:
       - 予算: 長い入力の割り増し（入力が 272K トークンを超えると入力 2 倍・出力 1.5 倍）は、o200k の見積もりが実際より 13% 以上少ないときだけ通りうる。
         通ったときの超過は、押さえ（本文のバイト数・実際の要求でトークン数の 3.7 倍前後）が割り増しを吸収しきれない分だけ。
       - 予算: 単価の表は手で写した値で、価格の改定や表に無い料金が入ると見積もりが実際を下回りうる（下の手順で流す直前に出典で確かめる）。
       - 秘密: 本物の鍵は起動のコマンドに直接書かない（シェルの履歴に残る）。上の例のように 1Password から読んで渡す。
     - **単価を流す直前に確かめる手順**: ① 使うモデルの `openai_prices.json` の `source` の URL を開き、Standard の入力・キャッシュ入力・出力・
       書き込みの単価と長い入力の割り増しが表と同じか確かめる ② 同じなら、そのモデルの `checked` をその日に書き換える（違えば表を直して書き換える）
       ③ 流す。結果の `cost` の `price_source`・`price_checked` に、使った出典と確かめた日が残る。
   - Codex CLI は製品と同じ固定版（`scripts/install/codex-version.env`）を子の PATH の先頭に置く（`--codex-bin`・既定 `tools/codex/bin`。一式がそろわなければ止まる）。
     作業場所に `tools/codex` が無ければ `make codex-install`（か `scripts/install/codex_install.sh`）で用意するか、置き場を `--codex-bin` で渡す。PATH の codex を使うのは `--codex-bin path` のときだけ。使った版は出力の meta に出る。
   - 問い（`--questions`・既定 `eval/search-v1/questions.jsonl`）を `--ids`・`--kinds`・`--limit` で絞り、問い × 範囲（`narrow`＝正解の資料の
     共通の親フォルダ・`wide`＝資料フォルダ全体）× 深さ（`quick,standard,deep,max`）× 回数 だけ順に 1 本ずつ流す。
   - `--env KEY=VALUE`（繰り返し可）は子（API・回答のワーカー・窓口）へ環境変数を足し、出力の meta に記録する（鍵の類の名前は受け付けない）。
   - `--narrow-top` は narrow を正解の最初の資料のトップフォルダにする（既定は正解の共通の親フォルダ）。
   - `--capture-input` は Codex と Ollama の間に 127.0.0.1 の中継（`answer_eval_capture.py`）を置き、最初の往復の入力を部品
     （基本の指示・開発者の指示・AGENTS.md の節・依頼文・会話の履歴・道具ごとの説明）ごとの文字数で出す（本文は残さない）。
     中継を通すと応答の流れが変わりうるので、内訳を見る 1 ターンにだけ使い、時間の測定には使わない。
   - 1 ターンの上限（`--turn-limit`・既定は製品と同じ 5400 秒）は回答のワーカーの `SHERPA_CODEX_WALL_CLOCK_LIMIT_S` に入る。
     上限＋300 秒で止める依頼を送り、さらに 180 秒で打ち切る（`timeout`）。
   - API・回答のワーカー・道具の窓口のログと Codex の会話の記録は作業場所の `answer-run/<id>/`・`users/` に残る（出力には入れない）。
3. 出力（`--out`・既定は OS の一時領域の専用フォルダ）: `answer_eval.json`（ターンごとの記録・範囲と深さごとの集計・道具とプログラムの合計。
   ターンが終わるごとに書き直す）と `answer_eval.md`（表）。1 ターンの記録:
   - `times`（送信からの秒）: `start`（Codex の開始）・`first_event`・`first_tool`・`first_evidence`（道具の出力に正解の資料の
     相対パスが初めて出た時刻。一覧の道具・ls や find だけのコマンドの出力・失敗の応答・引数は見ない）・`first_agent_message`・`first_text`（回答の本文）・`final`（確定）
   - `timeline`（`turn_timeline.py` の合計: モデル待ち・MCP・往復数・再送の入力トークン）・`breakdown`（本体のスレッドの割合・重なりは 1 回だけ数える）・`children_busy`（下調べ役の道具とシェルの時間）・`metrics`（turn_metrics の列）
   - `tools`（会話の記録の道具ごと）・`tool_log`（codex.log の道具の呼び出しの記録: 回数・時間・同じ引数の繰り返し・期限切れ・混雑）・
     `window`（窓口が受けてから返すまで）・`shell`（回数・時間・出力の大きさ・プログラム名ごとの回数）
   - `gold`（回答の出典に正解の資料が挙がったか・再現率・正解以外の出典の数 `other`・問いの `distractors` の資料を出典に挙げた数）・
     `items`（網羅の問いの必須の項目の名前が回答の文に出た数と再現率）
   - 取れない値（窓口の待ちだけの時間・途中まで返した期限切れ・簡易の内訳）は表の「取れなかった値・注意」に出す。
4. 片付ける: `python scripts/bench/answer_eval.py cleanup --workdir /abs/tmp/answer-eval/work`

### 測定の前と後の確かめ（`answer_eval_integrity.py`）と前後の比べ（`answer_eval_compare.py`）

- 資料は許可リスト（資料の一覧: 相対パス・大きさ・sha256 の TSV）で確かめる。評価セットの許可リストはリポジトリに置く
  （`eval/biz-v1/corpus.manifest`・`eval/search-v1/corpus.manifest`〔`build_corpus.py` で組んだ結果の一覧〕）。資料を変えたら
  `python scripts/bench/answer_eval.py manifest --corpus eval/<評価セット> --out eval/<評価セット>/corpus.manifest` で作り直す。
- `ingest` の `--corpus` の元ごとの取り込む木と許可リスト: `build_corpus.py` のある評価セット＝組んだ `corpus/` と `corpus.manifest`／
  `corpus/` と `corpus.manifest` を持つ評価セット／生成器の出力＝`corpus/` と `files.tsv`／フォルダ `X` の隣の `X.manifest`。
  どれでもなければ取り込まない。元の木ごとに、重ねる前に許可リストと完全に一致するかを確かめ、重ねた後の木も許可リストの和と比べる。
  余分・不足・大きさや中身の違い・シンボリックリンク（ディレクトリもファイルも）・普通のファイルでないもの・読めない所は、
  全部止める理由（終了コード 2・パスは端末にだけ出す）。許可リストの和は `<作業場所>/src/corpus.manifest` に書く。
- `run` の前に、登録した資料フォルダを許可リスト（既定 `<作業場所>/src/corpus.manifest`。それより前の取り込みの作業場所は
  `--manifest eval/<評価セット>/corpus.manifest`）と取り込んだときのハッシュで同じように確かめ、合わなければ始めない。
- 結果に書くもの: `corpus`（件数・大きさ・全体の sha256・拡張子ごとの件数・許可リストの件数とハッシュ・取り込みとの比べ。資料名は書かない）・
  `conditions`（対象のコミットの全桁と未コミットの変更の数・Codex の版・構成・モデル・深さ・範囲・回数・1 ターンの上限・問いの一覧と
  中身のハッシュと ID・埋め込みの方式と接続先の種類とモデルと次元・OCR・子へ実際に渡した全部の環境変数の名前と値の sha256 の先頭
  〔値は書かない。この回だけの置き場と窓口の番号・実行ごとに変わる値は印。checkout と作業場所のパスは印に替えてからハッシュにする〕）。
  meta の文も `conditions` から作る。
- 測定の後に、ターンごとの集計（道具・シェル・コードの実行・本体の往復・再送の入力トークン）を、会話の記録を 1 行ずつ数え直した値・
  道具の呼び出しの記録（codex.log の道具ごとの回数）・turn_metrics と突き合わせる（ターンの `reconcile`）。合わないものと、
  片方が無く照合できないものは md の「集計と記録の不一致・照合不能」に並べ、problems にも書く（終了コード 1）。
- 前後の比べ: `python scripts/bench/answer_eval_compare.py <前の結果> <後の結果> [--intended commit] [--out 比べ.md]`。
  比べるのは新しい形式（`conditions` の `format`・環境変数は名前とハッシュだけ）の結果どうしだけで、そうでなければ
  「旧形式なので比べられない」と出す（終了コード 1）。問いの ID・範囲・深さに重複がある結果も比べない。
  比べの条件は「`--intended` で許した項目をキーのタプルのパスで取り除いた `conditions` を `json.dumps(sort_keys=True)` した文字列が
  同じこと」だけで、展開や正規化はしない（型の違い・配列の中身も区別される）。違う項目（片方にだけある項目も）をキーのタプルのパスで並べ、
  None（照合不能）が 1 つでもあれば一致としない。表に値を出すのは記録の側で決めた既知の項目と環境変数のハッシュだけ（辞書は丸ごと出さない）。
  `--env` で明示した変数は、置き場・実行ごとの印に替えず、渡した値のハッシュを記録する。
  一致しなければ差と増減率を出さない（終了コード 1）。わざと変えてよいのは比べる目的の条件（`--intended commit`
  〔commit・dirty・branch〕・`construct`・`model`・`env.<名前>`）だけで、ほかの名前は受け付けない（終了コード 2）。
  記録する側（`integ.conditions`）は、明示的に既知と分かる値だけを残し、取れなかった値・形の不正な値は None にする
  （`integ.FIELD_CHECKS`）。埋め込みの条件は、測定の全体の設定（`--ollama-url` など）を DB に書いた後に取る。
  実測の充足は条件の一致と別に判定して出す: 実測は答えで終わり（status answer）・完了が complete・失敗の印（agentic_failure）が無く・
  確定の時間がある回だけ。記録した問い × 範囲 × 深さの予定の組のうち、前後それぞれ設定どおりの回数を実測できた組を数え、
  足りない組（未実測の組も含む）は件数と ID・実測の回数を出す。差と増減率は、条件が一致し、かつ実測が充足した組だけに出す。
- `run` は問いの ID・範囲・深さに重複があれば始めない。`build_corpus.py` を実行するのは、リポジトリの `eval/` の中の
  既知の評価セット（`BUILT_EVAL_SETS`・今は search-v1）だけで、ほかの資料では台本を実行せず一覧を取るだけにする。
