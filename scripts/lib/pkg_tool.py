#!/usr/bin/env python3
"""配布パッケージの作成と、依存の指紋（部品ごとの版・ハッシュ）の測定・照合。標準ライブラリだけで動く。

設計: docs/proposals/2026-10-05-パッケージと導入・更新の一本化.md（§3 パッケージの決まり・§3.4 依存の指紋）。

サブコマンド:
  build     アプリのツリーとオフラインの資材から、圧縮ファイルと .sha256 を作る（make package-full / package-app）
  fp-app    アプリだけのパッケージの事前照合（パッケージ・前回の記録・測った今の環境の 3 者が一致するか）
  fp-full   フルのパッケージの導入後の照合（測った環境がパッケージの指紋と合うか）。合えば記録用の値を書き出す

パッケージの先頭項目は PACKAGE-INFO（種類・版・コミット・プラットフォームごとの指紋）。
次の項目が PACKAGE-MANIFEST.sha256（アプリのファイル一覧・sha256sum -c の形式）。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Callable

PKG_INFO = "PACKAGE-INFO"
PKG_MANIFEST = "PACKAGE-MANIFEST.sha256"
TOP = "Sherpa"
KIT_REL = "dist/offline-kit"
INFO_FORMAT = "1"

# 圧縮ファイルに入れないもの（.env・data/・.venv・tools/ の実行物・オフライン資材の置き場は別に扱う）。
EXCLUDE_PREFIXES = (
    "tests", "fixtures", "scripts/bench", "scripts/golden", "scripts/refactor",
    ".git", ".env", "data", ".venv", ".venv.prev", "dist",
    "tools/node", "tools/codex", "tools/marp/node_modules",
)
# 資材のうち圧縮ファイルに入れないもの（古い方式のアプリ本体の tar.gz）。
KIT_SKIP_TOP = ("app",)

PLATFORMS = ("linux_x86_64", "darwin_arm64", "darwin_x86_64")
# 値が「複数の名前の集合」の部品。期待の集合が実際の集合に含まれていれば合う。
SET_COMPONENTS = frozenset({"chromium", "libreoffice", "fonts", "docker_engine", "analysis_tools"})

ANALYSIS_TOOLS = {"graphviz": "dot", "jq": "jq", "miller": "mlr"}
NODE_PACKAGES = {"marp": "@marp-team/marp-cli", "ast-grep": "@ast-grep/cli",
                 "mmdc": "@mermaid-js/mermaid-cli", "puppeteer": "puppeteer"}
DEFAULT_DARWIN_PYTHON = "3.12"


# ---------------------------------------------------------------------------
# 共通
# ---------------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_env_pins(path: Path) -> dict[str, str]:
    """scripts/install/codex-version.env の KEY="value" 行を読む。"""
    pins: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r'^([A-Z][A-Z0-9_]*)="([^"]*)"\s*$', line)
        if m:
            pins[m.group(1)] = m.group(2)
    return pins


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def constraint_pins(constraints: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in constraints.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.\-]*)==([^\s;#]+)", line.strip())
        if m:
            pins[normalize_name(m.group(1))] = m.group(2)
    return pins


def pins_digest(pins: dict[str, str]) -> str:
    return sha256_bytes("".join(f"{k}=={pins[k]}\n" for k in sorted(pins)).encode())


def requirements_digest(root: Path) -> str:
    """requirements.txt と constraints.txt の連結ハッシュ（scripts/lib/req_hash.sh と同じ式）。"""
    data = b"".join((root / name).read_bytes() for name in ("requirements.txt", "constraints.txt"))
    return sha256_bytes(data)


def codex_required_files(platform: str) -> tuple[str, ...]:
    base = ("bin/codex", "bin/codex-code-mode-host", "codex-path/rg", "bin/codex-exec-server")
    return base + (("codex-resources/bwrap",) if platform.startswith("linux_") else ())


def files_digest(pairs: list[tuple[str, str]]) -> str:
    return sha256_bytes("".join(f"{name} {digest}\n" for name, digest in sorted(pairs)).encode())


def deb_tokens(group_dir: Path) -> list[str]:
    """資材の .deb のうち、PACKAGES に名前のあるものを name=version の列にする。"""
    names_file = group_dir / "PACKAGES"
    if not names_file.is_file():
        return []
    wanted = set(names_file.read_text(encoding="utf-8").split())
    tokens = []
    for deb in sorted(group_dir.glob("*.deb")):
        parts = deb.name[:-4].split("_")
        if len(parts) < 3:
            continue
        name, version = parts[0], parts[1].replace("%3a", ":").replace("%3A", ":")
        if name in wanted:
            tokens.append(f"{name}={version}")
    return tokens


def docker_tar_images(tar_path: Path) -> dict[str, str]:
    """docker save の tar から {参照名: イメージ ID(sha256:…)} を読む。"""
    out: dict[str, str] = {}
    with tarfile.open(tar_path) as tf:
        member = tf.extractfile("manifest.json")
        if member is None:
            return out
        for entry in json.load(member):
            config = entry.get("Config", "")
            hex_id = os.path.basename(config)
            if hex_id.endswith(".json"):
                hex_id = hex_id[:-5]
            for tag in entry.get("RepoTags") or []:
                out[tag] = f"sha256:{hex_id}"
    return out


def tar_member_bytes(tar_path: Path, suffix: str) -> bytes | None:
    with tarfile.open(tar_path) as tf:
        for m in tf:
            if m.isfile() and m.name.endswith(suffix):
                f = tf.extractfile(m)
                return f.read() if f else None
    return None


def tar_member_exact(tar_path: Path, rel: str) -> bytes | None:
    with tarfile.open(tar_path) as tf:
        for m in tf:
            if m.isfile() and m.name.lstrip("./") == rel:
                f = tf.extractfile(m)
                return f.read() if f else None
    return None


def run_text(cmd: list[str], timeout: int = 60) -> str | None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


# ---------------------------------------------------------------------------
# 指紋の導出（パッケージを作るとき）
# ---------------------------------------------------------------------------
def python_value(version_text: str) -> str:
    m = re.search(r"(\d+)\.(\d+)", version_text)
    if not m:
        raise SystemExit(f"Python の版を読めません: {version_text!r}")
    return f"{m.group(1)}.{m.group(2)}/cpython-{m.group(1)}{m.group(2)}"


def derive_common(source: Path, platform: str, pins: dict[str, str], python_text: str) -> dict[str, str]:
    return {
        "requirements": requirements_digest(source),
        "python": python_value(python_text),
        "python_packages": pins_digest(constraint_pins(source / "constraints.txt")),
        "codex_version": pins["CODEX_PIN_VERSION"],
        "codex_complete": "yes",
    }


def node_pins(lock: Path) -> dict[str, str]:
    packages = json.loads(lock.read_text(encoding="utf-8"))["packages"]
    pins = {name: packages[f"node_modules/{pkg}"]["version"] for name, pkg in NODE_PACKAGES.items()}
    return {**pins, "node_lock": sha256_file(lock)}


def check_analysis_kit(source: Path, kit: Path, fp: dict[str, str]) -> None:
    """調査・作成ツールが必要なアプリに旧資材を組み合わせない。"""
    pins = constraint_pins(source / "constraints.txt")
    missing = [key for key in ("node", "chromium") if not fp.get(key)]
    if "fonts-noto-cjk=" not in fp.get("fonts", ""):
        missing.append("fonts-noto-cjk")
    for name in ("matplotlib", "contourpy", "cycler", "fonttools", "kiwisolver", "pyparsing",
                 "openpyxl", "xlrd", "python-docx", "python-pptx", "pandas", "pillow", "lxml", "xlsxwriter", "et-xmlfile"):
        if name not in pins or not any((kit / "wheels").glob(f"{name.replace('-', '_')}-{pins.get(name)}-*.whl")):
            missing.append(name)
    tokens = deb_tokens(kit / "analysis" / "debs")
    missing.extend(sorted((ANALYSIS_TOOLS.keys() | {"iproute2"}) - {t.split("=")[0] for t in tokens}))
    tar = kit / "marp" / "tools-marp-node_modules.tar.gz"
    sums = tar.parent / "SHA256SUMS"
    if not tar.is_file() or not sums.is_file() or sums.read_text().strip() != f"{sha256_file(tar)}  {tar.name}":
        missing.append(tar.name)
    if missing:
        raise SystemExit("調査・作成ツールの資材が不足または破損しています: " + ", ".join(missing))
    expected = node_pins(source / "tools" / "marp" / "package-lock.json")
    lock = tar_member_exact(tar, "node_modules/.slouch-lock.json")
    if not lock or sha256_bytes(lock) != expected["node_lock"] or fp.get("marp") != expected["marp"]:
        raise SystemExit("調査・作成ツールの版が異なります。閉域キットを作り直してください。")
    fp.update(expected, analysis_tools=",".join(sorted(tokens)))


def derive_from_kit(source: Path, kit: Path, platform: str, pins: dict[str, str]) -> dict[str, str]:
    """オフライン資材から、そのプラットフォームの部品の期待値を求める。資材に無いグループは入れない。"""
    py_file = kit / "wheels" / "COLLECTED-WITH-PYTHON-VERSION.txt"
    if not py_file.is_file():
        raise SystemExit(f"資材に Python の版の記録がありません: {py_file}")
    codex_tars = sorted((kit / "codex").glob("codex-package-*.tar.gz")) if (kit / "codex").is_dir() else []
    fp = derive_common(source, platform, pins, py_file.read_text(encoding="utf-8"))

    images: dict[str, str] = {}
    for sub in ("docker-images", "ocr"):
        d = kit / sub
        if d.is_dir():
            for tar_path in sorted(d.glob("*.tar")):
                images.update(docker_tar_images(tar_path))
    for ref, image_id in images.items():
        fp[f"docker_image/{ref}"] = image_id

    node = sorted((kit / "node").glob("node-v*.tar.xz")) if (kit / "node").is_dir() else []
    if node:
        m = re.match(r"node-(v[0-9.]+)-", node[0].name)
        if m:
            fp["node"] = m.group(1)
    marp = kit / "marp" / "tools-marp-node_modules.tar.gz"
    if marp.is_file():
        raw = tar_member_bytes(marp, "@marp-team/marp-cli/package.json")
        if raw:
            fp["marp"] = json.loads(raw)["version"]
    chromium = kit / "chromium" / "ms-playwright-chromium.tar.gz"
    if chromium.is_file():
        tops = set()
        with tarfile.open(chromium) as tf:
            for m in tf:
                top = m.name.lstrip("./").split("/", 1)[0]
                if top.startswith("chromium"):
                    tops.add(top)
        if tops:
            fp["chromium"] = ",".join(sorted(tops))
    for comp, sub in (("libreoffice", "libreoffice/debs"), ("docker_engine", "docker-engine/debs")):
        tokens = deb_tokens(kit / sub)
        if tokens:
            fp[comp] = ",".join(sorted(tokens))
    font_tokens = deb_tokens(kit / "fonts" / "noto-cjk-debs")
    if (kit / "fonts" / "hackgen").is_dir() and list((kit / "fonts" / "hackgen").glob("*.zip")):
        font_tokens.append("hackgen")
    if font_tokens:
        fp["fonts"] = ",".join(sorted(font_tokens))
    if (kit / "ocr").is_dir() and (source / "docker" / "ocr-models.lock.json").is_file():
        fp["ocr_models"] = sha256_file(source / "docker" / "ocr-models.lock.json")

    if codex_tars:
        pairs = []
        for rel in codex_required_files(platform):
            raw = tar_member_exact(codex_tars[0], rel)
            if raw is None:
                raise SystemExit(f"Codex の資材に必須ファイルがありません: {rel}")
            pairs.append((rel, sha256_bytes(raw)))
        fp["codex_files_sha256"] = files_digest(pairs)
    return fp


# macOS で brew の cask として入れる部品（システム側＝tools/ の退避の対象外）。brew は版が勝手に上がるため、
# 版は固定せず「入っているか」だけを指紋にする。
DARWIN_CASKS = {
    "libreoffice": ("libreoffice",),
    "fonts": ("font-noto-sans-cjk-jp", "font-hackgen"),
}


def derive_online(source: Path, platform: str, pins: dict[str, str], python_minor: str) -> dict[str, str]:
    """オフライン資材を使わない（オンラインで準備する）プラットフォームの期待値。"""
    fp = derive_common(source, platform, pins, python_minor)
    node_pin = parse_env_pins(source / "scripts" / "install/node-version.env").get("NODE_VERSION")
    lock = source / "tools" / "marp" / "package-lock.json"
    if not node_pin or not lock.is_file():
        raise SystemExit("macOS の指紋に要る scripts/install/node-version.env または tools/marp/package-lock.json がありません")
    fp["node"] = "v" + node_pin
    fp.update(node_pins(lock))
    fp["analysis_tools"] = ",".join(sorted(ANALYSIS_TOOLS))
    fp["chromium_available"] = "yes"
    for comp, names in DARWIN_CASKS.items():
        fp[comp] = ",".join(sorted(names))
    return fp


# ---------------------------------------------------------------------------
# 指紋の測定（導入のとき・今の環境から）
# ---------------------------------------------------------------------------
def tool_path(root: Path, rel: str, prev: bool) -> Path:
    return root / "tools" / (rel + (".prev" if prev else ""))


def venv_python(root: Path, prev: bool) -> Path:
    return root / (".venv.prev" if prev else ".venv") / "bin" / "python"


def _measure_python(root: Path, prev: bool, _p: str) -> str | None:
    py = venv_python(root, prev)
    out = run_text([str(py), "-c",
                    "import sys;print('%d.%d/%s' % (sys.version_info[0], sys.version_info[1], sys.implementation.cache_tag))"])
    return out.strip() if out else None


# 導入先の venv の python で動かす。要求（requirements.txt）から依存をたどり、固定ごとの値を JSON で出す。
_PKG_PROBE = r"""
import sys, json, re
from importlib import metadata
try:
    from packaging.requirements import Requirement
except ImportError:
    try:
        from pip._vendor.packaging.requirements import Requirement
    except ImportError:
        print("null"); sys.exit(0)
def norm(n): return re.sub(r"[-_.]+", "-", n).lower()
arg = json.loads(sys.argv[1])
pins, reqs = arg["pins"], arg["requirements"]
want = {}
queue = []
for line in reqs.splitlines():
    line = line.split(" #")[0].strip()
    if not line or line.startswith(("#", "-")):
        continue
    r = Requirement(line)
    if r.marker is not None and not r.marker.evaluate({"extra": ""}):
        continue
    queue.append((norm(r.name), set(r.extras)))
while queue:
    name, extras = queue.pop()
    known = want.get(name)
    if known is not None and extras <= known:
        continue
    want[name] = (known or set()) | extras
    try:
        dist = metadata.distribution(name)
    except metadata.PackageNotFoundError:
        continue
    for text in dist.requires or []:
        r = Requirement(text)
        if r.marker is not None and not any(r.marker.evaluate({"extra": e}) for e in (want[name] or {""})):
            continue
        queue.append((norm(r.name), set(r.extras)))
def installed(n):
    try: return metadata.version(n)
    except Exception: return None
out = {}
for n, v in pins.items():
    got = installed(n)
    out[n] = got if got is not None else ("-" if n in want else v)
missing = sorted(n for n in want if n not in pins and installed(n) is None)
print(json.dumps({"pins": out, "missing": missing}))
"""


def requirement_lines(path: Path, seen: set[Path] | None = None) -> list[str]:
    """requirements のファイルから要求の行を集める（行末の \\ の継続・コメント・-r で読む別ファイルを pip と同じに扱う）。"""
    seen = set() if seen is None else seen
    real = path.resolve()
    if real in seen:
        return []
    seen.add(real)
    out: list[str] = []
    text = re.sub(r"\\\r?\n", "", path.read_text(encoding="utf-8"))
    for raw in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        m = re.match(r"^(?:-r|--requirement)(?:\s+|=)?(.+)$", line)
        if m:
            out += requirement_lines(path.parent / m.group(1).strip(), seen)
        elif not line.startswith("-"):
            out.append(re.split(r"\s--", line, maxsplit=1)[0].strip())
    return out


def _measure_python_packages(root: Path, prev: bool, _p: str) -> str | None:
    """requirements.txt から実際に要る集まりを求め、固定ごとに入っている版（要るのに無ければ -）で指紋を作る。"""
    pins = constraint_pins(root / "constraints.txt")
    payload = json.dumps({"pins": pins, "requirements": "\n".join(requirement_lines(root / "requirements.txt"))})
    out = run_text([str(venv_python(root, prev)), "-c", _PKG_PROBE, payload], timeout=120)
    if not out:
        return None
    data = json.loads(out)
    if data is None:
        return None
    got = {normalize_name(k): v for k, v in data["pins"].items()}
    for name in data["missing"]:
        got[normalize_name(name)] = "-"
    for name in sorted(got):
        if got[name] != pins.get(name):
            print(f"python_packages: {name} 固定={pins.get(name, '(固定なし)')} / 環境={got[name]}", file=sys.stderr)
    return pins_digest(got)


def _measure_codex_version(root: Path, prev: bool, _p: str) -> str | None:
    out = run_text([str(tool_path(root, "codex", prev) / "bin" / "codex"), "--version"])
    return out.strip().split()[-1] if out and out.strip() else None


def _measure_codex_complete(root: Path, prev: bool, platform: str) -> str | None:
    base = tool_path(root, "codex", prev)
    ok = all(os.access(base / rel, os.X_OK) for rel in codex_required_files(platform))
    return "yes" if ok else "no"


def _measure_codex_files(root: Path, prev: bool, platform: str) -> str | None:
    base = tool_path(root, "codex", prev)
    pairs = []
    for rel in codex_required_files(platform):
        if not (base / rel).is_file():
            return None
        pairs.append((rel, sha256_file(base / rel)))
    return files_digest(pairs)


def _measure_node(root: Path, prev: bool, _p: str) -> str | None:
    out = run_text([str(tool_path(root, "node", prev) / "bin" / "node"), "--version"])
    return out.strip() if out else None


def _measure_node_package(root: Path, prev: bool, name: str) -> str | None:
    modules = tool_path(root, "marp/node_modules", prev)
    if name == "node_lock":
        lock = modules / ".slouch-lock.json"
        digest = sha256_file(lock)
        if digest != sha256_file(root / "tools" / "marp" / "package-lock.json"):
            return None
        for rel, pin in json.loads(lock.read_text(encoding="utf-8"))["packages"].items():
            if not rel or pin.get("optional"):
                continue
            pkg = modules / rel.removeprefix("node_modules/") / "package.json"
            if json.loads(pkg.read_text(encoding="utf-8"))["version"] != pin["version"]:
                return None
        return digest
    if name != "puppeteer" and not os.access(modules / ".bin" / name, os.X_OK):
        return None
    pkg = modules / NODE_PACKAGES[name] / "package.json"
    return json.loads(pkg.read_text(encoding="utf-8"))["version"]


def _measure_chromium(root: Path, _prev: bool, _p: str) -> str | None:
    """Chromium の置き場（`sherpa/providers/codex/sandbox.py::_playwright_dirs` と同じ順）で最初に見つかった部品の名前。"""
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    bases = [Path(env)] if env else [root / "tools" / "ms-playwright", Path.home() / ".cache" / "ms-playwright"]
    mac = _p.startswith("darwin_")
    if mac and not env:
        bases.append(Path.home() / "Library/Caches/ms-playwright")
    for base in bases:
        try:
            if mac:
                for app in ("Chromium", "Google Chrome for Testing"):
                    for exe in base.glob(f"chromium-*/chrome-mac*/{app}.app/Contents/MacOS/{app}"):
                        if exe.is_file() and os.access(exe, os.X_OK):
                            return exe.parents[4].name
                continue
            names = sorted(p.name for p in base.iterdir() if p.name.startswith("chromium"))
        except OSError:
            continue
        if names:
            return ",".join(names)
    return None


def _dpkg_tokens(names: list[str]) -> str | None:
    out = run_text(["dpkg-query", "-W", "-f", "${Package}=${Version}\\n", *names])
    if out is None:
        # 一部が未導入だと非 0 で終わるが、入っている分は出力される
        try:
            r = subprocess.run(["dpkg-query", "-W", "-f", "${Package}=${Version}\\n", *names],
                               capture_output=True, text=True, timeout=60)
            out = r.stdout
        except (OSError, subprocess.SubprocessError):
            return None
    return ",".join(sorted(line for line in out.splitlines() if line))


def _measure_fonts(_root: Path, _prev: bool, _p: str, expected: str = "") -> str | None:
    tokens = [t for t in expected.split(",") if t]
    names = [t.split("=")[0] for t in tokens if "=" in t]
    got = [t for t in (_dpkg_tokens(names) or "").split(",") if t] if names else []
    if "hackgen" in tokens:
        fc = run_text(["fc-list"]) or ""
        if "hackgen" in fc.lower():
            got.append("hackgen")
    return ",".join(sorted(got)) if got else None


def _brew_bin() -> str | None:
    found = shutil.which("brew")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
        if os.access(cand, os.X_OK):
            return cand
    return None


def _measure_casks(names: list[str]) -> str | None:
    """brew で入っている cask のうち、期待の名前に当たるもの（版は見ない）。"""
    brew = _brew_bin()
    out = run_text([brew, "list", "--cask"]) if brew else None
    if out is None:
        return None
    return ",".join(sorted(set(out.split()) & set(names)))


def _measure_debs(expected: str) -> str | None:
    names = [t.split("=")[0] for t in expected.split(",") if "=" in t]
    return _dpkg_tokens(names) if names else None


DOCKER_SAVE_TIMEOUT = 1800
CHILD_STOP_WAIT = 10


class _DeadlineReader:
    """子プロセスの出力を全体の期限つきで読む（期限を過ぎたら TimeoutError）。"""

    def __init__(self, fd: int, deadline: float) -> None:
        self.fd, self.deadline = fd, deadline

    def read(self, n: int = -1) -> bytes:
        chunks: list[bytes] = []
        left = n
        while left != 0:
            wait = self.deadline - time.monotonic()
            if wait <= 0 or not select.select([self.fd], [], [], wait)[0]:
                raise TimeoutError("docker save の読み取りが期限を過ぎました")
            data = os.read(self.fd, min(left, 1 << 20) if left > 0 else 1 << 20)
            if not data:
                break
            chunks.append(data)
            if left > 0:
                left -= len(data)
        return b"".join(chunks)


def _stop_child(proc: subprocess.Popen) -> None:
    """子プロセスを止めて回収する。守ること: 待ちは必ず上限つき（止まらない子で照合を止めない）。"""
    if proc.stdout:
        proc.stdout.close()
    for stop in (proc.terminate, proc.kill):
        if proc.poll() is not None:
            return
        try:
            stop()
        except OSError:
            pass
        try:
            proc.wait(timeout=CHILD_STOP_WAIT)
            return
        except subprocess.TimeoutExpired:
            continue


def _docker_save_config_digest(docker: list[str], ref: str) -> str | None:
    """docker save の出力を流し読みし、Config の blob の SHA-256 が名前と同じなら sha256:<hex> を返す。ディスクには置かない。"""
    proc = subprocess.Popen([*docker, "save", ref], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        reader = _DeadlineReader(proc.stdout.fileno(), time.monotonic() + DOCKER_SAVE_TIMEOUT)
        manifest = None
        hashes: dict[str, str] = {}
        with tarfile.open(fileobj=reader, mode="r|") as tf:
            for m in tf:
                if not m.isfile():
                    continue
                name = m.name.lstrip("./")
                f = tf.extractfile(m)
                if f is None:
                    continue
                if name == "manifest.json":
                    manifest = json.loads(f.read())
                else:
                    h = hashlib.sha256()
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                    hashes[name] = h.hexdigest()
                if manifest is not None and _docker_config_member(manifest, ref) in hashes:
                    break
        if not manifest:
            return None
        config = _docker_config_member(manifest, ref)
        hex_id = os.path.basename(config)
        hex_id = hex_id[:-5] if hex_id.endswith(".json") else hex_id
        return f"sha256:{hex_id}" if hashes.get(config) == hex_id else None
    except (OSError, ValueError, KeyError, tarfile.TarError):
        return None
    finally:
        _stop_child(proc)


def _docker_config_member(manifest: list[dict], ref: str) -> str:
    for entry in manifest:
        if any(t == ref or t.endswith("/" + ref) for t in entry.get("RepoTags") or []):
            return entry.get("Config", "").lstrip("./")
    return manifest[0].get("Config", "").lstrip("./") if manifest else ""


_OCR_IMAGE = "sherpa/ocr-worker:paddleocr-3.7.0-cpu"


def ocr_runtime_image(docker: list[str], ref: str = _OCR_IMAGE) -> tuple[str, str] | None:
    """OCR ワーカーの起動とアプリ更新の照合で使うイメージの名前と ID を得る。"""
    fmt = ('{{.Id}} {{.Os}}/{{.Architecture}} '
           '{{if .Config.Labels}}{{with index .Config.Labels "sherpa.overlay"}}{{json .}}{{end}}{{end}}')
    for candidate in (ref, ref + "-base"):
        out = run_text([*docker, "image", "inspect", "--format", fmt, candidate])
        fields = out.split() if out else []
        if len(fields) < 2 or fields[1] != "linux/amd64":
            return None
        if candidate == ref and fields[2:] == ['"1"']:
            continue
        if len(fields) != 2:
            return None
        return candidate, fields[0]
    return None


def _measure_docker_image(ref: str, expected: str = "", *, app_update: bool = False) -> str | None:
    """① inspect の .Id が期待値と同じならそれを返す ② 違えば docker save の Config の digest を返す。"""
    docker = shlex.split(os.environ.get("SHERPA_DOCKER", "docker"))
    if app_update and ref in (_OCR_IMAGE, "docker.io/" + _OCR_IMAGE):
        inspected = ocr_runtime_image(docker, ref)
        if not inspected:
            return None
        ref, image_id = inspected
    else:
        out = run_text([*docker, "image", "inspect", "--format", "{{.Id}}", ref])
        image_id = out.strip() if out else ""
    if not image_id:
        return None
    if image_id == expected:
        return image_id
    return _docker_save_config_digest(docker, ref)


def _measure_ocr_models(root: Path, _prev: bool, _p: str) -> str | None:
    cache = Path(os.environ.get("SHERPA_OCR_MODEL_CACHE") or root / "data" / "ocr-models")
    lock = root / "docker" / "ocr-models.lock.json"
    if not (cache / "official_models").is_dir() or not lock.is_file():
        return None
    return sha256_file(lock)


SIMPLE_MEASURES: dict[str, Callable[[Path, bool, str], str | None]] = {
    "requirements": lambda root, prev, p: requirements_digest(root),
    "python": _measure_python,
    "python_packages": _measure_python_packages,
    "codex_version": _measure_codex_version,
    "codex_complete": _measure_codex_complete,
    "codex_files_sha256": _measure_codex_files,
    "node": _measure_node,
    "chromium": _measure_chromium,
    "ocr_models": _measure_ocr_models,
}


def measure_component(root: Path, platform: str, prev: bool, name: str, expected: str, *,
                      app_update: bool = False) -> str | None:
    try:
        if name.startswith("docker_image/"):
            return _measure_docker_image(name[len("docker_image/"):], expected, app_update=app_update)
        if name == "chromium_available":
            return "yes" if _measure_chromium(root, prev, platform) else None
        if name in NODE_PACKAGES or name == "node_lock":
            return _measure_node_package(root, prev, name)
        if name == "analysis_tools":
            search = None
            if platform.startswith("darwin_"):
                search = "/usr/bin:/usr/local/bin:/opt/homebrew/bin"
            if not all(shutil.which(cli, path=search) for cli in ANALYSIS_TOOLS.values()):
                return None
            if platform.startswith("darwin_"):
                brew = _brew_bin()
                out = run_text([brew, "list", "--formula"]) if brew else None
                return ",".join(sorted(ANALYSIS_TOOLS.keys() & set(out.split()))) if out else None
            return _measure_debs(expected)
        if platform.startswith("darwin_") and name in DARWIN_CASKS:
            return _measure_casks([t for t in expected.split(",") if t])
        if name == "fonts":
            return _measure_fonts(root, prev, platform, expected)
        if name in ("libreoffice", "docker_engine"):
            return _measure_debs(expected)
        return SIMPLE_MEASURES[name](root, prev, platform)
    except (OSError, ValueError, KeyError):
        return None


def mismatches(expected: dict[str, str], actual: dict[str, str | None], label: str) -> list[str]:
    bad = []
    for name, want in sorted(expected.items()):
        got = actual.get(name)
        if got is None:
            bad.append(f"{name}: {label}を測れません（欠けている）")
        elif name in SET_COMPONENTS:
            missing = sorted(set(want.split(",")) - set(got.split(",")))
            if missing:
                bad.append(f"{name}: {label}に無い部品があります: {','.join(missing)}")
        elif got != want:
            bad.append(f"{name}: パッケージ={want} / {label}={got}")
    return bad


# ---------------------------------------------------------------------------
# PACKAGE-INFO の読み書き・記録
# ---------------------------------------------------------------------------
def read_kv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key] = value
    return out


def info_fingerprint(info: dict[str, str], platform: str) -> dict[str, str] | None:
    prefix = f"fp.{platform}."
    fp = {k[len(prefix):]: v for k, v in info.items() if k.startswith(prefix)}
    return fp or None


def record_fingerprint(record: dict[str, str]) -> dict[str, str]:
    return {k[3:]: v for k, v in record.items() if k.startswith("fp.")}


def measure_expected(root: Path, platform: str, prev: bool, expected: dict[str, str], *,
                     app_update: bool = False) -> dict[str, str | None]:
    return {name: measure_component(root, platform, prev, name, want, app_update=app_update)
            for name, want in expected.items()}


def write_fp_lines(out: Path, measured: dict[str, str | None]) -> None:
    out.write_text("".join(f"fp.{k}={v}\n" for k, v in sorted(measured.items()) if v is not None), encoding="utf-8")


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------
def _excluded(rel: str) -> bool:
    return any(rel == p or rel.startswith(p + "/") for p in EXCLUDE_PREFIXES)


def collect_entries(source: Path, kit: Path | None) -> list[tuple[str, Path]]:
    """(圧縮ファイル内の Sherpa/ からの相対パス, 実ファイル) を並べる。通常ファイルとリンクだけ。"""
    entries: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(source):
        rel_dir = Path(dirpath).relative_to(source).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = sorted(d for d in dirnames if not _excluded(f"{rel_dir}/{d}".lstrip("/")))
        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}".lstrip("/")
            if not _excluded(rel):
                entries.append((rel, Path(dirpath) / name))
    if kit is not None:
        for dirpath, dirnames, filenames in os.walk(kit):
            rel_dir = Path(dirpath).relative_to(kit)
            dirnames[:] = sorted(d for d in dirnames if rel_dir.parts or d not in KIT_SKIP_TOP)
            for name in sorted(filenames):
                rel = (Path(KIT_REL) / rel_dir / name).as_posix()
                if rel_dir.parts[:1] == ("ollama",) and not rel.startswith((
                        f"{KIT_REL}/ollama/dot-ollama/models/blobs/", f"{KIT_REL}/ollama/dot-ollama/models/manifests/")):
                    continue
                entries.append((rel, Path(dirpath) / name))
    return entries


def build_package(args: argparse.Namespace) -> int:
    source = Path(args.source).resolve()
    kit = Path(args.kit).resolve() if args.kit else None
    for needed in ("install.sh", "INSTALL.md", "requirements.txt", "constraints.txt", "scripts/install/codex-version.env"):
        if not (source / needed).is_file():
            print(f"✗ アプリのツリーに {needed} がありません: {source}", file=sys.stderr)
            return 1
    if kit is None or not kit.is_dir():
        print("✗ オフラインの資材（--kit）が必要です（Linux の指紋を資材から求めます）。"
              "先に scripts/offline/make_offline_kit.sh --fetch を実行してください。", file=sys.stderr)
        return 1

    if args.kind == "full" and not list((kit / "codex").glob("codex-package-*.tar.gz")):
        print("✗ オフラインの資材に Codex CLI（codex/codex-package-*.tar.gz）がありません。Codex は必須の部品です。"
              "--skip-codex を付けずに scripts/offline/make_offline_kit.sh --fetch を実行し直してください。", file=sys.stderr)
        return 1
    pins = parse_env_pins(source / "scripts" / "install/codex-version.env")
    kit_platform = os.environ.get("CODEX_PIN_KIT_PLATFORM") or pins.get("CODEX_PIN_KIT_PLATFORM") or "linux_x86_64"
    platforms = [p for p in args.platforms.split(",") if p]
    fingerprints: dict[str, dict[str, str]] = {}
    for platform in platforms:
        if platform == kit_platform:
            fingerprints[platform] = derive_from_kit(source, kit, platform, pins)
            if any(re.match(r"^matplotlib\b", line, re.IGNORECASE) for line in requirement_lines(source / "requirements.txt")):
                check_analysis_kit(source, kit, fingerprints[platform])
        elif platform.startswith("darwin_"):
            fingerprints[platform] = derive_online(source, platform, pins, args.darwin_python)
        else:
            print(f"ⓘ {platform} は資材の対象外のため、このパッケージには指紋を入れません。", file=sys.stderr)

    # ① 版は `+` より前だけ使う ② 中の VERSION は `<版>+<コミット>`（コミット不明なら版だけ）
    args.version = args.version.split("+", 1)[0]
    version_bytes = (f"{args.version}+{args.commit}\n" if args.commit != "unknown" else f"{args.version}\n").encode("utf-8")
    entries = collect_entries(source, kit if args.kind == "full" else None)
    if "VERSION" not in {rel for rel, _ in entries}:
        entries.append(("VERSION", source / "VERSION"))
    names = {rel for rel, _ in entries}
    names.add(PKG_INFO)

    # 先に各ファイルのハッシュを求め、一覧（PACKAGE-INFO を含み、一覧自身は含まない）を作る。
    info_lines = ["# Slouch package info", f"format={INFO_FORMAT}", f"kind={args.kind}",
                  f"version={args.version}", f"commit={args.commit}",
                  "platforms=" + ",".join(sorted(fingerprints))]
    for platform in sorted(fingerprints):
        for comp, value in sorted(fingerprints[platform].items()):
            info_lines.append(f"fp.{platform}.{comp}={value}")
    info_bytes = ("\n".join(info_lines) + "\n").encode("utf-8")

    manifest_lines = [f"{sha256_bytes(info_bytes)}  {PKG_INFO}"]
    for rel, path in entries:
        if rel in (PKG_INFO, PKG_MANIFEST) or path.is_symlink():
            continue
        digest = sha256_bytes(version_bytes) if rel == "VERSION" else sha256_file(path)
        manifest_lines.append(f"{digest}  {rel}")
    manifest_bytes = ("\n".join(manifest_lines) + "\n").encode("utf-8")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive = out_dir / f"sherpa-{args.version}-{args.kind}-{args.commit}.tar.gz"
    tmp = archive.with_name(archive.name + ".part")

    def add_bytes(tf: tarfile.TarFile, name: str, data: bytes) -> None:
        ti = tarfile.TarInfo(f"{TOP}/{name}")
        ti.size, ti.mode, ti.mtime = len(data), 0o644, args.mtime
        tf.addfile(ti, io.BytesIO(data))

    with gzip.GzipFile(tmp, "wb", compresslevel=6, mtime=args.mtime) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
        add_bytes(tf, PKG_INFO, info_bytes)
        add_bytes(tf, PKG_MANIFEST, manifest_bytes)
        for rel, path in entries:
            if rel in (PKG_INFO, PKG_MANIFEST):
                continue
            if rel == "VERSION":
                add_bytes(tf, rel, version_bytes)
                continue
            ti = tf.gettarinfo(str(path), f"{TOP}/{rel}")
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            if ti.isreg():
                with open(path, "rb") as f:
                    tf.addfile(ti, f)
            else:
                tf.addfile(ti)
    os.replace(tmp, archive)
    (out_dir / (archive.name + ".sha256")).write_text(f"{sha256_file(archive)}  {archive.name}\n", encoding="utf-8")
    print(f"created: {archive}（{args.kind}・{len(entries)} ファイル）")
    return 0


# ---------------------------------------------------------------------------
# fp-app / fp-full
# ---------------------------------------------------------------------------
def _load_expected(root: Path, platform: str) -> dict[str, str] | None:
    info = read_kv(root / PKG_INFO)
    return info_fingerprint(info, platform)


def cmd_fp_app(args: argparse.Namespace) -> int:
    root = Path(args.root)
    expected = _load_expected(root, args.platform)
    if expected is None:
        print(f"このパッケージはこのプラットフォーム（{args.platform}）に対応していません。", file=sys.stderr)
        return 2
    record_path = Path(args.record)
    if not record_path.is_file():
        print("前回の成功したインストールの記録がありません（初回導入にはフルのパッケージが必要です）。", file=sys.stderr)
        return 1
    recorded = {k: v for k, v in record_fingerprint(read_kv(record_path)).items()}
    measured = measure_expected(root, args.platform, args.prev, expected, app_update=True)
    bad = mismatches(expected, {k: recorded.get(k) for k in expected}, "前回の記録")
    bad += mismatches(expected, measured, "今の環境")
    if bad:
        print("\n".join(bad), file=sys.stderr)
        return 1
    if args.out:
        write_fp_lines(Path(args.out), measured)
    return 0


def cmd_fp_full(args: argparse.Namespace) -> int:
    root = Path(args.root)
    expected = _load_expected(root, args.platform)
    if expected is None:
        print(f"このパッケージはこのプラットフォーム（{args.platform}）に対応していません。", file=sys.stderr)
        return 2
    measured = measure_expected(root, args.platform, False, expected)
    bad = mismatches(expected, measured, "導入後の環境")
    if bad:
        print("\n".join(bad), file=sys.stderr)
        return 1
    # 資材に無く期待していない部品でも、今あるものは測って記録する。
    for name in ("node", "marp"):
        if name not in expected:
            value = measure_component(root, args.platform, False, name, "")
            if value is not None:
                measured[name] = value
    write_fp_lines(Path(args.out), measured)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build")
    b.add_argument("--kind", choices=("full", "app"), required=True)
    b.add_argument("--source", required=True)
    b.add_argument("--kit")
    b.add_argument("--out-dir", required=True)
    b.add_argument("--version", required=True)
    b.add_argument("--commit", required=True)
    b.add_argument("--platforms", default=",".join(PLATFORMS))
    b.add_argument("--darwin-python", default=DEFAULT_DARWIN_PYTHON)
    b.add_argument("--mtime", type=int, default=int(time.time()))
    b.set_defaults(func=build_package)

    for name, func in (("fp-app", cmd_fp_app), ("fp-full", cmd_fp_full)):
        p = sub.add_parser(name)
        p.add_argument("--root", required=True)
        p.add_argument("--platform", required=True)
        p.add_argument("--out")
        p.add_argument("--prev", action="store_true")
        if name == "fp-app":
            p.add_argument("--record", required=True)
        else:
            p.set_defaults(out=None)
        p.set_defaults(func=func)

    args = ap.parse_args(argv)
    if args.cmd == "fp-full" and not args.out:
        ap.error("fp-full には --out が必要です")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
