"""作成中の図を Slouch 側で描画し、同じ作業領域へ PNG を返す。"""
from __future__ import annotations

import json
import os
import re
import stat
import threading
from contextlib import contextmanager

from ... import mermaid_render
from . import sandbox, tool_env

_LIMIT = 128 * 1024
_MAX_DIAGRAMS = 16


def _receive(directory):
    fd = os.open("request", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError
    token, kind, nodes, edges = json.loads(raw)
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError
    return token, kind, nodes, edges


def _reply(directory, token, payload):
    # 作業側が用意した出力先やシンボリックリンクへ書き込まない。
    fd = os.open(token + ".part", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
    os.rename(token + ".part", token, src_dir_fd=directory, dst_dir_fd=directory)


def _serve(directory, env, stop, failures):
    try:
        for number in range(_MAX_DIAGRAMS):
            while not stop.wait(0.1):
                try:
                    token, kind, nodes, edges = _receive(directory)
                except FileNotFoundError:
                    continue
                os.unlink("request", dir_fd=directory)
                break
            else:
                return
            try:
                payload = mermaid_render.render(kind, nodes, edges, env=env, stop=stop)
            except mermaid_render.MermaidError as exc:
                failures.append(exc.with_traceback(None))
                payload = str(exc).encode()
            if stop.is_set():
                return
            if number + 1 == _MAX_DIAGRAMS:
                _reply(directory, "limit", b"")
            _reply(directory, token, payload)
    except (OSError, ValueError, TypeError, RecursionError):
        return
    finally:
        os.close(directory)


@contextmanager
def serve(tmp, settings):
    """作成ターンの間だけ、固定したディレクトリで構造化データを受け取る。"""
    failures = []
    env = sandbox.tool_environment()
    if ("mmdc" in tool_env.disabled_names(settings) or not env.enabled
            or not (env.bins.get("mmdc") and env.node and env.chrome)):
        yield failures
        return
    folder = tmp / "mermaid"
    directory = None
    try:
        folder.mkdir(mode=0o700)
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stop = threading.Event()
        thread = threading.Thread(target=_serve, args=(directory, env, stop, failures), daemon=True)
        thread.start()
    except (OSError, RuntimeError):
        if directory is not None:
            os.close(directory)
        failures.append(mermaid_render.MermaidError("setup", "図の作成を開始できませんでした。作業領域を確認してください。"))
        yield failures
        return
    try:
        yield failures
    finally:
        stop.set()
        thread.join()
