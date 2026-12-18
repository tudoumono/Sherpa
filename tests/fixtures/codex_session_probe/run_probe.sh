#!/bin/zsh
# 固定版 Codex を偽の API に向けて 1 回動かし、--json の出力・セッションの記録・モデルが受け取った出力を <控えの置き場>/<名前>/ に控える。
# usage: run_probe.sh <codex> <名前> <モデル> <手順の表> <multi_agent: true|false> <ephemeral: 1|0> <控えの置き場>
set -u
codex=$1; name=$2; model=$3; plan=${4:A}; multi=$5; eph=$6
here=${0:A:h}
out=${7:A}/$name; rm -rf $out; mkdir -p $out
home=$(mktemp -d); port=$((18700 + RANDOM % 200))
python3 $here/fake_responses.py $port $plan $out & srv=$!
sleep 0.5
cat > $home/config.toml <<TOML
model = "$model"
model_provider = "mock"
[model_providers.mock]
name = "mock"
base_url = "http://127.0.0.1:$port/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[agents]
default_subagent_model = "$model"
max_concurrent_threads_per_session = 2
[agents.worker]
description = "worker"
config_file = "$home/worker.toml"
TOML
printf 'model = "%s"\nmodel_reasoning_effort = "medium"\ndeveloper_instructions = "worker"\n' $model > $home/worker.toml
args=(exec --json --skip-git-repo-check --sandbox read-only -C $here/corpus -c features.multi_agent=$multi)
[ $eph = 1 ] && args+=(--ephemeral)
CODEX_HOME=$home $codex $args "probe" < /dev/null > $out/events.jsonl 2> $out/stderr.log
echo "exit=$?" > $out/exit.txt
kill $srv
(cd $home && find sessions -name '*.jsonl' 2>/dev/null | sort) > $out/sessions.txt
mkdir -p $out/sessions
for f in $(cat $out/sessions.txt); do cp $home/$f $out/sessions/; done
rm -rf $home 2>/dev/null || true
