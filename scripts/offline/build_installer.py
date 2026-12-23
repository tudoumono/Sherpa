"""更新コマンドがない旧版と新規導入用に、更新処理を単体で実行できる形にする。"""
from pathlib import Path
import zipfile


def build(output):
    lib = Path(__file__).resolve().parents[1] / "lib"
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(lib / "upgrade.py", "__main__.py")
        for name in ("upgrade_archive.py", "pkg_tool.py", "pkg_compat.py"):
            archive.write(lib / name, name)
    print(f"初回はこのファイルも一緒に搬入してください。 {output}")


if __name__ == "__main__":
    build(Path("dist/slouch-install.pyz"))
