from __future__ import annotations

IMPACT_ANSWER = {
    "lens": "impact",
    "headline": "消費税率の変更は TAXCALC と請求機能に影響します。",
    "route": {"path": ["影響", "コード", "資料"]},
    # ソース正典化（K12）: 「確実/要確認」判定は機構ごと撤去＝全件同格。summary は件数のみ
    # （並行バックエンドレーンとの突合要）。
    "summary": {"count": 2},
    "scope": {"world": "w1", "scope_paths": ["4期/02_設計/01_基本設計"], "source": "explicit"},
    "data": {
        "items": [
            # analyzer: 担当アナライザの来歴（コード分のみ・§7 裁定2）。「請求機能」（Batch・JCL分）は
            # analyzer を持たない＝キー自体を省略（実 API と同じ・render 側は it.analyzer で判定）。
            {"category": "ソース", "name": "TAXCALC", "status": "active",
             "analyzer": "cobol",
             "trace": ["TAXCALC", "TAX-RATE"],
             # 代表経路の辺ごとの根拠（実 API の `evidence`）: 関係の種類・解決の規則・参照元の文書と行を複数・切った分の件数
             "evidence": [{"type": "COPIES", "doc": "4期/03_開発/01_ソース/TAXCALC.cbl", "line": 12, "via": "copy",
                           "rule": "nearest_name", "sources_overflow_count": 2,
                           "sources": [{"via": "copy", "doc_id": "4期/03_開発/01_ソース/TAXCALC.cbl",
                                        "file": "4期/03_開発/01_ソース/TAXCALC.cbl", "line": 12, "rule": "nearest_name"},
                                       {"via": "copy", "doc_id": "4期/03_開発/01_ソース/TAXCALC.cbl",
                                        "file": "4期/03_開発/01_ソース/TAXCALC.cbl", "line": 40, "rule": "nearest_name"}]}]},
            {"category": "バッチ", "name": "請求機能", "status": "active",
             "trace": ["請求機能", "TAXCALC", "TAX-RATE"],
             "evidence": [{"doc": "4期/02_設計/01_基本設計/税計算仕様書.md"}]},
        ],
        "presumed": [],
    },
    "sources": [
        {"doc_id": "4期/02_設計/01_基本設計/税計算仕様書.md",
         "download_url": "/documents/download?world=w1&rel=4%E6%9C%9F%2F02_%E8%A8%AD%E8%A8%88%2F01_%E5%9F%BA%E6%9C%AC%E8%A8%AD%E8%A8%88%2F%E7%A8%8E%E8%A8%88%E7%AE%97%E4%BB%95%E6%A7%98%E6%9B%B8.md"},
    ],
}

# 送信の既定 SSE 応答（GET /chat/turns/{turn_id}/stream）。
# 個別テストは `install_api_mocks(page, stream_events=[...])` で丸ごと上書きできる。
_DEFAULT_STREAM_EVENTS = [
    {"type": "node", "id": "understand", "kind": "thought", "status": "done",
     "label": "依頼を理解", "detail": "消費税率の変更影響"},
    # 同一 id の think ステップが detail を変えながら進む（active→done）＝履歴が蓄積される。
    {"type": "node", "id": "flow-hist", "kind": "think", "status": "active",
     "label": "意図を特定", "detail": "検索: 消費税率"},
    {"type": "node", "id": "tool-graph", "kind": "tool", "status": "done",
     "label": "グラフ検索", "detail": "2件"},
    # ツール detail が「」形式＝クエリがチップ化される。
    {"type": "node", "id": "flow-chip", "kind": "tool", "status": "done",
     "label": "資料を検索（語句そのまま）", "detail": "「消費税率」"},
    {"type": "node", "id": "mcp-graph-neighbors", "kind": "tool", "status": "done",
     "label": "MCP graph_neighbors", "detail": "TAX-RATE の近傍を確認"},
    {"type": "node", "id": "flow-hist", "kind": "think", "status": "done",
     "label": "意図を特定", "detail": "再検索: 税率 改定"},
    {"type": "answer", "conversation_id": 101, "message": {"answer": IMPACT_ANSWER}},
]

# S3: 会話ロード時の trace 静的復元 e2e 用（messages.trace の実データ形＝agents.py の _node() と同じ shape）。
ANSWER_TRACE = [
    {"type": "node", "id": "understand", "kind": "think", "label": "質問を理解",
     "detail": "内容を把握しました", "status": "done"},
    {"type": "node", "id": "tool-graph", "kind": "tool", "label": "関係グラフを照会",
     "detail": "「消費税率」", "status": "done"},
]

# S4-e（複数プロファイル並用＋自動選択・UI表示・§6.3）: 計画ノード（id="plan"・
# sherpa/providers/base.py::_agentic_run_plan の _node() と同じ shape）＋sub:{profile_id}: 名前空間化
# ノード（_run_sub_plan 参照）を含む trace。ライブ配信（stream_events）・保存済み再描画（conversations
# 詳細の messages[].trace）の両方で使い回す（node の描画は id を見ない＝label/detail/kind のみのため
# 元々どちらでも無改修で復元できる・回帰用に固定する）。
PLAN_TRACE = [
    {"type": "node", "id": "plan", "kind": "think", "label": "進め方を計画",
     "detail": "researcher・reviewer の順で調べます", "status": "done"},
    {"type": "node", "id": "sub:researcher:think", "kind": "think", "label": "意図を特定",
     "detail": "検索: 消費税率", "status": "done"},
    {"type": "node", "id": "sub:researcher:tool-1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「消費税率」", "status": "done"},
    {"type": "node", "id": "sub:reviewer:tool-1", "kind": "tool", "label": "関係グラフを照会",
     "detail": "「TAX-RATE」", "status": "done"},
]
# usage_subs（複数形サイドカー・実行プロファイル2件以上・sherpa/providers/base.py::_usage_meta と
# 同じ標準形＋profile）を additive 表示するための回答（IMPACT_ANSWER に乗せる）。
PLAN_ANSWER = {**IMPACT_ANSWER, "usage_subs": [
    {"provider": "ollama", "model": "qwen2.5", "input_tokens": 1234, "output_tokens": 567,
     "cached_input_tokens": 0, "reasoning_output_tokens": 0, "profile": "researcher"},
    {"provider": "openai", "model": "gpt-4o-mini", "input_tokens": 89, "output_tokens": 45,
     "cached_input_tokens": 0, "reasoning_output_tokens": 12, "profile": "reviewer"},
]}

# parent_id によるネスト（拡張設計 §2/§10）の e2e 用。plan（親）→ step-1（plan の子）→
# step-1-detail（step-1 の子＝孫）の2段ネストを親→子の到着順で固定する。
V2_PARENT_ID_TRACE = [
    {"type": "node", "id": "plan", "kind": "think", "label": "進め方を計画",
     "detail": "下調べ役に任せます", "status": "done", "event_type": "plan_created"},
    {"type": "node", "id": "step-1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「消費税率」", "status": "done", "parent_id": "plan"},
    {"type": "node", "id": "step-1-detail", "kind": "think", "label": "検索結果を確認",
     "detail": "3件ヒット", "status": "done", "parent_id": "step-1"},
]

# 同じネストを**子が親より先に届く順**で固定する——親がまだ無い間は一時的にレーン直下（フラット）へ
# 置き、親（"late-parent"）が届いた時点で実 DOM 要素ごと子コンテナへ付け替わることを検証する。
V2_PARENT_ID_OUT_OF_ORDER_TRACE = [
    {"type": "node", "id": "child-early", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「消費税率」", "status": "done", "parent_id": "late-parent"},
    {"type": "node", "id": "late-parent", "kind": "think", "label": "進め方を計画",
     "detail": "下調べ役に任せます", "status": "done"},
]

# pending child（親未着のため一時的にレーン直下＝集約バケット対象へ置かれた子）が、親の到着で
# 実 DOM 要素ごと子コンテナへ付け替わる際に、集約バケットの帳簿（count/leafEls/表示件数）からも
# 正しく取り除かれることを3つの到着順で固定する（順序が違うと発火するコードパスが変わる）。

# 順序A: child(P) → P → 兄弟×2（親到着時点でバケットは1件だけ＝取り除くと0件になり丸ごと削除。
# 残り2件は新規バケットとして始まり、3件に届かないため集約は発生しない）。
V2_BUCKET_REPARENT_ORDER_A_TRACE = [
    {"type": "node", "id": "child-a", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「A」", "status": "done", "parent_id": "plan-a"},
    {"type": "node", "id": "plan-a", "kind": "think", "label": "進め方を計画",
     "detail": "下調べ役に任せます", "status": "done"},
    {"type": "node", "id": "sib-a1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「B」", "status": "done"},
    {"type": "node", "id": "sib-a2", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「C」", "status": "done"},
]

# 順序B: child(P) → 兄弟1 → P → 兄弟2 → 兄弟3（親到着時点でバケットはまだ集約前・2件中の1件を
# 取り除く＝leafEls から途中要素を splice する経路。残った1件から後で3件目に届いて正しく集約する）。
V2_BUCKET_REPARENT_ORDER_B_TRACE = [
    {"type": "node", "id": "child-b", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「A」", "status": "done", "parent_id": "plan-b"},
    {"type": "node", "id": "sib-b1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「B」", "status": "done"},
    {"type": "node", "id": "plan-b", "kind": "think", "label": "進め方を計画",
     "detail": "下調べ役に任せます", "status": "done"},
    {"type": "node", "id": "sib-b2", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「C」", "status": "done"},
    {"type": "node", "id": "sib-b3", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「D」", "status": "done"},
]

# 順序C: child(P) → 兄弟×2（この時点で3件に達し集約枠が既に出来ている）→ P → 兄弟3件目。
# 親到着で集約枠から child を取り除き、残り件数が AGG_MIN_RUN(3) 未満になるため集約枠自体を
# 解体して個別2件表示へ戻す経路（枠を残したまま「×2」で居座らせない）。その後届く兄弟3件目で
# 件数が再び3件に達し、新しく集約枠を作り直す（「×3」へ再集約）。
V2_BUCKET_REPARENT_ORDER_C_TRACE = [
    {"type": "node", "id": "child-c", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「A」", "status": "done", "parent_id": "plan-c"},
    {"type": "node", "id": "sib-c1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「B」", "status": "done"},
    {"type": "node", "id": "sib-c2", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「C」", "status": "done"},
    {"type": "node", "id": "plan-c", "kind": "think", "label": "進め方を計画",
     "detail": "下調べ役に任せます", "status": "done"},
    # 親到着で child が集約枠から取り除かれ、枠が解体されて個別2件表示（B・C）へ戻った*後*に、
    # 同種の4件目（実質バケット内では3件目）が届く——件数が再び AGG_MIN_RUN(3) に達し、
    # 新しく集約枠を作り直す（「×3」へ再集約）。
    {"type": "node", "id": "sib-c3", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「D」", "status": "done"},
]

# child(K,P) → 別種ノードX（バケット対象外）→ 兄弟B(K) → 兄弟C(K)（この時点で3件集約）→ P の順序。
# 親到着で集約枠が解体される時、残った兄弟（B・C）を「枠の旧位置へまとめて insertBefore」すると、
# 枠の外側に挟まっていた別種ノードXとの到着順が壊れる（本来 X,B,C,P の順であるべきところ
# B,C,X,P になる）。各要素が自分の到着順（_seq）が指す位置へ個別に戻ることを固定する。
V2_BUCKET_DISMANTLE_PRESERVES_ARRIVAL_ORDER_TRACE = [
    {"type": "node", "id": "child-d", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「A」", "status": "done", "parent_id": "plan-d"},
    {"type": "node", "id": "mid-d", "kind": "think", "label": "念のため確認",
     "detail": "他に手がかりが無いか探します", "status": "done"},
    {"type": "node", "id": "sib-d1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「B」", "status": "done"},
    {"type": "node", "id": "sib-d2", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「C」", "status": "done"},
    {"type": "node", "id": "plan-d", "kind": "think", "label": "進め方を計画",
     "detail": "下調べ役に任せます", "status": "done"},
]

# child(K,P) → 別種ノードX → 兄弟B(K) → 兄弟C(K)（この時点で3件集約）→ 兄弟D(K)（4件目・
# 枠は解体されず存続）→ P の順序。親到着で枠内の最古参（child）が取り除かれても枠自体は
# 存続する（残り3件で AGG_MIN_RUN を満たすため）——このとき枠の到着順・DOM 位置が
# 取り除かれた最古参のままだと、枠より後・X より前という誤った位置に取り残される
# （本来 X, 枠(B・C・D), P の順であるべきところ 枠, X, P になる）。
V2_BUCKET_SURVIVING_FRAME_REPOSITIONS_ON_DETACH_TRACE = [
    {"type": "node", "id": "child-e", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「A」", "status": "done", "parent_id": "plan-e"},
    {"type": "node", "id": "mid-e", "kind": "think", "label": "念のため確認",
     "detail": "他に手がかりが無いか探します", "status": "done"},
    {"type": "node", "id": "sib-e1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「B」", "status": "done"},
    {"type": "node", "id": "sib-e2", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「C」", "status": "done"},
    {"type": "node", "id": "sib-e3", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「D」", "status": "done"},
    {"type": "node", "id": "plan-e", "kind": "think", "label": "進め方を計画",
     "detail": "下調べ役に任せます", "status": "done"},
]

# child(K,P) → 兄弟B(K) → サブエージェント レーン開始 → 兄弟C(K)（この時点で3件集約・解体対象）
# → P の順序。レーン直下に実コンテンツとして置かれる `.fagent`（サブエージェントのレーン枠）に
# 到着順が刻まれていないと、集約枠の解体時の兄弟位置比較から漏れる（本来 B, レーン, C, P の
# 順であるべきところ レーン, B, C, P になる）。
V2_BUCKET_SURVIVES_SUBAGENT_LANE_INTERLEAVED_TRACE = [
    {"type": "node", "id": "child-f", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「A」", "status": "done", "parent_id": "plan-f"},
    {"type": "node", "id": "sib-f1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「B」", "status": "done"},
    {"type": "node", "id": "sub-f-start", "kind": "think", "label": "下調べ役に任せる",
     "detail": "qwen2.5 が資料を探して読みます（回答はこの後メインのAIが作ります）",
     "status": "done", "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
    {"type": "node", "id": "sib-f2", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「C」", "status": "done"},
    {"type": "node", "id": "plan-f", "kind": "think", "label": "進め方を計画",
     "detail": "下調べ役に任せます", "status": "done"},
]

# trace_version=2 のサブエージェント レーン e2e 用。agent_run_id/metrics.provider・model・
# is_local・name/event_type/evidence_ids は sherpa/exec_event.py・
# sherpa/providers/base.py（ハイブリッド下調べ役の `_sub_agent_metrics`/`_sub_agent_completed_node`）
# が実際に組む shape と同じ。`is_local`/`name` はサーバの権威ある判定（`agent_constructs.is_local`）・
# 表示名（下調べ役の "name"）をそのまま模す＝フロントは推測しない契約。
# 「資料を検索（語句そのまま）」を3件並べて集約表示（GREP×N 相当）の閾値（AGG_MIN_RUN=3）に届かせる。
V2_LANE_TRACE = [
    # 計画ノードの detail は表示名（「下調べ役」）のみを載せる（内部 slug "researcher" を
    # 直接出さない・providers/base.py::_agentic_run_plan の
    # `names = "・".join(s.get("name") or s["profile_id"] for s in chosen_subs)` と同じ規律）。
    {"type": "node", "id": "plan", "kind": "think", "label": "進め方を計画",
     "detail": "下調べ役に任せます", "status": "done", "event_type": "plan_created"},
    {"type": "node", "id": "search-helper", "kind": "think", "label": "下調べ役に任せる",
     "detail": "qwen2.5 が資料を探して読みます（回答はこの後メインのAIが作ります）",
     "status": "done", "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
    {"type": "node", "id": "sub:researcher:1:grep-1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「消費税率」", "status": "done", "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
    {"type": "node", "id": "sub:researcher:1:grep-2", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「税率 改定」", "status": "done", "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
    {"type": "node", "id": "sub:researcher:1:grep-3", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「TAX-RATE」", "status": "done", "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
    {"type": "node", "id": "sub:researcher:1:read-1", "kind": "tool", "label": "該当箇所を精読",
     "detail": "税計算仕様書.md 付近", "status": "done", "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
    {"type": "node", "id": "sub:researcher:1:eval-1", "kind": "evaluation", "label": "調査状況を評価",
     "detail": "十分な根拠が集まりました", "status": "done", "event_type": "evaluation_completed",
     "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
    # `_sub_agent_completed_node`: サブループ自身の完了合図。
    {"type": "node", "id": "sub:researcher:1:completed", "kind": "agent", "label": "下調べ役が完了しました",
     "detail": "", "status": "done", "event_type": "agent_completed", "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
    {"type": "node", "id": "evidence-committed", "kind": "evidence", "label": "根拠を確定",
     "detail": "2 件の根拠を機械検証済みとして確定しました", "status": "done",
     "event_type": "evidence_committed", "evidence_ids": ["ev-1", "ev-2"]},
]
V2_LANE_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                  "data": {**IMPACT_ANSWER["data"],
                          "evidence_packet": {"stop_reason": "no_tool_calls"}},   # →「自然終了」
                  "usage": {"provider": "openai", "model": "gpt-5.5",
                           "input_tokens": 900, "output_tokens": 120,
                           "cached_input_tokens": 0, "reasoning_output_tokens": 0, "is_local": "cloud"},
                  # `usage_sub.profile` は実際のサーバ（providers/base.py）が
                  # `sub.get("name") or profile_id` で組む値と同じく表示名を使う
                  # （内部 slug "search-helper-openai" を直接出さない）。
                  "usage_sub": {"provider": "ollama", "model": "qwen2.5", "input_tokens": 300,
                               "output_tokens": 40, "cached_input_tokens": 0,
                               "reasoning_output_tokens": 0, "is_local": "local", "profile": "下調べ役"}}

# 下調べ役 OFF（サブレーン無し）の trace_version=2 会話。「実行の分担」サマリが
# 「すべてクラウド AI が担当しました」に縮退することを固定する（利用者決定 2026-08-28）。
V2_NOSUB_TRACE = [
    {"type": "node", "id": "understand", "kind": "think", "label": "質問を理解",
     "detail": "内容を把握しました", "status": "done"},
    {"type": "node", "id": "tool-graph", "kind": "tool", "label": "関係グラフを照会",
     "detail": "「消費税率」", "status": "done"},
]
V2_NOSUB_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                   "data": {**IMPACT_ANSWER["data"],
                           "evidence_packet": {"stop_reason": "no_tool_calls"}},
                   "usage": {"provider": "openai", "model": "gpt-5.5",
                            "input_tokens": 400, "output_tokens": 80,
                            "cached_input_tokens": 0, "reasoning_output_tokens": 0, "is_local": "cloud"}}

# Codex(Ollama) 構成（`answer.usage.provider == "codex"`）の回帰用。Codex は常にこの provider
# 文字列を名乗るため、`is_local` をサーバが明示しないとフロントは接続先を判定できない——
# 実際のサーバ判定（`_usage_from_turn_completed`→`agent_constructs.is_local("codex", ...)`）が
# 返す形どおり `is_local: "local"` を明示したフィクスチャにする。
V2_CODEX_OLLAMA_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                          "data": {**IMPACT_ANSWER["data"],
                                  "evidence_packet": {"stop_reason": "no_tool_calls"}},
                          "usage": {"provider": "codex", "model": "qwen2.5",
                                   "input_tokens": 500, "output_tokens": 60,
                                   "cached_input_tokens": 0, "reasoning_output_tokens": 0, "is_local": "local"}}

# usage 自体が無い回答（旧メッセージ・heuristic 相当）の回帰用（誤断定しない）。
# 「担当不明」を出し、「すべてローカル」等へ誤って決め打たないことを固定する。
V2_NOUSAGE_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                     "data": {**IMPACT_ANSWER["data"],
                             "evidence_packet": {"stop_reason": "no_tool_calls"}}}

# 評価フェーズが「根拠不足」で打ち切った終了理由（`evaluation_blocked`）→
# 「根拠不足で中断」の平文固定の回帰用。
V2_BLOCKED_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                     "data": {**IMPACT_ANSWER["data"],
                             "evidence_packet": {"stop_reason": "evaluation_blocked"}},
                     "usage": {"provider": "openai", "model": "gpt-5.5",
                              "input_tokens": 300, "output_tokens": 40,
                              "cached_input_tokens": 0, "reasoning_output_tokens": 0, "is_local": "cloud"}}

# ターン上限到達（`turns_exhausted`）→「調査の上限に到達」の平文固定の回帰用
# （evidence_packet.stop_reason だけを唯一の根拠にする契約）。
V2_BUDGET_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                    "data": {**IMPACT_ANSWER["data"],
                            "evidence_packet": {"stop_reason": "turns_exhausted"}},
                    "usage": {"provider": "openai", "model": "gpt-5.5",
                             "input_tokens": 300, "output_tokens": 40,
                             "cached_input_tokens": 0, "reasoning_output_tokens": 0, "is_local": "cloud"}}

# 道具（tool）の1ターンあたり呼び出し上限に到達（`tools_per_turn_exceeded`・agentic_search.py が
# 実際に設定する値）→「調べる操作の回数の上限に到達」の平文固定の回帰用。
V2_TOOLS_LIMIT_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                         "data": {**IMPACT_ANSWER["data"],
                                 "evidence_packet": {"stop_reason": "tools_per_turn_exceeded"}},
                         "usage": {"provider": "openai", "model": "gpt-5.5",
                                  "input_tokens": 300, "output_tokens": 40,
                                  "cached_input_tokens": 0, "reasoning_output_tokens": 0, "is_local": "cloud"}}

# 出力上限で打ち切られた（`truncated`・agentic_search.py が finish_reason="length"/"max_tokens"/
# "MAX_TOKENS" から実際に設定する値）→「出力上限で途中終了」の平文固定の回帰用。
# 従来は自然終了と同じ "no_tool_calls" に丸められ「自然終了」と誤って表示されていた。
V2_TRUNCATED_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                       "data": {**IMPACT_ANSWER["data"],
                               "evidence_packet": {"stop_reason": "truncated"}},
                       "usage": {"provider": "openai", "model": "gpt-5.5",
                                "input_tokens": 300, "output_tokens": 40,
                                "cached_input_tokens": 0, "reasoning_output_tokens": 0, "is_local": "cloud"}}

# 内容フィルタで打ち切られた（`content_filtered`・agentic_search.py が finish_reason=
# "content_filter"/"SAFETY" から実際に設定する値）→「内容の制限で終了」の平文固定の回帰用。
V2_CONTENT_FILTERED_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                              "data": {**IMPACT_ANSWER["data"],
                                      "evidence_packet": {"stop_reason": "content_filtered"}},
                              "usage": {"provider": "openai", "model": "gpt-5.5",
                                       "input_tokens": 300, "output_tokens": 40,
                                       "cached_input_tokens": 0, "reasoning_output_tokens": 0,
                                       "is_local": "cloud"}}

# 安全上の理由で回答を控えた（`refusal`・agentic_search.py が実際に設定する値）→
# 「AI が回答を控えた」の平文固定の回帰用。
V2_REFUSAL_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                     "data": {**IMPACT_ANSWER["data"],
                             "evidence_packet": {"stop_reason": "refusal"}},
                     "usage": {"provider": "openai", "model": "gpt-5.5",
                              "input_tokens": 300, "output_tokens": 40,
                              "cached_input_tokens": 0, "reasoning_output_tokens": 0, "is_local": "cloud"}}

# 対応表に無い未知の stop_reason（将来の新しい値・壊れたデータ等）→「終了理由を確認できませんでした」
# へ誠実に落ち、かつ回答まで到達した経路（evidence_packet 経由）は既知/未知を問わず「中断」扱いに
# しないことの回帰用（未知＝不明であって失敗ではない）。
V2_UNKNOWN_STOP_REASON_ANSWER = {**IMPACT_ANSWER, "trace_version": 2,
                                 "data": {**IMPACT_ANSWER["data"],
                                         "evidence_packet": {"stop_reason": "future_unknown_reason"}},
                                 "usage": {"provider": "openai", "model": "gpt-5.5",
                                          "input_tokens": 300, "output_tokens": 40,
                                          "cached_input_tokens": 0, "reasoning_output_tokens": 0,
                                          "is_local": "cloud"}}

# 上と対で使う trace: レーンが `agent_completed` に到達せず `active` のまま answer を迎える
# （`trace: []` だとレーン自体が無く「aborted にならない」を検証できないため）。
V2_UNKNOWN_STOP_REASON_TRACE = [
    {"type": "node", "id": "search-helper", "kind": "think", "label": "下調べ役に任せる",
     "detail": "qwen2.5 が資料を探して読みます", "status": "done", "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
    {"type": "node", "id": "sub:researcher:1:grep-1", "kind": "tool", "label": "資料を検索（語句そのまま）",
     "detail": "「消費税率」", "status": "active", "agent_run_id": "sub:researcher:1",
     "metrics": {"provider": "ollama", "model": "qwen2.5", "is_local": "local", "name": "下調べ役"}},
]
