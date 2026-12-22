"""Marp レンダの外出し。Codex は .md を書くだけにし、レンダ（HTML/PDF/PPTX）は Codex 完了後に Sherpa 本体が行う。

pdf/pptx は Chromium を使うため `unshare -rn`（ネットワーク隔離）配下で実行する（隔離できない環境では pdf/pptx をスキップし、
html と .md だけを成果物にする＝fail-closed）。html は隔離不要。
設計: docs/design/chat.md「ファイル作成（個人の作業領域への成果物）」
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

_log = logging.getLogger("sherpa")

_DELIMITER = re.compile(r"^---[ \t]*$", re.MULTILINE)
_DIRECTIVE = re.compile(r"^(marp|theme|paginate):(.*)$", re.MULTILINE)

# 出力形式ごとの marp CLI フラグと拡張子（html は隔離不要・pdf/pptx は必須）
_FORMATS = (
    ("html", [], False),
    ("pdf", ["--pdf"], True),
    ("pptx", ["--pptx"], True),
)


def _frontmatter(path: Path) -> bool | None:
    """原稿先頭の Marp 指定を検査する。指定なしは None、不正な指定は False。"""
    try:
        with path.open("rb") as f:
            head = f.read(4096).decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    except OSError:
        return None
    if not _DELIMITER.match(head):
        return None
    parts = _DELIMITER.split(head, maxsplit=2)
    directives = _DIRECTIVE.findall(parts[1])
    fields = [(key, value.split(" #", 1)[0].strip()) for key, value in directives]
    options = dict(fields)
    if "marp" not in options or (options["marp"] == "false" and len(options) == len(fields)):
        return None
    theme = options.get("theme", "default")
    if len(theme) > 1 and theme[0] in ("'", '"') and theme[0] == theme[-1]:
        theme = theme[1:-1]
    return (all(v.startswith((" ", "\t")) for _, v in directives)
            and len(parts) == 3 and len(options) == len(fields) and options["marp"] == "true"
            and options.get("paginate", "true") in ("true", "false")
            and bool(re.fullmatch(r"[\w-]+", theme)))


def is_marp_markdown(path: Path) -> bool:
    """原稿先頭に有効な Marp 指定があれば True。"""
    return _frontmatter(path) is True


def _unshare_available() -> bool:
    """`unshare -rn` でネットワーク隔離ができるかのプローブ。netns 内で lo を UP にできるところまで検証し、できなければ False。"""
    if shutil.which("unshare") is None:
        return False
    try:
        r = subprocess.run(
            ["unshare", "-rn", "sh", "-c", "ip link set lo up"], timeout=10,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return r.returncode == 0
    except Exception:
        return False


def _resolve_theme_dir(theme_dirs: list[Path]) -> Path | None:
    """渡された順に見て、実在する最初のディレクトリを返す（無ければ None＝marp 既定テーマ）。"""
    for d in theme_dirs:
        try:
            if d.is_dir():
                return d
        except OSError:
            continue
    return None


def _marp_argv(marp_bin: str, src: Path, out: Path, fmt_flags: list[str], theme_dir: Path | None) -> list[str]:
    # `--allow-local-files` は付けない（Codex が書いた MD 内の `file:///...` 経由でローカルファイルを成果物へ埋め込めてしまうため）
    argv = [marp_bin, str(src), "--no-stdin", "--no-config-file"]
    if theme_dir is not None:
        argv += ["--theme-set", str(theme_dir)]
    argv += fmt_flags
    argv += ["-o", str(out)]
    return argv


def _run_render(argv: list[str], *, needs_network_isolation: bool, env: dict, cwd: Path, timeout: int) -> bool:
    """1形式分のレンダを実行。成功で True。失敗（非ゼロ終了・timeout・例外）は warning ログを出して False（例外は漏らさない）。"""
    if needs_network_isolation:
        # 新規 netns は loopback が DOWN のため `ip link set lo up` してから marp を exec する
        full_argv = ["unshare", "-rn", "sh", "-c",
                     'ip link set lo up 2>/dev/null && exec "$@"', "sh", *argv]
    else:
        full_argv = argv
    try:
        r = subprocess.run(
            full_argv, env=env, cwd=str(cwd), timeout=timeout,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except Exception as e:
        _log.warning("marp_render: レンダ失敗（%s）: %s", " ".join(full_argv[:3]), e)
        return False
    if r.returncode != 0:
        _log.warning(
            "marp_render: marp が非ゼロ終了（%s）: %s",
            r.returncode, (r.stderr or b"").decode("utf-8", errors="replace")[:500])
        return False
    return True


def _output_ready(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _failure_notice(src: Path, generated: list[str], reasons: dict[str, list[str]]) -> str:
    formats = "・".join(["Markdown", *generated])
    details = " ".join(f"{'・'.join(missing)} は{reason}。" for reason, missing in reasons.items())
    return f"「{src.name}」の生成形式は {formats} です。{details}"


def render_outputs(
    md_paths: list[Path], *, marp_bin: str | None, chrome_path: str | None,
    theme_dirs: list[Path], containment_root: Path, timeout: int = 180,
    failures: list | None = None, notices: list[str] | None = None, stop=None,
) -> list[Path]:
    """作業領域内の Marp 原稿を形式別に変換し、未生成の形式と理由を原稿ごとに記録する。"""
    root = containment_root.resolve()
    theme_dir = _resolve_theme_dir(theme_dirs)
    network_ok = None
    available = marp_bin and Path(marp_bin).is_file()
    env = dict(os.environ)
    if chrome_path:
        env["CHROME_PATH"] = chrome_path
    rendered: list[Path] = []
    for src in md_paths:
        try:
            if src.is_symlink() or not src.is_file() or not src.resolve().is_relative_to(root):
                continue
        except (OSError, RuntimeError):
            continue
        valid = _frontmatter(src)
        if valid is None:
            continue
        generated: list[str] = []
        reasons: dict[str, list[str]] = {}
        for fmt, flags, needs_network in _FORMATS:
            if stop is not None and stop.is_set():
                return rendered
            out = src.with_suffix(f".{fmt}")
            if not valid:
                reason = "原稿の先頭にあるスライド設定が不正です"
            elif not available:
                reason = "Marp が利用できません"
            elif out.is_symlink() or out.exists():
                reason = "同名のファイルがあるため変換しませんでした"
            elif needs_network and not chrome_path:
                reason = "Chromium が利用できません"
            else:
                if needs_network and network_ok is None:
                    network_ok = _unshare_available()
                if needs_network and not network_ok:
                    reason = "ネットワーク隔離ができないため変換を停止しました"
                else:
                    argv = _marp_argv(marp_bin, src, out, flags, theme_dir)
                    ok = _run_render(argv, needs_network_isolation=needs_network, env=env,
                                     cwd=src.parent, timeout=timeout)
                    if ok and _output_ready(out):
                        rendered.append(out)
                        generated.append(fmt.upper())
                        continue
                    reason = "変換に失敗しました"
            reasons.setdefault(reason, []).append(fmt.upper())
            if failures is not None:
                failures.append(fmt)
        if reasons and notices is not None:
            notices.append(_failure_notice(src, generated, reasons))
    return rendered
