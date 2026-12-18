"""旧形式 Office（.doc/.xls/.ppt）→ 新形式 OOXML の変換バックエンド。旧バイナリ（CFB）は XML 直パースで読めないため、前段で OOXML へ変換し、MD 化自体は OOXML アーム（値の権威）へ委譲する。変換器（LibreOffice 等）は構造抽出の権威にしない。

バックエンドの解決順: system_settings `legacy_backend` > MCP スナップショット env `SHERPA_MCP_LEGACY_BACKEND` > 既定 `"none"`。値は `none` | `libreoffice` | `office_com`。スナップショット段は、MCP サブプロセス（PG creds 無し）が親プロセスの実効値を `SHERPA_MCP_LEGACY_BACKEND` で受け取る（`providers/codex/mcp.py::_mcp_env`）ために残す（`SHERPA_LEGACY_EXTS`／`SHERPA_VLM_USABLE` も同じ）。
`office_com`（Windows の本物の Office・忠実変換）の COM interop は `deploy/office-com-worker.ps1` だけが持ち、ここ（WSL コア）は HTTP か WSL interop の one-shot で呼ぶ。動作形態は2つ:
- direct（既定・同一マシン）: `SHERPA_OFFICE_COM_URL` 未設定時、WSL interop（`powershell.exe`）で ps1 を one-shot 実行する。powershell.exe が検出できなければ到達不可。healthz は ps1 `-Healthz` の JSON を長め TTL でキャッシュする。
- http（別ホスト）: `SHERPA_OFFICE_COM_URL` 設定時、その常駐ワーカーを呼ぶ（`SHERPA_OFFICE_COM_TOKEN`・healthz は短 TTL でキャッシュ）。
`SHERPA_POWERSHELL_BIN` は direct の powershell.exe の明示パス。`SHERPA_LEGACY_EXTS` が設定されていれば最優先（office_com の URL/TOKEN を持たないサブプロセスに healthz probe をさせず、親の実効値を信じさせる）。
http モードの原本の渡し方 `transfer_mode`（system_settings `office_transfer_mode` > env `SHERPA_OFFICE_TRANSFER_MODE` > 既定 `"path"`）: `path`（Windows から見える絶対パス/UNC を JSON で渡す）｜`upload`（ファイル本体を multipart 送信し、原本 sha256 を `source_hash` として添えてワーカー側で検証させる）｜`auto`（path を試し、path 方式が使えないと判別できた場合＝パス変換不能／ネットワーク到達不能／worker が 404「file not found」の場合だけ upload へ縮退する。500 等の COM 変換失敗は縮退せずそのまま失敗とする）。direct モードには適用しない。
バックエンド none／soffice 未検出／ワーカー未到達／変換失敗はすべて「変換できない（None）」に倒し、呼び出し側は「未対応」として表示する（既定 none）。soffice/Office のバージョンは provenance に残す。
使う側は下位モジュールを import して属性で読む（`from sherpa.ingest.arms.legacy_convert import convert`）。
設計: docs/design/rag.md「アーム一覧」
"""

__all__ = ["base", "cache", "convert", "libreoffice", "office_convert", "office_extract", "office_probe", "settings",
           "soffice"]
