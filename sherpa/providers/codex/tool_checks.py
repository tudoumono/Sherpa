"""管理者と doctor が明示的に実行する、架空の入力だけの動作確認。"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path

from ... import ops_stop, path_rules
from . import process, sandbox, tool_env

_PLOT = """
import warnings
import matplotlib
from matplotlib import pyplot as plt, font_manager
warnings.filterwarnings("error", message="Glyph .* missing")
font = next(f.name for f in font_manager.fontManager.ttflist
            if f.name in ("Noto Sans CJK JP", "IPAexGothic", "Hiragino Sans", "IPAGothic"))
plt.plot([1, 2])
plt.title("売上", fontname=font)
plt.savefig("chart.png")
print(matplotlib.__version__)
"""
_SAMPLES = {
    "jq": """printf '%s' '{"id":7}' | jq -e '.id == 7' >/dev/null && jq --version""",
    "mlr": """printf 'id\\n1\\n2\\n' | mlr --csv count > count.csv &&
              test "$(tail -1 count.csv)" = 2 && mlr --version""",
    "ast-grep": """printf 'f(7);' | ast-grep run --lang js --pattern 'f($A)' --stdin > found &&
                   grep -Fq 'f(7)' found && ast-grep --version""",
    "dot": """printf 'digraph { "受注" -> "出荷" }' | dot -Tpng -o chart.png && dot -V 2>&1""",
    "mmdc": """printf 'sequenceDiagram\\n受付->>倉庫: 出荷' > sample.mmd &&
               mmdc -p .tmp/puppeteer.json -i sample.mmd -o chart.png >/dev/null && mmdc --version""",
    "matplotlib": f'python -I -B -c \'{_PLOT}\'',
}
_RENDER = {"dot", "mmdc", "matplotlib"}


def _mermaid_failure(stderr: bytes) -> str:
    """ブラウザの出力は返さず、決まった原因と案内だけを表示する。"""
    text = stderr.lower()
    if b"bwrap:" in text and b"namespace" in text:
        return "Mermaid CLI の起動前に Codex の作業環境を作れませんでした。Linux の名前空間の利用制限を確認してください"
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
    if b"spawn" in text and b"eacces" in text:
        return "ブラウザの起動が拒否されました。Chromium の実行権限と導入先の実行制限を確認してください"
    if b"no space left on device" in text:
        return "描画に使う一時領域の空き容量が不足しています"
    if b"failed to launch" in text:
        return "Chromium の起動に失敗しました。起動を妨げた原因は特定できませんでした"
    if b"target closed" in text:
        return "描画が完了する前に Chromium との接続が終了しました。起動時と描画中のどちらで終了したかは不明です"
    if b"permission denied" in text or b"eacces" in text:
        return "Mermaid CLI の実行権限と一時フォルダへの書き込みを確認してください"
    return "Mermaid CLI で図を作成できませんでした。Node.js と Chromium の導入を確認してください"


def _run(name: str, root: Path, cli: str) -> tuple[bool, str | None]:
    run, home = root / "run", root / "home"
    tmp = run / ".tmp"
    tmp.mkdir(parents=True)
    sandbox._write_codex_authoring_config(home, [], "medium", False, "doctor-check", None,
                                          system_settings={}, link_auth=False, rules=path_rules.EMPTY, tool_tmp=tmp)
    if name == "mmdc":
        config = tmp / "puppeteer.json"
        options = json.loads(config.read_text(encoding="utf-8"))
        options["dumpio"] = True
        config.write_text(json.dumps(options), encoding="utf-8")
    env = sandbox._codex_clean_env(home, tmp)
    env = {key: env[key] for key in ("HOME", "CODEX_HOME", "TMPDIR", "LANG")}
    env.update(sandbox.tool_environment().variables(tmp, None))
    cmd = [cli, "sandbox", "-P", "sherpa-authoring", "-C", str(run), "--", "/bin/sh", "-c", _SAMPLES[name]]
    if ops_stop.stopping():
        return False, None
    errors = subprocess.PIPE if name == "mmdc" else subprocess.DEVNULL
    with subprocess.Popen(cmd, env=env, cwd=run, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=errors, start_new_session=True) as proc:
        try:
            out, err = ops_stop.communicate(proc, 40 if name in _RENDER else 10)
        except subprocess.TimeoutExpired:
            process._killpg(proc)
            raise
    if proc.returncode:
        return False, _mermaid_failure(err or b"") if name == "mmdc" else None
    if name in _RENDER:
        with (run / "chart.png").open("rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return False, None
    version = re.search(rb"\b\d+\.\d+(?:\.\d+){0,2}\b", out)
    return True, version.group().decode() if version else None


def _check(row: dict, cli: str | None) -> tuple[str, str]:
    if not row["available"]:
        return ("ng" if row["installed"] else "skipped"), row["detail"] + "。" + row["how_to_install"]
    if not cli:
        return "incomplete", "管理下の Codex CLI を確認できません"
    try:
        with tempfile.TemporaryDirectory(prefix="slouch-tools-") as tmp:
            ok, detail = _run(row["id"], Path(tmp).resolve(), cli)
    except subprocess.TimeoutExpired:
        return "ng", "サンドボックスでの動作確認が時間切れになりました"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return "ng", "サンドボックスでの動作確認を完了できませんでした"
    if not ok:
        return "ng", detail or "サンドボックスで架空データを処理できませんでした"
    return "ok", "サンドボックスで架空データを処理しました" + (f"（{detail}）" if detail else "")


def probe(ids: list[str], *, settings: dict | None = None) -> list[dict]:
    disabled = tool_env.disabled_names(settings)
    cli = tool_env.managed_codex()
    results = []
    for row in sandbox.tool_environment().rows():
        if row["id"] not in ids:
            continue
        start = time.monotonic()
        if row["id"] in disabled:
            status, reason = "skipped", "管理者が無効にしているため実行しません"
        else:
            status, reason = _check(row, cli)
        results.append({"id": row["id"], "status": status, "reason": reason,
                        "elapsed_ms": int((time.monotonic() - start) * 1000)})
    return results
