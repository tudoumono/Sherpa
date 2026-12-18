"""PDF の MD と、文字の層の品質の判定。"""
from __future__ import annotations

from pathlib import Path

from . import base, arms_state


# ---- .pdf（テキスト層・バックエンド：pdfium・pypdf＝同梱既定 / pdfminer.six＝任意）----

def _normalize_pdf_text(txt: str) -> str:
    """PDF 抽出テキストを決定的に整形（改行正規化・行末空白除去・連続空行を1つに）。OCR はしない。"""
    lines = (txt or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out, blank = [], 0
    for ln in lines:
        ln = ln.rstrip()
        if ln.strip():
            out.append(ln)
            blank = 0
        else:
            blank += 1
            if blank == 1:                                   # 連続空行は1つに畳む（順序安定）
                out.append("")
    return "\n".join(out).strip()


def _pdfium_pages(p: Path) -> list[str] | None:
    """pdfium でページ毎テキストを取る。開けない（暗号化・破損）・失敗は None＝pypdf 経路へ任せる。"""
    from ..evidence import pdf_layout
    try:
        import pypdfium2 as pdfium
        with pdf_layout._PDFIUM_LOCK:
            document = pdfium.PdfDocument(str(p))
            try:
                pages = []
                for index in range(len(document)):
                    page = document[index]
                    try:
                        textpage = page.get_textpage()
                        try:
                            pages.append(textpage.get_text_range())
                        finally:
                            textpage.close()
                    finally:
                        page.close()
                return pages
            finally:
                document.close()
    except Exception:
        return None


def _pdf_pages(p: Path) -> list[str]:
    """PDF をページ毎テキストのリストに（バックエンド差を吸収）。バックエンド無/失敗は []。"""
    backend = arms_state._pdf_backend()
    if backend == "pdfium":
        pages = _pdfium_pages(p)
        if pages is not None:
            return pages
        backend = "pypdf" if _pypdf_importable() else None   # pdfium で開けないファイルは pypdf（空パスワード復号つき）へ
    if backend == "pypdf":
        from pypdf import PdfReader
        reader = PdfReader(str(p))
        if getattr(reader, "is_encrypted", False):
            try:
                if not reader.decrypt(""):                   # 空パスワードで開けない＝復号不可→未対応([])（破らない）
                    return []
            except Exception:
                return []
        return [(pg.extract_text() or "") for pg in reader.pages]
    if backend == "pdfminer":
        from pdfminer.high_level import extract_text
        return (extract_text(str(p)) or "").split("\f")      # pdfminer は改ページを \f で区切る
    return []


def _pypdf_importable() -> bool:
    try:
        __import__("pypdf")
        return True
    except Exception:
        return False


def _pdf_is_encrypted(p: Path) -> bool:
    """PDF が暗号化されているか（空パスワードで復号できるかは問わない・`pypdf` で判定）。

    `_pdf_pages` は暗号化 PDF も `[]` に丸めるため、一般失敗分岐が理由を失う。
    ここは判定専用で、バックエンドが `pdfminer` や未導入の場合は判定不能＝False。
    """
    if arms_state._pdf_backend() not in ("pdfium", "pypdf"):
        return False
    try:
        from pypdf import PdfReader
        return bool(getattr(PdfReader(str(p)), "is_encrypted", False))
    except Exception:
        return False


def _pdf_md(p: Path) -> str | None:
    """PDF のテキスト層 → 決定的 Markdown（`## ページ N` 見出し＋本文）。

    本文ゼロ（スキャン画像＝OCR要 / 暗号化 / 非テキスト）は None＝「未対応(変換失敗)」として可視化。
    """
    pages = _pdf_pages(p)
    out = []
    for i, raw in enumerate(pages, 1):
        body = _normalize_pdf_text(raw)
        if body:
            out.append(f"## ページ {i}\n\n{body}")
    return "\n\n".join(out) if out else None


def _apply_pdf_human_md(result, evidence, path: Path) -> None:
    """pdf_text アームの結果 `result.md` を、Evidence から組んだ人向け MD（表は Markdown の表）に差し替える。組めなければ pdfium 本文のまま。

    位置付き文字の無いページは pdfium のページ本文（`_pdf_md` と同じ整形）を使う。
    設計: docs/design/rag.md「人向け MD と RAG 正本の作り分け（マージの実際）」
    """
    from .. import human_md
    pages: list[str] | None = None

    def page_body(number: int) -> str:
        nonlocal pages
        if pages is None:
            pages = _pdf_pages(path)
        return _normalize_pdf_text(pages[number - 1]) if 0 < number <= len(pages) else ""

    try:
        md = human_md.render_pdf(evidence, page_body)
    except Exception:
        base._log.warning("PDF の人向け MD を Evidence から組めませんでした（pdfium の本文で代替します）: %s", path.name, exc_info=True)
        return
    if md:
        result.md = md


# ---- PDF ティア制＝テキスト層の品質で担当アームを決定的に選ぶ ----
_PDF_TEXT_MIN_CHARS = 30  # PDF テキスト層「十分」の判定しきい値（ページあたり平均抽出文字数）。診断用の good/sparse 分類に使い、テキストが存在する PDF は sparse でも決定的な pdf_text を継続する。0 以下は常に good


# 品質判定のメモ化: `accepts()` は pdf_text/vision の複数アームから同一 PDF に繰り返し呼ばれるため、
# `(resolved path,size,mtime_ns)` キーでプロセス内メモ化し、1 ファイル 1 回の抽出に抑える。上限超過は全消し。
_PDF_QUALITY_CACHE: dict[tuple[str, int, int], tuple[str, float]] = {}
_PDF_QUALITY_CACHE_MAX = 256


def _pdf_quality_cache_key(p: Path) -> tuple[str, int, int] | None:
    """`(resolved path, size, mtime_ns)` キー。stat 不可（存在しない/権限無し等）は None＝キャッシュせず都度計算。"""
    try:
        rp = p.resolve()
        st = rp.stat()
        return (str(rp), st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _pdf_quality_and_avg(p) -> tuple[str, float]:
    """PDF テキスト層の品質（good/sparse/empty/failed）とページ平均抽出文字数を計算する（メモ化）。

    `_pdf_pages` の例外は握り、失敗時は `("failed", 0.0)` を返す（壊れた PDF 1 件でループを止めない・empty とは区別する）。
    """
    path = Path(p)
    key = _pdf_quality_cache_key(path)
    if key is not None and key in _PDF_QUALITY_CACHE:
        return _PDF_QUALITY_CACHE[key]
    try:
        pages = _pdf_pages(path)
        texts = [_normalize_pdf_text(raw) for raw in pages]
        total = sum(len(t) for t in texts)
    except Exception:
        base._log.warning("PDF の文字の層を読み取れませんでした: %s", path.name, exc_info=True)
        result = ("failed", 0.0)                             # 抽出失敗は「文字の層が無い」ではない（視覚読み取りへ切り替えない）
    else:
        if total == 0:
            result = ("empty", 0.0)
        else:
            avg = round(total / (len(texts) or 1), 1)
            min_chars = _PDF_TEXT_MIN_CHARS
            quality = "sparse" if (min_chars > 0 and avg < min_chars) else "good"
            result = (quality, avg)
    if key is not None:
        if len(_PDF_QUALITY_CACHE) >= _PDF_QUALITY_CACHE_MAX:
            _PDF_QUALITY_CACHE.clear()                        # 上限超過は全消し
        _PDF_QUALITY_CACHE[key] = result
    return result


def pdf_text_quality(p) -> str:
    """PDF テキスト層の品質を決定的に判定: "good"（十分）/"sparse"（少ない）/"empty"（テキスト層ゼロ）/"failed"（抽出に失敗）。

    全ページ抽出→整形後の総文字数とページ平均で分類する（`_pdf_quality_and_avg` でメモ化）。バックエンド未導入は "empty" 扱い（`pdf_escalation_target` が上位アームへ委ねる）。抽出例外は "failed"（上位アームへは委ねない）。
    """
    return _pdf_quality_and_avg(p)[0]


def pdf_escalation_target(p) -> str | None:
    """テキスト層ゼロの PDF を vision に回すべきか。回すなら `"vision"`、それ以外は None。

    ティア判定をここに集約し、各 PDF アームの `accepts` がこの結果を参照する（pdf_text.accepts → target is None、vision.accepts → target == "vision"）。
    - good → None（pdf_text 続投）
    - sparse → None（存在するテキスト層を決定的に抽出し、AI 解釈を足さない）
    - empty → vision が実効利用可能なら `"vision"`、無ければ None
    """
    if Path(p).suffix.lower() != ".pdf":
        return None
    from .. import arms as _arms
    names = set(_arms.enabled_arm_names())
    if not arms_state._vision_pdf_ready(names):
        return None                                          # vision無し＝pdf_text（有効なら）が担当
    return "vision" if pdf_text_quality(p) == "empty" else None
