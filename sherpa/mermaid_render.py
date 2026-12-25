"""構造化された関係を、ネットワークを遮断した環境で PNG に変換する。"""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from PIL import Image

if TYPE_CHECKING:
    from .providers.codex.tool_env import ToolEnv

_RENDER_FILE_BYTES = 64 * 1024 * 1024
_MAX_BYTES = 16 * 1024 * 1024
_ISOLATION = "描画用のネットワーク隔離を開始できませんでした。実行環境の権限を確認してください"


class MermaidError(RuntimeError):
    def __init__(self, stage: str, message: str):
        self.stage = stage
        super().__init__(message)


def _permission_failure(text: bytes) -> str | None:
    reason = None
    for line in text.splitlines():
        if not any(code in line for code in (b"permission denied", b"eacces", b"eperm", b"operation not permitted")):
            continue
        if b"failed to launch" not in text and b"target closed" not in text:
            reason = "描画中に権限エラーが記録されました。拒否された操作は特定できませんでした"
        if b"chrome-sandbox" in line or b"chrome_sandbox" in line:
            return "Chromium の隔離用プログラムで権限エラーが発生しました。導入先の所有者と実行権限を確認してください"
        if any(op in line for op in (b"unshare", b"namespace", b"clone(")):
            return "描画中に名前空間またはプロセスの作成が拒否されました。実行環境の隔離設定を確認してください"
        if any(op in line for op in (b"socketpair", b"socket(", b"bind(", b"singletonsocket")):
            return "描画中にソケット操作が拒否されました。Chromium の隔離環境で端末内の通信制限を確認してください"
        if b"/proc/" in line:
            return "描画プロセスの情報へのアクセスが拒否されました。隔離環境の /proc の権限を確認してください"
        if b"kill eperm" in line or b"kill(" in line:
            return "描画プロセスへのシグナル送信が拒否されました。プロセスの隔離設定を確認してください"
        if b"crashpad" in line:
            return "Chromium の障害記録で権限エラーが発生しました。一時領域とプロセスの権限を確認してください"
        if b"zygote" in line:
            return "Chromium の子プロセスで権限エラーが発生しました。Linux の隔離設定を確認してください"
        if b"spawn " in line:
            return "ブラウザの起動が拒否されました。Chromium の実行権限と導入先の実行制限を確認してください"
        if b"mmdc:" in line:
            return "Mermaid CLI の起動が拒否されました。実行権限と導入先の実行制限を確認してください"
        if b"env:" in line and b"node" in line:
            return "Node.js の起動が拒否されました。実行権限と導入先の実行制限を確認してください"
        if b"mkdtemp" in line or b"mkdir" in line:
            return "描画用フォルダの作成が拒否されました。一時領域の書き込み権限を確認してください"
        if b"open " in line:
            if b"graph.png" in line:
                return "描画結果のファイルを開けませんでした。一時領域の書き込み権限を確認してください"
            if any(name in line for name in (b"graph.mmd", b"browser.json", b"config.json")):
                return "描画の入力または設定ファイルを開けませんでした。一時領域の読み取り権限を確認してください"
            if b"node_modules/" in line:
                return "Mermaid CLI の依存ファイルを開けませんでした。導入先の読み取り権限を確認してください"
        if b"node_modules/" in line and any(op in line for op in (b"stat ", b"access ", b"scandir ", b"readlink ")):
            return "Mermaid CLI の依存ファイルを参照できません。導入先の読み取り権限を確認してください"
        if b"eacces" in line or b"eperm" in line:
            for op, name in ((b"open", "ファイルを開く"), (b"scandir", "フォルダの一覧取得"),
                             (b"unlink", "一時ファイルの削除"), (b"rename", "ファイル名の変更"),
                             (b"stat", "ファイル情報の取得"), (b"access", "ファイルへのアクセス")):
                if b", " + op + b" " in line:
                    return "描画中に「" + name + "」操作が拒否されました。実行ユーザーの権限を確認してください"
    return reason


def _mermaid_failure(stderr: bytes, returncode: int | None = None) -> str:
    """ブラウザの出力は返さず、決まった原因と案内だけを表示する。"""
    text = stderr.lower()
    if b"bwrap:" in text and b"namespace" in text:
        return "Mermaid CLI の起動前に Codex の作業環境を作れませんでした。Linux の名前空間の利用制限を確認してください"
    if b"failed to bind()" in text and b"singletonsocket" in text:
        return "Chromium が端末内の一時ソケットを作れませんでした。作業環境の通信制限を確認してください"
    if b"running as root" in text:
        return "Chromium が管理者（root）での起動を拒否しました。Slouch の実行ユーザーを確認してください"
    if b"no usable sandbox" in text or b"failed to move to new namespace" in text:
        return "Chromium の隔離環境を作成できませんでした。Linux の名前空間とサンドボックスの利用制限を確認してください"
    if b"error while loading shared libraries" in text or b"library not loaded" in text:
        return "Chromium の実行に必要な共有ライブラリを読み込めませんでした"
    if b"cannot find module" in text or b"err_module_not_found" in text:
        return "Mermaid CLI の依存パッケージを確認してください"
    if b"could not find chrome" in text or b"browser was not found" in text:
        return "Chromium の実行ファイルが見つかりません。Slouch の実行ユーザーから見える導入先を確認してください"
    if returncode == -signal.SIGXFSZ or b"sigxfsz" in text or b"file size limit exceeded" in text:
        return "描画中にファイルサイズの上限を超えました。図の要素を減らして再試行してください"
    if b"no space left on device" in text:
        return "描画に使う一時領域の空き容量が不足しています"
    if b"read-only file system" in text or b"erofs:" in text:
        return "描画中に読み取り専用の領域への書き込みが拒否されました。作業領域を確認してください"
    if reason := _permission_failure(text):
        return reason
    if b"failed to launch" in text:
        return "Chromium の起動に失敗しました。起動を妨げた原因は特定できませんでした"
    if b"target closed" in text:
        return "描画が完了する前に Chromium との接続が終了しました。起動時と描画中のどちらで終了したかは不明です"
    if b"parse error on line" in text or b"no diagram type detected" in text:
        return "Mermaid CLI が図の記述を解釈できませんでした。図の種類と要素名を確認してください"
    if b"protocolerror" in text or b"protocol error (" in text:
        return "Chromium に送った描画用の命令が失敗しました。Mermaid CLI と Chromium の組み合わせを確認してください"
    if b"epipe" in text or b"econnreset" in text:
        return "描画中にプロセス間の通信が切れました。描画プロセスが途中で終了していないか確認してください"
    if b"javascript heap out of memory" in text:
        return "描画中に JavaScript のメモリが不足しました。実行環境のメモリ制限を確認してください"
    if returncode is not None and returncode < 0:
        return f"描画プロセスがシグナル {-returncode} で停止しました。実行環境の制限を確認してください"
    status = f"（終了コード {returncode}）" if returncode is not None else ""
    stage = "Mermaid CLI が図の作成を開始した後" if b"generating single mermaid chart" in text else "通信を隔離した後"
    return f"{stage}に描画処理が失敗しました{status}。原因は特定できませんでした"


def _source(kind, nodes, edges) -> str:
    if (kind not in ("sequence", "flow") or not isinstance(nodes, (list, tuple))
            or not isinstance(edges, (list, tuple)) or len(edges) > 120
            or any(not isinstance(edge, (list, tuple)) or len(edge) != 4 for edge in edges)):
        raise MermaidError("input", "図の種類と要素、接続の一覧を確認してください")
    try:
        diagram = import_module(".skills_base.create-diagram.scripts.diagram", __package__)
        return diagram.source(kind, nodes, edges)
    except (TypeError, ValueError):
        raise MermaidError("input", "要素の数、名称、接続先と確認状態を確認してください") from None
    except ImportError:
        raise MermaidError("setup", "図の作成に必要なスクリプトが見つかりません") from None


def _isolation() -> list[str]:
    if sys.platform == "linux":
        # Chromium を非 root で実行し、親が停止したときは別セッションの子も終了する。
        # Chromium が参照する /proc と子プロセスの PID 名前空間を一致させる。
        return ["/usr/bin/unshare", "--net", "--map-user=1000", "--map-group=1000",
                "--pid", "--mount-proc", "--fork", "--kill-child"]
    if sys.platform == "darwin":
        # 通常版 Chromium の一時ソケットの作成だけを許し、外部接続は許可しない。
        profile = ('(version 1)(allow default)(deny network*)'
                   '(allow network-bind (local unix-socket (regex '
                   '#"^(/private)?/var/folders/[^/]+/[^/]+/T/(com[.]google[.]chrome[.]for[.]testing|org[.]chromium[.]Chromium)'
                   '[.][a-zA-Z0-9]+/SingletonSocket$")))')
        return ["/usr/bin/sandbox-exec", "-p", profile]
    raise MermaidError("isolation", _ISOLATION)


def _run(root: Path, env: ToolEnv, stop) -> None:
    # /bin/sh の ulimit -f は Ubuntu では 512 バイト、macOS では 1024 バイト単位。
    blocks = _RENDER_FILE_BYTES // (1024 if sys.platform == "darwin" else 512)
    argv = [*_isolation(), "/bin/sh", "-c",
            f'ulimit -t 45 && ulimit -f {blocks} && : > started && exec "$@"', "sh",
            str(env.bins["mmdc"]), "-i", "graph.mmd", "-o", "graph.png", "-p", "browser.json",
            "-c", "config.json", "-s", "2"]
    variables = {"HOME": str(root), "TMPDIR": str(root), "LANG": "C.UTF-8",
                 "PATH": f"{env.node.parent}:/usr/bin:/bin", "PUPPETEER_SKIP_DOWNLOAD": "true",
                 "XDG_CACHE_HOME": str(root / "cache"), "XDG_CONFIG_HOME": str(root / "config")}
    if sys.platform == "linux":
        runtime = root / "runtime"
        runtime.mkdir(mode=0o700)
        variables["XDG_RUNTIME_DIR"] = str(runtime)
    with (root / "errors").open("w+b") as errors:
        try:
            proc = subprocess.Popen(argv, env=variables, cwd=root, start_new_session=True,
                                    stdin=subprocess.DEVNULL, stdout=errors, stderr=errors)
        except OSError:
            raise MermaidError("isolation", _ISOLATION) from None
        with proc:
            try:
                deadline = time.monotonic() + 60
                while stop is not None:
                    if stop.is_set():
                        raise MermaidError("cancel", "図の作成を中止しました")
                    try:
                        proc.wait(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            raise
                else:
                    proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                raise MermaidError("render" if (root / "started").is_file() else "isolation",
                                   "図の作成が制限時間を超えました") from None
            finally:
                try:
                    if proc.returncode is None:
                        os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if not (root / "started").is_file():
            errors.seek(0)
            detail = errors.read(4096).lower()
            if b"unshare:" in detail and b"mount" in detail and b"/proc" in detail:
                raise MermaidError("isolation", "描画環境専用の /proc を準備できませんでした。Linux のマウント制限を確認してください")
            raise MermaidError("isolation", _ISOLATION)
        if proc.returncode:
            size = errors.seek(0, os.SEEK_END)
            errors.seek(0)
            detail = errors.read(131072 if size <= 131072 else 65536)
            if size > 131072:
                errors.seek(size - 65536)
                detail += b"\n" + errors.read(65536)
            raise MermaidError("render", _mermaid_failure(detail, proc.returncode))


def _png(path: Path) -> bytes:
    try:
        if not path.is_symlink() and path.is_file() and path.stat().st_size <= _MAX_BYTES:
            with path.open("rb") as output:
                data = output.read(_MAX_BYTES + 1)
            with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
                if len(data) <= _MAX_BYTES and image.width * image.height <= 24_000_000:
                    image.verify()
                    return data
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        pass
    raise MermaidError("output", "指定サイズ内の有効な PNG 画像を確認できませんでした")


def render(kind, nodes, edges, *, env: ToolEnv, stop=None) -> bytes:
    text = _source(kind, nodes, edges)
    if ("mmdc" in env.disabled or not all(path and path.is_absolute()
                                         for path in (env.bins.get("mmdc"), env.node, env.chrome))):
        raise MermaidError("setup", "Mermaid CLI、Node.js、Chromium の導入と利用設定を確認してください")
    try:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            browser = {"executablePath": str(env.chrome), "headless": True, "pipe": True, "dumpio": True}
            if sys.platform == "darwin":
                browser["args"] = ["--single-process", "--disable-gpu"]
            config = {"securityLevel": "strict", "htmlLabels": False, "fontFamily": "Noto Sans CJK JP"}
            (root / "graph.mmd").write_text(text, encoding="utf-8")
            (root / "browser.json").write_text(json.dumps(browser), encoding="utf-8")
            (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
            _run(root, env, stop)
            return _png(root / "graph.png")
    except OSError:
        raise MermaidError("setup", "描画に使う一時領域の権限と空き容量を確認してください") from None
