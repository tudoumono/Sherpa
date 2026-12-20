"""通信を遮断した使い捨て環境専用。DB・モデル・個人領域を使わない。

導入済み Linux の複製で、サービスと同じ一般ユーザーでアプリ直下から実行する。
PATH="$PWD/tools/node/bin:$PWD/tools/codex/bin:$PATH" .venv/bin/python -B -m scripts.offline.offline_skills --full
--full なしは標準ライブラリだけで配備・読取・突合を確認する。
"""
from __future__ import annotations

import argparse
import re
import runpy
import subprocess
import tempfile
from pathlib import Path
from zipfile import BadZipFile, ZipFile


def check_files(skills: Path, expected: set[str]) -> None:
    index = skills.parent / "skill-index.md"
    listed = re.findall(r"^- (\S+) — ", index.read_text(encoding="utf-8"), re.M) if index.exists() else []
    if sorted(listed) != sorted(expected) or {p.name for p in skills.iterdir()} != expected:
        raise ValueError("標準手順の一覧と配備先を確認してください")
    if index.exists() and index.stat().st_mode & 0o077:
        raise ValueError("標準手順の一覧の権限を確認してください")
    for name in expected:
        (skills / name / "SKILL.md").read_text(encoding="utf-8")
    for path in skills.rglob("*"):
        if path.is_symlink():
            raise ValueError("標準手順にリンクがあります")
        if not path.is_file():
            continue
        if not path.read_bytes():
            raise ValueError(f"{path.relative_to(skills)} が空です")
        if path.suffix == ".md":
            for link in re.findall(r"\]\(([^()\s]+\.(?:md|py|css))\)", path.read_text(encoding="utf-8")):
                target = (path.parent / link).resolve()
                if not target.is_relative_to(skills) or not target.is_file():
                    raise ValueError(f"{path.relative_to(skills)} の参照先を確認してください")
    if "marp" in expected:
        (skills / "marp/themes/sherpa.css").read_text(encoding="utf-8")


def deploy(root: Path) -> Path:
    from sherpa import codex_skills as skills

    names = {p.name for p in skills.BASE_SKILLS_DIR.iterdir() if p.is_dir()}
    if len(names) != 15:
        raise ValueError(f"標準手順は15件の想定ですが{len(names)}件です")
    prefix = skills.INVESTIGATE_PREFIX
    research = {name for name in names if name.startswith(prefix)}
    run = root / "run"
    for label, skip, create, expected in (
        ("調査", None, False, research), ("通常", prefix, False, set()),
        ("作成", prefix, True, names - research), ("調査と作成", None, True, names),
    ):
        skills.deploy_skills(run, "sample", root / "users", skip_prefix=skip, authoring_skills=create)
        check_files(run / ".agents/skills", expected)
        print(f"OK 配備・読取 {label} {len(expected)}件", flush=True)
    return run


def reconcile(run: Path) -> None:
    script = run / ".agents/skills/investigate-data-analysis/scripts/reconcile.py"
    compare = runpy.run_path(str(script))["compare"]
    result = compare([("01", 1), ("02", 2)], [("01", 1), ("03", 2)])
    if result["counts"] != {"一致": 1, "左のみ": 1, "右のみ": 1}:
        raise ValueError("突合結果が一致しません")
    print("OK 突合・件数検査", flush=True)


def check_marp(run: Path) -> bool:
    from sherpa import marp_render
    from sherpa.providers.codex import sandbox

    source = run / "sample.md"
    source.write_text("---\nmarp: true\ntheme: sherpa\npaginate: true\n---\n# 受付集計\n", encoding="utf-8")
    notices = []
    outputs = marp_render.render_outputs(
        [source], marp_bin=sandbox._marp_bin(), chrome_path=sandbox._detect_chrome_path(),
        theme_dirs=[run / ".agents/skills/marp/themes"], containment_root=run, timeout=60, notices=notices,
    )
    for notice in notices:
        print(notice)
    if {p.suffix for p in outputs} != {".html", ".pdf", ".pptx"}:
        print("NG Marp・Chromium と unshare・ip（iproute2）の実行権限を確認してください")
        return False
    with ZipFile(source.with_suffix(".pptx")) as deck:
        valid = "ppt/slides/slide1.xml" in deck.namelist() and deck.testzip() is None
    valid = valid and source.with_suffix(".pdf").read_bytes().startswith(b"%PDF-")
    valid = valid and "受付集計" in source.with_suffix(".html").read_text(encoding="utf-8")
    print("OK" if valid else "NG", "Marp HTML・PDF・PPTX 検査")
    return valid


def full(run: Path) -> bool:
    from sherpa import path_rules
    from sherpa.providers.codex import sandbox, tool_checks, tool_env

    cli = tool_env.managed_codex()
    if not cli:
        raise ValueError("同梱の tools/codex/bin を PATH に追加してください")
    results = tool_checks.probe(list(tool_env.LABELS))
    for row in results:
        print(row["status"], row["id"], row["reason"], flush=True)

    tmp, home = run / ".tmp", run.parent / "home"
    tmp.mkdir()
    sandbox._write_codex_authoring_config(home, [], "medium", False, "doctor-check", None,
                                          system_settings={}, link_auth=False, rules=path_rules.EMPTY, tool_tmp=tmp)
    clean = sandbox._codex_clean_env(home, tmp)
    env = {key: clean[key] for key in ("HOME", "CODEX_HOME", "TMPDIR", "LANG")}
    env.update(sandbox.tool_environment().variables(tmp, None))
    script = Path(__file__).with_name("skill_samples.py")
    (tmp / "skill_samples.py").write_bytes(script.read_bytes())
    cmd = [cli, "sandbox", "-P", "sherpa-authoring", "-C", str(run), "--",
           "python", "-I", "-B", ".tmp/skill_samples.py"]
    proc = subprocess.run(cmd, cwd=run, env=env, timeout=150, stdin=subprocess.DEVNULL)
    return (check_marp(run) and proc.returncode == 0 and {r["id"] for r in results} == set(tool_env.LABELS)
            and all(r["status"] == "ok" for r in results))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="Codex の隔離内で道具と成果物も検査")
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory() as folder:
            run = deploy(Path(folder).resolve())
            reconcile(run)
            if args.full and not full(run):
                print("NG 隔離の権限、同梱の Python・Node・Chromium・日本語フォントを確認してください")
                return 1
    except (BadZipFile, OSError, ImportError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"NG {exc}。配布物と実行ユーザーの権限を確認してください")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
