"""ES の部分更新（`es.partial`）の単体試験の土台。test_ 接頭辞でないので収集されない。

tmp に資料フォルダ（本文の文書・Office の派生〔rag.md と rag_chunks.jsonl〕・テキスト資料・ソース・重要度の設定）を組み、
外部境界だけを差し替えて動かす: ES は `_es_doc_fake.DocEs`（`es.base._http`）、控えの表は手元の `MarkStore`（`store.es_marks` の 4 つの入口）、
埋め込みは本文の SHA-256 から決まる 8 次元（`embeddings.cfg`／`embeddings.embed`）。文書の列挙・分類・断片の組み立て・重要度の解決は本物。
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from sherpa import embeddings, store, worlds
from sherpa.es import base, build, indices
from sherpa.es import partial as es_partial
from sherpa.store import es_marks
from tests._replace_row import offline_row
from _es_doc_fake import DocEs

WORLD = "esp"
EC = {"provider": "p", "model": "m", "dim": 8}
_COBOL = "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. SAMPLE1.\n       PROCEDURE DIVISION.\n           STOP RUN.\n"


def fake_embed(texts, ec, **kw):
    return [[(b - 128) / 128 for b in hashlib.sha256(t.encode("utf-8")).digest()[:ec["dim"]]] for t in texts]


class MarkStore:
    """控えの表の手元の代わり（`store.es_marks` と同じ入口と意味）。"""

    def __init__(self):
        self.sets: dict = {}

    def read(self, world, *, row):
        s = self.sets.get(world)
        return None if s is None else es_marks.MarkSet(s["index"], s["failures"], dict(s["docs"]))

    def write_all(self, world, index_name, docs, *, row):
        self.sets[world] = {"index": index_name, "failures": 0, "docs": dict(docs)}

    def write_changed(self, world, src, dst, changed, removed, *, reset_failures, row):
        s = self.sets.get(world)
        if s is None or s["index"] != src:
            return False
        for rel in set(removed) - set(changed):
            s["docs"].pop(rel, None)
        s["docs"].update(changed)
        s["index"] = dst
        if reset_failures:
            s["failures"] = 0
        return True

    def note_failure(self, world, index_name, *, row):
        s = self.sets.get(world)
        if s is not None and s["index"] == index_name:
            s["failures"] += 1


class World:
    """tmp の資料フォルダと、その rag の派生の置き場。"""

    def __init__(self, root: Path):
        self.wd = root / "world"
        self.rag = root / "derived" / WORLD / "rag"
        self.wd.mkdir(parents=True)
        self.rag.mkdir(parents=True)

    def text(self, rel: str, lines: list[str]) -> None:
        p = self.wd / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def office(self, rel: str, paras: list[str]) -> None:
        """空の原本と、段落ごとに 1 断片の rag.md・rag_chunks.jsonl を書く（OCR の公開も段落を足すことで表す）。"""
        (self.wd / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.wd / rel).write_bytes(b"")
        md, rows = ["# AI検索用文書", ""], []
        for i, t in enumerate(paras):
            cid = f"rag-chunk:{hashlib.sha1(f'{rel}{i}'.encode()).hexdigest()[:24]}"
            md += [f"<!-- chunk:{cid} -->", t, ""]
            rows.append(json.dumps({"chunk_id": cid, "source_rel_path": rel, "content_type": "paragraph",
                                    "body": t}, ensure_ascii=False))
        out = self.rag / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        Path(str(out) + ".rag.md").write_text("\n".join(md), encoding="utf-8")
        Path(str(out) + ".rag_chunks.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")

    def source(self, rel: str) -> None:
        p = self.wd / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_COBOL, encoding="utf-8")

    def importance(self, folder: str, rule: str) -> None:
        p = self.wd / folder / "_重要度.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(rule + "\n", encoding="utf-8")

    def _derived(self, rel: str) -> list[Path]:
        return [Path(str(self.rag / rel) + s) for s in (".rag.md", ".rag_chunks.jsonl")]

    def remove(self, rel: str) -> None:
        (self.wd / rel).unlink()
        for p in self._derived(rel):
            p.unlink(missing_ok=True)

    def move(self, rel: str, new: str) -> None:
        (self.wd / new).parent.mkdir(parents=True, exist_ok=True)
        (self.wd / rel).rename(self.wd / new)
        for p, q in zip(self._derived(rel), self._derived(new)):
            if p.exists():
                q.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(p, q)

    def docs(self) -> list[str]:
        """ES に入る文書の rel（ソース・重要度の設定を除く）。"""
        return sorted(p.relative_to(self.wd).as_posix() for p in self.wd.rglob("*")
                      if p.is_file() and p.suffix != ".cbl" and p.name != "_重要度.txt")


def seed_world(w: World, n_text: int = 12, n_office: int = 8) -> None:
    for i in range(n_text):
        w.text(f"手順/t{i:02d}.md", [f"手順書 {i} の {j} 行目 処理番号 JOB-{i:04d}" for j in range(1 + (i * 17) % 70)])
    for i in range(n_office):
        w.office(f"設計/o{i:02d}.docx", [f"設計書 {i} の段落 {j} 項目 ITM-{i:03d}" for j in range(1 + i % 4)])
    w.text("台帳/一覧.csv", ["番号,名前", *(f"{k},品目{k}" for k in range(5))])
    w.source("src/sample.cbl")


class Harness:
    """外部境界を差し替え、同じ資料フォルダを部分更新と全体の作り直しの両方で ES へ入れる。"""

    def __init__(self, monkeypatch, tmp_path: Path):
        self.mp = monkeypatch
        self.world = World(tmp_path)
        monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
        monkeypatch.setenv("SHERPA_OBSERVATION_DIR", str(tmp_path / "observations"))
        monkeypatch.setenv("SHERPA_USE_FIXTURES", "1")
        monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
        monkeypatch.setattr(worlds, "world_dir", lambda w: self.world.wd if w == WORLD else None)
        monkeypatch.setattr(embeddings, "cfg", lambda settings=None, **kw: dict(EC))
        monkeypatch.setattr(embeddings, "embed", fake_embed)
        monkeypatch.setattr(embeddings, "cloud_selected_but_unavailable", lambda *a, **k: False)
        monkeypatch.setattr(store, "get_system_settings", lambda *a, **k: {})
        monkeypatch.setattr(base, "available", lambda: True)
        monkeypatch.setattr(base, "_embed_system_settings_snapshot", lambda: {})
        self.row = offline_row(WORLD)
        self.es = DocEs(WORLD)
        self.marks = MarkStore()

    def use(self, es: DocEs, marks: MarkStore) -> None:
        self.mp.setattr(base, "_http", es.req)
        for name in ("read", "write_all", "write_changed", "note_failure"):
            self.mp.setattr(es_marks, name, getattr(marks, name))

    def update(self, sig: str) -> dict:
        """部分更新の道（`partial.update_world`）で、試験の ES・控えへ入れる。"""
        self.use(self.es, self.marks)
        indices._building.pop(WORLD, None)
        return es_partial.update_world(WORLD, content_sig=sig, row=self.row)

    def rebuild(self, sig: str) -> DocEs:
        """同じ資料フォルダを、空の偽の ES へ全体の作り直しで入れる（比べる相手）。"""
        es = DocEs(WORLD)
        self.use(es, MarkStore())
        res = build.index_world(WORLD, content_sig=sig, row=self.row)
        assert res.get("available") is True and not res.get("error"), res
        self.use(self.es, self.marks)
        return es
