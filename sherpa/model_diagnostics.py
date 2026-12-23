"""モデルの動作確認で観測できた失敗と次の確認点。応答本文は分類にだけ使う。"""
from __future__ import annotations

import json
import re

CHECKS = {"codex.codex": "回答", "codex.sample_tools": "道具", "codex.image": "画像", "api.embed": "埋め込み",
          "infinity.embed": "埋め込み", "infinity.rerank": "再ランキング"}

# 通信経路上で HTTP 応答があっても、指定したモデルへの到達は保証されない。
GUIDE = {
    "dns": ("名前解決に失敗", "接続先への到達は未確認です。接続先とプロキシのホスト名、DNS を確認してください。"),
    "refused": ("接続を拒否された", "接続先またはプロキシのポート、サービスの起動状態を確認してください。"),
    "network": ("通信が中断", "接続先への到達は未確認です。通信経路、プロキシ、ファイアウォールを確認してください。"),
    "tls": ("TLS 接続に失敗", "証明書の信頼設定、有効期限、プロキシの証明書を確認してください。"),
    "proxy": ("プロキシ認証（407）", "プロキシから応答がありました。認証設定を確認してください。AI への到達は未確認です。"),
    "timeout": ("時間切れ", "通信とモデルの処理のどちらで待ったかは不明です。同じ接続先の他の確認結果と所要時間を比較してください。"),
    "auth": ("認証に失敗（401）", "HTTP 応答がありました。接続先とキーの組み合わせ、認証方式を確認してください。"),
    "denied": ("アクセス拒否（403）", "HTTP 応答がありました。アクセス権、通信元の制限、プロキシの設定を確認してください。"),
    "credentials": ("認証・権限", "キー、認証方式、接続先へのアクセス権を確認してください。"),
    "deployment": ("デプロイが見つからない（DeploymentNotFound）", "Azure OpenAI から応答がありました。この接続先の Azure リソースで、指定したデプロイ名と一致するデプロイが利用可能か確認してください。モデル名とデプロイ名が異なる場合は、デプロイ名を入力してください。"),
    "model": ("モデルが見つからない、または利用権限がない", "モデル名と利用権限を確認してください。Azure OpenAI ではデプロイ名を指定します。"),
    "path": ("接続先またはモデル（404）", "HTTP 応答がありました。URL、API バージョン、モデル名を確認してください。404 だけではどれが原因か特定できません。"),
    "limits": ("利用制限", "要求数や利用枠を確認し、時間を置いて試してください。"),
    "service": ("サーバー側のエラー（5xx）", "HTTP 応答がありました。プロキシや接続先の稼働状況を確認してください。"),
    "request": ("要求が拒否された（400）", "HTTP 応答がありました。API バージョンと、指定したモデルが対応する入力や設定を確認してください。"),
    "feature": ("モデルがこの使い方では使えない", "このモデルが動作確認の項目や指定したパラメーターに対応しているか確認してください。"),
    "tool": ("道具の結果を確認できない", "回答は返りました。道具の呼び出し、引数、結果を使った回答のどこまで成功したか確認してください。"),
    "image": ("画像の読み取り結果が不一致", "回答は返りました。画像入力の対応状況と画像送信の設定を確認してください。"),
    "vector": ("埋め込みの応答形式", "応答は返りました。埋め込み用モデルとベクトルの次元を確認してください。"),
    "rerank": ("再ランキングの応答形式", "応答は返りました。再ランキング用のモデルか、候補の件数・番号・点数を確認してください。"),
    "answered_model": ("応答したモデルを確認できない", "応答は返りましたが、指定したモデルの結果とは確認できません。接続先で公開しているモデル名と登録名を照合してください。"),
    "local": ("実行前の設定・起動", "接続先への到達は未確認です。Codex の導入状態、接続先の許可とキーを確認してください。"),
    "unknown": ("原因未特定", "この記録だけでは接続先への到達を判定できません。同じ接続先の他の項目やモデルの結果を確認してください。"),
}

_CODES = {value[0]: key for key, value in GUIDE.items()}
_HTTP = {400: "request", 401: "auth", 403: "denied", 404: "path", 407: "proxy", 408: "timeout", 429: "limits"}
_STATUS = re.compile(r'\b(?:http(?:/\d(?:\.\d)?)?|status(?: code)?)[:= ]+(\d{3})\b|'
                     r'\b(\d{3})\s+(?:unauthorized|forbidden|not found|bad request|too many requests|'
                     r'proxy authentication|internal server error|bad gateway|service unavailable|gateway timeout)\b')
_PATTERNS = (
    ("proxy", r"proxy authentication"),
    ("tls", r"certificate|self[- ]signed|local issuer|\bssl\b|tls handshake|unknownissuer"),
    ("dns", r"name or service not known|nodename nor servname|failed to lookup|dns error|could not resolve|temporary failure in name|getaddrinfo|enotfound"),
    ("refused", r"connection refused|connectionrefused|econnrefused"),
    ("network", r"network is unreachable|no route to host|connection reset|econnreset|network unreachable"),
    ("timeout", r"timed out|timeout|deadline exceeded"),
    ("credentials", r"unauthorized|invalid api key|invalid_api_key|not logged in|forbidden"),
    ("limits", r"rate limit|usage_limit_exceeded|insufficient_quota|quota exceeded|tokens per minute exceeded"),
)


def http_code(status):
    if isinstance(status, int) and 500 <= status < 600:
        return "service"
    return _HTTP.get(status)


def _failure_text(text):
    """最後の失敗イベントを優先し、通常の回答や使用トークン数を判定に使わない。"""
    errors = []
    for line in text[-65536:].splitlines():
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                pass
            else:
                if isinstance(event, dict):
                    if event.get("type") == "turn.failed":
                        return str(event).lower()
                    if event.get("type") != "error" and "error" not in event:
                        continue
        errors.append(line)
    return "\n".join(errors).lower()


def codex_reason(text):
    error = _failure_text(text)
    if re.search(r"(?:sandbox-exec|bwrap):.{0,40}execvp", error):
        return "Codex のサンドボックスが Codex 自身を起動できない（Codex の導入先を読ませる許可を確認）"
    if re.search(r"\bdeploymentnotfound\b|the api deployment for this resource does not exist", error):
        return GUIDE["deployment"][0]
    if re.search(r"\bmodel_not_found\b|\bmodel\b.{0,60}(?:not found|does not exist)", error):
        return GUIDE["model"][0]
    if re.search(r"model is not supported|not supported when using|unsupported model|model_not_supported|"
                 r"unsupported_(?:parameter|value)|operationnotsupported|does not support (?:image|tool)", error):
        return GUIDE["feature"][0]
    matches = _STATUS.findall(error)
    if matches:
        code = http_code(int("".join(matches[-1])))
        if code:
            return GUIDE[code][0]
    for code, pattern in _PATTERNS:
        if re.search(pattern, error):
            return GUIDE[code][0]
    return "つながらない（Codex が応答を返さなかった）"


def identify(reason):
    """現在と旧版の固定文言から保存できる分類を選ぶ。"""
    if not isinstance(reason, str):
        return "unknown"
    if reason in _CODES:
        return _CODES[reason]
    for prefix, code in (
        ("名前を引けない", "dns"), ("証明書の検証に失敗", "tls"), ("プロキシの認証", "proxy"),
        ("認証に失敗", "credentials"), ("モデルまたは宛先", "path"), ("利用の上限", "limits"),
        ("時間切れ", "timeout"), ("画像の数字と回答", "image"), ("道具の結果と回答", "tool"),
        ("確認用の道具の結果", "tool"), ("確認用の道具が", "tool"), ("次元が合わない", "vector"),
        ("応答のベクトル", "vector"), ("応答の形が正しくない", "vector"),
        ("Codex の設定", "local"), ("Codex CLI", "local"),
        ("Codex のサンドボックス", "local"), ("Codex を", "local"), ("宛先が許可", "local"),
    ):
        if reason.startswith(prefix):
            return code
    return "unknown"


def causes(run):
    return {r["id"]: identify(r.get("reason")) for r in run.get("results", [])
            if r.get("id") in CHECKS and r.get("status") == "ng"}


def descriptions(codes):
    grouped = {}
    for cid, label in CHECKS.items():
        code = codes.get(cid)
        if isinstance(code, str) and code in GUIDE:
            grouped.setdefault(code, []).append(label)
    return [{"checks": "・".join(labels), "title": GUIDE[code][0], "hint": GUIDE[code][1]}
            for code, labels in grouped.items()]
