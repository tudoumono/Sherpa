"""通常の起動表示でも、資源不足やワーカーの失敗は利用者に伝える。"""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_start_budget_keeps_warnings_without_allocation_details():
    result = subprocess.run(["bash", "-eu", "-c", """
        . scripts/lib/mem_budget.sh
        MB_CPUS_GIVEN=4
        SHERPA_OCR_THREADS=invalid
        mem_budget_compute 4096
        mem_budget_line --warnings
        mem_budget_cpu_line --warnings
        MB_HOST=8192 MB_DOCKER=4096 mem_budget_resources --warnings
    """], cwd=ROOT, capture_output=True, text=True, check=True, timeout=10)
    assert "残りが少ない" in result.stdout and "SHERPA_OCR_THREADS" in result.stdout
    assert "Settings → Resources" in result.stdout
    assert "ヒープ" not in result.stdout and "CPUの割り振り" not in result.stdout


def test_start_summary_distinguishes_partial_failure_and_keeps_access_url():
    script = (ROOT / "scripts/start.sh").read_text()
    summary = script[script.index("# --- 起動完了の案内"):]
    setup = """
        CHAT_URL=http://localhost/ LAN=0 MODE=serve ROOT=/example
        APP_LOG=app ANSWER_LOG=answer WORKER_LOG=worker
        mcp_up_rc=0 answer_up_rc=0 worker_up_rc=0
    """

    def run(verbose, code):
        return subprocess.run(["bash", "-eu", "-c", setup + summary], check=False, cwd=ROOT, timeout=10,
                              env={"VERBOSE": verbose, "ocr_up_rc": code}, capture_output=True, text=True)

    partial = run("0", "7")
    assert partial.returncode == 7 and "一部の機能" in partial.stdout
    assert "make up" in partial.stderr and "http://localhost/" in partial.stdout
    assert "tail -f" not in partial.stdout
    complete = run("1", "0")
    assert complete.returncode == 0 and "一部の機能" not in complete.stdout
    assert "make status" in complete.stdout and "tail -f" in complete.stdout
