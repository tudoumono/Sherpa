# Slouch MVP — 起動・運用タスク
#
# `make` だけを打つと、下の一覧（help）が出ます。
.PHONY: help-all start-full status-full restart-full restart-web-full restart-worker-full up-full bootstrap-full
.PHONY: upgrade-at upgrade-status upgrade-cancel upgrade upgrade-plan offline-package upgrade-package
.PHONY: backup-plan migration-check ocr-cache-check upgrade-help trace-text
.PHONY: help graph-reset-for-downgrade hooks dev-setup start stop restart restart-web restart-worker status ingest-status check-ports up down ps logs l bootstrap install-docker ocr-models ocr-retry ocr-cache-export ocr-cache-import \
        api serve ingest-worker answer-worker prod-check verify-kit verify-extension dist package-full package-app nuke notice notice-check \
        test test-unit test-api test-contract test-slow test-integration test-e2e \
        test-db-reset screenshots backup backup-check restore usage-backfill trace azure-smoke codex-compat mcp-http-live mcp-http-load answer-load ingest-load es-clone-probe ocr-page-live linux-systemd-check doctor upgrade-check sandbox-check \
        codex-install codex-version \
        gate-slice gate-plan gate-merge gate-merge-plan gate-release gate-ci gate-durations test-inventory test-durations doc-lint package-build

# 引数なしの `make` は一覧表示にする（いきなりサーバが起動すると事故になるため）。
.DEFAULT_GOAL := help

# make logs の後ろに並べた語（make logs convert embed / make l c e m / make logs help）は scripts/logs.sh の
# 引数として渡す。残りの目標は何もしない目標にし、同名の実目標（help・api）は定義しない
# （MAKECMDGOALS の慣用の書き方・GNU make 3.81 でも動く）。語は環境変数で渡し、シェル文字列に埋め込まない。
# n=500 は make の変数代入として来るため $(n)／$(N) で受ける。
ifneq ($(filter logs l,$(firstword $(MAKECMDGOALS))),)
LOGS_WORDS := $(wordlist 2,$(words $(MAKECMDGOALS)),$(MAKECMDGOALS))
# 後ろの語に help・api 以外の実在の目標名（start・nuke など）があれば、何も実行せず解析の段階で止める
# （ダミーの定義が後ろの実定義に上書きされて実目標が走る事故を防ぐ）。
LOGS_REAL := $(filter-out help api,$(shell sed -n 's/^\([a-zA-Z0-9_-][a-zA-Z0-9_-]*\):.*/\1/p' $(MAKEFILE_LIST)))
LOGS_BAD := $(filter $(LOGS_REAL),$(LOGS_WORDS))
ifneq ($(LOGS_BAD),)
$(error make logs の後ろには logs.sh の名前・短縮・動作の語だけ書けます（指定できない語: $(LOGS_BAD)）。指定できる名前: make logs help で一覧。動作の語: help(h) mem(m) report(r) err n=数字)
endif
ifneq ($(LOGS_WORDS),)
.PHONY: $(LOGS_WORDS)
$(LOGS_WORDS):
	@:
endif
endif

# 配布物のバージョン: タグ上なら git tag（例 v0.1.0）、そうでなければ VERSION ファイル（v プレフィックス付与）。
SHERPA_VERSION := $(shell git describe --tags --exact-match 2>/dev/null || printf 'v%s' "$$(cat VERSION 2>/dev/null | cut -d+ -f1 | grep . || echo 0.0.0)")

# テスト系ターゲットの Python。開発は .venv を正とする（無ければ python3 にフォールバック）。
PY ?= $(shell test -x .venv/bin/python && echo .venv/bin/python || echo python3)

# 開発ハーネスのゲート系ターゲットが比較する基点 ref（docs/20-開発ハーネス.md §5）。
BASE ?= main
# 単体+契約テストの壁時計予算（秒・確定値5分・docs/20-開発ハーネス.md §6）。環境変数で上書き可。
SHERPA_UNIT_BUDGET_SEC ?= 300
# make の変数代入（?= 含む）は既定では recipe のシェルへ自動で渡らない（コマンドライン代入や
# 元から環境変数だった場合を除く）。scripts/lib/gate_budget.sh は環境変数として読むため export する。
export SHERPA_UNIT_BUDGET_SEC

hooks:            ## git フック（scripts/git-hooks）を有効化＝Agent worktree の基点をローカル main に自動で揃える
	git config core.hooksPath scripts/git-hooks
	@echo "core.hooksPath=scripts/git-hooks（post-checkout: .claude/worktrees/agent-* の基点を main へ揃える）"

dev-setup:         ## 新しい貢献者向け: venv＋開発依存＋調査・作成ツール（Linux は sudo、Mac は brew）＋git フック＋.env雛形を1コマンドで用意（何度実行しても安全。CONTRIBUTING.md 参照）
	./scripts/dev/dev-setup.sh

ifeq ($(LOGS_WORDS),)
help:             ## よく使う操作を表示（make help-all で全コマンド）
	@echo "Slouch — make の使い方"
	@echo
ifneq ($(filter help-all,$(MAKECMDGOALS))$(filter 1,$(VERBOSE)),)
	@grep -hE '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) \
		| sed -E 's/^([a-zA-Z0-9_-]+):[^#]*## /\1|/' \
		| awk -F'|' '{printf "  make %-25s %s\n", $$1, $$2}'
else
	@printf '%s\n' '状態を調べる' \
		'  make status           サーバーの状態と画面を開く場所' \
		'  make ingest-status    資料の取り込みと画像の文字読み取りの進み具合' \
		'  make logs err         エラーだけを表示' \
		'  make logs help        ログの種類と絞り込み方' \
		'  make doctor           導入環境と接続先を点検' \
		'  make check-ports      ポートの設定と使用状況を確認' \
		'' '起動・停止する' \
		'  make start            止まっているものを起動' \
		'  make restart          処理完了を待って再起動' \
		'  make restart-web      アプリだけを再起動' \
		'  make restart-worker   取り込みワーカーだけを再起動' \
		'  make stop             処理完了を待ってすべて停止' \
		'' '詳しく見る' \
		'  make start-full       起動の手順とログの場所を詳しく表示' \
		'  make status-full      メモリの割り振りを詳しく表示' \
		'  make restart-full     再起動時の起動手順を詳しく表示' \
		'' '作業前に確認する' \
		'  make backup-plan      保存の計画だけを確認（停止・保存なし）' \
		'  make upgrade-plan     配布物を照合して停止の有無を表示（FILE=配布ファイル）' \
		'  make upgrade          配布物で更新（控えは BACKUP=app で本体、BACKUP=1 でデータ）' \
		'  make upgrade-at       更新を予約（TIME="年-月-日 時:分"）' \
		'  make upgrade-status   更新予約・結果を確認' \
		'  make upgrade-cancel   開始前の予約を取り消す' \
		'  make upgrade-help     更新前後の確認方法を表示' \
		'' 'コマンド一覧' \
		'  make help-all         保守・開発を含む全コマンドとオプション'
endif
endif

help-all: help                    ## 保守・開発も含めたコマンド一覧

start-full restart-full restart-web-full restart-worker-full status-full up-full bootstrap-full: export VERBOSE := 1
start-full: start                 ## 起動の手順とログの場所を詳しく表示
restart-full: restart             ## 再起動時の起動手順を詳しく表示
restart-web-full: restart-web     ## アプリだけ再起動し、起動手順を詳しく表示
restart-worker-full: restart-worker ## 取り込みワーカーだけ再起動し、起動手順を詳しく表示
status-full: status               ## メモリの割り振りを詳しく表示
up-full: up                       ## ストアの起動と OCR ワーカーの設定確認（起動時に詳細表示）
bootstrap-full: bootstrap         ## 初期設定とストアの確認を詳しく表示

start:            ## 利用者向け: 依存/ストア/アプリを一括起動（LAN=1 で LAN 公開・MODE=dev で開発モード）
	@LAN="$(LAN)" ./scripts/start.sh $(MODE)

stop:             ## 利用者向け: 新規受付を止め、処理完了後に全部停止（アプリ＋回答のワーカー＋道具のサーバー＋取り込みワーカー＋Caddy＋ストア＋OCR ワーカー。待機中の Ctrl+C で中止。KEEP_STORES=1 でストアと OCR ワーカーを残す・FORCE=1 で待たずに強制終了）
	@KEEP_STORES="$(KEEP_STORES)" FORCE="$(FORCE)" ./scripts/stop.sh

restart:          ## 利用者向け: アプリ・回答のワーカー・道具のサーバー・取り込みワーカー（＋Caddy）を再起動（ストアを維持し、受付済みの処理が終わるまで待機。待機中の Ctrl+C で中止）
	@SLOUCH_ACTION=restart KEEP_STORES=1 FORCE="$(FORCE)" ./scripts/stop.sh
	@echo "[4/4] 起動確認と受付再開"
	@LAN="$(LAN)" ./scripts/start.sh $(MODE)

restart-web:      ## 利用者向け: アプリ（Web）だけ再起動（回答のワーカー・道具のサーバー・取り込みワーカーは止めない＝実行中の回答と取り込みは続く。動いているストアは作り直さない。.env を変えたとき・版を変えたときは make restart）
	@STOP_ONLY=app KEEP_STORES=1 FORCE="$(FORCE)" ./scripts/stop.sh || true
	@SHERPA_KEEP_RUNNING_STORES=1 LAN="$(LAN)" ./scripts/start.sh $(MODE)

restart-worker:   ## 利用者向け: 取り込みワーカーだけ再起動（アプリは止めない。処理中の 1 件の完了を待つ。FORCE=1 で待たずに強制終了）
	@STOP_ONLY=worker KEEP_STORES=1 FORCE="$(FORCE)" ./scripts/stop.sh || true
	@LAN="$(LAN)" ./scripts/start.sh $(MODE)

status:           ## 利用者向け: サーバーの状態（ストア/アプリ/ワーカー/Caddy/OCR/メモリ）
	@./scripts/status.sh

ingest-status:    ## 利用者向け: 資料フォルダごとの取り込みと画像内文字の読み取りの状態
	@./scripts/ingest_status.sh

check-ports:      ## ポートの整合（compose 公開⇔アプリ接続先）と占有（他プロセス）を検査
	@./scripts/checks/check-ports.sh

# compose の `profiles` 付きサービス（OCR ワーカー）は、profile を指定した時だけ対象になる。
# down/ps/logs で付け忘れると「止めたつもりのワーカーが動き続ける」ため、常に付けて呼ぶ。
# up は既定 OFF を守るため付けない（OCR は `docker compose --profile ocr up -d ocr-worker`）。
# compose は自分のディレクトリの .env しか読まないため、SHERPA_ENV_FILE（本番 /etc/sherpa/sherpa.env 等）か
# リポジトリ直下の .env が存在すれば --env-file で渡す（scripts/lib/run-common.sh の sherpa_compose と同じ契約）。
# シェル環境の明示指定は --env-file より優先される（compose の仕様）。
SHERPA_ENV_FILE ?= .env
# 呼び出し側が明示したファイルが無い場合は、リポジトリの .env／compose 既定へ黙って落とさない。
# 何も明示せず既定 .env 自体が無い fresh checkout だけは、compose の `${VAR:-default}` で従来どおり起動できる。
ifneq ($(filter environment command line override,$(origin SHERPA_ENV_FILE)),)
ifeq ($(wildcard $(SHERPA_ENV_FILE)),)
$(error 指定された SHERPA_ENV_FILE がありません: $(SHERPA_ENV_FILE))
endif
endif
COMPOSE_ENV_FLAG := $(if $(wildcard $(SHERPA_ENV_FILE)),--env-file "$(SHERPA_ENV_FILE)",)
COMPOSE := docker compose $(COMPOSE_ENV_FLAG)
COMPOSE_ALL := $(COMPOSE) --profile ocr

up:                ## ストア起動（Postgres/Neo4j/ES）＋ OCR ワーカー（前提が揃っていれば）
	@bash -c '. scripts/lib/run-common.sh && sherpa_compose up -d'
	@./scripts/ocr/ocr-up.sh

ocr-models:        ## OCR のモデルを取得（medium・small・mobile の全部・約190MB・閉域へはこのフォルダを丸ごとコピー）
	@./scripts/ocr/fetch_ocr_models.sh

ocr-retry:         ## 失敗した OCR の仕事を積み直す（make ocr-retry [REASON=oom,timeout] [WORLD=<資料フォルダ>] [YES=1]・既定は対象の件数を出して yes を待つ・実行中と待ち中のものは触らない）
	@REASON="$(REASON)" WORLD="$(WORLD)" YES="$(YES)" ./scripts/ocr/ocr-retry.sh

ocr-cache-export:  ## OCR の読み取り結果の取り置きをファイルへ書き出す（make ocr-cache-export [WORLD=<資料フォルダ>] [OUT=<ファイル>]・環境を入れ替える前に）
	@WORLD="$(WORLD)" OUT="$(OUT)" ./scripts/ocr/ocr-cache.sh export

ocr-cache-check:   ## OCR の読み取り結果を復元前に検査（make ocr-cache-check FROM=<ファイル>・登録なし）
	@test -n "$${FROM:-}" || { echo "使い方: make ocr-cache-check FROM=<ファイル>"; exit 2; }
	@CHECK=1 ./scripts/ocr/ocr-cache.sh import

ocr-cache-import:  ## 書き出した取り置きを読み込む（make ocr-cache-import FROM=<ファイル> [MAP=旧=新] [CHECK=1]・今のエンジンの設定の行だけ・既にある行は上書きしない）
	@test -n "$(FROM)" || { echo "使い方: make ocr-cache-import FROM=<書き出した中身のファイル>"; exit 2; }
	@FROM="$(FROM)" MAP="$(MAP)" CHECK="$(CHECK)" ./scripts/ocr/ocr-cache.sh import

notice:            ## 帰属表示（NOTICE）・ライセンス全文・SBOM を生成（dist/notice/）
	$(PY) scripts/dev/gen_notice.py

notice-check:      ## 上記の生成物が最新かを検査（差分があれば失敗）
	$(PY) scripts/dev/gen_notice.py --check

doc-lint:           ## docs/templates・docs/design・docs/proposals の文書規約を検査（front matter/ID/リンク/アンカー/契約ブロック）
	$(PY) scripts/ci/doc_lint.py

down:              ## ストア停止（OCR ワーカーも止める）
	@$(COMPOSE_ALL) down

ps:                ## 状態（OCR ワーカーを含む）
	@$(COMPOSE_ALL) ps

logs: export LOGS_WORDS := $(LOGS_WORDS)
logs: export LOGS_NAME := $(NAME)
logs: export LOGS_MEM := $(MEM)
logs: export LOGS_REPORT := $(REPORT)
logs: export LOGS_HELP := $(HELP)
logs: export LOGS_N := $(if $(n),$(n),$(N))
logs:              ## 全ログを1画面で（make l c e＝convert と embed・h で一覧・m でメモリ行・r で集計・err でエラーだけ・n=500 で末尾行数）
	@./sherpactl logs $(ARGS)

l: logs            ## logs の短縮（make l c e m / make l h）

bootstrap:         ## ローカル利用ディレクトリ作成＋.env 用意＋ストア待ち
	@./scripts/install/bootstrap.sh

install-docker:    ## Docker Engine を入れる（sudo パスワードを1回入力）
	@bash scripts/install/install-docker.sh

test-unit:         ## 単体テスト（外部サービス不要・pytest -m unit）
	SHERPA_USE_FIXTURES=1 $(PY) -m pytest tests/unit -m unit

test-api:          ## FastAPI/TestClient 系（ものにより Neo4j/Postgres 使用・pytest -m api）
	SHERPA_USE_FIXTURES=1 $(PY) -m pytest tests/api -m api

test-contract:     ## 契約テスト（鏡モデルなど・pytest -m contract）
	SHERPA_USE_FIXTURES=1 $(PY) -m pytest tests/contract -m contract

test-slow:         ## 印 slow の単体・契約テスト（1 秒以上かかるもの・5 分の枠の外）
	SHERPA_USE_FIXTURES=1 $(PY) -m pytest tests/unit tests/contract -m slow -q

test-integration:  ## 結合テスト（Neo4j/Postgres/ES など外部サービスを使うものを含む・pytest -m integration）
	SHERPA_USE_FIXTURES=1 $(PY) -m pytest tests/integration -m integration

test-e2e:           ## ブラウザ UI テスト（Playwright・DB不要・APIはモック）
	$(PY) -m pytest tests/e2e

screenshots:        ## マニュアル用画像を再生成（モックAPI＋Playwright・docker不要。ARGS で --only 等を渡せる）
	$(PY) scripts/dev/capture_screenshots.py $(ARGS)

test: test-unit test-api test-contract test-integration  ## 単体＋API＋契約＋結合（ブラウザ系は含まない→test-e2e）

# --- 開発ハーネスのゲート（段階表は docs/20-開発ハーネス.md §5） ------------------------------

# 枝の名前は、シェルに解釈させないよう環境変数で渡す。
gate-slice gate-plan gate-merge gate-merge-plan gate-ci: export GATE_BASE := $(value BASE)
gate-slice gate-plan: export GATE_SINCE := $(value SINCE)
gate-slice:         ## 変更ファイルから該当テストを自動選択して実行（BASE=<ref> 既定 main。SINCE=<前に流したコミット> で残りだけ）
	$(PY) scripts/ci/check_sizes.py --base "$$GATE_BASE"
	$(PY) scripts/ci/gate_slice.py --base "$$GATE_BASE" $(if $(value SINCE),--since "$$GATE_SINCE")

gate-plan:          ## gate-slice が選ぶテスト・理由・予想の時間・検収に使える前の結果だけを表示（実行しない。BASE・SINCE は gate-slice と同じ）
	$(PY) scripts/ci/gate_slice.py --base "$$GATE_BASE" $(if $(value SINCE),--since "$$GATE_SINCE") --dry-run
	$(PY) scripts/ci/check_sizes.py --base "$$GATE_BASE"

# set -euo pipefail を使う target の shell。bash の場所は OS で違う（macOS は /bin/bash）ので PATH から解決する。
BASH_BIN := $(shell command -v bash 2>/dev/null || echo /bin/bash)
gate-merge:         ## 合流のゲート（前に成功した回の後の変更を全部: 単体+契約の slow 以外の全件＋関係する slow＋領域のスイート。まとめて合流した後に 1 回）
	$(PY) scripts/ci/gate_merge.py $(if $(filter command line environment,$(origin BASE)),--base "$$GATE_BASE")

gate-merge-plan:    ## gate-merge が流すものと、前に成功したコミットだけを表示（実行しない）
	$(PY) scripts/ci/gate_merge.py --dry-run $(if $(filter command line environment,$(origin BASE)),--base "$$GATE_BASE")

gate-release: SHELL := $(BASH_BIN)
gate-release:       ## リリース前フルゲート（結合+ブラウザ結合+本番前チェック。VERIFY_KIT=1で追加）
	set -euo pipefail; \
	$(MAKE) test; \
	$(MAKE) test-e2e; \
	$(MAKE) prod-check; \
	if [ "$(VERIFY_KIT)" = "1" ]; then $(MAKE) verify-kit; fi

gate-ci: SHELL := $(BASH_BIN)
gate-ci:            ## CI用（ruff+単体・契約の slow 以外の全件・予算チェック込み・Postgres serviceのみ前提）
	set -euo pipefail; \
	. scripts/lib/gate_budget.sh; \
	$(PY) scripts/ci/check_sizes.py --base "$$GATE_BASE" ; \
	ruff check . ; \
	gate_run_unit_contract_budgeted "$(PY)"

test-inventory: SHELL := $(BASH_BIN)
test-inventory:     ## テスト件数表（ディレクトリ別）＋ slow 以外の遅い20本（test-durations 呼び出し）
	set -euo pipefail; \
	SHERPA_USE_FIXTURES=1 $(PY) -m pytest tests/unit tests/contract --collect-only -q \
		| grep -oE '^tests/[^/]+/' | sort | uniq -c | sort -rn
	$(MAKE) test-durations

test-durations:     ## 単体+契約（slow 以外）を --durations=20 で実行し遅い20本を表示（1 秒以上のものは速くするか slow の印を付ける）
	SHERPA_USE_FIXTURES=1 $(PY) -m pytest tests/unit tests/contract -m "not slow" -q --durations=20

GATE_REPORTS := tmp/gate/reports
gate-durations: SHELL := $(BASH_BIN)
gate-durations:     ## 全スイートを流して、gate-plan の予想に使う実測の秒数（scripts/ci/gate_durations.json）を作り直す
	set -euo pipefail; mkdir -p $(GATE_REPORTS); export SHERPA_USE_FIXTURES=1; \
	$(PY) -m pytest tests/unit tests/contract -m "not slow" -q --junitxml=$(GATE_REPORTS)/fast.xml; \
	$(PY) -m pytest tests/unit tests/contract -m slow -q --junitxml=$(GATE_REPORTS)/slow.xml; \
	for s in api integration e2e; do $(PY) -m pytest tests/$$s -q --junitxml=$(GATE_REPORTS)/$$s.xml; done; \
	$(PY) -m scripts.ci.gate_run fast=$(GATE_REPORTS)/fast.xml slow=$(GATE_REPORTS)/slow.xml \
		both=$(GATE_REPORTS)/api.xml both=$(GATE_REPORTS)/integration.xml both=$(GATE_REPORTS)/e2e.xml

test-db-reset:      ## テスト専用 DB を作り直す（DROP→CREATE・既定は共有 sherpa_test。DBNAME=sherpa_test_template でひな型を作り直す）
	$(PY) scripts/ci/test_db_reset.py $(if $(DBNAME),--name $(DBNAME))

ifeq ($(LOGS_WORDS),)
api:               ## FastAPI 起動（dev 専用・fixtures フラグ ON＝架空 golden を grep 併用。本番では使わない→serve）
	./scripts/run-api.sh dev
endif

serve:             ## FastAPI 起動（本番・fixtures 非参照。SHERPA_ENV=production で fixtures を指す設定があれば起動拒否＝継承フラグも遮断）。取り込みは別プロセス（make ingest-worker）
	@./scripts/run-api.sh serve

graph-reset-for-downgrade: ## 世代で絞らない旧版へ戻す前に流す。全部の資料フォルダのグラフ（Entity）と世代の印（SherpaMeta）を消す（確認の y 入力あり・旧版の次の取り込みでグラフを作り直す）
	PYTHON_BIN="$(if $(filter .venv/bin/python,$(PY)),$(abspath $(PY)),$(if $(findstring /,$(PY)),$(PY),))" ./scripts/migration/graph-reset-for-downgrade.sh

ingest-worker:     ## 取り込みワーカーを前面で起動（MODE=dev で開発モード・既定 serve）。api／serve の前面起動のときは、取り込みを進めるためにこれも別の端末で動かす（make start は両方を起動する）
	@./scripts/run-ingest-worker.sh $(if $(filter dev,$(MODE)),dev,serve)

answer-worker:     ## 回答のワーカーを前面で起動（MODE=dev で開発モード・既定 serve）。api／serve の前面起動のときは、チャットの回答のためにこれも別の端末で動かす（make start は起動する）
	@./scripts/run-answer-worker.sh $(if $(filter dev,$(MODE)),dev,serve)

prod-check:        ## 本番 env/依存関係の軽い事前点検（SHERPA_ENV_FILE で env ファイル指定）
	@./scripts/check-production.sh

verify-kit:        ## オフラインキットの出荷ゲート（docker必須・搬入先相当ホストへ--network noneで実導入。ARGSでキットのパス指定可・既定dist/offline-kit）
	./scripts/offline/verify_offline_kit_apt.sh $(ARGS)

verify-extension:  ## 拡張の契約検査（アナライザ／頭脳provider／変換アーム／MCPツール・docs/21-拡張の契約.md）
	$(PY) scripts/dev/verify_extension.py

dist: notice       ## 配布物 tarball を生成（版名＋sha256＋NOTICE/SBOM・fixtures/tests 非同梱）
	@mkdir -p dist
	# NOTICE/ライセンス全文/SBOM は生成物のため git archive には入らない。tar を素で作ってから
	# 追記し、最後に圧縮する（帰属表示は配布物に同梱されていなければ意味がない）。GNU tar／sha256sum が
	# あればそれを使い、無い環境（macOS の標準構成）だけ Python（tarfile／hashlib）で同じ中身にする。
	git archive --format=tar --prefix=sherpa-$(SHERPA_VERSION)/ \
		-o dist/sherpa-$(SHERPA_VERSION).tar HEAD
	# 中の VERSION は `<版>+<コミット>`（同名の後勝ちで元の VERSION を置き換える）。
	printf '%s+%s\n' "$(PACKAGE_VERSION)" "$(PACKAGE_COMMIT)" > dist/notice/VERSION
	if tar --version 2>/dev/null | grep -q 'GNU tar'; then \
		tar --append --file=dist/sherpa-$(SHERPA_VERSION).tar \
			--transform 's,^dist/notice,sherpa-$(SHERPA_VERSION),' \
			dist/notice/NOTICE.md dist/notice/THIRD-PARTY-LICENSES.txt dist/notice/sbom.cdx.json dist/notice/VERSION; \
	else \
		$(PY) scripts/lib/portable_tools.py tar-append dist/sherpa-$(SHERPA_VERSION).tar sherpa-$(SHERPA_VERSION) \
			dist/notice/NOTICE.md dist/notice/THIRD-PARTY-LICENSES.txt dist/notice/sbom.cdx.json dist/notice/VERSION; \
	fi
	gzip -f dist/sherpa-$(SHERPA_VERSION).tar
	if command -v sha256sum >/dev/null 2>&1; then \
		cd dist && sha256sum sherpa-$(SHERPA_VERSION).tar.gz > sherpa-$(SHERPA_VERSION).tar.gz.sha256; \
	else \
		$(PY) scripts/lib/portable_tools.py sha256 --basename dist/sherpa-$(SHERPA_VERSION).tar.gz > dist/sherpa-$(SHERPA_VERSION).tar.gz.sha256; \
	fi
	@echo "created: dist/sherpa-$(SHERPA_VERSION).tar.gz (+ .sha256)  展開すると sherpa-$(SHERPA_VERSION)/ フォルダ"

# 配布パッケージ（フル＝アプリ＋オフラインの資材／アプリだけ）。最上位フォルダは Sherpa/。
# 先に scripts/offline/make_offline_kit.sh --fetch で dist/offline-kit/ を集めておく（指紋を資材から求めるため両方とも必要）。
PACKAGE_KIT ?= dist/offline-kit
PACKAGE_STAGE := dist/package-stage
PACKAGE_VERSION := $(patsubst v%,%,$(SHERPA_VERSION))
# VERSION が `<版>+<公開リポの中身のコミット>` ならその `+` の後ろ、無ければ HEAD の 9 桁。
PACKAGE_COMMIT := $(shell v="$$(cat VERSION 2>/dev/null)"; if printf '%s' "$$v" | grep -q +; then printf '%s' "$$v" | cut -d+ -f2; else git rev-parse --short=9 HEAD 2>/dev/null || echo unknown; fi)

# 展開の前に単独で流せる事前確認（圧縮ファイルの隣に .sha256 つきで置く）。
PACKAGE_PRECHECK = sherpa-$(PACKAGE_VERSION)-precheck-$(PACKAGE_COMMIT).sh

upgrade-at upgrade upgrade-plan: export UPGRADE_FILE := $(value FILE)
upgrade-at upgrade upgrade-plan: export UPGRADE_BACKUP := $(value BACKUP)
upgrade-at: export UPGRADE_TIME := $(value TIME)
upgrade-at:  ## アプリの更新を予約（TIME="年-月-日 時:分"）
	@python3 scripts/lib/upgrade_schedule.py schedule
upgrade-status:  ## 更新予約と直近の結果を表示
	@python3 scripts/lib/upgrade_schedule.py status
upgrade-cancel:  ## 開始前の更新予約を取り消す
	@python3 scripts/lib/upgrade_schedule.py cancel

upgrade upgrade-plan:  ## 配布物を照合し更新（upgrade-plan は確認のみ）
	@python3 scripts/lib/upgrade.py $(if $(filter upgrade-plan,$@),--plan) -- "$$UPGRADE_FILE"

offline-package:  ## Linux でオフライン資材を収集し初回導入用 ZIP を作成
	./scripts/offline/make_offline_kit.sh --fetch
	$(MAKE) package-full
	$(PY) scripts/offline/package_zip.py "dist/sherpa-$(PACKAGE_VERSION)-full-$(PACKAGE_COMMIT).tar.gz"
	$(PY) scripts/offline/build_installer.py

upgrade-package:  ## 収集済みの資材を使いアプリ更新用 ZIP を作成
	$(MAKE) package-app
	$(PY) scripts/offline/package_zip.py "dist/sherpa-$(PACKAGE_VERSION)-app-$(PACKAGE_COMMIT).tar.gz"
	$(PY) scripts/offline/build_installer.py

package-full:      ## フルのパッケージを生成（dist/sherpa-<版>-full-<コミット>.tar.gz＋.sha256）。初回導入・依存が変わる更新用
	$(MAKE) package-build PACKAGE_KIND=full

package-app:       ## アプリだけのパッケージを生成（dist/sherpa-<版>-app-<コミット>.tar.gz＋.sha256）。依存が変わらない更新用
	$(MAKE) package-build PACKAGE_KIND=app

package-build: notice
	@test -d "$(PACKAGE_KIT)" || { echo "オフラインの資材 $(PACKAGE_KIT) がありません。先に scripts/offline/make_offline_kit.sh --fetch を実行してください。"; exit 1; }
	rm -rf $(PACKAGE_STAGE)
	mkdir -p $(PACKAGE_STAGE)/Sherpa
	git archive --format=tar HEAD | tar -x -C $(PACKAGE_STAGE)/Sherpa
	cp dist/notice/NOTICE.md dist/notice/THIRD-PARTY-LICENSES.txt dist/notice/sbom.cdx.json $(PACKAGE_STAGE)/Sherpa/
	$(PY) scripts/lib/pkg_tool.py build --kind $(PACKAGE_KIND) --source $(PACKAGE_STAGE)/Sherpa --kit "$(PACKAGE_KIT)" \
		--out-dir dist --version "$(PACKAGE_VERSION)" --commit "$(PACKAGE_COMMIT)"
	cp $(PACKAGE_STAGE)/Sherpa/precheck.sh dist/$(PACKAGE_PRECHECK)
	if command -v sha256sum >/dev/null 2>&1; then \
		cd dist && sha256sum $(PACKAGE_PRECHECK) > $(PACKAGE_PRECHECK).sha256; \
	else \
		$(PY) scripts/lib/portable_tools.py sha256 --basename dist/$(PACKAGE_PRECHECK) > dist/$(PACKAGE_PRECHECK).sha256; \
	fi
	rm -rf $(PACKAGE_STAGE)

backup-plan:       ## バックアップの計画だけを表示（停止・保存なし）
	@./scripts/backup.sh --dry-run

backup:            ## データを退避（停止中のストア＋個人領域＋.env → data/backups/<日時>/。ARGS=--stop/--with-derived/--dry-run）
	@./scripts/backup.sh $(ARGS)

backup-check:      ## 控えの内容を検査する（make backup-check FROM=data/backups/<日時>・復元は行わない）
	@test -n "$(FROM)" || { echo "使い方: make backup-check FROM=data/backups/<日時>"; exit 2; }
	@./scripts/restore.sh --check "$(FROM)"

restore:           ## バックアップから戻す（make restore FROM=data/backups/<日時>・YES=1 で確認省略・既にある箱を置き換えるときは REPLACE=<箱の名前> も要る）
	@test -n "$(FROM)" || { echo "使い方: make restore FROM=data/backups/<日時>"; exit 2; }
	@YES="$(YES)" REPLACE="$(REPLACE)" ./scripts/restore.sh "$(FROM)"

usage-backfill:    ## 既存のassistantメッセージをturn_metrics/turn_tool_statsへ一度だけ移す（冪等・複数回実行可）
	./scripts/migration/usage-backfill.sh

trace-text: export FORMAT := text
trace-text: trace  ## 会話の調査記録を読みやすく表示（make trace-text CONV=123・本文や資料名を伏せるには MASK=1）

trace:             ## 会話の各ターンを段・道具の呼び出し（時刻・引数・件数・打ち切り）・調べた経路と見つかった資料・トークン・調査台帳の流れ・評価の材料（質問と回答の時刻・時間の内訳・検索の種類ごとの回数と時間と失敗・全文検索の方式・実入力・会話の合計）で書き出す（make trace CONV=<会話番号>[,<会話番号>...] か SINCE=<YYYY-MM-DD> [UNTIL=<YYYY-MM-DD>]（日本時間・どちらか片方・会話は 500 件まで）[FORMAT=text（人が読むテキスト・既定は jsonl＝分析用・1 ターン 1 行＋会話ごとの合計の行）] [MASK=1 [MASK_MODELS=1]] [OUT=<出力ファイル>]・読み取りだけ・MASK=1 で本文や資料名を伏せる・MASK_MODELS=1 でモデル名も伏せる）
	@case "$${CONV:-}" in *[!0-9,]*) echo "使い方: make trace CONV=<会話番号>[,<会話番号>...]（会話番号は数字とカンマだけ）"; exit 2;; esac; \
	case "$${SINCE:-}$${UNTIL:-}" in *[!0-9-]*) echo "使い方: SINCE・UNTIL は YYYY-MM-DD（日本時間）"; exit 2;; esac; \
	case "$${FORMAT:-jsonl}" in text|jsonl) ;; *) echo "使い方: FORMAT は text か jsonl"; exit 2;; esac; \
	if [ -n "$${CONV:-}" ] && [ -n "$${SINCE:-}$${UNTIL:-}" ]; then echo "使い方: CONV と SINCE はどちらか片方"; exit 2; fi; \
	if [ -z "$${CONV:-}" ] && [ -z "$${SINCE:-}" ]; then echo "使い方: make trace CONV=<会話番号>[,<会話番号>...] または SINCE=<YYYY-MM-DD> [UNTIL=<YYYY-MM-DD>] [FORMAT=text] [MASK=1] [OUT=<出力ファイル>]（CONV か SINCE のどちらか片方）"; exit 2; fi; \
	set --; \
	if [ -n "$${CONV:-}" ]; then set -- "$${CONV}"; else set -- --since "$${SINCE}"; fi; \
	if [ -n "$${UNTIL:-}" ]; then set -- "$$@" --until "$${UNTIL}"; fi; \
	if [ -n "$${FORMAT:-}" ]; then set -- "$$@" --format "$${FORMAT}"; fi; \
	if [ "$${MASK:-}" = 1 ]; then set -- "$$@" --mask; fi; \
	if [ "$${MASK_MODELS:-}" = 1 ]; then set -- "$$@" --mask-models; fi; \
	if [ -n "$${OUT:-}" ]; then set -- "$$@" --out "$${OUT}"; fi; \
	./sherpactl trace "$$@"

azure-smoke:        ## Azure OpenAI（等の OpenAI 互換接続先）への実疎通を確認（実 API 課金あり・確認プロンプト）。ARGS で --env-file/--dry-run 等を渡せる（例: ARGS="--env-file azure.env --yes"）
	$(PY) scripts/checks/azure_smoke.py $(ARGS)

codex-compat:      ## Codex CLI を新しい版へ上げる前の互換の通し試験（実 API は呼ばない・偽の接続先で本番の Codex 実行経路を1ターン確認）
	SHERPA_USE_FIXTURES=1 $(PY) scripts/dev/codex_compat.py

mcp-http-live:     ## 本物の Codex CLI と道具の HTTP の窓口の通しの確かめ（偽の接続先・専用 DB sherpa_mcp_live・窓口を別プロセスで起こして止める）
	SHERPA_USE_FIXTURES=1 $(PY) scripts/bench/mcp_http_live_check.py

mcp-http-load:     ## 道具の HTTP の窓口の負荷・メモリ・止め方の確かめ（公式 mcp のクライアントで直接・専用 DB sherpa_mcp_load・時間とメモリは表だけで合否にしない）
	SHERPA_USE_FIXTURES=1 $(PY) scripts/bench/mcp_http_load_check.py $(ARGS)

answer-load:       ## 回答を同時に流してプロセスごとの CPU・RSS・API の応答・出来事の量・ターンの時間を測る（偽の接続先・専用 DB sherpa_answer_load・表だけで合否にしない）。ARGS で --levels 1,8,16,30 等
	SHERPA_USE_FIXTURES=1 $(PY) scripts/bench/answer_load_check.py $(ARGS)

ingest-load:       ## 取り込みの時間・メモリ・ディスクを同じ入力・同じ条件で測る（架空の資料・偽の埋め込み・専用 DB sherpa_ingest_load・専用の資料フォルダ・表だけで合否にしない）。ARGS で --files 1000・--corpus・--scenario・--repo・--ocr（OCR のワーカーの docker を起こして画像の中の語が検索に入るまで測る・モデルは手元だけ）・--es-clone 等
	$(PY) scripts/bench/ingest_load_check.py $(ARGS)

es-clone-probe:    ## 測定用の資料フォルダ（ingest-load-*）の公開中の ES の索引を部分の入れ替えと同じ API で複製し、時間・ディスク・ハードリンクを測って複製を消す。ARGS で --world ingest-load-<id>（make ingest-load ARGS=--keep で残したもの）
	$(PY) scripts/bench/es_clone_probe.py $(ARGS)

ocr-page-live:     ## ページの OCR（pdf_page_ocr）を本物の OCR のワーカーのコンテナで通す確かめ（公式 mcp のクライアントで直接・専用 DB sherpa_ocr_page_live・一時の置き場・専用の compose のプロジェクト sherpa-ocr-page-live。イメージ・モデルが無ければ取り寄せずに未確認で終わる。時間とメモリは表だけで合否にしない。ARGS=--rehearse は台本の予行＝偽の推論）
	SHERPA_USE_FIXTURES=1 $(PY) scripts/bench/ocr_page_live_check.py $(ARGS)

linux-systemd-check: ## Linux・systemd の確かめ（Docker の中の systemd つきの Ubuntu に unit 4 つを手順書どおりに置き、起動・1 ターン・停止・起こし直しを見る。専用のストア sherpa-systemd-check・偽の接続先。SDC_KEEP=1 で残す）
	./scripts/bench/linux_systemd_check.sh

doctor:            ## 導入先の統合セットアップ検査（ストア疎通/ES版+kuromoji/設定/LLM最小プローブ/Codex経路・読み取り専用）。PROBE_CLOUD=1 で課金プロバイダの実接続も確認
	@PROBE_CLOUD="$(PROBE_CLOUD)" ./sherpactl doctor

migration-check:   ## 移行前後の原本・台帳と検索先を検査（JSON=1 で記録を標準出力、BEFORE=記録 で比較）
	@$(PY) -B -m scripts.migration.check_publication

upgrade-help:      ## 更新前後の確認方法を表示
	@$(PY) scripts/migration/upgrade_check.py --help

upgrade-check:     ## 旧の環境を 0.20.0 へ上げるときの確かめ（make upgrade-check ARGS="before --live --out <記録>" ほか・使い方は make upgrade-help）。終了コード 0＝合格・1＝不合格・2＝使い方や接続の誤り
	@$(PY) scripts/migration/upgrade_check.py $(ARGS)

sandbox-check:     ## Codex のサンドボックス（bubblewrap）の前提を確認（Ubuntu 23.10+ の AppArmor ユーザー名前空間制限・root不要）。直すには sudo bash scripts/install/setup-codex-sandbox.sh apply
	@./scripts/install/setup-codex-sandbox.sh check

codex-install:      ## 固定版 Codex CLI（scripts/install/codex-version.env）を tools/codex/ に導入（既に固定版なら何もしない・管理者権限不要。make start も同じ確認を行う）
	@./scripts/install/codex_install.sh

codex-version:      ## 固定版と、tools/codex/・PATH 上に実際にある Codex CLI の版を表示（導入は行わない）
	@./scripts/install/codex_install.sh --check

diag:              ## 解析用のログ回収バンドルを作る（機密を含めない・OSの一時領域）。ARGS で --days/--out 等を渡せる
	@./sherpactl diag $(ARGS)

nuke:              ## 完全初期化（ストア＋派生物＋個人領域＋OCR観測を消去。資料フォルダと .env は残す。確認は 2 回・端末必須。スクリプト用の省略は YES=I-UNDERSTAND-ALL-DATA-WILL-BE-DELETED・本番では不可）
	YES="$(YES)" ./scripts/maintenance/nuke.sh
