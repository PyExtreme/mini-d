"""Background worker: takes scout tasks off a Redis Stream and answers them with run_agent.

A task is a stream entry holding a task id. Its state is a hash, scout:task:<id>, that
scout creates and the worker updates: status, attempts, the answer, and a checkpoint after
every tool round. The entry is acknowledged only once the hash says done or failed.

A worker that dies leaves its entry pending. After CLAIM_IDLE seconds another worker
claims it and carries on from the last checkpoint instead of starting over. A live
worker touches its entry every CLAIM_IDLE / 3 seconds, so a slow task isn't taken
from it.

Run with: python -m app.worker
"""

import asyncio
import json
import logging
import os
import signal
import socket
import time
from contextlib import aclosing, suppress

import redis.asyncio as redis
from openai import AsyncOpenAI

from app import main as scout

CONSUMER = os.environ.get("HOSTNAME") or socket.gethostname()
CLAIM_IDLE = float(os.environ.get("SCOUT_TASK_CLAIM_IDLE_SECONDS", "60"))
MAX_ATTEMPTS = int(os.environ.get("SCOUT_TASK_MAX_ATTEMPTS", "3"))

log = logging.getLogger("worker")


async def next_task(r) -> tuple[str, str] | None:
    """(entry id, task id): first an entry a dead worker left behind, then a new one."""
    _, claimed, _ = await r.xautoclaim(
        scout.TASK_STREAM, scout.TASK_GROUP, CONSUMER, int(CLAIM_IDLE * 1000), "0-0", count=1
    )
    if not claimed:
        got = await r.xreadgroup(scout.TASK_GROUP, CONSUMER, {scout.TASK_STREAM: ">"}, count=1, block=2000)
        claimed = got[0][1] if got else []
    for entry_id, fields in claimed:
        return entry_id, (fields or {}).get("task", "")
    return None


async def finish(r, entry_id: str):
    """Acknowledge the entry and delete it. Only already-delivered entries are deleted,
    which keeps the group's lag (what KEDA scales on) valid."""
    async with r.pipeline(transaction=True) as p:
        p.xack(scout.TASK_STREAM, scout.TASK_GROUP, entry_id)
        p.xdel(scout.TASK_STREAM, entry_id)
        await p.execute()


async def keep_claimed(r, entry_id: str):
    while True:
        await asyncio.sleep(CLAIM_IDLE / 3)
        await r.xclaim(scout.TASK_STREAM, scout.TASK_GROUP, CONSUMER, 0, [entry_id], justid=True)


async def run_task(r, entry_id: str, task_id: str):
    key = scout.task_key(task_id)
    t = await r.hgetall(key)
    if not t or t["status"] in ("done", "failed"):  # expired, or finished before an ack was lost
        await finish(r, entry_id)
        return
    attempts = await r.hincrby(key, "attempts", 1)
    if attempts > MAX_ATTEMPTS:
        log.warning("task %s: giving up after %d attempts", task_id, MAX_ATTEMPTS)
        await r.hset(key, mapping={"status": "failed", "error": f"gave up after {MAX_ATTEMPTS} attempts",
                                   "updated": time.time()})
        await finish(r, entry_id)
        return

    resume = json.loads(t["checkpoint"]) if t.get("checkpoint") else None
    answer = [resume["answer"]] if resume else []
    calls = list(resume["tool_calls"]) if resume else []
    log.info("task %s: attempt %d, %s", task_id, attempts,
             f"resuming after round {resume['round']}" if resume else "starting")
    await r.hset(key, mapping={"status": "running", "worker": CONSUMER, "updated": time.time()})

    async def checkpoint(cp: dict):
        cp = {**cp, "answer": "".join(answer), "tool_calls": calls}
        await r.hset(key, mapping={"checkpoint": json.dumps(cp), "round": cp["round"], "updated": time.time()})
        log.info("task %s: checkpoint after round %d", task_id, cp["round"])

    keeper = asyncio.create_task(keep_claimed(r, entry_id))
    try:
        async with aclosing(scout.run_agent(t["question"], int(t["top_k"]), resume, checkpoint)) as events:
            async for event, data in events:
                if event == "sources":
                    await r.hset(key, "sources", json.dumps(data))
                elif event == "token":
                    answer.append(data["text"])
                elif event == "tool_call":
                    calls.append(data)
                elif event == "error":
                    await r.hset(key, mapping={"status": "failed", "error": data["detail"], "updated": time.time()})
                elif event == "done":
                    await r.hset(key, mapping={
                        "status": "done", "answer": "".join(answer), "model": data["model"],
                        "tool_calls": json.dumps(calls), "updated": time.time(),
                    })
                    await r.hdel(key, "checkpoint")
                    log.info("task %s: done, %d tokens, %d tool calls", task_id, data["tokens"], len(calls))
    finally:
        keeper.cancel()
        with suppress(asyncio.CancelledError):
            await keeper
    await finish(r, entry_id)


async def main():
    stopping = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopping.set)
    r = redis.from_url(scout.REDIS_URL, decode_responses=True)
    await scout.create_group(r)
    scout.state["llm"] = AsyncOpenAI(base_url=scout.MODEL_BASE_URL, api_key=scout.MODEL_API_KEY)
    log.info("worker %s on %s, model %s at %s", CONSUMER, scout.TASK_STREAM, scout.MODEL_NAME, scout.MODEL_BASE_URL)
    # On SIGTERM, finish the task in hand (within the grace period) and take no more.
    while not stopping.is_set():
        task = await next_task(r)
        if task:
            await run_task(r, *task)
    # Leave the group, or every pod that ever ran stays listed in it. Only with nothing
    # pending: deleting a consumer drops its pending entries.
    if not await r.xpending_range(scout.TASK_STREAM, scout.TASK_GROUP, "-", "+", 1, consumername=CONSUMER):
        await r.xgroup_delconsumer(scout.TASK_STREAM, scout.TASK_GROUP, CONSUMER)
    log.info("worker %s stopping", CONSUMER)
    await r.aclose()


if __name__ == "__main__":
    asyncio.run(main())
