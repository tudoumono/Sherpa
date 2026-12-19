#!/usr/bin/env bash
# Single entrypoint for running the answer worker (takes chat turns from the table and runs them).
#
# Usage:
#   ./scripts/run-answer-worker.sh dev    # development: fixtures enabled
#   ./scripts/run-answer-worker.sh serve  # production: fixtures forcibly disabled
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# インストールの途中・展開しただけ・依存の記録との不一致なら起動を断る（systemd もこのスクリプトを実行する）。
# shellcheck source=scripts/lib/install_state.sh
. "$ROOT/scripts/lib/install_state.sh"
if ! pkg_install_guard; then
  exit 78
fi

MODE="${1:-serve}"

case "$MODE" in
  dev|api|development) MODE="dev" ;;
  serve|prod|production) MODE="serve" ;;
  *)
    echo "usage: $0 [dev|serve]" >&2
    exit 2
    ;;
esac

# .env を取り込む（run-api.sh と同じ。明示指定 ＞ .env ＞ 既定）。
# shellcheck source=scripts/lib/run-common.sh
. "$ROOT/scripts/lib/run-common.sh"
# 復元が途中で止まっている箱では起動を断る（systemd もこのスクリプトを実行する）。
# shellcheck source=scripts/lib/restore_state.sh
. "$ROOT/scripts/lib/restore_state.sh"
if ! restore_guard; then
  exit 78
fi
ENV_FILE="$(sherpa_dotenv_file)"
if [ -f "$ENV_FILE" ]; then
  sherpa_source_dotenv "$ENV_FILE"
elif [ "${SHERPA_REQUIRE_ENV_FILE:-0}" = "1" ]; then
  echo "missing env file: $ENV_FILE" >&2
  exit 1
fi

if [ "$MODE" = "dev" ]; then
  export SHERPA_ENV="development"
  export SHERPA_USE_FIXTURES="1"
else
  export SHERPA_ENV="production"
  unset SHERPA_USE_FIXTURES
fi

export PYTHONUNBUFFERED="${PYTHONUNBUFFERED:-1}"
export PYTHONDONTWRITEBYTECODE="${PYTHONDONTWRITEBYTECODE:-1}"
# glibc の malloc が作る領域（arena）を絞り、解放済みメモリが OS へ戻りやすくする（Linux のみ効く・環境変数で上書き可）。
export MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}"

if [ -z "${PYTHON_BIN:-}" ]; then
  if [ -x "${SHERPA_VENV:-$ROOT/.venv}/bin/python" ]; then PYTHON_BIN="${SHERPA_VENV:-$ROOT/.venv}/bin/python"; else PYTHON_BIN="python3"; fi
fi
exec "$PYTHON_BIN" -m sherpa.answer_worker
