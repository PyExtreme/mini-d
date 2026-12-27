"""scout: answer questions about Kubernetes and llm-d with a model and tools served over MCP."""

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress

import httpx2
import redis.asyncio as redis
from fastapi import FastAPI, HTTPException, Path, Response
from fastapi.responses import StreamingResponse
from mcp import Client
from openai import AsyncOpenAI, OpenAIError
from pydantic import BaseModel, Field

MODEL_BASE_URL = os.environ.get("SCOUT_MODEL_BASE_URL", "http://sim/v1")
MODEL_NAME = os.environ.get("SCOUT_MODEL_NAME", "Qwen/Qwen3-0.6B")
MODEL_API_KEY = os.environ.get("SCOUT_MODEL_API_KEY", "not-needed")
TOP_K = int(os.environ.get("SCOUT_TOP_K", "4"))
MAX_TOKENS = int(os.environ.get("SCOUT_MAX_TOKENS", "300"))
# A stream that sends nothing for longer than a proxy's idle timeout gets cut.
HEARTBEAT_SECONDS = float(os.environ.get("SCOUT_HEARTBEAT_SECONDS", "15"))
# MCP servers as name=url pairs. Their tools are listed on every request.
MCP_SERVERS = dict(
    pair.split("=", 1)
    for pair in os.environ.get("SCOUT_MCP_SERVERS", "docs=http://scout-docs/mcp").split(",")
    if pair
)
SEARCH_TOOL = os.environ.get("SCOUT_SEARCH_TOOL", "search_docs")  # always called first
TOOL_ROUNDS = int(os.environ.get("SCOUT_TOOL_ROUNDS", "3"))  # model turns that may call tools
TOOL_CHOICE = os.environ.get("SCOUT_TOOL_CHOICE", "auto")  # "required" forces a call each round
TOOL_TIMEOUT = float(os.environ.get("SCOUT_TOOL_TIMEOUT_SECONDS", "15"))
TOOL_RESULT_CHARS = int(os.environ.get("SCOUT_TOOL_RESULT_CHARS", "2000"))
MCP_API_KEY = os.environ.get("SCOUT_MCP_API_KEY")  # sent as a bearer token, e.g. to an AI gateway
# Background tasks (POST /tasks) need Redis: a stream for the queue, a hash per task.
REDIS_URL = os.environ.get("SCOUT_REDIS_URL")
TASK_STREAM, TASK_GROUP = "scout:tasks", "workers"
TASK_TTL = 24 * 3600  # seconds a task and its answer are kept

log = logging.getLogger("scout")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    state["llm"] = AsyncOpenAI(base_url=MODEL_BASE_URL, api_key=MODEL_API_KEY)
    log.info("model %s at %s, tool servers %s", MODEL_NAME, MODEL_BASE_URL, MCP_SERVERS)
    if REDIS_URL:
        state["redis"] = redis.from_url(REDIS_URL, decode_responses=True)
        try:
            await create_group(state["redis"])
        except redis.RedisError as e:  # workers create it too
            log.warning("could not create the task group: %s", e)
    yield
    if "redis" in state:
        await state["redis"].aclose()
    state.clear()


async def create_group(r):
    """The workers' consumer group, from the start of the stream, so KEDA can read its lag."""
    try:
        await r.xgroup_create(TASK_STREAM, TASK_GROUP, id="0", mkstream=True)
    except redis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise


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
    tool_calls: list[dict]


def build_messages(question: str, hits: list[dict]) -> list[dict]:
    context = "\n\n---\n\n".join(f"[{h['source']}]\n{h['text']}" for h in hits)
    return [
        {
            "role": "system",
            "content": "Answer using the context and, when you need to look at the cluster "
            "or compute something, the tools. Cite the [source] you used. If neither has the "
            "answer, say so.",
        },
        {"role": "user", "content": f"Context:\n{context}\n\nQuestion: {question}"},
    ]


class Bearer(httpx2.Auth):
    def __init__(self, token: str):
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


async def connect(stack: AsyncExitStack) -> dict:
    """Open a client to each MCP server and list its tools: {tool name: (client, tool)}.
    A server that can't be reached is left out, so its tools are missing for this request."""

    async def one(name: str, url: str):
        try:
            auth = Bearer(MCP_API_KEY) if MCP_API_KEY else None
            client = await stack.enter_async_context(
                Client(url, auth=auth, read_timeout_seconds=TOOL_TIMEOUT)
            )
            return [(t.name, (client, t)) for t in (await client.list_tools()).tools]
        except Exception as e:  # any failure here only means fewer tools
            log.warning("tool server %s (%s) unavailable: %r", name, url, e)
            return []

    tools = {}
    for name, url in MCP_SERVERS.items():  # in turn: the exit stack isn't safe to share across tasks
        tools.update(await one(name, url))
    return tools


async def call_tool(tools: dict, name: str, arguments: str | dict) -> tuple[bool, str, dict | None]:
    """Run one tool. Returns (ok, text for the model, structured result)."""
    if name not in tools:
        return False, f"no tool named {name!r}", None
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            return False, "the arguments are not valid JSON", None
    client, _ = tools[name]
    try:
        r = await client.call_tool(name, arguments)
    except Exception as e:  # the server went away mid-request, timed out, ...
        log.warning("tool %s failed: %r", name, e)
        return False, f"calling {name} failed: {type(e).__name__}", None
    text = "\n".join(c.text for c in r.content if c.type == "text")
    return not r.is_error, text[:TOOL_RESULT_CHARS], r.structured_content


def tool_spec(tool) -> dict:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": tool.input_schema,
        },
    }


async def model_chunks(messages: list[dict], **kwargs):
    stream = await state["llm"].chat.completions.create(
        model=MODEL_NAME, messages=messages, max_tokens=MAX_TOKENS, stream=True, **kwargs
    )
    async with stream:
        async for chunk in stream:
            yield chunk


async def run_agent(question: str, top_k: int, resume: dict | None = None, checkpoint=None):
    """Yield (event, data): sources, then any number of token, tool_call and tool_result,
    then done or error.

    After each round of tool calls, `checkpoint` (if given) is awaited with
    {"round", "sources", "messages"}. Passing that back as `resume` carries on from there."""
    t0 = time.monotonic()
    model, tokens, finish, n_calls = MODEL_NAME, 0, None, 0
    async with AsyncExitStack() as stack:
        tools = await connect(stack)
        if resume:
            sources, messages, first = resume["sources"], resume["messages"], resume["round"]
        else:
            ok, text, result = await call_tool(tools, SEARCH_TOOL, {"query": question, "top_k": top_k})
            hits = (result or {}).get("result", []) if ok else []
            if not ok:
                log.warning("%s failed, answering without context: %s", SEARCH_TOOL, text)
            sources = [
                Source(source=h["source"], chunk=h["chunk"], score=h["score"], preview=h["text"][:160])
                .model_dump()
                for h in hits
            ]
            messages, first = build_messages(question, hits), 0
        yield "sources", sources
        specs = [tool_spec(t) for _, t in tools.values()]
        try:
            for round_ in range(first, TOOL_ROUNDS + 1):
                kwargs = {}
                if specs:
                    choice = "none" if round_ == TOOL_ROUNDS else TOOL_CHOICE
                    kwargs = {"tools": specs, "tool_choice": choice}
                calls: dict[int, dict] = {}
                async for chunk in model_chunks(messages, **kwargs):
                    model = chunk.model or model
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    finish = choice.finish_reason or finish
                    if choice.delta.content:
                        tokens += 1
                        yield "token", {"text": choice.delta.content}
                    for d in choice.delta.tool_calls or []:
                        c = calls.setdefault(d.index, {"id": "", "name": "", "arguments": ""})
                        c["id"] = d.id or c["id"]
                        if d.function:
                            c["name"] += d.function.name or ""
                            c["arguments"] += d.function.arguments or ""
                if not calls:
                    break
                messages.append({
                    "role": "assistant",
                    "tool_calls": [
                        {"id": c["id"], "type": "function",
                         "function": {"name": c["name"], "arguments": c["arguments"]}}
                        for c in calls.values()
                    ],
                })
                for c in calls.values():
                    n_calls += 1
                    yield "tool_call", {"name": c["name"], "arguments": c["arguments"]}
                    ok, text, _ = await call_tool(tools, c["name"], c["arguments"])
                    yield "tool_result", {"name": c["name"], "ok": ok, "preview": text[:200]}
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": text})
                if checkpoint:
                    await checkpoint({"round": round_ + 1, "sources": sources, "messages": messages})
        except OpenAIError as e:
            log.warning("model call failed after %d tokens: %s", tokens, e)
            yield "error", {"detail": f"model call failed: {type(e).__name__}"}
            return
    log.info("answer done: %d tokens, %d tool calls in %.1fs", tokens, n_calls, time.monotonic() - t0)
    yield "done", {"model": model, "tokens": tokens, "tool_calls": n_calls, "finish_reason": finish}


@app.post("/ask", response_model=AskResponse)
async def ask(req: AskRequest) -> AskResponse:
    answer, sources, calls, model = [], [], [], MODEL_NAME
    async with aclosing(run_agent(req.question, req.top_k)) as events:
        async for event, data in events:
            if event == "sources":
                sources = data
            elif event == "token":
                answer.append(data["text"])
            elif event == "tool_call":
                calls.append(data)
            elif event == "error":
                raise HTTPException(status_code=502, detail=data["detail"])
            elif event == "done":
                model = data["model"]
    return AskResponse(answer="".join(answer), model=model, sources=sources, tool_calls=calls)


def sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


async def with_heartbeat(items, seconds: float):
    """Yield from an async iterator, and None each time `seconds` pass without an item.
    The iterator runs in one task of its own: MCP clients must be closed by the task that
    opened them."""
    queue: asyncio.Queue = asyncio.Queue(maxsize=64)

    async def pump():
        try:
            async for item in items:
                await queue.put((True, item))
        except Exception as e:
            await queue.put((False, e))
            return
        await queue.put((False, None))

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                ok, item = await asyncio.wait_for(queue.get(), seconds)
            except TimeoutError:
                yield None
                continue
            if ok:
                yield item
            elif item is None:
                return
            else:
                raise item
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def stream_answer(question: str, top_k: int):
    """SSE: one event per item from run_agent, and `: ping` while nothing happens."""
    async for item in with_heartbeat(run_agent(question, top_k), HEARTBEAT_SECONDS):
        yield ": ping\n\n" if item is None else sse(*item)


@app.post("/ask/stream")
async def ask_stream(req: AskRequest) -> StreamingResponse:
    return StreamingResponse(
        stream_answer(req.question, req.top_k),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


def task_key(task_id: str) -> str:
    return f"scout:task:{task_id}"


@app.post("/tasks", status_code=202)
async def create_task(req: AskRequest) -> dict:
    """Queue a question for a background worker. Poll GET /tasks/{id} for the answer."""
    r = state.get("redis")
    if r is None:
        raise HTTPException(status_code=404, detail="background tasks are off (no SCOUT_REDIS_URL)")
    task_id, now = uuid.uuid4().hex, time.time()
    try:
        async with r.pipeline(transaction=True) as p:
            p.hset(task_key(task_id), mapping={
                "status": "queued", "question": req.question, "top_k": req.top_k,
                "attempts": 0, "created": now, "updated": now,
            })
            p.expire(task_key(task_id), TASK_TTL)
            p.xadd(TASK_STREAM, {"task": task_id})
            await p.execute()
    except redis.RedisError as e:
        log.warning("could not queue a task: %s", e)
        raise HTTPException(status_code=503, detail="the task queue is unavailable")
    return {"id": task_id, "status": "queued"}


@app.get("/tasks/{task_id}")
async def get_task(task_id: str = Path(pattern="^[0-9a-f]{32}$")) -> dict:
    r = state.get("redis")
    if r is None:
        raise HTTPException(status_code=404, detail="background tasks are off (no SCOUT_REDIS_URL)")
    try:
        t = await r.hgetall(task_key(task_id))
    except redis.RedisError:
        raise HTTPException(status_code=503, detail="the task queue is unavailable")
    if not t:
        raise HTTPException(status_code=404, detail="no such task")
    return {
        "id": task_id,
        "status": t["status"],
        "question": t["question"],
        "attempts": int(t.get("attempts", 0)),
        "round": int(t.get("round", 0)),
        "worker": t.get("worker"),
        "answer": t.get("answer"),
        "model": t.get("model"),
        "error": t.get("error"),
        "sources": json.loads(t.get("sources", "[]")),
        "tool_calls": json.loads(t.get("tool_calls", "[]")),
        "created": float(t["created"]),
        "updated": float(t["updated"]),
    }


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/readyz")
def readyz(response: Response) -> dict:
    # Ready as soon as it runs: a tool server or the model being down shouldn't take
    # scout out of the Service, it answers with what it has.
    if "llm" not in state:
        response.status_code = 503
        return {"status": "starting"}
    return {"status": "ready"}
