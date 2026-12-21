"""after・external・ready・code・embed-keep の流れ。
"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

from psycopg import IsolationLevel

from . import baseline, common, embed_keep_cmd, send, sizes
from . import external as ext
from . import facts as facts_mod
from . import ready as ready_mod


def code(rep: common.Report) -> int:
    """これから起こす版の定義を見る（DB につながない）。"""
    from sherpa.store import destructive_ddl

    from . import code_check
    code_check.check(rep, destructive_ddl.startup_ddl(), code_check.load_classes())
    return common.EXIT_NG if rep.failed() else common.EXIT_OK


def _users_dir(root: Path, env: dict) -> Path:
    v = env.get("SHERPA_USERS_DIR", "")
    return Path(v) if v.startswith("/") else root / (v or "data/users")


def after(rep: common.Report, *, root: Path, env_file: Path, record_path: Path) -> int:
    """新しい箱につないでいることを確かめてから、基準と比べる。"""
    record = common.read_record(record_path)
    if not record.get("stopped") or "baseline" not in record:
        raise common.UsageError("止めた後の before の記録ではありません")
    env = common.load_env(env_file)
    box = common.box_name(root, env)
    print(f"つなぐ箱: {box}")
    if box == record.get("box"):
        raise common.UsageError("旧の箱につないでいます（新しい環境の設定ファイルを指定してください）")
    conn = common.connect()
    conn.isolation_level = IsolationLevel.REPEATABLE_READ
    with conn:
        review = ext.read_review(conn) if ext.raw_review_exists(conn) else None
        if review is None:
            rep.put("M-1", common.NG, "外部への送信の確認の設定", "ありません（0.20.0 で直接起こしていない）")
        elif not review.get("facts_applied"):
            rep.put("M-1", common.NG, "外部への送信の確認", "external --facts を流していません")
        else:
            rep.put("M-1", common.OK, "外部への送信の確認", f"状態 {review['state']}・経路 {len(review['routes'])}")
        expected, unexpected = baseline.compare(record["baseline"], conn, _users_dir(root, env), common.now_utc())
    for i, d in enumerate(expected, 1):
        rep.put(f"M-2.{i}", common.INFO, "想定した違い", d)
    for i, d in enumerate(unexpected, 1):
        rep.put(f"M-3.{i}", common.NG, "想定していない違い", d)
    if not unexpected:
        rep.put("M-3", common.OK, "想定していない違い", "なし")
    return common.EXIT_NG if rep.failed() else common.EXIT_OK


def _auth_now(env: dict, service_home: Path | None, project: str) -> tuple[bool | None, bool]:
    """新しい環境のサービスの Codex のログイン情報と、`--service-home` が要るか。別の利用者が動かしていて無ければ None。"""
    f = facts_mod.collect(common.ROOT, env, True, service_home, live=False, project=project)
    return f["auth_json"], bool(f.get("service_home_needed"))


def external(rep: common.Report, args, *, root: Path, env_file: Path) -> int:
    """表示・旧の事実の反映・管理者の決定。条件が合わなければ何も変えずに 1 で止まる。"""
    env = common.load_env(env_file)
    box = common.box_name(root, env)
    print(f"つなぐ箱: {box}")
    if (args.approve_cloud or args.keep_local or args.revoke or args.convert_simple) and not args.by:
        raise common.UsageError("--by <管理者の ID> が要ります")
    if args.model is not None and (not args.keep_local or not args.model.strip()):
        raise common.UsageError("--model <Ollama のモデル名> は --keep-local と一緒に指定してください")
    try:
        if args.facts:
            record = common.read_record(args.facts)
            auth, need_home = _auth_now(env, Path(args.service_home) if args.service_home else None, box)
            if auth is None:
                rep.put("E-0", common.ASK, "Codex のログイン情報",
                        "決められません（--service-home <サービスの利用者のホーム> を指定してください。決められない経路は外しません）"
                        if need_home else "決められません（決められない経路は外しません）")
            sandbox = facts_mod.sandbox(env, facts_mod.systemd_env(), env_file.is_file())
            with common.connect(write=True) as conn:
                new = ext.apply_facts(conn, record, now=common.now_utc(), auth_now=auth, sandbox_now=sandbox)
            rep.put("E-1", common.OK, "旧の事実の反映", f"残った経路 {len(new['routes'])}（{', '.join(new['routes']) or 'なし'}）")
            if new["simple_count"] and "simple" not in new["routes"]:
                rep.put("E-2", common.ASK, "簡易回答の利用者", f"{new['simple_count']} 人（送り先は変わらない。"
                        "external --convert-simple --by <管理者の ID> で「自動」へ戻す。戻すまでは確認待ちで止まる）")
            return common.EXIT_OK
        if args.approve_cloud or args.keep_local or args.revoke or args.convert_simple:
            if args.keep_local and args.model:
                _keep_local_ready(env, args.model)
            decision = ext.KEEP_LOCAL if args.keep_local else ext.APPROVE
            if args.revoke or args.convert_simple:
                decision = ext.REVOKE if args.revoke else ext.CONVERT
            with common.connect(write=True) as conn:
                new, n = ext.apply_decision(conn, decision, args.by, model=args.model)
            rep.put("E-1", common.OK, "決定", f"状態 {new['state']}・設定を変えた人 {n}")
            return common.EXIT_OK
    except ext.Refused as e:
        rep.put("E-1", common.NG, "止めました（何も変えていません）", str(e))
        return common.EXIT_NG
    with common.connect() as conn:
        ext.show(rep, conn, None)
    return common.EXIT_NG if rep.failed() else common.EXIT_OK


def _keep_local_ready(env: dict, model: str) -> None:
    """Ollama で続ける前の確かめ（サンドボックス・中央の Ollama につながる・モデルがある）。だめなら `Refused`。"""
    if facts_mod.sandbox(env, facts_mod.systemd_env(), True) is not True:
        raise ext.Refused("Codex のサンドボックスが切られています")
    with common.connect() as conn:
        url = send._text(send.system_values(conn, ["ollama_url"]).get("ollama_url")) or "http://localhost:11434"
    state, have, _ = send.ollama_models(url, [model])
    if have is None:
        raise ext.Refused(f"Ollama（中央の宛先）: {state}")
    if not have[0]:
        raise ext.Refused("Ollama にそのモデルがありません")


def ready(rep: common.Report, *, root: Path, env_file: Path, start: bool, state: str | None, world: str | None = None) -> int:
    """`--start` で ES のコンテナの起動時刻と回数を控え、`ready` で比べ、索引の状態を見る。"""
    env = common.load_env(env_file)
    box = common.box_name(root, env)
    print(f"つなぐ箱: {box}")
    path = Path(state) if state else Path(env.get("RUN_DIR") or root / "run") / "upgrade-ready.json"
    container = sizes.es_container(box)
    if start:
        common.write_record(path, {"box": box, **ready_mod.start_state(container)})
        rep.put("R-0", common.OK, "更新の前の控え", "書きました")
        return common.EXIT_OK
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved = saved if saved.get("box") == box else None
    except (OSError, ValueError):
        saved = None
    url = sizes.es_url(env, box)
    ready_mod.check(rep, saved, container, lambda p: sizes.es_get(url, p), ready_mod.mapping_version(), world=world)
    return common.EXIT_NG if rep.failed() else common.EXIT_OK


def _space_now(root: Path, env: dict) -> tuple:
    """いちばん大きい索引の大きさ・キャッシュの置き場（派生物）の空き・Docker の置き場の空き・同じディスクか。"""
    v = env.get("SHERPA_DERIVED_DIR", "")
    derived = Path(v) if v.startswith("/") else root / (v or "data/derived")
    free_cache, dev_c = sizes._free(derived)
    droot = (common.run(["docker", "info", "--format", "{{.DockerRootDir}}"], 15) or "").strip()
    free_docker, dev_d = sizes._free(Path(droot)) if droot else (None, None)
    stats = sizes.index_stats(sizes.es_url(env, common.box_name(root, env)))
    same = None if dev_c is None or dev_d is None else dev_c == dev_d
    return (stats or {}).get("max"), free_cache, free_docker, same


@contextlib.contextmanager
def _published_now(world: str):
    """更新を止めている間の `(今の設定, 公開中の索引の印, 何も消さない理由)`。"""
    from sherpa import embeddings
    from sherpa.es import reading
    with common.connect() as conn:
        if (why := embed_keep_cmd.hold_updates(conn, world)):
            yield None, None, why
            return
        meta, failed = reading.index_meta_read(world)
        if (why := embed_keep_cmd.meta_refusal(meta, failed)):
            yield None, meta, why
            return
        try:
            embed_keep_cmd.module().settle(world, meta)   # 見せる件数を、消える件数と同じにする
        except OSError:
            yield None, meta, "埋め込みのキャッシュを読み書きできないので何も消しません"
            return
        yield embeddings.cfg(system_settings=embed_keep_cmd.all_settings(conn), probe=False, index_dim=meta.get("dim")), meta, None


def embed_keep(rep: common.Report, args, *, root: Path, env_file: Path) -> int:
    """残っている前の埋め込みを見る・切り替えの前の容量・手放す。"""
    env = common.load_env(env_file)
    print(f"つなぐ箱: {common.box_name(root, env)}")
    ek = embed_keep_cmd.module()
    with common.connect() as conn:
        names = embed_keep_cmd.worlds(conn)
    if args.status:
        embed_keep_cmd.status(rep, ek, names)
        return common.EXIT_OK
    if args.plan:
        if not args.dim or args.dim <= 0:
            raise common.UsageError("--plan には --dim <新しい次元> が要ります")
        added = embed_keep_cmd.plan(rep, ek, names, args.dim)
        embed_keep_cmd.plan_space(rep, added, *_space_now(root, env))
        return common.EXIT_NG if rep.failed() else common.EXIT_OK
    if not args.world or args.world not in names:
        raise common.UsageError("--release には登録した資料フォルダの --world が要ります")
    embed_keep_cmd.release(rep, ek, args.world, lambda: _published_now(args.world), input)
    return common.EXIT_NG if rep.failed() else common.EXIT_OK
