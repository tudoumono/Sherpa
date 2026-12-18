"""環境の診断のうち、Ollama の用途ごとの接続先とモデルの実在の確認。"""
from __future__ import annotations

import json
import re

from . import base


def _resolve_ollama_usages(sys_s: dict | None, rows: list[dict] | None) -> list[dict] | None:
    """Ollama が実際に必要とされる用途を (URL, モデル, 用途) 単位で列挙する。

    中央既定 URL への `/api/tags` 疎通だけでは、個人の `ollama_url` 上書き経由の利用を見落とし、false OK（別の URL/モデルが
    壊れているのに見えない）と false NG（使っていない中央既定が単に未起動なだけ）の両方を招く。
    システム既定と有効な利用者全員の保存設定の両方から、実際に使われる (URL, モデル) の組を集める
    （`sherpa.keys.resolve_ollama_url` を再利用し、解決ロジックを再実装しない）。

    戻り値: 判定できない（`sys_s`／`rows` 不明・`model_catalog` 解決が壊れた設定で例外を投げた・
    `ollama_url` が JSONB 由来の非文字列値等）場合は `None`（呼び出し元は安全側で `ng` にする）。
    判定できて実際にはどこからも使われていなければ空リスト。

    `url`／`model` は `(url, model)` のタプルを辞書キーとして使う（`usages` の集約）ため、
    非文字列（`dict`／`list` 等・ハッシュ不能）が紛れ込むと `TypeError` で本関数の外まで
    伝播しかねない。`_add()` を唯一の登録経路にし、そこで型を検証する（文字列以外は
    `type_error` フラグを立てて無視＝「未設定」と同じ黙殺ではなく、最終的に関数全体の
    戻り値を `None` へ倒す＝他の「判定できない」失敗と同じ契約に揃える）。

    システム既定・利用者行いずれの `effective_agent()`／`resolve_ollama_url()` も、例外を
    「その用途は使われていない」（黙って追加しない）へ丸めず `type_error` を立てる（判定不能→
    最終的に関数全体を `None` へ倒す）。判定できないことを「使っていない」と区別できないまま
    黙殺すると、設定解決が壊れているだけの環境が「Ollama は未使用（任意構成）」という無関係な
    SKIP に化けてしまう（`check_ollama_probes` の fail-closed 契約と食い違う）。

    embed（埋め込み）は per-user 設定を持たない（`sherpa.embeddings.cfg()` は
    `user_settings` を読まない・システム既定のみ）ため、chat／codex のようにシステム既定＋
    有効な利用者ごとに解決するのではなく、`sys_s` から一度だけ解決する。`cfg()` 自体が
    `provider != "ollama"` を安全に返す設計（例外を投げず None／別プロバイダの dict を返す）
    のため、その解決自体が例外を投げた場合だけ `type_error` を立てる（他の解決要因と同じ
    fail-closed 契約）。
    """
    if sys_s is None or rows is None:
        return None
    from sherpa import agent_constructs, embeddings, keys, model_catalog
    usages: dict[tuple[str, str], set[str]] = {}
    type_error = False

    def _add(url: object, model: object, purpose: str) -> None:
        nonlocal type_error
        if not url or not model:
            return
        if not isinstance(url, str) or not isinstance(model, str):
            type_error = True
            return
        usages.setdefault((url, model), set()).add(purpose)

    try:
        codex_model = model_catalog.codex_model("ollama", sys_s)
    except Exception:
        # 壊れた `system_settings`（型不正な JSONB 値等）で `model_catalog` 側が例外を投げても、
        # `run_all()` 全体を未捕捉の traceback で巻き込まない＝この関数自身の「判定できない」
        # 契約（`None`）にそのまま乗せる。
        return None

    try:
        ec = embeddings.cfg(None, system_settings=sys_s, probe=False)  # 接続先とモデルだけ見る（次元は測らない）
    except Exception:
        type_error = True
        ec = None
    if ec and ec.get("provider") == "ollama":
        _add(ec.get("url"), ec.get("model"), "埋め込み（ベクトル検索）")

    for row in rows:
        row_settings = {"agent": row.get("agent"), "codex_model_provider": row.get("codex_model_provider"),
                        "ollama_url": row.get("ollama_url")}
        try:
            url = keys.resolve_ollama_url(row_settings, system_settings=sys_s)
        except Exception:
            type_error = True
            url = None
        try:
            eff = agent_constructs.effective_agent(row_settings, system_settings=sys_s)
            codex_to = agent_constructs.codex_model_provider(row_settings, system_settings=sys_s) if eff == "codex" else None
        except Exception:
            # この利用者行が Codex(Ollama) を使うか自体を判定できない＝「使っていない」に丸めず判定不能にする。
            type_error = True
            codex_to = None
        if codex_to == "ollama":
            _add(url, codex_model, "Codex(Ollama) 実行モデル")

    if type_error:
        return None
    return [{"url": u, "model": m, "purposes": sorted(p)} for (u, m), p in usages.items()]


_OLLAMA_DEFAULT_HOST = "registry.ollama.ai"
_OLLAMA_DEFAULT_NAMESPACE = "library"
_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")

# Ollama 公式 grammar（`types/model/name.go`・v0.31.2 時点）に準拠:
#   - いずれの part（host／namespace／model／tag）も**先頭文字は英数字または `_` のみ**
#     （先頭の `-` は不可・host／model／tag は先頭の `.` も不可＝`.`／`-` は2文字目以降でのみ
#     許可）。内部/末尾は下記のとおり広く許可する。
#   - host は英数字／`_`／`.`／`-`／`:`（先頭以外は `:` も許可・IPv6 表記等を含め特定の
#     ポート番号形式に限定しない＝数字 port 限定にしない）。
#   - namespace は英数字／`_`／`-` のみ（`.` は不可）。
#   - model／tag は英数字／`_`／`.`／`-`。
#   - `/`・空白等はいずれの部位にも含められない。
#   - 長さ上限: host 350 文字・namespace／model／tag 各80文字。
# いずれも `fullmatch()` で照合する（`match()` ＋ 末尾 `$` は対象文字列の**末尾に改行が1つ
# 付いていても**マッチしてしまう＝`$` は「文字列末尾」だけでなく「末尾の改行の直前」にも
# マッチする Python 正規表現の仕様。`fullmatch()` は文字列全体の消費を要求するため、
# 末尾に改行が紛れ込んだ値を正しく拒否する）。
_OLLAMA_HOST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]*$")
_OLLAMA_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")
_OLLAMA_MODEL_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_OLLAMA_HOST_MAX_LEN = 350
_OLLAMA_NAME_PART_MAX_LEN = 80   # namespace／model／tag


def _normalize_ollama_ref(ref: str) -> tuple[str, str, str, str] | None:
    """モデル参照を Ollama 流の正規形 `(host, namespace, model, tag)`（すべて小文字）へ分解する。
    戻り値 `None` は「不正な参照・何とも一致しようがない」ことを示す。

    形式は `[scheme://]host[:port]/namespace/model[:tag]`（scheme 付きは常に3要素フル修飾のみ）
    または scheme 無しの `[[host[:port]/]namespace/]model[:tag]`。先頭の `scheme://`
    （`http://`／`https://` 等）は接続先の記法として許容し、取り除いてから残りを解析する
    （Ollama は OCI 互換レジストリからの取得を scheme 付き参照でも受け付ける・scheme を理由に
    完全修飾な参照全体を不正扱いにしない）。scheme を取り除いた後に `://` がまだ残る場合は不正。

    **scheme 検出時は host/namespace/model の3要素そろっていない参照を不正として拒否する**
    （公式 parser 準拠）。`http://qwen2.5`（0要素）や `https://library/qwen2.5`（2要素）を
    scheme 無しの短縮形と同一視し「既定 host・既定/指定 namespace の省略」として受理すると、
    実行時に Codex/Ollama クライアントへ渡るのは正規化前の**生の参照文字列そのもの**（doctor は
    表示・比較用の正規化しか行わず、実際に送信される値はここでは書き換えない）であり、doctor が
    「一致」と判定しても実際には解決できない参照を「モデルを確認できました」と誤って OK にする
    false-green を生む。

    タグの区切りは**最後の `/` より後**にある最後の `:`（レジストリのポート番号 `host:port/...`
    をタグ区切りと誤認しない）。タグ省略時は Ollama 自身が `:latest` を補って解決する契約のため
    こちらも補う。明示的な `:` の**直後にタグが無い**参照（例 `"qwen2.5:"`）は、暗黙の `:latest`
    補完とは別物の不正な参照として扱う（Ollama 自身もこの欠落パートを解決できない）。

    host/namespace/model の判定は Ollama 自身の grammar と同じ**完全に位置ベース**の規則
    （スラッシュの個数だけで決まる・先頭要素がドメインやポートを含む見た目でも host とは
    見なさない）:
      - スラッシュ0個: model のみ（host・namespace は既定値）。
      - スラッシュ1個: `namespace/model`（host は既定値）。**この形では host を指定できない**
        （取り違えると `registry.ollama.ai/qwen2.5` のような2要素参照を「既定 host ＋既定
        namespace＝裸の qwen2.5」と誤って同一視してしまう＝実際には namespace が
        `"registry.ollama.ai"` という別のモデルを指す）。
      - スラッシュ2個: `host[:port]/namespace/model`。**custom host を指定するには必ず
        3要素そろえる**必要がある。
      - それ以外（3個以上）: 不正。
    既定 host（`registry.ollama.ai`）・既定 namespace（`library`）は、省略時だけでなく明示指定時も
    正規化後の値が既定値と一致すれば自然に同一の正規形（小文字化した文字列そのもの）へ畳み込まれる
    ため、追加の特別扱いは不要。

    **要素数がそろっていても文字種・長さが不正なら受理しない**（`_OLLAMA_HOST_RE`／
    `_OLLAMA_NAMESPACE_RE`／`_OLLAMA_MODEL_TAG_RE`／`_OLLAMA_HOST_MAX_LEN`／
    `_OLLAMA_NAME_PART_MAX_LEN` 参照）。位置（スラッシュの個数）だけを見て要素数の解釈を決める
    設計のため、例えば `registry.example.com:5000/qwen2.5`（スラッシュ1個）は「namespace が
    `registry.example.com:5000`」と解釈されるが、`:` は namespace の構成文字として無効（host の
    ポート区切りとしてのみ有効・かつ3要素形でしか host を指定できない）。namespace はさらに `.`
    も無効（model／tag とは異なる文字集合）。ここで弾かずに受理すると、実際には解決不能な参照を
    「見つからない＝pull すれば取得できる」と誤案内してしまう（`_probe_ollama_usage` は `None` を
    「不正な参照です」と正しく案内する分岐と、見つからない場合の「pull してください」という分岐を
    明確に分けているため、この判定漏れは後者の誤った案内に直結する）。
    """
    ref = str(ref)
    m = _URL_SCHEME_RE.match(ref)
    had_scheme = bool(m)
    if m:
        ref = ref[m.end():]
    if "://" in ref:
        return None
    slash_idx = ref.rfind("/")
    head = ref[:slash_idx] if slash_idx >= 0 else ""
    tail = ref[slash_idx + 1:] if slash_idx >= 0 else ref
    if ":" in tail:
        repo_tail, tag = tail.rsplit(":", 1)
        if not tag:
            return None
    else:
        repo_tail, tag = tail, "latest"
    if not repo_tail:
        return None
    parts = (head.split("/") if head else []) + [repo_tail]
    if had_scheme and len(parts) != 3:
        return None
    if len(parts) == 1:
        host, namespace, model = _OLLAMA_DEFAULT_HOST, _OLLAMA_DEFAULT_NAMESPACE, parts[0]
    elif len(parts) == 2:
        host, namespace, model = _OLLAMA_DEFAULT_HOST, parts[0], parts[1]
    elif len(parts) == 3:
        host, namespace, model = parts[0], parts[1], parts[2]
    else:
        return None
    if not host or not namespace or not model:
        return None
    for part, max_len, pattern in (
        (host, _OLLAMA_HOST_MAX_LEN, _OLLAMA_HOST_RE),
        (namespace, _OLLAMA_NAME_PART_MAX_LEN, _OLLAMA_NAMESPACE_RE),
        (model, _OLLAMA_NAME_PART_MAX_LEN, _OLLAMA_MODEL_TAG_RE),
        (tag, _OLLAMA_NAME_PART_MAX_LEN, _OLLAMA_MODEL_TAG_RE),
    ):
        if len(part) > max_len or not pattern.fullmatch(part):
            return None
    return host.lower(), namespace.lower(), model.lower(), tag.lower()


def _ollama_ref_display(parsed: tuple[str, str, str, str]) -> str:
    """`_normalize_ollama_ref` の戻り値から、既定値を省いた最短表記の表示文字列を組み立てる
    （利用者が入力した表記に近い見た目で案内する・内部の比較は常にフル修飾の4要素で行う）。"""
    host, namespace, model, tag = parsed
    if host == _OLLAMA_DEFAULT_HOST.lower() and namespace == _OLLAMA_DEFAULT_NAMESPACE.lower():
        repo = model
    elif host == _OLLAMA_DEFAULT_HOST.lower():
        repo = f"{namespace}/{model}"
    else:
        repo = f"{host}/{namespace}/{model}"
    return f"{repo}:{tag}"


def _probe_ollama_usage(url: str, model: str, sys_s: dict | None) -> tuple[bool, str]:
    """1つの (url, model) について疎通＋必要モデルの有無を確認する。表示する接続先は host[:port]
    のみ（`sherpa.llm._redact_url_for_error` と同じ縮約＝匿名化表示・userinfo/path/query は出さない）。

    `sys_s`（読み取り専用 SELECT で既に取得済みの system_settings）を `llm.ollama_url()` へ明示的に
    渡す。省略すると `assert_ollama_url_allowed()`（`ollama_url()` が内部で呼ぶ SSRF 許可判定）が
    `sherpa.store.get_system_settings()`（未初期化なら `_ensure()`→`init_schema()` を実行する高水準
    API）を自分で読みに行き、doctor の読み取り専用契約（DDL を発火させない）に違反する。

    接続失敗・応答解析失敗のいずれも、生の例外文字列をそのまま埋め込まない
    （`SsrfBlocked`／`ValueError` 等は不正な URL 自体を repr で含みうる＝パターンベースの秘密
    マスクでは検出できない値を再連結してしまう恐れがあるため、`health._classify()` と同じ安全な
    分類ラベルだけを使う）。応答が想定外の形（JSON でない・`models` が配列でない等）でも例外を
    外へ漏らさず、必ず `(False, ...)` を返す。`url` が想定外の型（設定破損等）でも表示用の解析で
    落ちないよう try で囲む。
    """
    from sherpa import health, llm
    try:
        display = llm._redact_url_for_error(url) or "（解析できません）"
    except Exception:
        display = "（解析できません）"
    try:
        with llm.urlopen_no_redirect(llm.ollama_url(url, "/api/tags", system_settings=sys_s),
                                     timeout=base._ES_TIMEOUT) as r:
            data = json.loads(r.read())
        if not isinstance(data, dict):
            raise ValueError("Ollama のタグ一覧応答が予期しない形式です（JSON オブジェクトではありません）")
        raw_models = data.get("models") if data.get("models") is not None else []
        if not isinstance(raw_models, list):
            raise ValueError("Ollama のタグ一覧応答が予期しない形式です（models が配列ではありません）")
        names: set[str] = set()
        for entry in raw_models:
            name = entry.get("name") if isinstance(entry, dict) else None
            if isinstance(name, str) and name:
                names.add(name)
    except Exception as e:
        return False, f"{display} に接続できません: {health._classify(e)}（{type(e).__name__}）"

    configured = _normalize_ollama_ref(model)
    if configured is None:
        return False, f"{display}: モデル参照 {model!r} が不正です（管理画面の設定を確認してください）"
    display_ref = _ollama_ref_display(configured)
    same_repo_tags: list[str] = []
    for n in names:
        parsed = _normalize_ollama_ref(n)
        if parsed is None:
            continue   # Ollama 応答側の不正な参照（通常は起きない）は安全側で無視する
        if parsed[:3] != configured[:3]:   # host/namespace/model の一致（タグ抜き）
            continue
        if parsed[3] == configured[3]:
            return True, f"{display}: モデル {display_ref} を確認できました"
        same_repo_tags.append(_ollama_ref_display(parsed))
    if same_repo_tags:
        return False, (f"{display}: モデル {display_ref} は見つかりませんが、モデル名一致・タグ違いが"
                       f"あります（{', '.join(sorted(same_repo_tags))}）。ollama pull {model} で "
                       f"{display_ref} を取得してください")
    return False, f"{display}: モデル {display_ref} が見つかりません（ollama pull {model} が必要な可能性）"


def check_ollama_probes(sys_s: dict | None, rows: list[dict] | None) -> list[base.CheckResult]:
    """Ollama はローカル接続でありクラウド排他（A7）の対象外・課金も発生しないため既定で実施する。

    用途（`_resolve_ollama_usages`）が1つも見つからなければ、`docker-compose.yml` の Ollama
    サービスが既定でコメントアウトされていることと整合する任意構成として `skip` にする。用途を
    判定できない場合（設定を読めない）は、未導入と紛れないよう `ng` にする（fail-closed）。
    """
    cid_base, label_base = "llm_ollama", "ローカルLLM（Ollama）"
    usages = _resolve_ollama_usages(sys_s, rows)
    if usages is None:
        return [base.CheckResult(cid_base, f"{label_base} 最小プローブ", "ng",
                            "構成を読み取れないため Ollama の要否を確認できません（安全側で失敗扱い）")]
    if not usages:
        return [base.CheckResult(cid_base, f"{label_base} 最小プローブ", "skip",
                            "現在の構成では使われていません（任意構成のため問題ありません）")]
    out = []
    multiple = len(usages) > 1
    for i, usage in enumerate(usages, start=1):
        ok, detail = _probe_ollama_usage(usage["url"], usage["model"], sys_s)
        purpose = "・".join(usage["purposes"])
        cid = f"{cid_base}_{i}" if multiple else cid_base
        out.append(base.CheckResult(cid, f"{label_base}（{purpose}）", "ok" if ok else "ng", detail))
    return out
