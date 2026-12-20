"""閉域診断が作る使い捨ての作業領域でだけ実行する。"""
from pathlib import Path
from runpy import run_path
from zipfile import ZipFile


def helper(name):
    script, = Path(".agents/skills").glob(f"*/scripts/{name}.py")
    return run_path(str(script))


def office(name):
    if name == "ledger":
        return helper(name)["create"](["番号", "件数"], [["001", 2]], total="件数")
    if name == "report":
        doc = helper(name)["create"]("受付")
        doc.add_paragraph("受付件数は2件です。")
        return doc
    slides = helper(name)
    deck = slides["create"]("受付", "日報")
    slides["points"](deck, "集計", ["受付2件"], source="架空の受付表")
    return deck


def generate(name, path):
    if name == "chart":
        helper(name)["render"]("bar", ["朝", "夕"], {"受付": [1, 2]}, title="日報",
                               xlabel="時間帯", ylabel="件数", note="全体", path=path)
    elif name in ("dot", "sequence"):
        helper("diagram")["render"](name, ["受付", "記録"], [(0, 1, "登録", "推定")], path)
    else:
        helper(name)["save"](office(name), path)


def inspect_file(path):
    if path.suffix == ".png":
        from PIL import Image
        with Image.open(path) as image:
            if image.format != "PNG":
                raise ValueError
            image.verify()
        return
    part = {".docx": "word/document.xml", ".pptx": "ppt/slides/slide1.xml", ".xlsx": "xl/workbook.xml"}
    with ZipFile(path) as archive:
        if archive.testzip() or not {"[Content_Types].xml", part[path.suffix]} <= set(archive.namelist()):
            raise ValueError
    if path.suffix == ".xlsx":
        import pandas as pd
        if pd.read_excel(path, sheet_name="明細", dtype=str).values.tolist() != [["001", "2"]]:
            raise ValueError


def main():
    for path in Path(".agents/skills").rglob("*"):
        if path.is_file():
            path.read_bytes()
    print("OK 隔離内の標準手順・補助資料の読取")
    failed = False
    for name, suffix, need in (
        ("ledger", "xlsx", "openpyxl・pandas"), ("report", "docx", "python-docx"),
        ("slides", "pptx", "python-pptx"), ("chart", "png", "matplotlib・Noto Sans CJK JP"),
        ("dot", "png", "Graphviz"), ("sequence", "png", "mmdc・Chromium"),
    ):
        path = Path(f"{name}.{suffix}")
        stage = "補助処理"
        try:
            generate(name, path)
            print("OK", stage, name)
            stage = "成果物検査"
            inspect_file(path)
            print("OK", stage, path)
        except Exception as exc:
            print("NG", stage, name, type(exc).__name__, need, "と読書き権限を確認してください")
            failed = True
    return int(failed)


if __name__ == "__main__":
    if Path(__file__).resolve() != Path.cwd() / ".tmp/skill_samples.py":
        raise SystemExit("閉域診断から実行してください")
    raise SystemExit(main())
