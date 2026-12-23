#!/usr/bin/env python3
"""Send the same chat requests to all three setups at the same moments.

Run it on a cluster node (it uses ClusterIPs and pod IPs), after setup.sh:
    python3 load.py --tenants 16 --rate 9 --requests 180 --runs 5 --out many.json

Each request is one tenant's long system prompt plus a new question. Every run
makes new system prompts, so all three caches start without them.
"""
import argparse
import http.client
import json
import random
import string
import subprocess
import threading
import time
import urllib.request

SETUPS = {
    "service": ("bench-service", "sim-model-server"),
    "queue": ("bench-queue", "mini-picker"),
    "prefix": ("bench-prefix", "mini-picker"),
}


def kubectl(*args):
    return json.loads(subprocess.check_output(["kubectl", *args, "-o", "json"]))


def discover():
    out = {}
    for name, (ns, svc) in SETUPS.items():
        pods = kubectl("get", "pods", "-n", ns, "-l", "mini-d/variant=sim")["items"]
        out[name] = {
            "host": kubectl("get", "svc", "-n", ns, svc)["spec"]["clusterIP"],
            "pods": sorted(p["status"]["podIP"] for p in pods),
        }
    return out


def metrics(ip):
    """Sum of each metric over its label sets."""
    out = {}
    with urllib.request.urlopen(f"http://{ip}:8000/metrics", timeout=5) as r:
        for line in r.read().decode().splitlines():
            if line and line[0] != "#":
                name, value = line.split("{")[0].split()[0], line.split()[-1]
                out[name] = out.get(name, 0) + float(value)
    return out


def words(rng, n):
    return " ".join("".join(rng.choices(string.ascii_lowercase, k=rng.randint(3, 7))) for _ in range(n))


def request(host, at, body, out, i):
    time.sleep(max(0, at - time.time()))
    start = time.time()
    try:
        c = http.client.HTTPConnection(host, 80, timeout=120)
        c.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
        r = c.getresponse()
        ttft = None
        while line := r.readline():
            if ttft is None and line.startswith(b"data:") and b'"content":"' in line.replace(b" ", b"").replace(b'"content":""', b""):
                ttft = time.time() - start
        out[i] = {"status": r.status, "ttft": ttft, "total": time.time() - start, "late": start - at}
        c.close()
    except OSError as e:
        out[i] = {"status": 0, "error": str(e), "ttft": None, "total": time.time() - start, "late": start - at}


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def one_run(setups, a, seed):
    rng = random.Random(seed)
    systems = [words(rng, a.system_words) for _ in range(a.tenants)]
    at, plan = 0.0, []
    for _ in range(a.requests):
        at += rng.expovariate(a.rate)
        tenant = rng.randrange(a.tenants)
        plan.append((at, json.dumps({
            "model": "bench-sim", "stream": True, "max_tokens": a.output, "ignore_eos": True,
            "messages": [{"role": "system", "content": systems[tenant]},
                         {"role": "user", "content": words(rng, a.question_words)}]}).encode()))
    before = {n: [metrics(ip) for ip in s["pods"]] for n, s in setups.items()}
    results = {n: [None] * len(plan) for n in setups}
    t0 = time.time() + 1
    threads = [threading.Thread(target=request, args=(s["host"], t0 + at, body, results[n], i))
               for i, (at, body) in enumerate(plan) for n, s in setups.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    run = {}
    for n, s in setups.items():
        after = [metrics(ip) for ip in s["pods"]]
        delta = lambda key: [y.get(key, 0) - x.get(key, 0) for x, y in zip(before[n], after)]
        hits, queries = sum(delta("vllm:prefix_cache_hits_total")), sum(delta("vllm:prefix_cache_queries_total"))
        run[n] = {"requests": results[n], "hit_rate": hits / queries if queries else None,
                  "prompt_tokens_per_pod": delta("vllm:prefix_cache_queries_total")}
    return run


def line(name, rs, hit):
    ok = [r for r in rs if r["status"] == 200 and r["ttft"] is not None]
    t = [r["ttft"] * 1000 for r in ok]
    return (f"{name:8} ok={len(ok)}/{len(rs)}  TTFT ms p50={pct(t, .5):.0f} p90={pct(t, .9):.0f} p99={pct(t, .99):.0f}"
            f"  total p50={pct([r['total'] * 1000 for r in ok], .5):.0f} p99={pct([r['total'] * 1000 for r in ok], .99):.0f}"
            f"  cache hits={hit:.0%}  sent late max={max(r['late'] for r in rs) * 1000:.0f}ms")


def compact(x):
    ok = [r for r in x["requests"] if r["status"] == 200 and r["ttft"] is not None]
    return {
        "failed": len(x["requests"]) - len(ok),
        "hit_rate": round(x["hit_rate"] or 0, 3),
        "prompt_tokens_per_pod": [int(t) for t in x["prompt_tokens_per_pod"]],
        "ttft_ms": [round(r["ttft"] * 1000) for r in ok],
        "total_ms": [round(r["total"] * 1000) for r in ok],
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--tenants", type=int, default=16)
    p.add_argument("--rate", type=float, default=9, help="requests per second, to each setup")
    p.add_argument("--requests", type=int, default=180, help="per setup and run")
    p.add_argument("--runs", type=int, default=5)
    p.add_argument("--system-words", type=int, default=2000)
    p.add_argument("--question-words", type=int, default=50)
    p.add_argument("--output", type=int, default=40, help="tokens per answer")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out")
    a = p.parse_args()

    setups, runs = discover(), []
    for r in range(a.runs):
        run = one_run(setups, a, a.seed * 1000 + r)
        runs.append(run)
        for n in setups:
            share = [f"{x / max(1, sum(run[n]['prompt_tokens_per_pod'])):.0%}" for x in run[n]["prompt_tokens_per_pod"]]
            print(r, line(n, run[n]["requests"], run[n]["hit_rate"]), "split", "/".join(share), flush=True)
        time.sleep(0.5)
    print("all runs")
    for n in setups:
        hit = sum(x[n]["hit_rate"] for x in runs) / len(runs)
        print("  ", line(n, [q for x in runs for q in x[n]["requests"]], hit))
    if a.out:
        with open(a.out, "w") as f:
            json.dump({"config": {k: v for k, v in vars(a).items() if k != "out"}, "runs": [{n: compact(x) for n, x in run.items()} for run in runs]}, f)


if __name__ == "__main__":
    main()
