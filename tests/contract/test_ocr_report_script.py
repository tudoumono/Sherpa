"""`scripts/ocr_report.sh`（OCR レポート）: 試験用 DB の仕事から状態・理由・種類・大きさ・重なりの表を出し、
資料フォルダ名・ファイル名・理由の自由文を画面にも詳細にも出さない。bash 3.2 でも動く書き方。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Json

from sherpa import store
from sherpa.store import ocr_documents, ocr_jobs

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ocr_report.sh"

# 出力に出してはいけない名前（架空）
WORLD_BIG = "機密プロジェクトXYZ"
WORLD_SMALL = "他社案件ABC"
WORLD_NO_JOBS = "機密の第三案件"
FILE_NAME = "極秘設計書_ABC.xlsx"
FREE_TEXT_CODE = "極秘設計書_ABC"
FORBIDDEN = [WORLD_BIG, WORLD_SMALL, WORLD_NO_JOBS, FILE_NAME, FREE_TEXT_CODE, "極秘", "機密", "他社案件"]


def _job(world: str, route: str, status: str, *, kind: str, sha: str | None = None,
         size: tuple[int, int] | None = None, error_code: str | None = None) -> None:
    route_input = {"route_input_id": route, "status": "selected", "input_kind": "asset", "reason_code": kind,
                   "asset_sha256": sha, "pixel_size": list(size) if size else None, "asset_rel_path": FILE_NAME}
    if kind == "scan_page_render_fallback":
        route_input.update(input_kind="page_render", asset_sha256=None, asset_rel_path=None)
    leased = status == "leased"
    with ocr_jobs._connect() as connection:
        connection.execute(
            "INSERT INTO ocr_jobs (world, source_rel_path, source_content_hash, "
            "route_manifest_hash, route_input_id, route_input, engine_profile_hash, status, attempts, "
            "error_code, lease_owner, lease_token, lease_expires_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s,CASE WHEN %s THEN now() + interval '1 hour' END)",
            (
                world, FILE_NAME, "sha256:" + "b" * 64, "sha256:" + "c" * 64, route, Json(route_input),
                "sha256:" + "e" * 64, status, error_code, "w" if leased else None, "t" if leased else None, leased,
            ),
        )


def _doc(world: str, rel: str, *, seqs: tuple[int, int | None] = (1, 1), published: str | None = None) -> None:
    """文書ごとの状態の行を 1 つ置く。公開の時刻は 1 時間前。"""
    with ocr_jobs._connect() as connection:
        connection.execute(
            "INSERT INTO ocr_documents (world, source_rel_path, source_content_hash, engine_profile_hash, change_seq, "
            "published_seq, published_hash, published_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() - interval '1 hour' END)",
            (world, rel, "sha256:" + "b" * 64, "sha256:" + "e" * 64, seqs[0], seqs[1], published,
             published is not None),
        )


def _clear() -> None:
    with ocr_jobs._connect() as connection:
        connection.execute("DELETE FROM ocr_jobs")
        connection.execute("DELETE FROM ocr_documents")
        connection.execute("DELETE FROM ocr_worker_heartbeats")


@pytest.fixture()
def seeded():
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    dsn = os.environ.get("SHERPA_PG_DSN", "")
    if "sherpa_test" not in str(conninfo_to_dict(dsn).get("dbname", "")):
        pytest.skip("試験用 DB ではないため、仕事の表を空にする試験は流さない")
    if not shutil.which("psql") and not shutil.which("docker"):
        pytest.skip("infra down: psql も docker も無い")
    _clear()
    sha = {name: "sha256:" + name * 64 for name in "12345"}
    emb, mimg, mdraw, page = "evidence_raster_asset", "metafile_embedded_bitmap", "metafile_rendered", "scan_page_render_fallback"
    scan_img = "scan_page_image"
    # 件数の多い WORLD_BIG が W1、WORLD_SMALL が W2
    _job(WORLD_BIG, "a1", "failed", kind=emb, sha=sha["1"], size=(4299, 3036), error_code="oom")
    _job(WORLD_BIG, "a2", "succeeded", kind=emb, sha=sha["1"], size=(4299, 3036))
    _job(WORLD_BIG, "a3", "succeeded", kind=scan_img, sha=sha["2"], size=(800, 600))
    _job(WORLD_BIG, "a4", "failed", kind=mimg, sha=sha["3"], size=(2000, 1500), error_code="timeout")
    _job(WORLD_BIG, "a5", "queued", kind=mdraw, sha=sha["4"], size=(3000, 3000))
    _job(WORLD_BIG, "a6", "succeeded", kind=page)
    _job(WORLD_SMALL, "b1", "failed", kind=page, error_code="engine_failure")
    _job(WORLD_SMALL, "b2", "leased", kind=emb, sha=sha["5"], size=(5000, 4000))
    _job(WORLD_SMALL, "b3", "failed", kind=emb, sha=sha["1"], size=(4299, 3036), error_code=FREE_TEXT_CODE)
    published = "sha256:" + "f" * 64
    _doc(WORLD_BIG, FILE_NAME, seqs=(2, 1))                                    # 読み取りの残りがあるので公開待ちでない
    _doc(WORLD_BIG, "pub.xlsx", seqs=(2, 1))                                   # 公開待ち
    _doc(WORLD_BIG, "done.xlsx", published=published)                          # 公開済み
    _doc(WORLD_SMALL, "done.xlsx", published=published)                        # 公開済み
    _doc(WORLD_NO_JOBS, "pub.xlsx", seqs=(3, 2))                               # 仕事の行が無い資料フォルダの公開待ち
    yield
    _clear()


def _run(tmp_path: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), "--out", str(tmp_path / "out"), *args],
        capture_output=True, text=True, cwd=cwd or tmp_path, env=dict(os.environ), timeout=300,
    )


def _section(text: str, title: str) -> list[str]:
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(title))
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith(("[", "詳細:"))), len(lines))
    return lines[start:end]


def _cells(lines: list[str], label: str) -> list[str]:
    line = next(item for item in lines if item.strip().startswith(label))
    return line.split()


@pytest.mark.slow
def test_report_prints_tables_for_the_test_database(seeded, tmp_path):
    done = _run(tmp_path)
    assert done.returncode == 0, done.stderr
    out = done.stdout

    assert _cells(_section(out, "[仕事の状態]"), "全体")[1:] == ["1", "1", "3", "4", "0", "0", "9"]
    assert _cells(_section(out, "[仕事の状態]"), "W1")[1:] == ["1", "0", "3", "2", "0", "0", "6"]
    assert _cells(_section(out, "[仕事の状態]"), "W2")[1:] == ["0", "1", "0", "2", "0", "0", "3"]

    reasons = _section(out, "[失敗の理由]")
    assert _cells(reasons, "oom")[:3] == ["oom", "メモリ不足", "1"]
    assert _cells(reasons, "timeout")[:3] == ["timeout", "時間切れ", "1"]
    assert _cells(reasons, "other")[1:2] == ["1"]

    kinds = _section(out, "[対象の種類]")
    assert _cells(kinds, "埋め込み画像")[1:] == ["4", "1", "2", "1"]
    assert any(line.split()[:3] == ["スキャン", "PDF", "のページの画像"] and line.split()[3:] == ["1", "1", "0", "0"]
               for line in kinds)
    assert any(line.split()[:2] == ["WMF/EMF", "の中の画像"] and line.split()[2:] == ["1", "0", "1", "0"] for line in kinds)
    assert any(line.split()[:2] == ["WMF/EMF", "の図全体の描画"] and line.split()[2:] == ["1", "0", "0", "1"] for line in kinds)
    assert any(line.split()[:3] == ["スキャン", "PDF", "のページ"] and line.split()[3:] == ["2", "1", "1", "0"]
               for line in kinds)

    bands = _section(out, "[画像の大きさ]")
    assert _cells(bands, "12～16M画素")[1:] == ["3", "1", "2", "1", "0"]
    assert _cells(bands, "16M画素～")[1:] == ["1", "0", "0", "0", "1"]
    assert _cells(bands, "大きさ不明")[1:] == ["2", "1", "1", "0", "0"]

    dups = _section(out, "[同じ画像を除く]")
    assert _cells(dups, "全体")[1:] == ["9", "7", "2"]
    assert _cells(dups, "未完了（待ち・実行中・失敗）")[1:] == ["6", "5", "1"]
    assert _cells(dups, "失敗")[1:] == ["4", "3", "1"]
    assert _cells(dups, "失敗のうち同じ画像が成功済み")[1:] == ["2", "1", "1"]

    line = "[文書の状態] 読み取りの残り {}／公開待ち {}（文書の数）"
    assert line.format(2, 2) in out.splitlines()
    # 状態の台本が使う store の数と、同じ表から同じ数になる
    counts = [ocr_documents.progress_counts(world) for world in (WORLD_BIG, WORLD_SMALL, WORLD_NO_JOBS)]
    total = {key: sum(c[key] for c in counts) for key in ("reading_documents", "awaiting_publication")}
    assert line.format(total["reading_documents"], total["awaiting_publication"]) in out.splitlines()
    detail = next((tmp_path / "out").glob("ocr-report-*-detail.txt")).read_text(encoding="utf-8")
    docs = _section(detail, "[文書の状態]")
    assert _cells(docs, "全体")[1:] == ["2", "2"]
    assert _cells(docs, "W1")[1:] == ["1", "1"]
    assert _cells(docs, "W2")[1:] == ["1", "0"]

    assert len(out.splitlines()) <= 40


@pytest.mark.parametrize("name", [
    "READING_LEFT", "AWAITING_PUBLICATION",
])
def test_report_copies_the_store_conditions_for_document_states(name):
    text = SCRIPT.read_text(encoding="utf-8")
    assert f'OCR_DOC_{name}="{getattr(ocr_documents, name)}"' in text


@pytest.mark.slow
def test_report_saves_detail_and_never_prints_names_or_free_text(seeded, tmp_path):
    done = _run(tmp_path)
    assert done.returncode == 0, done.stderr
    shown = re.search(r"^詳細: (.+)$", done.stdout, re.M)
    assert shown is not None
    saved = sorted((tmp_path / "out").glob("ocr-report-*-detail.txt"))
    assert len(saved) == 1 and saved[0].name in shown.group(1)
    detail = saved[0].read_text(encoding="utf-8")
    assert "W1" in detail and "[資料フォルダ × 失敗の理由]" in detail and "[対象の種類 × 画像の大きさ × 状態]" in detail
    summary = next((tmp_path / "out").glob("ocr-report-*-summary.txt")).read_text(encoding="utf-8")
    for text in (done.stdout, done.stderr, detail, summary):
        for word in FORBIDDEN:
            assert word not in text
        assert "写真を撮って" not in text


def test_report_runs_from_any_directory_and_reports_empty_queue(seeded, tmp_path):
    with ocr_jobs._connect() as connection:
        connection.execute("DELETE FROM ocr_jobs")
        connection.execute("DELETE FROM ocr_documents")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    done = _run(tmp_path, cwd=elsewhere)
    assert done.returncode == 0, done.stderr
    assert "[OCR] 仕事はありません" in done.stdout
    assert "ワーカーの記録なし" in done.stdout


def _beat(worker_id: str, status: str, *, memory_wait: bool, counts: tuple[int, int] = (0, 0)) -> None:
    ocr_jobs.record_worker_heartbeat(
        worker_id, engine_profile_hash="sha256:" + "e" * 64, available=True, unavailable_reason=None,
        model_hashes_valid=True, status=status,
        metadata={"memory_wait": memory_wait, "mem_available_mb": 100,
                  "memory_yields": counts[0], "memory_resumes": counts[1]},
    )


def test_report_counts_recent_workers_and_those_waiting_for_memory(seeded, tmp_path):
    _beat("w-waiting", "idle", memory_wait=True, counts=(3, 2))
    _beat("w-working", "processing", memory_wait=False, counts=(1, 1))
    _beat("w-stopping", "stopping", memory_wait=True, counts=(5, 5))  # 止まる途中は数えない
    _beat("w-old", "idle", memory_wait=True, counts=(7, 7))
    with ocr_jobs._connect() as connection:
        connection.execute("UPDATE ocr_worker_heartbeats SET last_seen_at = now() - interval '2 hours' WHERE worker_id = 'w-old'")
    done = _run(tmp_path)
    assert done.returncode == 0, done.stderr
    assert "[ワーカー] ワーカー 2 本（うち空きメモリ待ち 1 本）・空きメモリで譲った 4 回・戻った 3 回" in done.stdout
    assert "w-waiting" not in done.stdout and "w-old" not in done.stdout


@pytest.mark.slow
def test_pruning_old_reports_does_not_print_the_saved_path_when_removal_fails(seeded, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    for index in range(12):
        stamp = f"20200101-{index:06d}"
        (out / f"ocr-report-{stamp}-detail.txt").write_text("old", encoding="utf-8")
        (out / f"ocr-report-{stamp}-summary.txt").write_text("old", encoding="utf-8")
    # 消せない状況を作る外部コマンドの代役（保存先の絶対パスを stderr に出す本物の rm の失敗を模す）
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_rm = fake_bin / "rm"
    fake_rm.write_text(
        '#!/bin/sh\nfor a in "$@"; do case "$a" in -*) ;; *) echo "rm: $a: Permission denied" >&2 ;; esac; done\nexit 1\n'
    )
    fake_rm.chmod(0o755)
    done = subprocess.run(
        ["/bin/bash", str(SCRIPT), "--out", str(out)],
        capture_output=True, text=True, cwd=tmp_path, timeout=300,
        env={**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"},
    )
    assert done.returncode == 0, done.stderr
    assert str(tmp_path) not in done.stderr and str(tmp_path) not in done.stdout
    assert "古いレポートを消せませんでした" in done.stdout


def _fake_docker_two_stores(tmp_path: Path, mine_label: str) -> tuple[Path, Path]:
    """PostgreSQL のコンテナが 2 つ（ほかのプロジェクトの物が先）並ぶ偽の docker。docker exec の相手を記録する。"""
    bindir, log = tmp_path / "fakebin", tmp_path / "exec.log"
    bindir.mkdir()
    for name in ("awk", "sed", "grep", "head", "tail", "cat", "date", "mkdir", "rm", "ls", "sort", "tr", "cut", "wc",
                 "printenv", "dirname", "basename", "mktemp", "find", "uname", "env", "sh", "bash", "timeout", "gtimeout"):
        real = shutil.which(name)
        if real:
            (bindir / name).symlink_to(real)
    docker = bindir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  info) exit 0 ;;\n"
        "  ps) printf 'other-pg\\tpostgres:16\\nmine-pg\\tpostgres:16\\n'; exit 0 ;;\n"
        "  inspect) eval name=\\${$#}\n"
        f"    case \"$3\" in *Labels*) case \"$name\" in mine-*) echo '{mine_label}' ;; *) echo other-project ;; esac ;;\n"
        "      *) echo POSTGRES_DB=sherpa ;; esac; exit 0 ;;\n"
        f"  exec) shift; [ \"$1\" = -i ] && shift; echo \"$1\" >> '{log}'\n"
        "    case \"$*\" in *'select 1'*) echo 1; exit 0 ;; esac; exit 1 ;;\n"
        "esac\nexit 1\n",
        encoding="utf-8")
    docker.chmod(0o755)
    return bindir, log


def _run_with_fake_docker(tmp_path: Path, bindir: Path) -> subprocess.CompletedProcess:
    env = {"PATH": str(bindir), "HOME": str(tmp_path / "home"), "LANG": "C"}
    return subprocess.run(["/bin/bash", str(SCRIPT), "--out", str(tmp_path / "out")],
                          capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)


def test_report_connects_to_its_own_projects_postgres_when_another_store_runs(tmp_path):
    """同じ機械にほかのストアの PostgreSQL（POSTGRES_DB=sherpa）が先に並んでいても、自分の compose のプロジェクトの物につなぐ。"""
    bindir, log = _fake_docker_two_stores(tmp_path, "sherpa-mvp")
    done = _run_with_fake_docker(tmp_path, bindir)
    assert done.returncode == 3 and "OCR の仕事の表を読めません" in done.stderr
    assert set(log.read_text(encoding="utf-8").split()) == {"mine-pg"}


def test_report_refuses_to_guess_when_no_postgres_belongs_to_its_project(tmp_path):
    """自分のプロジェクトの物が無く、候補が複数あるときは、どれにもつながず、決められないと出す。"""
    bindir, log = _fake_docker_two_stores(tmp_path, "renamed-project")
    done = _run_with_fake_docker(tmp_path, bindir)
    assert done.returncode == 3 and "どれか決められません" in done.stderr
    assert not log.exists()
