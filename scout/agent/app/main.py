"""scout v0: answer questions about Kubernetes and llm-d docs with retrieval + a model."""

import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
from fastapi import FastAPI, HTTPException, Response
from fastembed import TextEmbedding
from openai import AsyncOpenAI, OpenAIError
from pydantic import BaseModel, Field

DATA_DIR = Path(os.environ.get("SCOUT_DATA_DIR", "data"))
EMBED_MODEL = os.environ.get("SCOUT_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
EMBED_CACHE = os.environ.get("SCOUT_EMBED_CACHE")  # None -> fastembed's default cache
MODEL_BASE_URL = os.environ.get("SCOUT_MODEL_BASE_URL", "http://sim/v1")
MODEL_NAME = os.environ.get("SCOUT_MODEL_NAME", "Qwen/Qwen3-0.6B")
MODEL_API_KEY = os.environ.get("SCOUT_MODEL_API_KEY", "not-needed")
TOP_K = int(os.environ.get("SCOUT_TOP_K", "4"))
CHUNK_CHARS = int(os.environ.get("SCOUT_CHUNK_CHARS", "1200"))
EMBED_BATCH = int(os.environ.get("SCOUT_EMBED_BATCH", "4"))

log = logging.getLogger("scout")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

state: dict = {}


def strip_front_matter(text: str) -> str:
    """Drop the YAML header Kubernetes docs pages start with."""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4 :]
    return text


def chunk(text: str, size: int) -> list[str]:
    """Group paragraphs into chunks of roughly `size` characters."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks, current = [], ""
    for p in paragraphs:
        if current and len(current) + len(p) > size:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{p}" if current else p
    if current:
        chunks.append(current)
    return chunks


def load_corpus(data_dir: Path) -> list[dict]:
    docs = []
    for path in sorted(data_dir.glob("*.md")):
        for i, text in enumerate(chunk(strip_front_matter(path.read_text()), CHUNK_CHARS)):
            docs.append({"source": path.name, "chunk": i, "text": text})
    return docs


@asynccontextmanager
async def lifespan(app: FastAPI):
    t0 = time.monotonic()
    embedder = TextEmbedding(EMBED_MODEL, cache_dir=EMBED_CACHE)
    chunks = load_corpus(DATA_DIR)
    if not chunks:
        raise RuntimeError(f"no *.md files found in {DATA_DIR}")
    texts = [c["text"] for c in chunks]
    vectors = np.array(list(embedder.embed(texts, batch_size=EMBED_BATCH)), dtype=np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    state.update(
        embedder=embedder,
        chunks=chunks,
        vectors=vectors,
        llm=AsyncOpenAI(base_url=MODEL_BASE_URL, api_key=MODEL_API_KEY),
    )
    log.info("indexed %d chunks from %s in %.1fs", len(chunks), DATA_DIR, time.monotonic() - t0)
    yield
    state.clear()


app = FastAPI(title="scout", lifespan=lifespan)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=TOP_K, ge=1, le=10)


class Source(BaseModel):
    source: str
    chunk: int
    score: float
    preview: str


class AskResponse(BaseModel):
    answer: str
    model: str
    sources: list[Source]


def retrieve(question: str, k: int) -> list[tuple[dict, float]]:
    q = np.array(next(state["embedder"].query_embed([question])), dtype=np.float32)
    q /= np.linalg.norm(q)
    scores = state["vectors"] @ q
    top = np.argsort(-scores)[:k]
    return [(state["chunks"][i], float(scores[i])) for i in top]


@app.post("/ask", response_model=AskResponse)
async def ask(req: AskRequest) -> AskResponse:
    hits = retrieve(req.question, req.top_k)
    context = "\n\n---\n\n".join(f"[{c['source']}]\n{c['text']}" for c, _ in hits)
    messages = [
        {
            "role": "system",
            "content": "Answer using only the context. Cite the [source] you used. "
            "If the context does not contain the answer, say so.",
        },
        {"role": "user", "content": f"Context:\n{context}\n\nQuestion: {req.question}"},
    ]
    try:
        resp = await state["llm"].chat.completions.create(
            model=MODEL_NAME, messages=messages, max_tokens=300
        )
    except OpenAIError as e:
        log.warning("model call failed: %s", e)
        raise HTTPException(status_code=502, detail=f"model call failed: {type(e).__name__}")
    return AskResponse(
        answer=resp.choices[0].message.content or "",
        model=resp.model,
        sources=[
            Source(source=c["source"], chunk=c["chunk"], score=round(s, 3), preview=c["text"][:160])
            for c, s in hits
        ],
    )


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/readyz")
def readyz(response: Response) -> dict:
    if "vectors" not in state:
        response.status_code = 503
        return {"status": "loading"}
    return {"status": "ready", "chunks": len(state["chunks"])}
