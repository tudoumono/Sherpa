"""起動する OCR のイメージと、コンテナに渡すコードの指紋を求める。"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/lib"))
from pkg_tool import ocr_runtime_image  # noqa: E402


def code_digest(source: Path) -> str:
    """開発時に版が同じでも、コードの変更・削除でコンテナを更新する。"""
    if source.is_symlink() or not (source / "ingest/ocr_worker.py").is_file():
        raise ValueError("OCR ワーカーのコードを確認できません。")
    digest = hashlib.sha256()
    for path in sorted(source.rglob("*.py")):
        if path.is_symlink():
            raise ValueError("リンク先のコードは使えません。")
        digest.update(path.relative_to(source).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


if __name__ == "__main__":
    if sys.argv[1:] == ["image"]:
        image = ocr_runtime_image(["docker"])
        if not image:
            sys.exit("OCR の元イメージを確認できません。フルパッケージの OCR イメージを確認してください。")
        print(image[0])
    elif sys.argv[1:] == ["digest"]:
        print(code_digest(ROOT / "sherpa"))
    else:
        sys.exit(2)
