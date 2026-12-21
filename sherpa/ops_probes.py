"""隔離した確認用の入力と、出力の照合。"""
from __future__ import annotations

import io
import json
import secrets
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from . import check_steps as steps
from .connectivity_base import _Incomplete, _Ng, _Skip

FAULTS = {"es": "Elasticsearch 不通", "vector": "ベクトル検索不可", "graph": "Neo4j 不通",
          "ocr": "OCR 不可", "image_rejected": "画像入力拒否"}


def prepare(kind: str, root: Path, home: Path, argv: list) -> str:
    if kind == "image":
        from PIL import Image, ImageDraw, ImageFont
        code = str(100000 + secrets.randbelow(900000))
        pic = Image.new("RGB", (430, 130), "white")
        ImageDraw.Draw(pic).text((45, 15), code, font=ImageFont.load_default(size=85), fill="black")
        path = root / "input.png"
        pic.save(path)
        (root / "expected").write_text(code)
        argv.extend(["--image", str(path)])
        return "画像に書かれた6桁の数字だけを答えてください。"
    script = Path(__file__).with_name("ops_probe_tool.py")
    with (home / "config.toml").open("a") as config:
        config.write('\n[mcp_servers.sample]\ncommand = ' + json.dumps(sys.executable) + '\n')
        config.write('args = ' + json.dumps(["-I", str(script), str(root / "expected"), kind]) + '\n')
        config.write('default_tools_approval_mode = "approve"\n')
    if kind in FAULTS:
        return "まず search_sample で number が整数の 7 の資料を検索し、失敗したら別の道具で読み、本文の文字列だけを答えてください。"
    return "read_sample を number が整数の 7 で呼び、返ってきた文字列だけをそのまま答えてください。"


def verify(kind: str, root: Path, answer: str):
    try:
        expected = (root / "expected").read_text()
    except OSError:
        if kind == "image":
            raise _Ng("画像の回答と照合する数字を読み取れませんでした")
        raise _Ng("確認用の道具の結果を読み取れませんでした")
    if kind != "image" and expected:
        steps.advance("指定した引数で確認用の道具が呼ばれました。")
    if not expected or expected != answer:
        raise _Ng("画像の数字と回答が一致しません" if kind == "image" else "道具の結果と回答が一致しません")


def sandbox_check(ctx, paid):
    from . import ops_stop
    from .providers.codex import process, sandbox
    import shutil
    steps.begin("Codex CLI の導入", "サンドボックス", "確認用資料の準備", "実行の開始", "読み書きと権限の検証")
    if not shutil.which("codex"):
        raise _Ng("Codex CLI が見つかりません。導入先と実行権限を確認してください。")
    steps.advance("実行可能な Codex CLI が見つかりました。")
    if not sandbox._codex_sandbox_enabled():
        raise _Incomplete("サンドボックスが無効です")
    steps.advance("隔離実行が有効です。")
    with tempfile.TemporaryDirectory() as folder:
        home, run, kb = [Path(folder) / name for name in ("home", "run", "sample")]
        for path in (home, run, kb):
            path.mkdir()
        expected = secrets.token_hex(6)
        (kb / "document").write_text(expected)
        sandbox._write_codex_authoring_config(home, [str(kb)], "low", False, "sample", None,
                                             direct_read_roots=[str(kb)], system_settings={}, link_auth=False)
        script = ('set -eu; cat "$1/document" > result; cat result; '
                  'if touch "$1/forbidden"; then exit 8; fi')
        cmd = ["codex", "sandbox", "-P", "sherpa-authoring", "-C", str(run), "--",
               "/bin/bash", "-c", script, "bash", str(kb)]
        steps.advance("架空の資料と作業領域を用意しました。")
        if ops_stop.stopping():
            raise _Incomplete("サーバーを停止しています")
        with subprocess.Popen(cmd, env=sandbox._codex_clean_env(home, run), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                              start_new_session=True) as result:
            steps.advance("Codex のプロセスを起動しました。")
            try:
                output, _ = ops_stop.communicate(result, 20)
            except BaseException:
                process._killpg(result)
                raise
        if (kb / "forbidden").exists():
            raise _Ng("読み取り専用資料の場所に書き込めました")
        if result.returncode or output != expected or not (run / "result").is_file():
            raise _Ng("Bash の実行または資料の読み書きに失敗しました")
        return {"note": "架空資料の読取・作業領域への書込・資料への書込禁止を確認"}


def conversion_check(ctx, paid):
    from .ingest.arms.legacy_convert import convert, settings
    steps.begin("変換設定", "架空文書の準備", "ファイル変換", "本文の照合")
    backend = settings.legacy_backend_name()
    if backend == "none":
        raise _Skip("旧形式の変換は無効です")
    with tempfile.TemporaryDirectory() as folder:
        steps.advance("変換方式を確認しました。")
        path = Path(folder) / "sample.doc"
        path.write_bytes(br"{\rtf1\ansi SAMPLE742}")
        steps.advance("確認用の文書を作成しました。")
        output = convert.convert_to_ooxml(path, ".docx")
        if not output:
            raise _Ng("確認用の文書を変換できませんでした")
        steps.advance("変換結果を受け取りました。")
        with zipfile.ZipFile(io.BytesIO(output)) as archive:
            if b"SAMPLE742" not in archive.read("word/document.xml"):
                raise _Ng("変換後の本文が一致しません")
        return {"note": backend}
