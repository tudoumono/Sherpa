# make_offline_kit.sh から読み込む。Linux x86_64 用の実行物は収集機の node_modules と分ける。
echo "--- 調査・作成ツール（jq・Miller・Graphviz・iproute2） ---"
if [ "$FETCH" = 1 ]; then
  _apt_collect_debs "jq miller graphviz iproute2" "$OUT/analysis/debs" || { fail "調査・作成ツールの収集に失敗しました。"; exit 1; }
else
  note "[計画] $APT_BASE_IMAGE で jq miller graphviz iproute2 と依存を収集 → $OUT/analysis/debs/"
fi

echo "--- 8. Node.js + marp・ast-grep・Mermaid CLI ---"
NODE_TARBALL="node-v${NODE_VERSION}-linux-x64.tar.xz"
NODE_URL="https://nodejs.org/dist/v${NODE_VERSION}/${NODE_TARBALL}"
NODE_SHASUMS_URL="https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt"
if [ "$FETCH" = 1 ] && [ "$SKIP_NODE" != 1 ]; then
  if [ "$(uname -m)" != x86_64 ]; then
    fail "Node.js と ast-grep は Linux x86_64 の収集機で準備してください。"
    exit 1
  fi
  reset_dir "$OUT/node"
  reset_dir "$OUT/marp"
  curl -fsSL "$NODE_URL" -o "$OUT/node/$NODE_TARBALL"
  curl -fsSL "$NODE_SHASUMS_URL" -o "$OUT/node/SHASUMS256.txt"
  (cd "$OUT/node" && grep " $NODE_TARBALL\$" SHASUMS256.txt | sha256sum -c -)
  (
    work="$(mktemp -d)"
    trap 'rm -rf "$work"' EXIT
    tar -xJf "$OUT/node/$NODE_TARBALL" -C "$work" --strip-components=1
    cp "$ROOT/tools/marp/package.json" "$ROOT/tools/marp/package-lock.json" "$work/"
    PATH="$work/bin:$PATH" bash "$ROOT/scripts/install/node_tools.sh" "$work"
    tar -C "$work" -czf "$OUT/marp/tools-marp-node_modules.tar.gz" node_modules
    cd "$OUT/marp"
    sha256sum tools-marp-node_modules.tar.gz > SHA256SUMS
  )
  ok "marp・ast-grep・Mermaid CLI: $OUT/marp/tools-marp-node_modules.tar.gz"
elif [ "$SKIP_NODE" = 1 ]; then
  warn "--skip-node のため Node.js・marp・ast-grep・Mermaid CLI を収集しません。"
else
  note "[計画] $NODE_URL を取得し sha256 検証、npm ci で固定版を新規展開 → $OUT/marp/tools-marp-node_modules.tar.gz"
fi
