"""BM25 retrieval over the policy knowledge base.

Small and dependency-free on purpose: with ~25 short sections, lexical search
is easy to debug, and the retrieval eval (``evals/retrieval.jsonl``) tells us
when it stops being good enough to justify embeddings.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from importlib import resources

STOP = set("a an the and or of to in on for is are be by with when it its this that as at from not can only any who how what".split())


def tokenize(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    out = []
    for w in words:
        if w in STOP:
            continue
        # Light stemming: refunds -> refund, charged -> charge.
        for suf in ("ing", "ed", "es", "s"):
            if len(w) > 4 and w.endswith(suf):
                w = w[: -len(suf)]
                break
        out.append(w)
    return out


@dataclass(frozen=True)
class Chunk:
    doc: str
    section: str
    text: str

    @property
    def id(self) -> str:
        return f"{self.doc}#{self.section}"


def load_chunks() -> list[Chunk]:
    chunks = []
    for f in sorted(resources.files("opsagent.kb").iterdir(), key=lambda p: p.name):
        if not f.name.endswith(".md"):
            continue
        doc = f.name[:-3]
        title, section, buf = "", None, []
        for line in f.read_text().splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
            elif line.startswith("## "):
                if section:
                    chunks.append(Chunk(doc, section, f"{title}: {section}. " + " ".join(buf).strip()))
                section, buf = line[3:].strip(), []
            elif line.strip():
                buf.append(line.strip())
        if section:
            chunks.append(Chunk(doc, section, f"{title}: {section}. " + " ".join(buf).strip()))
    return chunks


class BM25:
    def __init__(self, chunks: list[Chunk], k1: float = 1.4, b: float = 0.75):
        self.chunks = chunks
        self.k1, self.b = k1, b
        self.docs = [tokenize(c.text) for c in chunks]
        self.avgdl = sum(len(d) for d in self.docs) / len(self.docs)
        df = Counter(t for d in self.docs for t in set(d))
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.tf = [Counter(d) for d in self.docs]

    def search(self, query: str, k: int = 3) -> list[tuple[Chunk, float]]:
        q = tokenize(query)
        scores = []
        for i, tf in enumerate(self.tf):
            dl = len(self.docs[i])
            s = 0.0
            for t in q:
                if t in tf:
                    s += self.idf[t] * tf[t] * (self.k1 + 1) / (tf[t] + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
            scores.append(s)
        order = sorted(range(len(scores)), key=lambda i: -scores[i])[:k]
        return [(self.chunks[i], scores[i]) for i in order if scores[i] > 0]


_INDEX: BM25 | None = None


def index() -> BM25:
    global _INDEX
    if _INDEX is None:
        _INDEX = BM25(load_chunks())
    return _INDEX
