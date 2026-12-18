# CLAUDE.md — 業務AI基盤

現行設計の入口は **`docs/01-現行設計の入口.md`**（着手前に一読・正典/as-built へ誘導）。
このファイルは Claude Code が毎セッション守るべき「振る舞いの契約」。

## プロジェクト概要

社内業務ドキュメントを対象に、Codex エージェント中核の Agentic RAG で
検索・分析・改修の影響範囲調査・ドキュメントチェック・トラブルシュートを行う基盤。

スタック: WSL / FastAPI / Codex CLI / OpenAI API / Ollama / Elasticsearch / Neo4j / RDB

**コンセプト（決定2026-09-19）**: Sherpa は**ソースが神様**として検索し回答する。新規開発 PJ 向けの RAG
というより、保守運用・改修など**すでにあるシステム**で最大限効果を発揮するアプリ。設計書とソースが
食い違えばソースを正とし食い違いを報告する。評価（見直し）は根拠の量でなく必要な根拠種別（ソースは常に
必須・選んだ範囲にソースが無いときは止めずにその旨を出す）の充足で判定する。グラフ・ES が不調でもソース直読（grep／原本読取）で回答する＝グラフ不調は回答
不能の理由にしない。一次情報は内部リポの提案書（2026-09-19・非公開）。

## 厳守ルール（振る舞いの契約）

### ファイル/ディレクトリ
- 登録ディレクトリ（資料フォルダ。コード上の名前は `world`）配下（本番 `data/kb/{world}/…`）は **読み取り専用**。編集・削除・移動を絶対にしない。
  （フォルダ木＝範囲そのもの＝鏡。Office/PDF系は決定的MD、cobol/jcl/copybook は plain text・MD化しない）
- ただし dev の `fixtures/corpus/**` は**テストデータ＝再構成・変更可**（制約はテストが緑のままであることだけ・決定2026-06-28）。本番の READ-ONLY と混同しない。
- 書き込みは `users/{user_id}/workspace/` のみ。成果物は `workspace/outputs/` に出力する。
- 個人アップロード（`workspace`）は **grep のみ**。ベクトル/グラフ RAG に索引化しない。

### 検索・経路
- 経路は依頼内容で選択: 直接 grep（共有 `md/` ＋ ソース原文 `src/` ＋ 個人 `workspace/`）/ RAG-ES / RAG-Neo4j。
- RAG（ES・Neo4j）は **共有 KB のみ**。個人ファイルは RAG の引用元に出さない。

### 範囲スコープ（**取り込みモデルは `docs/03-鏡モデル.md` が正典**・決定2026-06-28）
- **「ディレクトリの鏡」**＝登録ディレクトリ全体が**1つの資料フォルダ**（1グラフ＋1 ES インデックス）。フォルダ木が**そのまま範囲**。
- **範囲はフォルダのフィルタ**（どの階層でも＝部分木を1つの資料フォルダとして検索/分析）。グラフも ES も同じフィルタ。
- **同一性＝パス**（複製は別ノード）。**リンク（COPY/CALL）＝同世代（トップフォルダ）内の最近傍**・世代跨ぎなし。同名は「対応」関係で表示。
- **即反映（ライブ鏡）**：更新＝置換／削除＝消える。**「版」概念はアプリから撤去**（世代＝トップフォルダ／履歴・差分は Git は検討事項）。
- Neo4j は **資料フォルダ単位**（論理1つの資料フォルダ＋フォルダフィルタ）。物理分離は将来の最適化。※旧「版」中心表現は MIRROR-MODEL に置換済。

### モデル分担
- メイン = OpenAI API、サブ = ローカル LLM（`--oss`）。
- 検索/RAG クエリ生成はサブが下書き → メインが検証 → 実行。

### 会話・共有
- 会話履歴の正本は DB。各会話に Codex `session_id` を紐付け、`resume` で継続。
- 共有はログイン必須＋招待ユーザーのみ＋閲覧専用＋有効期限。

### コメント規律（決定2026-10-02）
- コードのコメント・docstring に書くのは次の4つだけ: ①その関数・クラスが何をするか（1〜2行）②説明資料
  （`docs/design/*.md`）に対応する節があればその紐づけ（例 `設計: docs/design/simple.md「リクエスト送信」`・
  設計書と同じ言葉で書く）③段階のある処理は段階ごとの短い手順（`# ① … ② … ③ …`）④破ると事故になる守ること（理由は書かない）。
- 経緯・修正履歴・RV／台帳の番号・日付・過去の提案書への参照・「なぜそうしたか」の長い説明は書かない
  （経緯と理由は課題管理簿・提案書・説明資料・Git へ。一般化できる教訓は `docs/17-開発の教訓.md` へ）。

### 削除
- 削除は `documents` 台帳を辿り、**原本（`uploads/` or ソース `src/`）・MD・ES・Neo4j** の派生物まで一括伝播。

### セキュリティ
- メイン推論は外部 OpenAI。「渡す」の可否はこの3行で判定する（**拡張子の許可リストは安全の
  判断根拠ではない**＝解析器の割り当てと種別表示にのみ使う。安全は秘匿判定が担う）:
  - 本文テキスト・画像を推論の入力として送るのは**可**（要求の本文に載せて送る形。Codex が資料の画像を開く `view_image` もこれに当たる）。
  - ファイルを外部クラウドへアップロードして永続化するのは**不可**（Files API 不使用）。
  - 秘匿ファイル（`ingest.text_kind.is_sensitive`）の本文を送るのは**不可**。
  区分によるローカル振り分けは将来拡張。
- 一時 embed（チェック時）は**共有 KB インデックスに書かない**。クエリベクトルのみで
  照合 → 破棄し、個人文書を RAG の引用元に出さない。
- 鍵・トークン・`.env` の内容を端末に出さない（cat/echo 禁止）。確認は長さ/接頭辞か実呼び出しのステータスコードのみ
  （PreToolUse フック `scripts/claude-hooks/deny-secrets.sh` が機械的に拒否する）。

### 実環境の固有名（記録に残さない・決定2026-09-24）
- 利用者の実環境（試験環境）に由来する社内固有の名前を、リポジトリ（コード・テスト・文書・RV 台帳）・コミットメッセージ・
  RV への依頼文・メモに**書かない**。対象＝プログラム/ソースのファイル名・画面/帳票名・項目名・設計書名・コード値・
  ホスト名/パス/IP・利用者の質問文そのもの。
- 一般名に置き換える（例: 対象帳票・バッチ側のソース・SQL を持つソース・画面側の定数定義・区分・日付項目・詳細設計書）。
  テストの例文や開発用データ（`fixtures/`）に使う名前も架空のものにする（実環境と無関係な名前＝公開の評価データや
  架空のサンプルは対象外）。評価の結論も一般化して書く。
- 公開リポジトリへ書き出す前に、該当しそうな名前が無いかを確かめる（CLAUDE.md も公開される＝この節にも固有名を書かない）。

### 作業委譲（Claude Code サブエージェント運用）
- タスク実行は適切な粒度で `.claude/agents/` のサブエージェントへ委譲（self-contained な指示＝対象・既存規約・受け入れ条件・やらないこと）。
  メインは**立案・契約管理・検収**（diff レビュー＋作成物ごとの Codex RV）。自己判断の例外は可。
- モデル3段: コーディング＝`feature-implementer`（Sonnet 既定）／軽微・機械的＝`light-task-runner`（Haiku）／
  文書作成＝`doc-writer`（Sonnet）。**Opus は設計判断が濃い例外のみ**（使ったら理由を報告）。迷ったら軽い方から。
- 対象ファイルが重ならなければ**並行実行**。サブエージェント/テストは10分級前提で**一発完走**（細切れの待ち・ポーリングをしない）。
- 並列レーンは `lane` スキル（`.claude/skills/lane/`）で起票→委譲→検収→合流する。サブエージェントの完了報告は
  参考情報＝検収はメインが `make gate-slice BASE=main` を自分で走らせた出力だけを根拠にする（自己申告・スモーク数値は根拠にしない）。

### 開発の型（正典＝`docs/20-開発ハーネス.md`）
- ループ: 提案書→スライス→委譲→検収→敵対 RV（1巡以上・台帳）→最小是正→段階ゲート→マージ→現在地への追随→
  変わった前提を書いて次スライスを再考。
- 敵対 RV の前提3点（閉域LAN・最大20人・単一worker）・指摘の3分類（契約違反/データ破壊/セキュリティ＝採用・
  エッジは受容記録が既定・改善案は却下）。
- テスト規範（要約）: 新規は実害の再現に限る・モックは外部境界だけ・単体・契約テスト（印 `slow` 以外の全件）は壁時計上限あり・1 秒以上かかるテスト関数は印 `slow`。
  是正ごとは関係する試験だけ（`make gate-slice`）、全件は RV クローズ後の最終コミットで1回。
- 2エージェント同一チェックアウト禁止＝**worktree 分離**。Agent の worktree は `origin/main` 基点＝`make hooks`
  の post-checkout でローカル main へ揃える（レーン指示でも `git merge-base main HEAD` を確認）。詳細は 20 を参照。

## 正典・詳細への入口（契約の根拠）

- **取り込み/範囲/同一性の正典＝`docs/03-鏡モデル.md`**（登録ディレクトリ＝1つの資料フォルダ・範囲＝フォルダ prefix・同一性＝パス・即反映・
  「版」概念は撤去。登録フォルダの直下のフォルダ（トップフォルダ）＝システムの境界で、**構造リンクも言及エッジ
  （`DOCUMENTS via="mention"`・辞書突合で Document→コード）も同じトップフォルダの中だけで張る**＝`docs/05-グラフ語彙.md` §2/§5 参照）。
  実装＝`ingest/graph/`（旧の入口 `ingest/world_graph.py` は試験のために残す）／`ingest/world_neo4j.py`／`worlds.py`／`scope.py`。
  **退役した概念・API（版ライフサイクル・旧 canonical_id の版修飾・auto-scope 推定/要確認(scope)・`versions`/`merge`/`neo4j_load`/`semantic`・
  検索接続前の並走chunk系統＝`search_render`/`chunker`/`status_semantics`・`.search_blocks.jsonl`/`.chunks.jsonl`・
  OCR 観測の検索専用描画＝`observation_render.render`/`render_many`・`.rag_observations.md`/`.rag_observation_chunks.jsonl`・
  **OCR の反映の回（`runs/ocr_reflect.py`・`ingest_runs.op='ocr_reflect'`・`ocr_documents` の反映の欄）・OCR の先読み
  （`ocr_prefetch`・`ocr_prefetch_jobs`）・OCR の結果の rag.md／初回の取り込みへの合流・OCR の `.ai_observations.jsonl`
  （`observation_render.py` ごと）**（2026-12-13＝OCR は grep 専用の後追い。OCR の文字は DB の結果から作る grep 用の平文
  `{observation_dir}/ocr-text/{rel}.ocr.md` にだけ入る）・**rag/legacy 系統切替トグル**（`SHERPA_SEARCH_RAG_GREP`／
  `SHERPA_SEARCH_RAG_ES`／`SHERPA_ES_PARENT_RETURN`・rag_chunks 破損時の per-file legacy 縮退は
  別契約のため対象外）・**`usage_metering`**（system_settings フィールド・env `SHERPA_USAGE_METERING`・
  `metering.enabled()`）・**`SHERPA_EXEC_EVENT_V2`**（v1 平坦ログへの退避分岐）・
  **`SHERPA_AGENTIC_EVIDENCE_VERIFY`**（機械検証の明示 OFF 退避口）
  （TOGGLE-RM・2026-09-03＝実益のない切替の概念ごと撤去・常時ON化）・
  **調査の方式 B（`plan_gate`・Sherpa が final ごとに受理を決める計画書方式）と方式の切り替え `SHERPA_LEDGER_STYLE`・
  評価専用の `SHERPA_LEDGER_GATE_DRYRUN`・注記 `target_unresolved`**（2026-11-06＝C-check に固定・A の JSON 台帳は素の Codex 等の道で残る）・
  **意味層 LLM 抽出（`graph_extract.extract_world`/l_extract）・`concept_propose`/`auto_bridge`/`concepts.json`・
  `REALIZES`・概念ラベル7種（`Parameter`/`BusinessRule`/`Function`/`Screen`/`Report`/`Standard`/`Incident`）と
  概念エッジ7種（`USES`/`REFERENCES`/`IMPLEMENTED_BY`/`PRODUCED_BY`/`CONFORMS_TO`/`RELATES_TO`/`REALIZES`）・
  確実/要確認判定（ノードの `extraction_method` による信頼度分岐・影響一覧のフィルタチップ/行バッジ）**
  （GRAPH-SRC・2026-09-04＝ソース正典化で撤去・復活させない）・
  **意図分類の AI（依頼の仕分け・Tier2）＝`intent_llm`・使えるモデルの用途 `intent`・利用の記録の kind `intent` を書く処理（過去の行は残す）**
  （2026-11-30＝曖昧な質問は確認カードに固定）・
  **下調べ役と見直し役（`multi_agent`）・管理画面の下調べ役のモデル `codex_worker_model`・最大の見直しの回数 `max_review_rounds`**
  （2026-12-16＝成功の記録が 0 件で撤去・起動の引数は常に `features.multi_agent=false`）は復活させない。**
- **画面の最上位原則＝`docs/04-画面の原則.md`**（タスク起点・専門用語ゼロ・回答末尾に出典＝原本DL）。利用者UC（UC-1〜3）は全て
  **会話で依頼→会話に答え**（`docs/12-ユースケース.md`）＝チャットが主入口。初期 MVP・縦切りの経緯は内部リポの文書（非公開・履歴）。
- **GraphRAG オントロジー＝`docs/05-グラフ語彙.md`**（網羅性優先＋経路を返す／クローズド語彙／決定的構造のみ事前計算・意味の解釈はクエリ時のエージェント）。影響分析の抽出・クエリはこれに従う。
- **as-built／現在地**: 認証/共有/監査/個人workspace＝`docs/06-認証と個人領域.md`／データモデル＝`docs/07-データモデル.md`／
  実装現在地＝実装の現在地（内部リポの文書・非公開。チェックはコードに遅れる＝コードで確認）。決定経緯は内部リポの引継ぎ文書（非公開）。
- KB は全社1つ＋利用者登録可（将来：管理者/部門スコープ）。テキスト送信可・ファイルは OpenAI に残さない・チェック時の一時 embed は破棄（上の「セキュリティ」節が契約）。
