"""評価と Linux の動作確認で、世代をまたぐ Codex の呼び出しを読み取る。"""
import gzip
import subprocess
import sys

from scripts.bench import answer_eval_metrics, codex_logs, ledger_scoring

_CALL = ('INFO sherpa.codex: tool_call conv=7 turn=t attempt=1 call=a role=parent tool=list_docs '
         'status=ok count=1 ms=12 query="確認用 tool=private" turn_id=t conv=7 request_id=r\n')
_END = ("INFO sherpa.codex: end conv=7 uid=u returncode=0 thread_id=x events={'turn.completed': 1} "
        "mcp_calls=1 turn_id=t conv=7 request_id=r\n")


def test_tool_metrics_across_generations_count_compression_pair_once(tmp_path):
    current = tmp_path / "codex.log"
    (tmp_path / "codex-20261219-100000.log.gz").write_bytes(gzip.compress(_CALL.encode()))
    middle = tmp_path / "codex-20261219-100000-2.log"
    middle.write_text(_CALL.replace("call=a", "call=b"), encoding="utf-8")
    middle.with_suffix(".log.gz").write_bytes(gzip.compress(middle.read_bytes()))
    current.write_text(_CALL.replace("call=a", "call=c")
                       + 'INFO sherpa.codex: tool_call conv=70 query="tool_call conv=7 tool=private"\n',
                       encoding="utf-8")

    log = codex_logs.CodexLog(current)
    stats = answer_eval_metrics.parse_tool_log(log.lines(), 7)
    assert not log.missing and stats["rows"] == 3
    assert list(stats["by_tool"]) == ["list_docs"]
    assert stats["by_tool"]["list_docs"]["ms_sum"] == 36


def test_corrupt_generation_flags_incomplete_metrics_without_losing_readable_rows(tmp_path):
    current = tmp_path / "codex.log"
    assert codex_logs.CodexLog(current).missing
    (tmp_path / "codex-20261219-100000.log.gz").write_bytes(b"invalid")
    (tmp_path / "codex-20261219-110000.log").write_text(_CALL + _END, encoding="utf-8")

    log = codex_logs.CodexLog(current)
    assert answer_eval_metrics.parse_tool_log(log.lines(), 7)["rows"] == 1
    assert log.missing


def test_ledger_uses_latest_exit_for_conversation_even_without_current_file(tmp_path):
    current = tmp_path / "codex.log"
    (tmp_path / "codex-20261219-100000.log.gz").write_bytes(gzip.compress(_END.encode()))
    assert ledger_scoring.read_codex_log(current, 7) == {"returncode": 0, "events": {"turn.completed": 1}}
    current.write_text(_END.replace("returncode=0", "returncode=1") + _END.replace("conv=7", "conv=70"),
                       encoding="utf-8")
    assert ledger_scoring.read_codex_log(current, 7)["returncode"] == 1


def test_systemd_check_only_accepts_same_conversation_and_prints_no_log(tmp_path):
    current = tmp_path / "codex.log"
    (tmp_path / "codex-20261219-100000.log.gz").write_bytes(gzip.compress(_CALL.encode()))
    command = [sys.executable, codex_logs.__file__, str(current), "7"]
    for end, code in [(_END, 0), (_END.replace("conv=7", "conv=70"), 1), (_END.replace("mcp_calls=1", "mcp_calls=10"), 1)]:
        current.write_text(end, encoding="utf-8")
        result = subprocess.run(command, cwd=tmp_path, capture_output=True, check=False)
        assert result.returncode == code and not result.stdout and not result.stderr
