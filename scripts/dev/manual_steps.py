"""手順書の操作箇所を製品画面で示す。撮影時だけ枠を重ねる。"""
from __future__ import annotations

from copy import deepcopy


def _admin(page):
    from test_admin_console_ui import _install_console

    _install_console(page)
    local = "http://localhost:11434"
    config = dict(cloud_endpoint={"kind": "openai", "base_url": "https://api.openai.com/v1", "assignable": True},
                  revision="sample", indices=[], uses=[], image={"openai": True, "ollama": True}, chat_default=[local, "sample-standard"],
                  checks={local: {"sample-standard": "ok"}},
                  ops_status=dict(kind="ollama", host="localhost:11434", model="sample-standard",
                                  external=False, approved=False, available=True, reason=""),
                  connections={local: {"name": "社内", "models": [
                      dict(name="sample-standard", label="標準", description="仕様や資料、コードの確認に",
                           chat=True, audience="all"),
                      dict(name="sample-fast", label="手早く", description="用語の意味を確認するときに",
                           chat=True, audience="all")]}})
    page.route("**/admin/ai", lambda r: r.fulfill(json=config))


def _feedback(page):
    from test_feedback_answer_kinds_ui import _fulfill, _items, _summary

    _admin(page)
    page.route("**/admin/feedback/summary?**", _fulfill(_summary()))
    page.route("**/admin/feedback/items?**", _fulfill(_items()))


def _publication(page):
    _admin(page)
    shared = dict(documents=150, errors=0, missing=0, bytes=68157440, cache_bytes=1048576, status="ready")
    state = dict(world="w1", live=dict(shared, slot="A", id="one", provider="Azure OpenAI",
                                      model="sample-cloud", dimensions=512),
                 standby=dict(shared, slot="B", id="two", provider="Ollama", model="sample-local", dimensions=1024),
                 mode="important", free_bytes=85899345920, required_bytes=268435456, shared_bytes=0, changes={},
                 blocked=[], busy=False, token="confirmation")
    page.route("**/admin/publication/w1", lambda r: r.fulfill(json=state))


def _empty(page):
    _admin(page)
    page.route("**/worlds", lambda r: r.fulfill(json={"worlds": []}))


def _pick(page, choose=False):
    frame = page.frame_locator("#screen iframe")
    for selector in ["#pickbtn", "#pbody [data-cd='/mnt/c']", "#pbody [data-cd='/mnt/c/ProjectA']"]:
        frame.locator(selector).click()
    if choose:
        frame.locator("#pchoose").click()


def _files(page, search=False):
    frame = page.frame_locator("#screen iframe")
    frame.locator("#tabbtn-status").click()
    if search:
        frame.get_by_text("検索の設定と動作確認", exact=True).click()
        frame.locator("#esq").fill("消費税率")


def _recursive(page):
    _files(page)
    page.frame_locator("#screen iframe").locator("#recursive").check()


def _web(page):
    method = dict(id="c" * 64, default=True, label="標準", description="普段の調査に",
                  provider="openai", model="sample-chat", web_search=True)
    page.route("**/chat/methods", lambda r: r.fulfill(json=[method]))


def _swap(page):
    page.locator("[data-change]").first.click()
    page.locator("dialog.ai-swap select").select_option(index=1)


def _ops_model(page):
    page.locator('#screen summary:has-text("使用するモデル")').click()


def _changed_rules(page):
    _files(page)
    page.frame_locator("#screen iframe").locator("select[data-set]").first.select_option("priority")


def _user_form(page):
    frame = page.frame_locator("#screen iframe")
    frame.locator("#nu-uid").fill("sample01")
    frame.locator("#nu-name").fill("利用者 一郎")
    frame.locator("#nu-pw").fill("●" * 16)


def _admin_click(selector):
    def click(page):
        page.frame_locator("#screen iframe").locator(selector).first.click()
    return click


def _save_answer(page):
    _answer(page)
    page.click("#exportbtn")


def _open_publication(page):
    page.frame_locator("#screen iframe").locator("#tabbtn-publication").click()


def _fill(page):
    page.locator("#scopelabel", has_text="全体").wait_for()
    page.fill("#input", "消費税率を変えたい。影響は？")


def _answer(page):
    _fill(page)
    page.click("#send")
    page.locator(".ref-list a[data-dl]").first.wait_for()


def _invite(page):
    _answer(page)
    page.click("#sharebtn")
    page.locator("#share-invitees").wait_for()


def _personal(page):
    page.click("#scopebtn")
    page.click("[data-scope-all].on")
    page.click("#scopebtn")
    page.click('[data-lens="author"]')
    page.click("#personaltoggle")


def _menu(page):
    page.click("#topbar-user")


def steps(scene):
    from mock_api import SETTINGS_RESP, USER_MEMBER, _DEFAULT_STREAM_EVENTS

    events = deepcopy(_DEFAULT_STREAM_EVENTS)
    answer = events[-1]["message"]["answer"]
    answer["source_rows"] = [dict(group="回答の根拠", path=answer["sources"][0]["doc_id"], positions=["12行目"])]
    member = dict(user=USER_MEMBER, settings={**SETTINGS_RESP, "user_api_keys_allowed": True}, stream_events=events)

    def shot(name, label, target, setup=None, *, url="chat", size=(680, 300), routes=None):
        return scene(name, url+".html", label, setup=setup, is_chat=url == "chat", focus=target,
                     frame_size=size, mock_kwargs={**member, "auth_status": 401 if url == "login" else 200},
                     routes=routes, viewport=(1340, 900))

    def admin(name, label, section, target=None, *, size=(780, 390), setup=None, routes=_admin):
        return scene(name, "admin.html#"+section, label, setup=setup, focus=target or f'#sections a[href="#{section}"]',
                     frame_size=size, routes=routes, viewport=(1340, 900))

    return _member_steps(shot) + _folder_steps(admin) + _console_steps(admin, scene)


def _member_steps(shot):
    return [
        shot("10-left", "チャット履歴を開き直す", "#sideopen", lambda p: p.click("#sideclose"), size=(460, 205)),
        shot("00-right", "右側の設定を開き直す", "#rightopen", lambda p: p.click("#rightclose"), size=(530, 180)),
        shot("10-vote", "回答の評価を選ぶ", '[data-fb="down"]', _answer, size=(500, 190)),
        shot("11-web", "Web検索が使える場合の表示", "#websearchtoggle", _fill, routes=_web, size=(400, 270)),
        shot("12-delete", "削除するファイルの行を確認する", "#file-list [data-fileid]",
             url="workspace", size=(550, 255)),
        shot("00-home", "ホームから質問を始める", ".home-cta", url="home", size=(490, 190)),
        shot("00-news", "お知らせを確認する", '.section-title:has-text("お知らせ")', url="home", size=(955, 275)),
        shot("10-menu", "会話の操作を開く", ".conv-more", _answer, size=(405, 240)),
        shot("11-details", "使用するモデルの詳細", "#method-details summary", size=(400, 265)),
        shot("12-filter", "ファイル名で絞り込む", "#filter", url="workspace", size=(520, 270)),
        shot("13-theme", "配色を変える", "#themebtn", size=(420, 170)),
        shot("13-hooks", "通知先の登録を始める", "#issue-hook", lambda p: p.click("#show-hooks"),
             url="integrations", size=(600, 240)),
        shot("00-open", "上のチャットを押す", 'a[href="chat.html"]', url="home", size=(850, 185)),
        shot("00-scope", "共有資料の範囲を開く", "#scopebtn", size=(410, 440)),
        shot("00-all", "全体の選択を確認する", "[data-scope-all]", lambda p: p.click("#scopebtn"), size=(460, 340)),
        shot("00-type", "質問を入力する", "#input", _fill, size=(690, 190)),
        shot("00-send", "矢印で送る", "#send", _fill, size=(720, 185)),
        shot("00-task", "調べるを選ぶ", '[data-lens="investigate"]', size=(430, 290)),
        shot("10-history", "履歴を検索する", "#hist-search", size=(420, 290)),
        shot("10-whole", "会話全体を書き出す", "#exportbtn", _answer, size=(680, 180)),
        shot("10-new", "新しい会話を始める", "#newbtn", size=(450, 245)),
        shot("10-download", "出典の原本をダウンロードする", ".ref-list a[data-dl]", _answer, size=(700, 360)),
        shot("10-save", "回答を書き出す", '[data-export]', _answer, size=(720, 260)),
        shot("10-format", "保存形式を選ぶ", ".save-chat select", _save_answer,
             size=(540, 430)),
        shot("11-method", "調べ方を選ぶ", "#turn-method", size=(410, 420)),
        shot("11-folder", "一つのフォルダを選ぶ", '[data-scope="4期"]', lambda p: p.click("#scopebtn"), size=(450, 360)),
        shot("11-author", "作るを選ぶ", '[data-lens="author"]', size=(410, 345)),
        shot("12-login", "ユーザー名を入力する", "#username", url="login", size=(545, 515)),
        shot("12-submit", "ログインボタンを押す", "#submit", url="login", size=(530, 340)),
        shot("12-password", "パスワードを変更する", "#new-password", url="change-password", size=(520, 505)),
        shot("12-expiry", "共有期限を決める", "#share-days", _invite, size=(655, 375)),
        shot("12-share", "会話の共有を開く", "#sharebtn", _answer, size=(640, 215)),
        shot("12-invite", "招待する相手を入力する", "#share-invitees", _invite, size=(675, 565)),
        shot("12-workspace", "マイワークスペースを開く", 'a[href="workspace.html"]', url="home", size=(780, 155)),
        shot("12-upload", "ファイルを追加する", "#dropzone", url="workspace", size=(1140, 385)),
        shot("12-add", "チャットから手元の資料を追加する", "#chat-upload-btn", size=(420, 310)),
        shot("12-get", "一覧からファイルを保存する", '#file-list a[download], #file-list a[href*="download"]',
             url="workspace", size=(1070, 315)),
        shot("12-personal", "個人ファイルをオンにした状態", "#personaltoggle", _personal, size=(430, 490)),
        shot("13-font", "文字サイズを選ぶ", "#fontbtn", size=(550, 145)),
        shot("13-permission", "必要な機能に絞る", "#key-features", lambda p: p.click("#ext-key-issue-open"),
             url="integrations", size=(690, 460)),
        shot("13-user", "右上の利用者メニューを開く", "#topbar-user", url="home", size=(460, 170)),
        shot("13-password", "パスワード変更を選ぶ", "#um-changepw", _menu, url="home", size=(415, 330)),
        shot("13-integration", "外部連携を開く", "#um-integrations", _menu, url="home", size=(415, 320)),
        shot("13-issue", "キー発行の入口を確認する", "#ext-key-issue-open", url="integrations", size=(780, 310)),
    ]


def _folder_steps(admin):
    return [
        admin("20-standby", "待機中の差分を再取り込み", "folders", 'frame:[data-pub="refresh"]',
              setup=_open_publication, routes=_publication, size=(700, 255)),
        admin("20-refresh", "資料を取り込む", "folders", "frame:[data-refresh]", size=(580, 235)),
        admin("20-list", "ファイル一覧だけ更新する", "folders", "frame:[data-file-state]", size=(590, 235)),
        admin("20-rel", "ファイルの関係を確認する", "folders", "frame:#rows [data-relation]", setup=_recursive),
        admin("20-check", "置き方を点検する", "folders", "frame:#chk-btn", setup=_admin_click("#tabbtn-setup")),
        admin("22-edit", "ユーザーを編集する", "users", "frame:#user-tbody [data-edit]", size=(530, 210)),
        admin("23-rule", "検索の扱いを選ぶ", "folders", "frame:select[data-set]", setup=_changed_rules,
              size=(600, 265)),
        admin("20-folders", "登録フォルダの場所", "folders"),
        admin("20-pick", "フォルダ選択の入口", "folders", "frame:#pickbtn", routes=_empty),
        admin("20-choose", "開いたフォルダを確認する", "folders", "frame:#pchoose", setup=_pick, routes=_empty),
        admin("20-register", "選んだフォルダで取り込みを開始する", "folders", "frame:#regbtn",
              setup=lambda p: _pick(p, True), routes=_empty, size=(990, 410)),
        admin("20-filelist", "登録後にファイル一覧を開く", "folders", "frame:#tabbtn-status", setup=_files),
        admin("20-save", "ファイルごとの変更を確認する", "folders", "frame:#file-save", setup=_changed_rules),
        admin("21-open", "検索の設定と動作確認を開く", "folders",
              'frame:summary:has-text("検索の設定と動作確認")', setup=_files),
        admin("21-run", "検索語を入れて検索する", "folders", "frame:#esbtn", setup=lambda p: _files(p, True)),
        admin("20-publication", "検索データの公開タブを選ぶ", "folders", "frame:#tabbtn-publication"),
        admin("20-trial", "同じ検索語で両方を比較する", "folders", 'frame:button[value="both"]',
              setup=_open_publication, routes=_publication, size=(780, 335)),
        admin("20-compare", "切り替える前に確認する", "folders", 'frame:[data-pub="switch"]',
              setup=_open_publication, routes=_publication, size=(1000, 495)),
        admin("22-users", "ユーザーの管理を開く", "users"),
        admin("22-name", "ユーザー名を入力する", "users", "frame:#nu-uid"),
        admin("22-role", "役割を選ぶ", "users", "frame:#nu-role"),
        admin("22-add", "入力を確認して追加する", "users", "frame:#nu-submit", setup=_user_form),
        admin("22-audit", "操作の記録を確認する", "audit"),
        admin("22-csv", "CSVの取り込みを開く", "users", "frame:#csv-open"),
    ]


def _console_steps(admin, scene):
    return [
        admin("24-dashboard", "表示の更新", "dashboard", 'button:has-text("今すぐ更新")', size=(510, 220)),
        admin("24-dot", "サービスの状態を確認する", "dashboard", "#healthdot", size=(530, 180)),
        scene("24-recheck", "status.html", "システム状態の再チェック", focus="#recheck-btn",
              routes=_admin, viewport=(1340, 900), frame_size=(535, 210)),
        admin("24-feedback", "回答への評価を集計する", "answers", 'a[href="#feedback"]', size=(510, 235)),
        admin("24-export", "期間を確認して改善ログを保存", "feedback", "frame:#export-csv",
              routes=_feedback, size=(560, 220)),
        admin("24-tag", "理由で絞り込む", "feedback", "frame:#f-tag", routes=_feedback, size=(660, 285)),
        admin("24-confirm", "変更前後を確認する", "model-settings", "dialog.ai-swap select",
              setup=_swap, size=(680, 455)),
        admin("24-swap", "調べ方の割り当てを変更する", "model-settings", "[data-change]:enabled",
              size=(635, 245)),
        admin("24-history", "以前の調査を探す", "investigate", 'button:has-text("調査履歴")', size=(510, 230)),
        admin("24-key", "キーを発行する前の確認", "integrations", "frame:#ext-key-issue-open"),
        admin("24-open", "システム管理の入口", "dashboard", 'a[href="admin.html"]', size=(840, 155)),
        admin("24-jobs", "処理状況の詳細確認を開く", "jobs"),
        admin("24-limits", "利用制限を開く", "policies"),
        admin("24-usage", "利用統計を開く", "usage"),
        admin("24-errors", "障害と警告を確認する", "errors"),
        admin("24-resources", "リソースを確認する", "resources"),
        admin("24-api", "API公開設定を開く", "integrations"),
        admin("24-notices", "外部への通知を開く", "notifications"),
        admin("24-chat", "チャット設定を開く", "chat-options"),
        admin("24-vector", "検索設定を開く", "vector-settings"),
        admin("24-ingest", "取り込み設定を開く", "ingest-settings"),
        admin("24-advanced", "詳細設定を開く", "advanced"),
        admin("24-connections", "接続先登録を開く", "connections"),
        admin("24-profiles", "モデル登録を開く", "profiles"),
        admin("24-models", "調べ方の設定を開く", "model-settings", size=(1130, 530)),
        admin("24-ops-model", "運用アシスタントに専用のAIを指定する", "investigate",
              '#screen button:has-text("専用に指定")', setup=_ops_model, size=(1130, 435)),
        admin("24-checks", "AIへの送信なしで動作確認する", "checks", '#screen button:has-text("AI 送信なし")'),
        admin("24-investigate", "運用アシスタントを開く", "investigate", size=(1000, 410)),
        admin("24-answers", "回答履歴を開く", "answers"),
    ]


def capture_step(page, scene, out):
    """押す場所の周辺を撮る。画像は画面内の座標に合わせて切り出す。"""
    selector = scene.focus
    root = page
    if selector.startswith("frame:"):
        root = page.frame_locator("#screen iframe")
        selector = selector.removeprefix("frame:")
    target = root.locator(selector).first
    target.wait_for(state="visible", timeout=4000)
    target.scroll_into_view_if_needed()
    if selector.startswith("#sections"):
        target.evaluate("el => el.scrollIntoView({block:'center',behavior:'instant'})")
    page.evaluate("document.fonts.ready")
    box = target.bounding_box()
    width, height = scene.frame_size
    vw, vh = scene.viewport
    x, y, w, h = (round(box[k]) for k in ("x", "y", "width", "height"))
    left = max(0, min(x + w//2 - width//2, vw-width))
    if selector in ('[data-lens="investigate"]', '[data-lens="author"]', "#turn-method"):
        left = vw - width
    if selector in ("#send", "#input"):
        left = 290
    top = max(0, min(y + h//2 - height//2, vh-height))
    if not (left <= x < x+w <= left+width and top <= y < y+h <= top+height):
        raise ValueError(f"操作箇所が枠外です {box}")
    if target.evaluate("el=>!!el.closest('dialog[open]')"):
        target.evaluate("el=>Object.assign(el.style,{outline:'3px solid #d52c24',outlineOffset:'2px'})")
    else:
        page.evaluate("""([x,y,w,h]) => {
            const ring=document.createElement('div');
            Object.assign(ring.style,{position:'fixed',pointerEvents:'none',zIndex:2147483647,
          left:(x-3)+'px',top:(y-3)+'px',width:(w+6)+'px',height:(h+6)+'px',
          borderRadius:'9px',boxSizing:'border-box',outline:'3px solid #d52c24',
          boxShadow:'0 0 0 5px white,0 3px 14px #0003'});
            document.body.append(ring);
        }""", [x,y,w,h])
    page.screenshot(path=str(out.with_name(out.stem + "-view.png")), scale="css")
    page.screenshot(path=str(out), clip=dict(x=left, y=top, width=width, height=height))
