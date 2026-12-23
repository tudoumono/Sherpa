#!/usr/bin/env bash
# 個人領域・派生物・プラグインの展開と退避を行う。

restore_dir() {  # $1=tar $2=展開先
  local tar="$1" dir="$2" parent tmp before
  parent="$(dirname "$dir")"
  before="$dir.before-restore-$STAMP"
  if ! mkdir -p "$parent"; then
    fail "復元先の親ディレクトリを作れません: $parent"
    return 1
  fi
  if ! tmp="$(mktemp -d "$parent/.sherpa-restore-$(basename "$dir").XXXXXX")"; then
    fail "復元用の一時ディレクトリを作れません: $parent"
    return 1
  fi
  if ! tar xzf "$tar" -C "$tmp"; then
    rm -rf -- "$tmp"
    fail "展開に失敗しました: ${tar}（現在の $dir は変更していません）"
    return 1
  fi
  if [ -e "$dir" ]; then
    if ! mv "$dir" "$before"; then
      rm -rf -- "$tmp"
      fail "現在の内容を退避できません: $dir → $before"
      return 1
    fi
    note "今の内容を退避: $before"
  elif [ -L "$dir" ]; then
    if ! mv "$dir" "$before"; then
      rm -rf -- "$tmp"
      fail "現在の symlink を退避できません: $dir → $before"
      return 1
    fi
    note "今の symlink を退避: $before"
  fi
  if ! mv "$tmp" "$dir"; then
    if [ -e "$before" ] || [ -L "$before" ]; then mv "$before" "$dir"; fi
    rm -rf -- "$tmp"
    fail "復元済みディレクトリへの切替に失敗しました: $dir"
    return 1
  fi
  ok "$dir"
}
abort_dirs() {
  fail "  原因を直してから、同じ控えで復元をやり直してください（それまで起動は断られます）。"
  exit 1
}
