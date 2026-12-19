# Linux・systemd での常駐の確かめ用のイメージ（scripts/bench/linux_systemd_check.sh が作って使う・製品の配布物ではない）。
# Ubuntu 24.04 に systemd を PID 1 で動かし、手順書の置き場（/opt/sherpa/Sherpa）へ Python の依存と固定版の Codex CLI を入れておく。
# アプリのファイルは確かめのたびに台本が入れ直す（このイメージには入れない）。
# 文脈は台本が一時の置き場に集めた requirements.txt・constraints.txt と Codex の導入に要る台本だけ。
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      systemd systemd-sysv dbus ca-certificates curl make procps iproute2 openssl sudo \
      python3 python3-venv python3-dev build-essential \
 && rm -rf /var/lib/apt/lists/*

# コンテナで要らない・動かない systemd の部品を止める（端末・ログインの管理・時刻の同期）。
RUN systemctl mask getty.target console-getty.service systemd-logind.service systemd-timesyncd.service \
      systemd-networkd-wait-online.service systemd-resolved.service 2>/dev/null || true

COPY requirements.txt constraints.txt /opt/sherpa/Sherpa/
RUN python3 -m venv /opt/sherpa/Sherpa/.venv \
 && /opt/sherpa/Sherpa/.venv/bin/python -m pip install --no-cache-dir \
      --only-binary tree-sitter,tree-sitter-java,tree-sitter-c-sharp,tree-sitter-c,tree-sitter-javascript,tree-sitter-bash,tree-sitter-css,tree-sitter-embedded-template \
      -r /opt/sherpa/Sherpa/requirements.txt -c /opt/sherpa/Sherpa/constraints.txt

COPY scripts/ /opt/sherpa/Sherpa/scripts/
RUN /opt/sherpa/Sherpa/scripts/install/codex_install.sh \
 && rm -rf /opt/sherpa/Sherpa/scripts

# Chromium（スライドの PDF/PPTX の書き出し）: 閉域キットと同じ playwright で取り、閉域キットの導入と同じ置き場（tools/ms-playwright）に入れる。
RUN python3 -m venv /tmp/pw \
 && /tmp/pw/bin/python -m pip install --no-cache-dir -c /opt/sherpa/Sherpa/constraints.txt playwright \
 && PLAYWRIGHT_BROWSERS_PATH=/opt/sherpa/Sherpa/tools/ms-playwright /tmp/pw/bin/python -m playwright install --with-deps chromium \
 && rm -rf /tmp/pw /var/lib/apt/lists/*

STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
