"""管理者と doctor が明示的に実行する、架空の入力だけの動作確認。"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path

from ... import ops_stop, path_rules
from ...mermaid_render import _mermaid_failure
from . import diagram_bridge, process, sandbox, tool_env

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
    "jq": """printf '%s' '{"id":7}' | jq '.id' > found && : > .tmp/processed &&
             read -r result < found && test "$result" = 7 && jq --version""",
    "mlr": """printf 'id\\n1\\n2\\n' | mlr --csv count > count.csv && : > .tmp/processed &&
              test "$(tail -1 count.csv)" = 2 && mlr --version""",
    "ast-grep": """printf 'f(7);' | ast-grep run --lang js --pattern 'f($A)' --stdin > found && : > .tmp/processed &&
                   grep -Fq 'f(7)' found && ast-grep --version""",
    "dot": """printf 'digraph { "受注" -> "出荷" }' | dot -Tpng -o chart.png && dot -V 2>&1""",
    "mmdc": """python3 -I -B -c 'import runpy
runpy.run_path("diagram.py")["render"]("sequence", ["受付", "倉庫"], [[0, 1, "出荷", "確認済み"]], "chart.png")'""",
    "matplotlib": f'python -I -B -c \'{_PLOT}\'',
}
_RENDER = {"dot", "mmdc", "matplotlib"}


def _stage(stages, label, status, detail):
    stages.append({"label": label, "status": status, "detail": detail})


def _run(name: str, root: Path, cli: str, stages: list) -> tuple[bool, str | None]:
    run, home = root / "run", root / "home"
    tmp = run / ".tmp"
    tmp.mkdir(parents=True)
    sandbox._write_codex_authoring_config(home, [], "medium", False, "doctor-check", None,
                                          system_settings={}, link_auth=False, rules=path_rules.EMPTY, tool_tmp=tmp)
    if name == "mmdc":
        skill = Path(__file__).resolve().parents[2] / "skills_base/create-diagram/scripts/diagram.py"
        shutil.copyfile(skill, run / "diagram.py")
    env = sandbox._codex_clean_env(home, tmp)
    env = {key: env[key] for key in ("HOME", "CODEX_HOME", "TMPDIR", "LANG")}
    env.update(sandbox.tool_environment().variables(tmp, None))
    script = ": > .tmp/started && " + _SAMPLES[name]
    cmd = [cli, "sandbox", "-P", "sherpa-authoring", "-C", str(run), "--", "/bin/sh", "-c", script]
    if ops_stop.stopping():
        return False, "停止処理中のため、確認を開始できませんでした"
    errors = subprocess.PIPE if name == "mmdc" else subprocess.DEVNULL
    bridge = diagram_bridge.serve(tmp, {}) if name == "mmdc" else nullcontext()
    with bridge as failures, subprocess.Popen(
        cmd, env=env, cwd=run, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=errors, start_new_session=True,
    ) as proc:
        try:
            out, err = ops_stop.communicate(proc, 80 if name == "mmdc" else 40 if name in _RENDER else 10)
        except subprocess.TimeoutExpired:
            process._killpg(proc)
            raise
        finally:
            if (tmp / "started").is_file():
                _stage(stages, "サンドボックスの起動", "ok", "隔離した作業環境で一時ファイルを作成できました。")
                if (tmp / "processed").is_file():
                    _stage(stages, "架空データの処理", "ok", "確認用データの処理が終了しました。")
    if proc.returncode:
        if b"bwrap:" in (err or b"") and b"namespace" in err:
            return False, _mermaid_failure(err)
        if not (tmp / "started").is_file():
            return False, "隔離した作業環境を確認できません。Codex の起動権限と一時領域を確認してください"
        if name == "mmdc":
            if failures:
                error = failures[0]
                if error.stage in ("render", "output"):
                    _stage(stages, "描画環境の通信隔離", "ok", "外部通信を遮断した環境で描画を開始しました。")
                if error.stage == "output":
                    _stage(stages, "架空データの処理", "ok", "描画コマンドが正常に終了しました。")
                return False, str(error)
            return False, "作業環境から Slouch に図を依頼できませんでした。Python と作業領域を確認してください"
        if (tmp / "processed").is_file():
            return False, "処理結果の照合かバージョンの取得に失敗しました。導入したツールの版を確認してください"
        return False, "架空データを処理できません。実行権限と依存ソフトを確認してください"
    if name == "mmdc":
        _stage(stages, "描画環境の通信隔離", "ok", "外部通信を遮断した環境で描画を開始しました。")
    if name in _RENDER:
        _stage(stages, "架空データの処理", "ok", "描画コマンドが正常に終了しました。")
        try:
            with (run / "chart.png").open("rb") as f:
                if f.read(8) != b"\x89PNG\r\n\x1a\n":
                    return False, "描画結果が PNG 形式ではありません。描画ツールの版を確認してください"
        except OSError:
            return False, "描画結果を読み取れません。一時領域の空き容量と権限を確認してください"
    _stage(stages, "出力の検証", "ok", "PNG 形式を確認しました。" if name in _RENDER else "処理結果が期待値と一致しました。")
    version = re.search(rb"\b\d+\.\d+(?:\.\d+){0,2}\b", out)
    return True, version.group().decode() if version else None


def _requirements(row, env, cli):
    yield "ツールの導入", row["installed"], "管理対象の導入先にツールがあります。", (
        "管理対象の導入先で利用できません。実行権限と導入先を確認してください。" + row["how_to_install"])
    if row["id"] in {"ast-grep", "mmdc"}:
        yield "Node.js", env.node, "実行ファイルがあります。", "管理対象の Node.js と実行権限を確認してください。"
    if row["id"] == "mmdc":
        yield "Chromium", env.chrome, "描画用の実行ファイルがあります。", (
            "管理下の Chromium が見つかりません。Playwright の導入先と実行権限を確認してください。")
    if row["id"] == "matplotlib":
        yield "Python 環境", env.allow_venv, "Python 環境を読み取れます。", "Python 環境の読み取りが禁止されています。"
    yield "実行条件", row["available"] and cli, "管理下の Codex CLI と隔離設定を確認しました。", (
        "管理下の Codex CLI の導入とサンドボックスの設定を確認してください。")


def _check(row: dict, cli: str | None) -> tuple[str, str]:
    stages = row["stages"]
    for label, ready, success, problem in row["requirements"]:
        if not ready:
            return ("ng" if row["installed"] else "skipped"), problem
        _stage(stages, label, "ok", success)
    try:
        with tempfile.TemporaryDirectory(prefix="slouch-tools-") as tmp:
            ok, detail = _run(row["id"], Path(tmp).resolve(), cli, stages)
    except subprocess.TimeoutExpired:
        return "incomplete", "サンドボックスでの動作確認が時間切れになりました"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return "ng", "サンドボックスでの動作確認を完了できませんでした"
    if not ok:
        return "ng", detail or "サンドボックスで架空データを処理できませんでした"
    if row["id"] == "mmdc":
        return "ok", "Slouch で架空の図を描画し、作業環境で PNG を受け取りました"
    return "ok", "サンドボックスで架空データを処理しました" + (f"（{detail}）" if detail else "")


def probe(ids: list[str], *, settings: dict | None = None) -> list[dict]:
    disabled = tool_env.disabled_names(settings)
    cli = tool_env.managed_codex()
    results = []
    env = sandbox.tool_environment()
    for row in env.rows():
        if row["id"] not in ids:
            continue
        start = time.monotonic()
        stages = row["stages"] = []
        row["requirements"] = list(_requirements(row, env, cli))
        labels = [label for label, *_ in row["requirements"]]
        labels.append("サンドボックスの起動")
        if row["id"] == "mmdc":
            labels.append("描画環境の通信隔離")
        labels.extend(["架空データの処理", "出力の検証"])
        if row["id"] in disabled:
            status, reason = "skipped", "管理者が無効にしているため実行しません"
            _stage(stages, "利用設定", "skipped", reason)
            labels.insert(0, "利用設定")
        else:
            status, reason = _check(row, cli)
            if status != "ok":
                label = labels[len(stages)] if len(stages) < len(labels) else "一時領域の終了処理"
                _stage(stages, label, "ng" if status == "skipped" else status, reason)
        for label in labels[len(stages):]:
            _stage(stages, label, "skipped", "前の段階で停止したため、確認していません。")
        results.append({"id": row["id"], "status": status, "reason": reason, "stages": stages,
                        "elapsed_ms": int((time.monotonic() - start) * 1000)})
    return results
