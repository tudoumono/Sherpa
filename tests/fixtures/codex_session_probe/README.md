# 固定版 Codex のシェルの出力の記録を確かめる材料

固定版の Codex（`scripts/install/codex-version.env`）を偽の OpenAI 互換 API に向けて動かし、シェルの出力がどこに残るかを確かめる。
有料の API は呼ばない。結果は `docs/design/codex.md` §4.4。資料の名前と中身はすべて架空。

- `corpus/`: 架空の資料（`src/sample_calc.cbl`＝UTF-8・`src/legacy_note.txt`＝CP932）
- `fake_responses.py`: 手順の表どおりに道具の呼び出しを返す偽の API（Responses の SSE）。モデルが受け取った道具の出力を `seen.jsonl` に控える
- `plans/`: 手順の表（`shell.json`＝親が cat・rg・iconv・長い出力／`subagent.json`＝下調べ役が sed／`code_mode.json`＝`exec` の中の `tools.exec_command`）
- `run_probe.sh`: 1 回動かして `--json` の出力・セッションの記録・`seen.jsonl` を控える
- `recorded/`: 2026-12-16 に 0.162.1 で控えた記録の抜粋（道具の呼び出しと出力の行だけ・パスは `/probe` に置き換え）。シェルの取得の記録の試験が読む

```sh
# Codex のサンドボックス（seatbelt）を入れ子で使うので、Claude Code ではサンドボックスの外で流す
./run_probe.sh tools/codex/bin/codex shell_keep gpt-5.5 plans/shell.json false 0 /tmp/probe-out
./run_probe.sh tools/codex/bin/codex sub_keep gpt-5.5 plans/subagent.json true 0 /tmp/probe-out
./run_probe.sh tools/codex/bin/codex code_keep gpt-6-luna plans/code_mode.json false 0 /tmp/probe-out
# 6 番目の引数を 1 にすると --ephemeral（セッションの記録が 1 本も書かれないことを確かめる）
```
