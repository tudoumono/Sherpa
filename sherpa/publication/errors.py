"""公開先の操作で HTTP に返す例外。"""
from fastapi import HTTPException


class PublicationBusy(HTTPException):
    """公開先の更新と読み取りが競合した。"""
