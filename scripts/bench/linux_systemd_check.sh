#!/usr/bin/env bash
# 同梱の systemd の unit 4 つ（道具のサーバー・回答のワーカー・アプリ・取り込みワーカー）を、手順書（docs/manual/40-運用.md
# 「常駐起動（systemd）」）のとおりに置いたとき、Linux で起動・1 ターンの回答・停止・起こし直しできるかを確かめる。
# Linux は Docker の中の systemd つきの Ubuntu 24.04（特権つきのコンテナ・docker/systemd-check/Dockerfile）。
# ストアは専用の compose のプロジェクトと専用のポートで立て、開発用のストア（sherpa-mvp）とリポジトリの data/ には触れない。
# モデルはコンテナの中の偽の Responses API（https・自己署名の CA をコンテナの信頼に足す）。本物の API は呼ばない。
#
#   make linux-systemd-check
#   SDC_KEEP=1 make linux-systemd-check   # 終わってもコンテナとストアを残す（調べる用。片付けは下の「片付け」）
#
# 最後に確かめの表（OK／NG／未確認）を出す。NG が 1 つでもあれば終了コード 1。
# 止めるときは、途中で失敗しても、起こしたコンテナを消し、専用のストアを止める（ボリュームは残す）。
# 片付け: docker rm -f sherpa-systemd-check-host; docker compose -p sherpa-systemd-check down
#         ボリューム（sherpa-systemd-check_pg・_neo4j・_es）とイメージ（sherpa-systemd-check:dev）も消すなら -v と docker image rm。
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PROJECT="${SDC_PROJECT:-sherpa-systemd-check}"
IMAGE="${SDC_IMAGE:-sherpa-systemd-check:dev}"
CT="${PROJECT}-host"
PG_PORT="${SDC_PGPORT:-25432}"
ES_PORT="${SDC_ES_PORT:-29200}"
NEO_HTTP_PORT="${SDC_NEO4J_HTTP_PORT:-27474}"
NEO_BOLT_PORT="${SDC_NEO4J_BOLT_PORT:-27687}"
KEEP="${SDC_KEEP:-0}"
APP=/opt/sherpa/Sherpa
LIB=/usr/local/lib/sherpa-check
FAKE_URL="https://127.0.0.1:8443/openai/v1"
FAKE_TEXT="answer-load-check の偽の回答です"
INTERRUPTED="途中で止まったため"
UNITS="sherpa-mcp sherpa-answer sherpa-api sherpa-ingest"
# 守ること: 下の 2 つは、この確かめの専用のストアと確かめ用の管理者だけに使う（開発用・本番の値にしない）。
STORE_PW="systemd-check-only"
ADMIN_UID="check-admin"
ADMIN_PW="systemd-check-admin-only"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/linux-systemd-check.XXXXXX")"
RESULTS="$WORK/results.tsv"
: > "$RESULTS"

say() { printf '・ %s\n' "$*"; }
row() {  # $1=番号 $2=確かめ $3=OK|NG|未確認 $4=根拠
  printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" >> "$RESULTS"
  printf '  [%s] %s %s — %s\n' "$3" "$1" "$2" "$4"
}
in_ct() { docker exec -i "$CT" bash -c "$1"; }
as_api() { docker exec -i "$CT" runuser -u sherpa-api -- bash -c "cd $APP && set -a && . /etc/sherpa/sherpa.env && set +a && $1"; }
client() { printf '%s\n' "$ADMIN_PW" | docker exec -i "$CT" "$APP/.venv/bin/python" "$LIB/client.py" "$@"; }
# 専用のストアの compose（設定は専用の env だけを読む・メモリは compose の既定の小さい値＝自動の割り振りをしない）。
compose() {
  (
    export SHERPA_ENV_FILE="$WORK/stores.env" SHERPA_NEO4J_HEAP_RESOLVED=1g
    . "$ROOT/scripts/lib/run-common.sh"
    sherpa_compose -p "$PROJECT" -f "$ROOT/docker-compose.yml" "$@"
  )
}
clip() { python3 -c 'import sys; print(" ".join(sys.stdin.read().split())[:int(sys.argv[1])])' "$1"; }
json_get() { python3 -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); v=d.get(sys.argv[1]); print("" if v is None else v)' "$1" 2>/dev/null; }
main_pid() { in_ct "systemctl show -p MainPID --value $1.service"; }
nrestarts() { in_ct "systemctl show -p NRestarts --value $1.service"; }
set_delay() { in_ct "echo $1 > /etc/sherpa-check/fake-delay"; }
wait_codex() {  # 回答のワーカーの下で Codex が動き始めるまで待つ（上限 $1 秒）
  local i
  for i in $(seq 1 "$1"); do
    in_ct "pgrep -u sherpa-api -f 'codex exec' >/dev/null" && return 0
    sleep 1
  done
  return 1
}

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if [ "$KEEP" = 1 ]; then
    echo "SDC_KEEP=1 のため、コンテナ ${CT} と専用のストア（${PROJECT}）を残します。"
  else
    docker rm -f "$CT" >/dev/null 2>&1 || true
    [ -f "$WORK/stores.env" ] && compose down >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# ---------------------------------------------------------------------------
# ① 守り: 開発用のストアと同じ名前・ポートを使わない
# ---------------------------------------------------------------------------
if [ "$PROJECT" = sherpa-mvp ]; then
  echo "✗ 開発用のストアと同じプロジェクト名（sherpa-mvp）は使えません。" >&2; exit 2
fi
for p in "$PG_PORT" "$ES_PORT" "$NEO_HTTP_PORT" "$NEO_BOLT_PORT"; do
  case "$p" in 5432|9200|7474|7687) echo "✗ 開発用のストアのポート（${p}）は使えません。" >&2; exit 2 ;; esac
done
command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1 || { echo "✗ Docker を使えません。" >&2; exit 2; }
docker rm -f "$CT" >/dev/null 2>&1 || true
if [ -z "$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT")" ]; then
  for p in "$PG_PORT" "$ES_PORT" "$NEO_HTTP_PORT" "$NEO_BOLT_PORT"; do
    if (exec 3<>"/dev/tcp/127.0.0.1/$p") 2>/dev/null; then
      echo "✗ ポート ${p} は使われています（SDC_PGPORT などで変えてください）。" >&2; exit 2
    fi
  done
fi
printf 'POSTGRES_PASSWORD=%s\nNEO4J_PASSWORD=%s\nPGPORT=%s\nSHERPA_ES_PORT=%s\nSHERPA_NEO4J_HTTP_PORT=%s\nSHERPA_NEO4J_BOLT_PORT=%s\n' \
  "$STORE_PW" "$STORE_PW" "$PG_PORT" "$ES_PORT" "$NEO_HTTP_PORT" "$NEO_BOLT_PORT" > "$WORK/stores.env"

# ---------------------------------------------------------------------------
# ② 準備: イメージ・専用のストア・コンテナ・アプリの置き場（手順書のとおり）
# ---------------------------------------------------------------------------
say "イメージを作ります（${IMAGE}・依存と固定版の Codex CLI）"
ctx="$WORK/ctx"
mkdir -p "$ctx/scripts/lib" "$ctx/scripts/install"
cp "$ROOT/requirements.txt" "$ROOT/constraints.txt" "$ctx/"
cp "$ROOT/scripts/install/codex_install.sh" "$ROOT/scripts/install/codex-version.env" "$ctx/scripts/install/"
cp "$ROOT/scripts/lib/run-common.sh" "$ROOT/scripts/lib/codex_pin.sh" "$ctx/scripts/lib/"
if ! docker build -q -f "$ROOT/docker/systemd-check/Dockerfile" -t "$IMAGE" "$ctx" > "$WORK/build.log" 2>&1; then
  tail -20 "$WORK/build.log" >&2; echo "✗ イメージを作れませんでした。" >&2; exit 2
fi

say "専用のストアを起こします（プロジェクト ${PROJECT}・ポート ${PG_PORT}/${ES_PORT}/${NEO_HTTP_PORT}/${NEO_BOLT_PORT}）"
if ! compose up -d --no-build --wait postgres neo4j elasticsearch > "$WORK/stores.log" 2>&1; then
  tail -20 "$WORK/stores.log" >&2; echo "✗ 専用のストアを起こせませんでした。" >&2; exit 2
fi

say "systemd つきのコンテナを起こします（${CT}）"
docker run -d --name "$CT" --hostname sherpa-check --privileged --cgroupns=private \
  --tmpfs /run --tmpfs /run/lock --network "${PROJECT}_default" "$IMAGE" >/dev/null || exit 2
for _ in $(seq 1 60); do
  st="$(in_ct 'systemctl is-system-running' 2>/dev/null || true)"
  case "$st" in running|degraded) break ;; esac
  sleep 1
done

say "アプリのファイルを ${APP} へ置きます（data/・fixtures/・tests/ は入れない）"
(cd "$ROOT" && git ls-files -co --exclude-standard | grep -vE '^(data|fixtures|tests)/' | while IFS= read -r f; do [ -e "$f" ] && printf '%s\n' "$f"; done \
  | COPYFILE_DISABLE=1 tar --no-xattrs -cf - -T -) | docker exec -i "$CT" tar -xf - --no-same-owner -C "$APP" || exit 2
docker exec -i "$CT" mkdir -p "$LIB"
for f in client.py db_tool.py fake_model.py sandbox_probe.py chrome_probe.py; do
  docker cp "$ROOT/docker/systemd-check/$f" "$CT:$LIB/$f" >/dev/null || exit 2
done

say "利用者・設定ファイル・unit を手順書のとおりに置きます"
in_ct "cd $APP && bash scripts/install/setup-runtime-users.sh" > "$WORK/users.log" 2>&1 || { tail -20 "$WORK/users.log" >&2; exit 2; }
# 設定ファイル: .env.example を写して、確かめの値を後ろに足す（後ろの行が勝つ）。中身は出力しない。
docker exec -i "$CT" bash -c "install -d -m 0750 -g sherpa-workspace /etc/sherpa && cp $APP/.env.example /etc/sherpa/sherpa.env && cat >> /etc/sherpa/sherpa.env && chgrp sherpa-workspace /etc/sherpa/sherpa.env && chmod 0640 /etc/sherpa/sherpa.env" <<EOF

# ---- linux-systemd-check ----
SHERPA_ADMIN_PASSWORD=$ADMIN_PW
SHERPA_AUDIT_IP_SALT=linux-systemd-check-salt
POSTGRES_PASSWORD=$STORE_PW
PGHOST=postgres
PGPORT=5432
ES_URL=http://elasticsearch:9200
NEO4J_URI=bolt://neo4j:7687
NEO4J_PASSWORD=$STORE_PW
SHERPA_KB_DIR=/srv/sherpa/kb
SHERPA_USERS_DIR=/srv/sherpa/users
SHERPA_DERIVED_DIR=/srv/sherpa/derived
SHERPA_BROWSE_ROOTS=/srv
SHERPA_LAN=0
SHERPA_DISABLE_EMBED=1
EOF
in_ct "set -e; cd $APP; mkdir -p data; chgrp -R sherpa-workspace data; chmod -R g+rwX data
  for u in $UNITS; do cp deploy/systemd/\$u.service /etc/systemd/system/; done
  d=/srv/sherpa/kb/demo; mkdir -p \$d/billing/src \$d/billing/docs
  printf '%s\n' 'def close_month(rows):' '    total = sum(r[\"amount\"] for r in rows)' '    return {\"total\": total, \"tax\": round(total * 0.1)}' > \$d/billing/src/close_month.py
  printf '%s\n' '# 請求の締め' '' '月末に close_month を動かし、請求書を作る。' > \$d/billing/docs/readme.md
  chown -R sherpa-ingest:sherpa \$d; chmod -R u=rwX,g=rX,o=rX \$d
  c=/etc/sherpa-check; mkdir -p \$c; cd \$c
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=sherpa-check-ca -keyout ca.key -out ca.crt \
    -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign 2>/dev/null
  openssl req -newkey rsa:2048 -nodes -subj /CN=127.0.0.1 -keyout srv.key -out srv.csr 2>/dev/null
  printf 'subjectAltName=IP:127.0.0.1,DNS:localhost\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n' > ext.cnf
  openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 -extfile ext.cnf -out srv.crt 2>/dev/null
  cp ca.crt /usr/local/share/ca-certificates/sherpa-check-ca.crt; update-ca-certificates >/dev/null 2>&1
  echo 0 > fake-delay
  printf '%s\n' '[Unit]' 'Description=fake Responses API for linux-systemd-check' '[Service]' \
    'Environment=PYTHONUNBUFFERED=1' \
    'ExecStart=$APP/.venv/bin/python $LIB/fake_model.py 8443 /etc/sherpa-check/srv.crt /etc/sherpa-check/srv.key /etc/sherpa-check/fake-delay' \
    > /etc/systemd/system/sherpa-check-fake-model.service
  systemctl daemon-reload
  systemctl enable sherpa-api.service sherpa-mcp.service sherpa-answer.service sherpa-ingest.service >/dev/null 2>&1
  systemctl start sherpa-check-fake-model.service" > "$WORK/setup.log" 2>&1 || { tail -20 "$WORK/setup.log" >&2; exit 2; }
printf '%s\n' "$ADMIN_PW" | as_api "$APP/.venv/bin/python $LIB/db_tool.py prepare $FAKE_URL $ADMIN_UID" > "$WORK/prepare.log" 2>&1 \
  || { tail -20 "$WORK/prepare.log" >&2; exit 2; }

# ---------------------------------------------------------------------------
# ③ 1. 手順書の順で起動し、active のまま保つ
# ---------------------------------------------------------------------------
echo ""
echo "== 1. 起動 =="
in_ct "systemctl restart sherpa-mcp.service && systemctl restart sherpa-answer.service && systemctl restart sherpa-api.service && systemctl restart sherpa-ingest.service"
health=NG
for _ in $(seq 1 60); do
  if in_ct "curl -fsS --max-time 2 http://127.0.0.1:8000/healthz >/dev/null 2>&1"; then health=OK; break; fi
  sleep 1
done
sleep 15
bad=""
for u in $UNITS; do
  st="$(in_ct "systemctl is-active $u.service")"; nr="$(nrestarts "$u")"
  [ "$st" = active ] && [ "$nr" = 0 ] || bad="$bad ${u}(${st}・起こし直し ${nr} 回)"
done
if [ -z "$bad" ]; then row 1a "4 つの unit が active のまま" OK "起動 15 秒後も 4 つとも active・起こし直し 0 回"
else row 1a "4 つの unit が active のまま" NG "$bad"; fi
row 1b "/healthz が応答する" "$health" "curl http://127.0.0.1:8000/healthz"
apid="$(main_pid sherpa-answer)"
hb="$(as_api "$APP/.venv/bin/python $LIB/db_tool.py heartbeat $apid" 2>&1 | tail -1)"
case "$hb" in pid=*) row 1c "回答のワーカーの心拍が表に載る" OK "$hb" ;; *) row 1c "回答のワーカーの心拍が表に載る" NG "MainPID $apid: $hb" ;; esac
win="$(in_ct "cd $APP && . scripts/lib/run-common.sh && mcp_window_state")"
[ "$win" = window ] && row 1d "道具のサーバーの窓口が応答する" OK "mcp_window_state=window" \
                    || row 1d "道具のサーバーの窓口が応答する" NG "mcp_window_state=$win"

# ---------------------------------------------------------------------------
# ④ 2. 硬化の設定の下で動く
# ---------------------------------------------------------------------------
echo ""
echo "== 2. 硬化 =="
bad=""
for u in $UNITS; do
  props="$(in_ct "systemctl show -p User -p Group -p ProtectSystem -p PrivateTmp -p NoNewPrivileges -p ProtectHome $u.service" | sort | tr '\n' ' ')"
  for want in User=sherpa-api Group=sherpa-workspace ProtectSystem=strict PrivateTmp=yes NoNewPrivileges=yes ProtectHome=yes; do
    case " $props" in *" $want "*) ;; *) bad="$bad $u:$want" ;; esac
  done
done
[ -z "$bad" ] && row 2a "unit の硬化の設定が効いている" OK "4 つとも sherpa-api/sherpa-workspace・ProtectSystem=strict・PrivateTmp・NoNewPrivileges・ProtectHome" \
              || row 2a "unit の硬化の設定が効いている" NG "$bad"
# unit と同じ利用者・硬化の一時の unit で、確かめの Python を 1 本流す（$1=台本の名前）。
as_unit_py() {
  in_ct "cd $APP && systemd-run --quiet --wait --pipe -p User=sherpa-api -p Group=sherpa-workspace -p UMask=0007 \
  -p NoNewPrivileges=true -p PrivateTmp=true -p ProtectHome=true -p ProtectSystem=strict -p ReadOnlyPaths=/srv/sherpa/kb \
  -p 'ReadWritePaths=$APP/data -/srv/sherpa/users -/srv/sherpa/derived -/var/log/sherpa' -p WorkingDirectory=$APP \
  /bin/bash -c '. scripts/lib/run-common.sh; sherpa_source_dotenv /etc/sherpa/sherpa.env; export SHERPA_ENV=production; exec .venv/bin/python $LIB/$1'" 2>&1 | tail -1
}
probe="$(as_unit_py sandbox_probe.py)"
case "$probe" in ok*) row 2b "Codex のサンドボックス（bubblewrap）が unit の硬化の下で動く" OK "${probe#ok	}" ;;
                 *) row 2b "Codex のサンドボックス（bubblewrap）が unit の硬化の下で動く" NG "$probe" ;; esac

# 運用する利用者: 手順書の 1 行（usermod -aG sherpa-workspace）で入れた一般の利用者は設定ファイルを読め、入れていない利用者は読めない。
# 読み方は ./install.sh（-f で見つける）と run-common.sh（SHERPA_ENV_FILE の値を読む）と同じ。
docker exec -i "$CT" bash -c "cat > $LIB/read_env.sh && chmod 755 $LIB/read_env.sh" <<'EOF'
#!/bin/bash
cd /opt/sherpa/Sherpa || exit 1
[ -f /etc/sherpa/sherpa.env ] || { echo "設定ファイルが見つからない"; exit 1; }
export SHERPA_ENV_FILE=/etc/sherpa/sherpa.env
. scripts/lib/run-common.sh
sherpa_env_default SHERPA_DERIVED_DIR
printf '%s\n' "${SHERPA_DERIVED_DIR:-}"
EOF
in_ct "id check-operator >/dev/null 2>&1 || useradd -m check-operator; id check-outsider >/dev/null 2>&1 || useradd -m check-outsider
  USER=check-operator; usermod -aG sherpa-workspace \"\$USER\""
op="$(in_ct "runuser -u check-operator -- $LIB/read_env.sh" 2>&1 | tail -1)"
other="$(in_ct "runuser -u check-outsider -- $LIB/read_env.sh" 2>&1 | tail -1)"
if [ "$op" = /srv/sherpa/derived ] && [ "$other" != /srv/sherpa/derived ]; then
  row 2e "運用する利用者（sherpa-workspace に入れた一般の利用者）だけが設定ファイルを読める" OK "入れた利用者は SHERPA_DERIVED_DIR を読めた・入れていない利用者は読めない"
else
  row 2e "運用する利用者（sherpa-workspace に入れた一般の利用者）だけが設定ファイルを読める" NG "入れた利用者: ${op:-空}・入れていない利用者: ${other:-空}"
fi

# ---------------------------------------------------------------------------
# ⑤ 3. チャットの 1 ターン（偽のモデル・頭脳は Codex）
# ---------------------------------------------------------------------------
echo ""
echo "== 3. 1 ターン =="
reg="$(client register "$ADMIN_UID" /srv/sherpa/kb/demo 180 2>&1 | tail -1)"
if [ "$(printf '%s' "$reg" | json_get ok)" = True ]; then
  row 3a "資料フォルダの登録と取り込み（取り込みワーカー）" OK "$reg"
else
  row 3a "資料フォルダの登録と取り込み（取り込みワーカー）" NG "$reg"
fi
out="$(client turn "$ADMIN_UID" demo "請求の締めの流れを短く答えてください。" 240 2>&1 | tail -1)"
if [ "$(printf '%s' "$out" | json_get end)" = answer ] && printf '%s' "$out" | grep -q "$FAKE_TEXT"; then
  row 3b "送信 → 回答のワーカー → Codex → 回答" OK "終わりの出来事 answer・偽のモデルの本文が返った"
else
  row 3b "送信 → 回答のワーカー → Codex → 回答" NG "$(printf '%s' "$out" | clip 300)"
fi
endline="$(in_ct "grep 'sherpa.codex: end ' $APP/data/run/codex.log | tail -1")"
callline="$(in_ct "grep 'sherpa.codex: tool_call ' $APP/data/run/codex.log | tail -1")"
if printf '%s' "$endline" | grep -q 'returncode=0' && printf '%s' "$endline" | grep -q 'mcp_calls=1' \
   && printf '%s' "$callline" | grep -q 'status=ok'; then
  row 3c "Codex が道具のサーバーの窓口（HTTP）で道具を呼べた" OK "codex.log: returncode=0 mcp_calls=1・$(printf '%s' "$callline" | grep -o 'tool=[a-z_]* status=[a-z]*')"
else
  row 3c "Codex が道具のサーバーの窓口（HTTP）で道具を呼べた" NG "$(printf '%s / %s' "$endline" "$callline" | clip 300)"
fi

# ---------------------------------------------------------------------------
# ⑥ 4. 停止: 実行中の回答に止める合図・TimeoutStopSec の中で終わる・終了コード 0・止まっている間は 503
# ---------------------------------------------------------------------------
echo ""
echo "== 4. 停止 =="
set_delay 40
sent="$(client send "$ADMIN_UID" demo "止める確かめの質問です。" 2>&1 | tail -1)"
tid="$(printf '%s' "$sent" | json_get turn_id)"
if [ -n "$tid" ] && wait_codex 30; then
  t0="$(date +%s)"
  in_ct "systemctl stop sherpa-answer.service"
  el=$(( $(date +%s) - t0 ))
  res="$(in_ct "systemctl show -p Result --value sherpa-answer.service")"
  code="$(in_ct "systemctl show -p ExecMainStatus --value sherpa-answer.service")"
  left="$(in_ct "pgrep -u sherpa-api -f 'codex exec' | wc -l" | tr -d ' ')"
  if [ "$res" = success ] && [ "$code" = 0 ] && [ "$el" -lt 60 ] && [ "$left" = 0 ]; then
    row 4a "systemctl stop が実行中の回答を止めて終わる" OK "${el} 秒・Result=${res}・終了コード ${code}・Codex の残り 0"
  else
    row 4a "systemctl stop が実行中の回答を止めて終わる" NG "${el} 秒・Result=${res}・終了コード ${code}・Codex の残り ${left}"
  fi
  st="$(client last "$ADMIN_UID" "$(printf '%s' "$sent" | json_get conversation_id)" 2>&1 | tail -1)"
  note="$(printf '%s' "$st" | json_get content | grep -E -m1 "Slouch の停止で止まったため|$INTERRUPTED")"
  if [ -n "$note" ]; then
    row 4b "止めた回答に、サービスの停止で止まった旨の注記が残る" OK "会話の最後の回答: $(printf '%s' "$note" | clip 80)"
  else
    row 4b "止めた回答に、サービスの停止で止まった旨の注記が残る" NG "$(printf '%s' "$st" | clip 300)"
  fi
else
  row 4a "systemctl stop が実行中の回答を止めて終わる" NG "回答を実行中にできませんでした: $sent"
  row 4b "止めた回答に、サービスの停止で止まった旨の注記が残る" 未確認 "4a が成り立たない"
  in_ct "systemctl stop sherpa-answer.service"
fi
set_delay 0
s503="$(client send "$ADMIN_UID" demo "止まっている間の送信です。" 2>&1 | tail -1)"
if [ "$(printf '%s' "$s503" | json_get status)" = 503 ]; then
  row 4c "回答のワーカーが止まっている間、送信が 503" OK "status=503"
else
  row 4c "回答のワーカーが止まっている間、送信が 503" NG "$(printf '%s' "$s503" | clip 200)"
fi
in_ct "systemctl start sherpa-answer.service"
sleep 5

# ---------------------------------------------------------------------------
# ⑦ 5. 起こし直し: kill -9・生死の lock の接続を DB の側から切る
# ---------------------------------------------------------------------------
echo ""
echo "== 5. 起こし直し =="
set_delay 40
sent="$(client send "$ADMIN_UID" demo "落とす確かめの質問です。" 2>&1 | tail -1)"
tid="$(printf '%s' "$sent" | json_get turn_id)"
if [ -n "$tid" ] && wait_codex 30; then
  old="$(main_pid sherpa-answer)"; n0="$(nrestarts sherpa-answer)"; since="$(in_ct 'date +%s')"
  in_ct "kill -9 $old"
  new=""
  for _ in $(seq 1 30); do
    sleep 1
    cur="$(main_pid sherpa-answer)"
    if [ "$(nrestarts sherpa-answer)" -gt "$n0" ] && [ "$cur" != 0 ] && [ "$cur" != "$old" ] \
       && [ "$(in_ct 'systemctl is-active sherpa-answer.service')" = active ]; then new="$cur"; break; fi
  done
  set_delay 0
  if [ -n "$new" ]; then
    row 5a "kill -9 の後 Restart=on-failure で起こし直される" OK "pid ${old} → ${new}・起こし直し $(nrestarts sherpa-answer) 回"
  else
    row 5a "kill -9 の後 Restart=on-failure で起こし直される" NG "30 秒以内に active に戻らない（MainPID $(main_pid sherpa-answer)）"
  fi
  for _ in $(seq 1 20); do
    st="$(client last "$ADMIN_UID" "$(printf '%s' "$sent" | json_get conversation_id)" 2>&1 | tail -1)"
    printf '%s' "$st" | grep -q "$INTERRUPTED" && break
    sleep 1
  done
  if printf '%s' "$st" | grep -q "$INTERRUPTED"; then
    row 5b "落ちたときの回答に「途中で止まった」注記が残る" OK "会話の最後の回答: $(printf '%s' "$st" | json_get content | head -1 | clip 80)"
  else
    row 5b "落ちたときの回答に「途中で止まった」注記が残る" NG "$(printf '%s' "$st" | clip 300)"
  fi
  left="$(in_ct "journalctl -u sherpa-answer.service --since @$since --no-pager -o cat | grep -m1 -E 'remains running after unit stopped|Failed to kill control group'")"
  nleft="$(in_ct "pgrep -u sherpa-api -f 'codex exec' | wc -l" | tr -d ' ')"
  if [ -z "$left" ] && [ "$nleft" = 0 ]; then
    row 5d "kill -9 の後、落ちたワーカーの子（Codex）が残らない" OK "sherpa-api の codex exec が 0 本"
  elif [ -z "$left" ]; then
    row 5d "kill -9 の後、落ちたワーカーの子（Codex）が残らない" NG "sherpa-api の codex exec が ${nleft} 本残っている"
  else
    row 5d "kill -9 の後、落ちたワーカーの子（Codex）が残らない" 未確認 "コンテナの cgroup では systemd が子を消せない: ${left}"
  fi
  in_ct "pkill -9 -u sherpa-api -f 'codex exec' 2>/dev/null; true"
else
  set_delay 0
  row 5a "kill -9 の後 Restart=on-failure で起こし直される" NG "回答を実行中にできませんでした: $sent"
  row 5b "落ちたときの回答に「途中で止まった」注記が残る" 未確認 "5a が成り立たない"
fi
sleep 3
for _ in $(seq 1 20); do
  apid="$(main_pid sherpa-answer)"
  as_api "$APP/.venv/bin/python $LIB/db_tool.py heartbeat $apid" >/dev/null 2>&1 && break
  sleep 1
done
n0="$(nrestarts sherpa-answer)"; since="$(in_ct 'date +%s')"
kl="$(as_api "$APP/.venv/bin/python $LIB/db_tool.py kill-lock $apid" 2>&1 | tail -1)"
exit1=""; back=""
for _ in $(seq 1 40); do
  sleep 1
  [ -n "$exit1" ] || exit1="$(in_ct "journalctl -u sherpa-answer.service --since @$since --no-pager -o cat | grep -m1 'Main process exited'")"
  if [ -n "$exit1" ] && [ "$(nrestarts sherpa-answer)" -gt "$n0" ] && [ "$(in_ct 'systemctl is-active sherpa-answer.service')" = active ]; then back=1; break; fi
done
if printf '%s' "$exit1" | grep -q 'status=1/FAILURE' && [ -n "$back" ]; then
  row 5c "生死の lock の接続を切ると終了コード 1 で終わって起こし直される" OK "${kl}・${exit1##*: }・起こし直し $(nrestarts sherpa-answer) 回"
else
  row 5c "生死の lock の接続を切ると終了コード 1 で終わって起こし直される" NG "${kl}・${exit1:-終了の行なし}・active に戻った=${back:-いいえ}"
fi

# 書く場所: ここまでの 4 つの unit のログに、書けない・読めないの行が無いか
perm="$(in_ct "journalctl -u 'sherpa-*.service' --no-pager -o cat | grep -E 'Permission denied|Read-only file system|PermissionError' | grep -v ms-playwright | sort -u | head -3")"
[ -z "$perm" ] && row 2c "書く場所（data・利用者の置き場・派生・ログ）が足りている" OK "4 つの unit のログに書けない・読めないの行なし" \
               || row 2c "書く場所（data・利用者の置き場・派生・ログ）が足りている" NG "$(printf '%s' "$perm" | head -1 | clip 250)"
pw="$(in_ct "journalctl -u 'sherpa-*.service' --no-pager -o cat | grep -m1 'ms-playwright'")"
chrome="$(as_unit_py chrome_probe.py)"
if [ -n "$pw" ]; then
  row 2d "スライドの書き出しの Chromium を unit の利用者が見つけて起こせる" NG "$(printf '%s' "$pw" | sed 's/.*WARNING //' | clip 250)"
else
  case "$chrome" in
    ok*) row 2d "スライドの書き出しの Chromium を unit の利用者が見つけて起こせる" OK "${chrome#ok	}" ;;
    *) row 2d "スライドの書き出しの Chromium を unit の利用者が見つけて起こせる" NG "$(printf '%s' "${chrome#ng	}" | clip 250)" ;;
  esac
fi

# ---------------------------------------------------------------------------
# ⑧ 6. make status・make stop が 4 つの unit を扱う
# ---------------------------------------------------------------------------
echo ""
echo "== 6. make status・make stop =="
in_ct "cd $APP && SHERPA_ENV_FILE=/etc/sherpa/sherpa.env make status" > "$WORK/status.txt" 2>&1
bad=""
for name in アプリ 取り込みワーカー 回答のワーカー 道具のサーバー; do
  line="$(grep -E "^[[:space:]]+\[[^]]+\][[:space:]]+${name}[[:space:]]" "$WORK/status.txt" | head -1)"
  case "$line" in *"[OK]"*) ;; *) bad="${bad}${bad:+・}${name}: $(printf '%s' "$line" | sed -E 's/^ +//; s/ +/ /g')" ;; esac
done
[ -z "$bad" ] && row 6a "make status が 4 つの unit を動いていると出す" OK "4 つとも [OK]" \
              || row 6a "make status が 4 つの unit を動いていると出す" NG "$bad"
rc=0
in_ct "cd $APP && SHERPA_ENV_FILE=/etc/sherpa/sherpa.env make stop" > "$WORK/stop.txt" 2>&1 || rc=$?
bad=""
for u in $UNITS; do
  st="$(in_ct "systemctl is-active $u.service")"
  [ "$st" = inactive ] || bad="$bad $u=$st"
  grep -q "${u}.service を停止しました" "$WORK/stop.txt" || bad="$bad ${u}の停止の行なし"
done
if [ "$rc" = 0 ] && [ -z "$bad" ]; then row 6b "make stop が 4 つの unit を止める" OK "終了コード 0・4 つとも inactive"
else row 6b "make stop が 4 つの unit を止める" NG "終了コード ${rc}${bad}"; fi

# ---------------------------------------------------------------------------
# ⑨ 表
# ---------------------------------------------------------------------------
echo ""
echo "== 確かめの表 =="
printf '| 番号 | 確かめ | 結果 | 根拠 |\n|---|---|---|---|\n'
sort -t "$(printf '\t')" -k1,1 "$RESULTS" | awk -F '\t' '{printf "| %s | %s | %s | %s |\n", $1, $2, $3, $4}'
ng="$(awk -F '\t' '$3 == "NG"' "$RESULTS" | wc -l | tr -d ' ')"
un="$(awk -F '\t' '$3 == "未確認"' "$RESULTS" | wc -l | tr -d ' ')"
echo ""
echo "NG ${ng} 件・未確認 ${un} 件"
[ "$ng" = 0 ]
