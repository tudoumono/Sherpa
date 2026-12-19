from __future__ import annotations

from mock_http import (
    UNHANDLED,
    _json,
)
from mock_traces import (
    ANSWER_TRACE,
    IMPACT_ANSWER,
    PLAN_ANSWER,
    PLAN_TRACE,
    V2_LANE_ANSWER,
    V2_LANE_TRACE,
)


def _history(route, cid_str):
    if cid_str == "102":
        # RV再検証 HIGH#1 回帰: clarify/停止等で assistant 応答が無い user-only ターンが
        # 積み上げから消えないこと（1件目のユーザー発言には応答が無い）。
        return _json(route, {"conversation": {"id": 102, "title": "clarify入り会話", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "それ、直して",
                                  "created_at": "2026-07-01T08:40:00+00:00"},
                                 {"role": "user", "content": "消費税率の変更点を直して",
                                  "created_at": "2026-07-01T08:41:00+00:00"},
                                 {"role": "assistant", "answer": IMPACT_ANSWER, "trace": ANSWER_TRACE,
                                  "created_at": "2026-07-01T08:41:20+00:00"},
                             ]})
    if cid_str == "103":
        # RV再検証 HIGH#2 回帰: 自分の会話は全ターン trace 無しでも積み上げる
        # （「（記録なし）」の積み上げ・placeholder のままにしない）。
        return _json(route, {"conversation": {"id": 103, "title": "記録なし会話", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "こんにちは",
                                  "created_at": "2026-07-01T08:30:00+00:00"},
                                 {"role": "assistant", "answer": IMPACT_ANSWER, "trace": None,
                                  "created_at": "2026-07-01T08:30:10+00:00"},
                             ]})
    if cid_str == "104":
        # 受領共有: trace を返さない既存 posture。右ペインは既定のプレースホルダのまま
        # （積み上げを描画しない）。
        return _json(route, {"conversation": {"id": 104, "title": "共有された障害調査",
                                               "origin": "received_share", "version": "v1",
                                               "read_only": True,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "原因は？",
                                  "created_at": "2026-07-01T08:20:00+00:00"},
                                 {"role": "assistant", "answer": IMPACT_ANSWER, "trace": None,
                                  "created_at": "2026-07-01T08:20:10+00:00"},
                             ]})
    if cid_str == "108":
        # RV Med（Codex 2026-07-07）: sanitized 共有側の確認カードは store 側で
        # answer={"lens":"clarify"}（question 無し）に縮退する。受領共有 origin でも
        # chat.js のプレースホルダ分岐（「（確認のやり取り）」）に入り、空白/崩れ表示にならない。
        return _json(route, {"conversation": {"id": 108, "title": "共有用（サニタイズ済み会話）",
                                               "origin": "received_share", "version": "v1",
                                               "read_only": True,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "税率を変えたら夜間バッチが落ちる？",
                                  "created_at": "2026-07-01T09:40:00+00:00"},
                                 {"role": "assistant", "content": "どの調べ方をしますか？",
                                  "answer": {"lens": "clarify"}, "trace": None,
                                  "created_at": "2026-07-01T09:40:05+00:00"},
                             ]})
    return UNHANDLED


def _cards(route, cid_str):
    if cid_str == "105":
        # UIフィードバック（2026-07-03・AI回答のMarkdown表示）: 履歴ロードでも太字/コード/
        # リスト/コードブロックがMD整形され、XSS注入はエスケープされたまま残ることの回帰用。
        md_answer = {**IMPACT_ANSWER, "headline": (
            "**結論**\n"
            "- `list_docs` で確認\n"
            "- 対象は **6件**\n"
            "```\npath_prefix=4期更改\n```\n"
            "<img src=x onerror=alert(1)> と [link](javascript:alert(1)) は無害\n"
            # RV LOW（2026-07-03）: code fence 内からの </pre> 脱出と、esc() 済み実体の再解釈も固定。
            "```\n</code></pre><img src=x onerror=window.__xss=1>\n```\n"
            "&lt;img src=x onerror=window.__xss=2&gt; と &amp;amp; はそのまま見える")}
        return _json(route, {"conversation": {"id": 105, "title": "MD表示確認", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "4期更改資料はどのくらいある？",
                                  "created_at": "2026-07-01T09:10:00+00:00"},
                                 {"role": "assistant", "answer": md_answer, "trace": ANSWER_TRACE,
                                  "created_at": "2026-07-01T09:10:20+00:00"},
                             ]})
    if cid_str == "106":
        # P1-c（Codex 強化計画 Phase1）: 履歴ロードでも「作成したファイル」カードが
        # 表示されること（answer JSONB 保存経由の再現・ライブ SSE を経由しない）。
        author_answer = {
            "lens": "author", "headline": "消費税率の一覧をExcelにまとめました。",
            "route": {"path": ["文書を検索", "資料を作成"]}, "summary": {"total": 1},
            "scope": {"world": "w1", "scope_paths": [], "source": "all"},
            "data": {"citations": [{"doc_id": "4期/02_設計/01_基本設計/税計算仕様書.md",
                                    "quote": "消費税率は10%", "span": [3, 3]}]},
            "sources": [{"doc_id": "4期/02_設計/01_基本設計/税計算仕様書.md",
                        "download_url": "/documents/download?world=w1&rel=x"}],
            "created_files": [{"name": "消費税率一覧.xlsx",
                               "download_url": "/workspace/files/501/download"}],
        }
        return _json(route, {"conversation": {"id": 106, "title": "資料作成の履歴", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税率の一覧をExcelにまとめて",
                                  "created_at": "2026-07-01T09:20:00+00:00"},
                                 {"role": "assistant", "answer": author_answer, "trace": ANSWER_TRACE,
                                  "created_at": "2026-07-01T09:20:20+00:00"},
                             ]})
    if cid_str == "107":
        # S1（ask_user-improvements.md）: 保存された確認カード（answer.question）の履歴復元。
        # 1つ目の確認は回答済み（それ以降の user に同じ「確認ID:」がある＝選択内容つき・disabled）、
        # 2つ目の確認は未回答（最新＝操作可能のまま）。
        q1 = {"interaction_id": "ask-aaa111", "mode": "single", "prompt": "どの調べ方をしますか？",
              "options": [{"id": "impact", "label": "影響範囲", "description": "変更の波及を調べる"},
                          {"id": "qa", "label": "仕様・内容", "description": "資料を検索する"}],
              "allow_free_text": False, "original_message": "税率を変えたい"}
        q2 = {"interaction_id": "ask-bbb222", "mode": "single", "prompt": "どの範囲で調べますか？",
              "options": [{"id": "all", "label": "全体", "description": ""},
                          {"id": "sub", "label": "この部分だけ", "description": ""}],
              "allow_free_text": True, "original_message": "範囲を絞りたい"}
        return _json(route, {"conversation": {"id": 107, "title": "確認カード復元の確認", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "税率を変えたい",
                                  "created_at": "2026-07-01T10:00:00+00:00"},
                                 {"role": "assistant", "answer": {"lens": "clarify", "question": q1},
                                  "trace": ANSWER_TRACE, "created_at": "2026-07-01T10:00:05+00:00"},
                                 # 回答（[data-ask-submit] が組み立てる整形文＝確認ID を含む）。
                                 {"role": "user",
                                  "content": "確認事項: どの調べ方をしますか？\n確認ID: ask-aaa111\n選択: 影響範囲\n元の依頼: 税率を変えたい",
                                  "created_at": "2026-07-01T10:00:30+00:00"},
                                 {"role": "assistant", "answer": IMPACT_ANSWER, "trace": ANSWER_TRACE,
                                  "created_at": "2026-07-01T10:00:40+00:00"},
                                 {"role": "user", "content": "範囲を絞りたい",
                                  "created_at": "2026-07-01T10:01:00+00:00"},
                                 {"role": "assistant", "answer": {"lens": "clarify", "question": q2},
                                  "trace": ANSWER_TRACE, "created_at": "2026-07-01T10:01:05+00:00"},
                             ]})
    return UNHANDLED


def _plans(route, cid_str):
    if cid_str == "109":
        # S4-e: 保存済みターンの再描画＝計画ノード（id="plan"）＋名前空間化ノード
        # （sub:{profile_id}:）を含む trace の復元と、usage_subs（プロファイル別内訳）の
        # additive 表示を固定する（PLAN_TRACE/PLAN_ANSWER 参照）。
        return _json(route, {"conversation": {"id": 109, "title": "計画付き調査の履歴", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税率を変えたい",
                                  "created_at": "2026-07-01T11:00:00+00:00"},
                                 {"role": "assistant", "answer": PLAN_ANSWER, "trace": PLAN_TRACE,
                                  "created_at": "2026-07-01T11:00:20+00:00"},
                             ]})
    if cid_str == "110":
        # EXT-2/EV-0（拡張設計 §4.4）: 書き出し（menus.js::_answerLines）の根拠/参考2区分を
        # 固定する（test_export_menu_txt_and_md_split_grounded_and_reference_sources 参照）。
        # exportChat() は GET /conversations/{cid} から再取得したメッセージを書き出すため、
        # ライブ SSE と同じ answer 形（sources_verified 付き）をここでも返す必要がある。
        ev0_answer = {
            "lens": "qa", "headline": "確認しました。",
            "route": {"path": ["文書を検索"]}, "summary": {"total": 1},
            "scope": {"world": "w1", "scope_paths": [], "source": "all"},
            "data": {"citations": [{"doc_id": "4期/02_設計/01_基本設計/税計算仕様書.md",
                                    "quote": "消費税率は10%", "span": [3, 3]}]},
            "sources": [
                {"doc_id": "4期/02_設計/01_基本設計/税計算仕様書.md",
                 "download_url": "/documents/download?world=w1&rel=x"},
                {"doc_id": "参考資料.md", "download_url": "/documents/download?world=w1&rel=y"},
            ],
            "sources_verified": ["4期/02_設計/01_基本設計/税計算仕様書.md"],
        }
        return _json(route, {"conversation": {"id": 110, "title": "書き出し2区分確認", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税率は?",
                                  "created_at": "2026-07-01T12:00:00+00:00"},
                                 {"role": "assistant", "answer": ev0_answer, "trace": None,
                                  "created_at": "2026-07-01T12:00:10+00:00"},
                             ]})
    if cid_str == "111":
        # EXT-4（拡張設計 §10）: trace_version=2 の保存済みターンを、ライブ時と同じ階層描画
        # （サブエージェント レーン・集約・「実行の分担」サマリ）で復元できることを固定する
        # （render.js の TraceTreeV2 をストリーミングと共通で使う契約）。
        return _json(route, {"conversation": {"id": 111, "title": "階層表示の履歴", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税率を変えたい",
                                  "created_at": "2026-08-28T11:00:00+00:00"},
                                 {"role": "assistant", "answer": V2_LANE_ANSWER, "trace": V2_LANE_TRACE,
                                  "created_at": "2026-08-28T11:00:20+00:00"},
                             ]})
    return UNHANDLED


def _methods(route, cid_str):
    if cid_str == "112":
        # SC-6b（調べ方ブロック §4.3・裁定4）: `lens_source=="explicit"` のときだけ調べ方を
        # 復元し、探す対象（layer）は無条件に復元する（会話を開き直した時の右ペイン反映）。
        explicit_answer = {**IMPACT_ANSWER, "lens": "impact",
                           "scope": {"world": "w1", "scope_paths": [], "source": "all",
                                     "layer": "docs", "layer_applied": False,
                                     "lens_source": "explicit"}}
        return _json(route, {"conversation": {"id": 112, "title": "調べ方を明示した会話", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税率を変えたい",
                                  "created_at": "2026-08-29T10:00:00+00:00"},
                                 {"role": "assistant", "answer": explicit_answer, "trace": None,
                                  "created_at": "2026-08-29T10:00:10+00:00"},
                             ]})
    if cid_str == "113":
        # 同・調べ方が自動判定（lens_source omitted/"auto"）のときは調べ方を「自動」に戻す
        # （直前ターンの明示扱いにしない）が、探す対象（layer）は復元する。
        auto_answer = {**IMPACT_ANSWER, "lens": "qa",
                      "scope": {"world": "w1", "scope_paths": [], "source": "all",
                                "layer": "code", "layer_applied": True}}
        return _json(route, {"conversation": {"id": 113, "title": "調べ方は自動の会話", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税の仕様は？",
                                  "created_at": "2026-08-29T10:10:00+00:00"},
                                 {"role": "assistant", "answer": auto_answer, "trace": None,
                                  "created_at": "2026-08-29T10:10:10+00:00"},
                             ]})
    if cid_str == "114":
        # WEB-1: 直近回答の scope.web_search を復元する（頭脳が Codex＋管理者
        # 許可のときだけ表示される行のため、settings= で eligibility を揃えたテストが使う）。
        web_search_answer = {**IMPACT_ANSWER, "lens": "qa",
                             "scope": {"world": "w1", "scope_paths": [], "source": "all",
                                       "layer": "both", "web_search": True}}
        return _json(route, {"conversation": {"id": 114, "title": "Web検索ONの会話", "origin": "own",
                                               "version": "v1", "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税の最新の解説は？",
                                  "created_at": "2026-08-31T10:00:00+00:00"},
                                 {"role": "assistant", "answer": web_search_answer, "trace": None,
                                  "created_at": "2026-08-31T10:00:10+00:00"},
                             ]})
    if cid_str == "115":
        # SC-6c（調べる深さ・調べ方ブロック §3.2・§4.3）: 範囲/探す対象と同じく
        # scope.depth_profile を無条件に復元する（明示指定のときだけ復元する lens とは違う）。
        # duration_ms（LOG-1a）と合わせて回答ヘッダの「調べる深さ: 深く・所要 N分N秒」表示も
        # このフィクスチャで固定する（252000ms=4分12秒）。
        depth_answer = {**IMPACT_ANSWER, "lens": "qa", "duration_ms": 252000,
                       "scope": {"world": "w1", "scope_paths": [], "source": "all",
                                 "layer": "both", "depth_profile": "deep"}}
        return _json(route, {"conversation": {"id": 115, "title": "調べる深さを深くした会話",
                                               "origin": "own", "version": "v1",
                                               "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税率を変えたい",
                                  "created_at": "2026-08-31T11:00:00+00:00"},
                                 {"role": "assistant", "answer": depth_answer, "trace": None,
                                  "created_at": "2026-08-31T11:00:10+00:00"},
                             ]})
    return UNHANDLED


def _answers(route, cid_str):
    if cid_str == "116":
        # SC-6e（検索経路トグル・調べ方ブロック §3.6）: scope.tools を無条件に復元する
        # （範囲/探す対象/調べる深さと同じ・欠落=全ON）。
        tools_answer = {**IMPACT_ANSWER, "lens": "qa",
                       "scope": {"world": "w1", "scope_paths": [], "source": "all",
                                 "layer": "both",
                                 "tools": {"grep": False, "fulltext": True, "graph": True}}}
        return _json(route, {"conversation": {"id": 116, "title": "検索経路を絞った会話",
                                               "origin": "own", "version": "v1",
                                               "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税率を変えたい",
                                  "created_at": "2026-09-01T11:00:00+00:00"},
                                 {"role": "assistant", "answer": tools_answer, "trace": None,
                                  "created_at": "2026-09-01T11:00:10+00:00"},
                             ]})
    if cid_str == "119":
        # S4: グラフ縮退の troubleshoot（原因候補が無く qa 相当の下地＝citations だけ）。
        degraded_trouble = {
            "lens": "troubleshoot",
            "headline": "関係のつながりをたどる検索に接続できなかったため、資料とソースを直接調べた結果で回答します。\n\n夜間バッチの停止は TAXCALC の異常終了が原因の可能性があります。",
            "route": {"path": ["文書を検索"]}, "summary": {"total": 1},
            "scope": {"world": "w1", "scope_paths": [], "source": "all", "layer": "both"},
            "data": {"type": "qa", "citations": [
                {"doc_id": "4期/03_開発/01_ソース/TAXCALC.cbl", "span": [10, 12],
                 "quote": "ABEND-CODE 0C7"}]},
            "sources": [],
        }
        return _json(route, {"conversation": {"id": 119, "title": "グラフ不調で縮退した会話",
                                               "origin": "own", "version": "v1",
                                               "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "夜間バッチが止まる",
                                  "created_at": "2026-09-19T12:00:00+00:00"},
                                 {"role": "assistant", "answer": degraded_trouble, "trace": None,
                                  "created_at": "2026-09-19T12:00:10+00:00"},
                             ]})
    if cid_str == "118":
        # S4（裁定⑦）: 明示状態（利用者が実際に切り替えた軸）を会話メタへ保存した会話。
        # `tools` は grep OFF だが、触ったのは grep だけ＝graph は「既定のまま ON」。
        explicit_answer = {**IMPACT_ANSWER, "lens": "qa",
                          "scope": {"world": "w1", "scope_paths": [], "source": "all",
                                    "layer": "both",
                                    "tools": {"grep": False, "fulltext": True, "graph": True},
                                    "tools_explicit": ["grep"]}}
        return _json(route, {"conversation": {"id": 118, "title": "検索経路を1軸だけ操作した会話",
                                               "origin": "own", "version": "v1",
                                               "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "消費税率を変えたい",
                                  "created_at": "2026-09-19T11:00:00+00:00"},
                                 {"role": "assistant", "answer": explicit_answer, "trace": None,
                                  "created_at": "2026-09-19T11:00:10+00:00"},
                             ]})
    if cid_str == "117":
        # 範囲パネルの折りたたみツリー化（実環境指摘 2026-09-02）: 深い階層（SCOPES の
        # "4期/03_開発/01_ソース"）を選択済みの会話を開き直しても、祖先が自動展開されて
        # 選択行が見える（データ自体は既存の scope.source=="explicit" 復元と同じ経路）。
        deep_scope_answer = {**IMPACT_ANSWER, "lens": "qa",
                             "scope": {"world": "w1", "scope_paths": ["4期/03_開発/01_ソース"],
                                       "source": "explicit", "layer": "both"}}
        return _json(route, {"conversation": {"id": 117, "title": "深い範囲を選んだ会話",
                                               "origin": "own", "version": "v1",
                                               "read_only": False,
                                               "contains_personal_workspace": False},
                             "messages": [
                                 {"role": "user", "content": "TAXCALCの実装を確認したい",
                                  "created_at": "2026-09-02T10:00:00+00:00"},
                                 {"role": "assistant", "answer": deep_scope_answer, "trace": None,
                                  "created_at": "2026-09-02T10:00:10+00:00"},
                             ]})
    return UNHANDLED


def _default_conversation(route):
    # 既定（101）: UIフィードバック（2026-07-03）積み上げ表示の回帰用に3ターン
    # （記録なし→trace有→trace有＝最新）。
    return _json(route, {"conversation": {"id": 101, "title": "消費税率の相談", "origin": "own",
                                         "version": "v1", "read_only": False,
                                         "contains_personal_workspace": False},
                         "messages": [
                             {"role": "user", "content": "消費税率を変えたい",
                              "created_at": "2026-07-01T08:50:00+00:00"},
                             {"role": "assistant", "answer": IMPACT_ANSWER, "trace": None,
                              "created_at": "2026-07-01T08:50:30+00:00"},
                             {"role": "user", "content": "対象範囲はどこまでですか？",
                              "created_at": "2026-07-01T08:55:00+00:00"},
                             {"role": "assistant", "answer": IMPACT_ANSWER, "trace": ANSWER_TRACE,
                              "created_at": "2026-07-01T08:55:20+00:00"},
                             {"role": "user", "content": "影響はどこまで及びますか？",
                              "created_at": "2026-07-01T09:00:00+00:00"},
                             {"role": "assistant", "answer": IMPACT_ANSWER, "trace": ANSWER_TRACE,
                              "created_at": "2026-07-01T09:00:20+00:00"},
                         ]})
