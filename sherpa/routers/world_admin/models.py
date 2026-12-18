"""資料フォルダの管理のエンドポイントの要求のモデル。"""
from __future__ import annotations

from pydantic import BaseModel

from . import base


# world（取込ディレクトリ）レジストリ管理（register/rebind/delete）。

class WorldReq(BaseModel):
    path: str  # 参照元（フォルダ選択で得た WSL パス）。
    label: str | None = None  # 表示名（未指定はフォルダ名）。UI が見せるのはこれ。
    world_id: str | None = None  # 内部識別子（省略時は自動採番・UI からは出さない）。


class RebindReq(BaseModel):
    path: str
    label: str | None = None


class DiffReq(BaseModel):
    path: str  # 差分チェック対象フォルダ（登録しない・読み取り専用）。


class FileStateReq(BaseModel):
    start: bool = False


class DiskEstimateReq(BaseModel):
    path: str | None = None  # 登録前のフォルダ（フォルダ選択で得た WSL パス）。
    world_id: str | None = None  # 登録済みの資料フォルダの更新前の見積もり。


class ReconvertReq(BaseModel):
    rel: str  # 再変換対象（world root 相対パス・失敗一覧の 1 行）。


class RerunReq(BaseModel):
    world: str | None = base._WorldField
