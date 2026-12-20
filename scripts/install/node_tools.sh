#!/usr/bin/env bash
# 開発・macOS・閉域用の収集で同じ lock を使い、Chromium は Playwright だけで管理する。
set -euo pipefail
dir="${1:?tools/marp の場所を指定してください}"
if ! command -v npm >/dev/null 2>&1; then
  echo "Node.js 24 と npm が必要です。" >&2
  exit 1
fi
export PUPPETEER_SKIP_DOWNLOAD=true
npm --prefix "$dir" ci --include=optional --ignore-scripts --no-audit --no-fund --engine-strict
node "$dir/node_modules/@ast-grep/cli/postinstall.js"
for cli in marp ast-grep mmdc; do
  "$dir/node_modules/.bin/$cli" --version
done
cp "$dir/package-lock.json" "$dir/node_modules/.slouch-lock.json"
