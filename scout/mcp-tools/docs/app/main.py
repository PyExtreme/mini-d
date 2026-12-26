"""MCP server with one tool, search_docs: semantic search over the docs in data/."""

import logging
import os
import re
import time
from pathlib import Path

import numpy as np
from fastembed import TextEmbedding
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

DATA_DIR = Path(os.environ.get("DOCS_DATA_DIR", "data"))
EMBED_MODEL = os.environ.get("DOCS_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
EMBED_CACHE = os.environ.get("DOCS_EMBED_CACHE")  # None -> fastembed's default cache
CHUNK_CHARS = int(os.environ.get("DOCS_CHUNK_CHARS", "1200"))
EMBED_BATCH = int(os.environ.get("DOCS_EMBED_BATCH", "4"))
# Host headers to accept (DNS rebinding protection). Entries ending in :* match any port.
ALLOWED_HOSTS = os.environ.get("MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*").split(",")

log = logging.getLogger("docs")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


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


# Built at import, before uvicorn opens the port: the startup probe waits for it.
t0 = time.monotonic()
embedder = TextEmbedding(EMBED_MODEL, cache_dir=EMBED_CACHE)
chunks = load_corpus(DATA_DIR)
if not chunks:
    raise RuntimeError(f"no *.md files found in {DATA_DIR}")
vectors = np.array(
    list(embedder.embed([c["text"] for c in chunks], batch_size=EMBED_BATCH)), dtype=np.float32
)
vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
log.info("indexed %d chunks from %s in %.1fs", len(chunks), DATA_DIR, time.monotonic() - t0)

mcp = MCPServer("docs", version="0.1.1")


@mcp.tool()
def search_docs(query: str, top_k: int = 3) -> list[dict]:
    """Search the Kubernetes and llm-d docs. Returns the top_k most relevant chunks,
    each with its source file, chunk number, similarity score and text."""
    top_k = max(1, min(top_k, 10))
    q = np.array(next(embedder.query_embed([query])), dtype=np.float32)
    q /= np.linalg.norm(q)
    scores = vectors @ q
    top = np.argsort(-scores)[:top_k]
    return [{**chunks[i], "score": round(float(scores[i]), 3)} for i in top]


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "chunks": len(chunks)})


# Stateless: no MCP session to pin a client to one pod, so the Service can spread calls.
app = mcp.streamable_http_app(
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=ALLOWED_HOSTS
    ),
)
