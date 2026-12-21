"""調査・作成ツールの導入先とターンごとの実行条件。"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

_TOOLS = Path(__file__).resolve().parents[3] / "tools"
_MODULES = _TOOLS / "marp" / "node_modules"
_NODE = _TOOLS / "node" / "bin"
_SYSTEM = tuple(map(Path, ("/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin")))
_PACKAGES = {"ast-grep": "@ast-grep/cli", "mmdc": "@mermaid-js/mermaid-cli"}
LABELS = {
    "jq": ("jq", "JSON の項目抽出", "jq '.id' sample.json"),
    "mlr": ("Miller（mlr）", "CSV の集計", "mlr --csv count sample.csv"),
    "ast-grep": ("ast-grep", "構文の検索", "ast-grep run --lang js --pattern 'f($A)' sample.js"),
    "dot": ("Graphviz（dot）", "日本語の依存関係図", "dot -Tpng sample.dot -o sample.png"),
    "mmdc": ("Mermaid CLI（mmdc）", "日本語のシーケンス図", "mmdc -p .tmp/puppeteer.json -i sample.mmd -o sample.png"),
    "matplotlib": ("matplotlib", "日本語のグラフ", "python -I sample.py"),
}


DISABLED_KEY = "disabled_authoring_tools"


def disabled_names(settings: dict | None) -> set[str]:
    return LABELS.keys() & ((settings or {}).get(DISABLED_KEY) or [])


def _managed(path: Path, root: Path) -> bool:
    try:
        return root.resolve() == root and path.resolve(strict=True).is_relative_to(root) and path.is_file() and os.access(path, os.X_OK)
    except (OSError, RuntimeError):
        return False


def system_bin(name: str) -> Path | None:
    for directory in _SYSTEM:
        p = directory / name
        if directory != Path("/bin") and _managed(p, directory.parent):
            return p
    return None


def _service_home() -> Path | None:
    if os.name == "posix":
        import pwd
        try:
            return Path(pwd.getpwuid(os.getuid()).pw_dir)
        except KeyError:
            return None
    return None


def managed_codex() -> str | None:
    raw = shutil.which("codex")
    if not raw:
        return None
    path = Path(raw)
    for root in (_TOOLS / "codex", Path("/usr"), Path("/opt/homebrew")):
        if path.is_relative_to(root) and _managed(path, root):
            return raw
    home = _service_home()
    if home and path == home / ".local/bin/codex" and _managed(path, home / ".codex/packages/standalone"):
        return raw
    return None


def _chrome(raw: str | None) -> Path | None:
    if not raw:
        return None
    chrome = Path(raw)
    if chrome.name not in {"chrome", "Chromium", "Google Chrome", "Google Chrome for Testing", "chromium"}:
        return None
    roots = [_TOOLS / "ms-playwright", Path("/Applications/Google Chrome.app"),
             Path("/Applications/Chromium.app"), Path("/opt/google/chrome"), Path("/usr/lib/chromium")]
    home = _service_home()
    if home:
        roots.extend([home / ".cache/ms-playwright", home / "Library/Caches/ms-playwright"])
    for root in roots:
        if chrome.is_relative_to(root) and _managed(chrome, root) and chrome.resolve() == chrome:
            return chrome
    return None


def _mermaid_browser(raw: str | None) -> Path | None:
    """Playwright の同じ版の描画専用ブラウザがあれば使う。"""
    chrome = _chrome(raw)
    if not chrome or os.environ.get("CHROME_PATH") or os.environ.get("CHROMIUM_PATH"):
        return chrome
    for parent in chrome.parents:
        match = re.fullmatch(r"chromium-(\d+)", parent.name)
        if not match or parent.parent.name != "ms-playwright":
            continue
        folder = parent.parent / f"chromium_headless_shell-{match[1]}"
        platform = chrome.relative_to(parent).parts[0]
        if not re.fullmatch(r"chrome-(?:mac(?:-arm64|-x64)?|linux(?:64)?)", platform):
            continue
        for name in ("chrome-headless-shell", "headless_shell"):
            subdir = platform if name == "headless_shell" else platform.replace("chrome-", "chrome-headless-shell-")
            candidate = folder / subdir / name
            if _managed(candidate, folder) and candidate.resolve() == candidate:
                return candidate
    return chrome


def _package_version(name: str) -> str | None:
    path = _MODULES / _PACKAGES[name] / "package.json"
    try:
        if path.resolve().is_relative_to(_MODULES):
            version = json.loads(path.read_text(encoding="utf-8"))["version"]
            if isinstance(version, str) and re.fullmatch(r"[0-9]+(\.[0-9]+){1,3}", version):
                return version
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None
    return None


class ToolEnv:
    """管理下の実行経路だけを使う。資料の閲覧範囲は変更しない。"""

    def __init__(self, venv: Path | None, chrome: str | None, *, allow_venv: bool, enabled: bool):
        self.disabled: set[str] = set()
        self.venv = venv
        self.allow_venv = allow_venv
        self.chrome = _mermaid_browser(chrome)
        self.enabled = enabled
        self.node = _NODE / "node" if _managed(_NODE / "node", _NODE) else system_bin("node")
        self.bins = {name: system_bin(name) for name in ("jq", "mlr", "dot")}
        for name in _PACKAGES:
            exe = _MODULES / ".bin" / name
            self.bins[name] = exe if _managed(exe, _MODULES) else None

    def disable(self, names: set[str]) -> list[Path]:
        """共通の検索パスに残る実行ファイルも、今回の作業環境では読み取らせない。"""
        blocked = []
        self.disabled = names
        for name in sorted(names):
            if name == "matplotlib":
                if self.allow_venv and self.venv:
                    site = self.venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
                    package = site / "matplotlib"
                    if package.is_dir() and package.resolve() == package:
                        blocked.append(package)
                continue
            self.bins[name] = None
            aliases = (name, "sg") if name == "ast-grep" else (name,)
            for directory in _SYSTEM:
                for alias in aliases:
                    exe = directory / alias
                    if _managed(exe, directory.parent):
                        blocked.append(exe.resolve())
            if name in _PACKAGES:
                package = _MODULES / ("@ast-grep" if name == "ast-grep" else _PACKAGES[name])
                if package.is_dir() and package.resolve() == package:
                    blocked.append(package)
                for alias in aliases:
                    exe = _MODULES / ".bin" / alias
                    if _managed(exe, _MODULES) and not exe.resolve().is_relative_to(package):
                        blocked.append(exe.resolve())
        if "mmdc" in names:
            self.chrome = None
        return list(dict.fromkeys(blocked))

    def read_roots(self) -> list[Path]:
        roots = []
        if any(self.bins[name] for name in _PACKAGES):
            roots.append(_MODULES)
            if self.node and self.node.parent == _NODE:
                roots.append(_NODE)
        if self.chrome and self.bins["mmdc"]:
            if self.chrome.parent.name == "MacOS":
                roots.append(self.chrome.parent.parent)
            else:
                roots.append(self.chrome.parent)
        for exe in [*self.bins.values(), self.node]:
            if exe and exe.is_relative_to("/opt/homebrew/bin"):
                install = exe.resolve().parent.parent
                if install.is_relative_to("/opt/homebrew/Cellar"):
                    roots.append(install)
        base = Path(sys.base_prefix)
        if (self.venv and self.allow_venv and base.is_relative_to(Path.home() / ".local/share/uv/python")
                and base.resolve() == base):
            roots.append(base)
        if sys.platform == "darwin":
            if self.chrome and self.bins["mmdc"]:
                roots.append(Path("/System/Library/CoreServices/SystemAppearance.bundle"))
            if self.node:
                roots.append(Path("/System/Library/OpenSSL/openssl.cnf"))
            if self.allow_venv or self.chrome or self.bins["dot"]:
                roots.append(Path("/System/Library/Fonts"))
        return roots

    def variables(self, tmp: Path, rg_dir: Path | None) -> dict[str, str]:
        paths = []
        if self.venv and self.allow_venv:
            paths.append(self.venv / "bin")
        if self.node and self.node.parent == _NODE:
            paths.append(_NODE)
        if any(self.bins[name] for name in _PACKAGES):
            paths.append(_MODULES / ".bin")
        paths.extend(exe.resolve().parent for exe in [*self.bins.values(), self.node]
                     if exe and exe.is_relative_to("/opt/homebrew/bin"))
        paths.extend(_SYSTEM)
        if rg_dir:
            paths.append(rg_dir)
        env = {"PATH": os.pathsep.join(map(str, paths)), "MPLBACKEND": "Agg",
               "MPLCONFIGDIR": str(tmp / "matplotlib"), "XDG_CACHE_HOME": str(tmp / "cache"),
               "PUPPETEER_CACHE_DIR": str(tmp / "puppeteer"), "PUPPETEER_SKIP_DOWNLOAD": "true"}
        if self.chrome:
            env["PUPPETEER_EXECUTABLE_PATH"] = str(self.chrome)
        return env

    def _python_package(self) -> tuple[bool, str | None]:
        if not self.venv:
            return False, None
        site = self.venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        if not (site / "matplotlib" / "__init__.py").is_file():
            return False, None
        for path in site.glob("matplotlib-*.dist-info"):
            match = re.fullmatch(r"matplotlib-([0-9.]+)\.dist-info", path.name)
            if match:
                return True, match[1]
        return True, None

    def rows(self) -> list[dict]:
        rows = []
        for name, (label, use, example) in LABELS.items():
            if name in self.disabled:
                continue
            installed, version = bool(self.bins.get(name)), None
            how = {"jq": "OS の jq を導入", "mlr": "OS の Miller を導入",
                   "dot": "OS の Graphviz と日本語フォントを導入"}.get(name)
            reason = ""
            if name == "matplotlib":
                installed, version = self._python_package()
                how = "アプリの Python 依存と日本語フォントを導入"
                if not self.allow_venv:
                    reason = "この実行では Python 環境の読み取りが禁止されています"
            elif name in _PACKAGES:
                how = "アプリの Node.js と作成ツールを導入"
                version = _package_version(name) if installed else None
                if not self.node:
                    reason = "Node.js が見つかりません"
                elif name == "mmdc" and not self.chrome:
                    reason = "管理下の Chromium が見つかりません"
            if not installed:
                reason = "導入先に見つかりません"
            elif not self.enabled:
                reason = "Codex サンドボックスを利用できません"
            rows.append({"id": name, "label": label, "installed": installed, "version": version,
                         "available": not reason, "used_by": [use], "example": example, "how_to_install": how,
                         "detail": reason or "実行経路あり（動作未確認）"})
        return rows

    def write(self, tmp: Path) -> None:
        if tmp.is_symlink():
            raise ValueError("作業用フォルダを確認できません")
        if self.chrome:
            with (tmp / "puppeteer.json").open("x", encoding="utf-8") as out:
                options = {"executablePath": str(self.chrome), "headless": True, "pipe": True}
                if sys.platform == "darwin" and self.chrome.name in ("chrome-headless-shell", "headless_shell"):
                    # macOS の作業領域では子プロセス間の Mach ポートを登録できない。
                    options["args"] = ["--single-process", "--disable-gpu"]
                json.dump(options, out)
        with (tmp / "capabilities.json").open("x", encoding="utf-8") as out:
            json.dump({"tools": self.rows()}, out, ensure_ascii=False)
