#!/usr/bin/env python3
"""Draw ttft.svg from results/{many,busy,few}.json: python3 bench/plot.py"""
import json
from pathlib import Path

from load import pct

HERE = Path(__file__).parent
SERIES = [("service", "Kubernetes Service", "#257de0"),
          ("queue", "Picker, queue + KV only", "#f47230"),
          ("prefix", "Picker + prefix affinity", "#00b894")]
LOADS = [("many", "16 prompts, 9 req/s", "more than one pod can cache"),
         ("busy", "16 prompts, 14 req/s", "close to full capacity"),
         ("few", "4 prompts, 9 req/s", "every pod can cache them all")]
INK, MUTED, GRID = "#191919", "#666666", "#e4e4e4"
W, LEFT, PANEL, GAP, TOP, BAR, GROUP, MAX = 960, 190, 330, 50, 112, 18, 88, 4000


def text(x, y, s, size=12, fill=INK, anchor="start", weight="normal"):
    return f'<text x="{x}" y="{y}" font-size="{size}" fill="{fill}" text-anchor="{anchor}" font-weight="{weight}">{s}</text>'


def bar(x, y, w, h, fill):
    r = min(4, w / 2)
    return (f'<path d="M{x} {y}h{w - r:.1f}q{r} 0 {r} {r}v{h - 2 * r}q0 {r} {-r} {r}h{-(w - r):.1f}z" fill="{fill}"/>')


def main():
    bottom = TOP + GROUP * len(LOADS)
    height = bottom + 56
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {height}" width="{W}" height="{height}" '
         'font-family="system-ui, -apple-system, Segoe UI, sans-serif" role="img" '
         'aria-label="Time to first token by setup and load">',
         f'<rect width="{W}" height="{height}" fill="#ffffff"/>',
         text(20, 30, "Time to first token, by how requests are routed", 17, weight="600")]
    x = 20
    for _, name, color in SERIES:
        o.append(f'<rect x="{x}" y="46" width="12" height="12" rx="3" fill="{color}"/>')
        o.append(text(x + 18, 56, name, 12, MUTED))
        x += 40 + 6.6 * len(name)
    data = {k: json.loads((HERE / "results" / f"{k}.json").read_text())["runs"] for k, _, _ in LOADS}
    for p, (q, title) in enumerate([(.5, "p50 (typical request)"), (.99, "p99 (slowest 1%)")]):
        px = LEFT + p * (PANEL + GAP)
        o.append(text(px, TOP - 22, title, 13, weight="600"))
        for tick in range(0, MAX + 1, 1000):
            gx = px + PANEL * tick / MAX
            o.append(f'<line x1="{gx}" x2="{gx}" y1="{TOP - 10}" y2="{bottom - 12}" stroke="{GRID}"/>')
            o.append(text(gx, bottom + 6, f"{tick / 1000:g} s", 11, MUTED, "middle"))
        for g, (load, name, note) in enumerate(LOADS):
            y = TOP + g * GROUP
            if p == 0:
                o.append(text(20, y + 25, name, 13))
                o.append(text(20, y + 42, note, 11, MUTED))
            for i, (s, _, color) in enumerate(SERIES):
                v = pct([t for run in data[load] for t in run[s]["ttft_ms"]], q)
                by, w = y + i * (BAR + 2), PANEL * v / MAX
                o.append(bar(px, by, w, BAR, color))
                o.append(text(round(px + w + 6, 1), by + 13, f"{v} ms", 11))
    o.append(text(20, height - 16, "900 requests per bar. Simulated model servers (llm-d-inference-sim), 3 pods per setup, not real GPUs.", 11, MUTED))
    o.append("</svg>")
    (HERE / "ttft.svg").write_text("\n".join(o) + "\n")


if __name__ == "__main__":
    main()
