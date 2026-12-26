#!/usr/bin/env python3
"""Stream scout answers through a rollout and count how many finish.

    python3 bench/stream_rollout.py --url http://127.0.0.1:8080 --streams 60 --every 0.5 --restart-at 5

Starts one POST /ask/stream every --every seconds, runs
`kubectl rollout restart deploy/scout` at --restart-at seconds, and waits for the
rollout and for every stream. A stream counts as ok when it ends with a done event.
The streams that matter are the ones open when the old pod is told to stop, which
is after the new pod is Ready. --restart-at 0 skips the restart, for a baseline.
"""
import argparse
import http.client
import json
import subprocess
import threading
import time
import urllib.parse


def stream(url, question, t0, out):
    u = urllib.parse.urlsplit(url)
    rec = {"start": round(time.time() - t0, 2), "status": None, "tokens": 0, "end": None}
    out.append(rec)
    try:
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=60)
        conn.request(
            "POST", "/ask/stream", json.dumps({"question": question}),
            {"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        rec["status"] = resp.status
        event = None
        for raw in resp:
            line = raw.decode().rstrip("\n")
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: ") and event == "token":
                rec["tokens"] += 1
            elif line.startswith("data: ") and event in ("done", "error"):
                rec["end"] = event
                rec["detail"] = json.loads(line[6:])
        conn.close()
    except Exception as e:  # anything that isn't a clean end is what we're counting
        rec["error"] = f"{type(e).__name__}: {e}"
    rec["stop"] = round(time.time() - t0, 2)


def outcome(rec):
    if rec["status"] != 200:
        return "failed"
    return {"done": "ok", "error": "error event"}.get(rec["end"], "cut")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--url", required=True, help="where scout is reachable, e.g. the Gateway")
    p.add_argument("--streams", type=int, default=60)
    p.add_argument("--every", type=float, default=0.5, help="seconds between new streams")
    p.add_argument("--restart-at", type=float, default=5)
    p.add_argument("--deploy", default="scout")
    p.add_argument("--namespace", default="default")
    p.add_argument("--selector", default="app=scout", help="labels of the Deployment's pods")
    p.add_argument("--out", help="write every stream's record to this JSON file")
    args = p.parse_args()

    t0, recs, threads, marks = time.time(), [], [], {}

    def restart():
        time.sleep(args.restart_at)
        marks["restart"] = round(time.time() - t0, 2)
        kc = ["kubectl", "-n", args.namespace]
        subprocess.run([*kc, "rollout", "restart", f"deploy/{args.deploy}"], check=True)
        while "stopping" not in marks:
            pods = json.loads(subprocess.check_output(
                [*kc, "get", "pods", "-l", args.selector, "-o", "json"]))["items"]
            if any(p["metadata"].get("deletionTimestamp") for p in pods):
                marks["stopping"] = round(time.time() - t0, 2)
            time.sleep(0.5)
        subprocess.run([*kc, "rollout", "status", f"deploy/{args.deploy}", "--timeout=600s"],
                       check=True, stdout=subprocess.DEVNULL)
        marks["rolled"] = round(time.time() - t0, 2)

    if args.restart_at > 0:
        threads.append(threading.Thread(target=restart))
        threads[-1].start()
    for i in range(args.streams):
        time.sleep(max(0, t0 + i * args.every - time.time()))
        q = f"How does a Deployment roll out new pods? ({i})"
        threads.append(threading.Thread(target=stream, args=(args.url, q, t0, recs)))
        threads[-1].start()
    for t in threads:
        t.join()

    counts = {}
    for r in recs:
        counts[outcome(r)] = counts.get(outcome(r), 0) + 1
    print(f"restart at {marks.get('restart', '-')} s, old pod stopping at "
          f"{marks.get('stopping', '-')} s, rollout done at {marks.get('rolled', '-')} s")
    print(", ".join(f"{k}: {v}" for k, v in sorted(counts.items())), f"(of {len(recs)})")
    if "stopping" in marks:
        open_then = [r for r in recs if r["start"] <= marks["stopping"] < r["stop"]]
        print(f"open when the old pod got its stop: {len(open_then)}, "
              f"ok: {sum(outcome(r) == 'ok' for r in open_then)}")
    for r in sorted(recs, key=lambda r: r["start"]):
        if outcome(r) != "ok":
            print(f"  {outcome(r):12} start {r['start']:6.2f} stop {r['stop']:6.2f} "
                  f"status {r['status']} tokens {r['tokens']} {r.get('error') or r.get('detail', '')}")
    if args.out:
        with open(args.out, "w") as f:
            json.dump({"args": vars(args), "marks": marks, "streams": recs}, f, indent=1)


if __name__ == "__main__":
    main()
