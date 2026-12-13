#!/usr/bin/env python3
"""
e2e_latency.py - End-to-end latency test for Minerva's tutor, with report-ready graphs.

Sends questions to the FastAPI /tutor/chat endpoint (the same NDJSON stream the UI reads)
and times three moments per request:
  sources  - the API has embedded the question and searched pgvector
  ttft     - the first answer token arrived (time to first token)
  total    - the answer finished ("done")

It runs two conditions so the cost of RAG is visible:
  with_rag    - a course that has uploaded materials
  without_rag - a course with no materials (retrieval returns nothing)

Outputs (in --out, default ./e2e_results):
  e2e_runs.csv              one row per request (raw data, for the appendix)
  e2e_summary.csv           median / p95 / mean per condition and metric
  e2e_summary.md            the same summary as a Markdown table
  fig1_breakdown.png/.pdf   where the time goes: retrieval -> first token -> generation
  fig2_distribution.png/.pdf  every run, TTFT and total, per condition
  fig3_vs_vllm.png/.pdf     end-to-end vs vLLM-only (GuideLLM) baseline

Usage (on the main VM):
  pip install httpx matplotlib
  python3 e2e_latency.py --api http://localhost:8000 --user akincai \
      --rag-course ENGR-E516 --norag-course EMPTY-COURSE --runs 10

Redraw the graphs from an earlier run without sending requests:
  python3 e2e_latency.py --plot-only --out e2e_results
"""

import argparse
import csv
import json
import os
import statistics
import time

DEFAULT_QUESTION = "Summarize the main idea of lecture 2 in three sentences."

# Report styling: light surface, recessive grid, fixed categorical order.
COLORS = {
    "retrieval": "#257de0",   # slot 1 blue
    "first_token": "#f47230", # slot 2 orange
    "generation": "#00b894",  # slot 3 aqua
}
CONDITION_COLORS = {"with_rag": "#257de0", "without_rag": "#f47230", "vllm_only": "#00b894"}
LABELS = {
    "with_rag": "End-to-end, with RAG",
    "without_rag": "End-to-end, no RAG",
    "vllm_only": "vLLM only (GuideLLM)",
}
TEXT = "#191919"
TEXT_2 = "#666666"
GRID = "#e5e5e5"


# ---------------------------------------------------------------- measuring

def run_one(client, api, user, course, question, timeout):
    """Send one tutor question and time the stream. Returns a dict."""
    body = {"user_id": user, "course": course,
            "messages": [{"role": "user", "content": question}]}
    start = time.perf_counter()
    sources_t = first_t = None
    n_sources = tokens = 0
    status = "ok"
    try:
        with client.stream("POST", f"{api}/tutor/chat", json=body, timeout=timeout) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if not line:
                    continue
                event = json.loads(line)
                now = time.perf_counter() - start
                kind = event.get("type")
                if kind == "sources":
                    sources_t = now
                    n_sources = len(event.get("sources") or [])
                elif kind == "token":
                    tokens += 1
                    if first_t is None:
                        first_t = now
                elif kind == "error":
                    status = "error: " + str(event.get("message", ""))[:80]
                    break
                elif kind == "done":
                    break
    except Exception as err:  # timeout, connection error, HTTP error
        status = f"failed: {type(err).__name__}"
    total = time.perf_counter() - start
    return {"sources_s": sources_t, "ttft_s": first_t, "total_s": total,
            "n_sources": n_sources, "token_events": tokens, "status": status}


def measure(args):
    """Send --requests questions per condition, --concurrency at a time."""
    import httpx
    from concurrent.futures import ThreadPoolExecutor
    rows = []
    conditions = [("with_rag", args.rag_course)]
    if args.norag_course:
        conditions.append(("without_rag", args.norag_course))
    limits = httpx.Limits(max_connections=args.concurrency + 2)
    with httpx.Client(limits=limits) as client, \
            ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        # With --questions-file, each recorded request uses the next question in the file,
        # so vLLM's prefix cache can't reuse an identical earlier prompt.
        questions = [args.question]
        if args.questions_file:
            with open(args.questions_file) as f:
                questions = [q.strip() for q in f if q.strip()]
        ask = lambda course, i=0: run_one(client, args.api, args.user, course,
                                          questions[i % len(questions)], args.timeout)
        for cond, course in conditions:
            # Warm-up: one request per worker (loads the embedding model, warms every
            # inference VM behind the load balancer). Not recorded.
            print(f"[{cond}] warm-up x{args.concurrency} ...")
            list(pool.map(lambda _: run_one(client, args.api, args.user, course,
                                            "Warm-up: say hello.", args.timeout),
                          range(args.concurrency)))
            n = args.requests or args.runs
            batch_start = time.perf_counter()
            results = list(pool.map(lambda i: ask(course, i), range(n)))
            wall = time.perf_counter() - batch_start
            ok = sum(r["status"] == "ok" for r in results)
            for i, r in enumerate(results, 1):
                r.update({"condition": cond, "course": course, "run": i,
                          "vms": args.vms, "concurrency": args.concurrency,
                          "batch_wall_s": round(wall, 3)})
                rows.append(r)
                fmt = lambda v: "  -  " if v is None else f"{v:6.2f}s"
                print(f"[{cond}] req {i:3d}: sources {fmt(r['sources_s'])}  "
                      f"TTFT {fmt(r['ttft_s'])}  total {fmt(r['total_s'])}  "
                      f"chunks {r['n_sources']}  tokens {r['token_events']}  {r['status']}")
            print(f"[{cond}] {ok}/{n} ok in {wall:.1f}s -> "
                  f"{ok / wall * 60:.1f} requests/min\n")
    return rows


# ---------------------------------------------------------------- files

FIELDS = ["condition", "course", "run", "vms", "concurrency", "batch_wall_s",
          "sources_s", "ttft_s", "total_s", "n_sources", "token_events", "status"]


def save_runs(rows, path):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k) for k in FIELDS})


def load_runs(path):
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            for k in ("sources_s", "ttft_s", "total_s"):
                r[k] = float(r[k]) if r[k] not in ("", "None") else None
            r["run"] = int(r["run"])
            r["n_sources"] = int(r["n_sources"])
            r["vms"] = int(r.get("vms") or 1)
            r["concurrency"] = int(r.get("concurrency") or 1)
            r["batch_wall_s"] = float(r.get("batch_wall_s") or 0)
            rows.append(r)
    return rows


def ok_rows(rows, cond):
    return [r for r in rows if r["condition"] == cond and r["status"] == "ok"
            and r["ttft_s"] is not None]


def pct(values, p):
    s = sorted(values)
    k = (len(s) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def summarize(rows):
    out = []
    for cond in ("with_rag", "without_rag"):
        good = ok_rows(rows, cond)
        total_runs = len([r for r in rows if r["condition"] == cond])
        if not good:
            continue
        for metric in ("sources_s", "ttft_s", "total_s"):
            vals = [r[metric] for r in good if r[metric] is not None]
            if not vals:
                continue
            out.append({"condition": cond, "metric": metric.replace("_s", ""),
                        "n_ok": len(good), "n_total": total_runs,
                        "median_s": statistics.median(vals),
                        "p95_s": pct(vals, 95),
                        "mean_s": statistics.mean(vals),
                        "min_s": min(vals), "max_s": max(vals)})
    return out


def save_summary(summary, out_dir):
    keys = ["condition", "metric", "n_ok", "n_total", "median_s", "p95_s",
            "mean_s", "min_s", "max_s"]
    with open(os.path.join(out_dir, "e2e_summary.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        for s in summary:
            w.writerow({k: (round(v, 3) if isinstance(v, float) else v) for k, v in s.items()})
    lines = ["| Condition | Metric | Median (s) | p95 (s) | Mean (s) | Successful runs |",
             "| --- | --- | ---: | ---: | ---: | ---: |"]
    names = {"sources": "Time to sources", "ttft": "Time to first token", "total": "Total"}
    for s in summary:
        lines.append(f"| {LABELS[s['condition']]} | {names[s['metric']]} | "
                     f"{s['median_s']:.2f} | {s['p95_s']:.2f} | {s['mean_s']:.2f} | "
                     f"{s['n_ok']}/{s['n_total']} |")
    with open(os.path.join(out_dir, "e2e_summary.md"), "w") as f:
        f.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------- graphs

def style():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        "font.family": "DejaVu Sans", "font.size": 10,
        "axes.edgecolor": GRID, "axes.labelcolor": TEXT_2, "axes.titlecolor": TEXT,
        "axes.titlesize": 12, "axes.titleweight": "bold", "axes.titlelocation": "left",
        "axes.spines.top": False, "axes.spines.right": False,
        "xtick.color": TEXT_2, "ytick.color": TEXT_2,
        "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8,
        "axes.axisbelow": True, "legend.frameon": False,
        "figure.facecolor": "white", "axes.facecolor": "white",
        "savefig.dpi": 300, "savefig.bbox": "tight",
    })
    return plt


def save(fig, out_dir, name, note, y=-0.01, va="top"):
    fig.text(0.01, y, note, fontsize=7.5, color=TEXT_2, ha="left", va=va, wrap=True)
    for ext in ("png", "pdf"):
        fig.savefig(os.path.join(out_dir, f"{name}.{ext}"))
    print(f"saved {name}.png / .pdf")


def fig_breakdown(plt, rows, out_dir, note):
    """Stacked horizontal bars of median phase durations: where the time goes."""
    conds = [c for c in ("with_rag", "without_rag") if ok_rows(rows, c)]
    fig, ax = plt.subplots(figsize=(7.5, 2.6 + 0.8 * len(conds)))
    for y, cond in enumerate(conds):
        good = ok_rows(rows, cond)
        src = statistics.median([r["sources_s"] or 0 for r in good])
        ttft = statistics.median([r["ttft_s"] for r in good])
        total = statistics.median([r["total_s"] for r in good])
        parts = [("retrieval", src, "Retrieval (embed + pgvector)"),
                 ("first_token", max(ttft - src, 0), "Prompt + first token (Langflow + vLLM prefill)"),
                 ("generation", max(total - ttft, 0), "Answer generation (vLLM decode)")]
        left = 0
        for key, width, label in parts:
            ax.barh(y, width, left=left, height=0.55, color=COLORS[key],
                    edgecolor="white", linewidth=2, label=label if y == 0 else None)
            if width / max(total, 1e-9) > 0.08:  # label only segments wide enough to read
                ax.text(left + width / 2, y, f"{width:.1f}s", ha="center", va="center",
                        color="white", fontsize=9, fontweight="bold")
            left += width
        ax.text(total, y, f"  {total:.1f}s total", va="center", color=TEXT, fontsize=9)
    ax.set_yticks(range(len(conds)), [LABELS[c] for c in conds])
    ax.invert_yaxis()
    ax.set_xlabel("Median time per request (seconds)")
    ax.grid(axis="y", visible=False)
    ax.set_xlim(0, ax.get_xlim()[1] * 1.15)
    ax.set_title("Where the time goes in one tutor request")
    # Room below the plot for the axis label, then the legend, then the note.
    fig.subplots_adjust(left=0.24, right=0.97, top=0.88, bottom=0.46)
    fig.legend(*ax.get_legend_handles_labels(), loc="upper left",
               bbox_to_anchor=(0.24, 0.27), ncol=1, fontsize=9)
    save(fig, out_dir, "fig1_breakdown", note, y=0.01, va="bottom")
    plt.close(fig)


def fig_distribution(plt, rows, out_dir, note):
    """Every run as a dot, with the median as a bar - TTFT and total in separate panels."""
    conds = [c for c in ("with_rag", "without_rag") if ok_rows(rows, c)]
    fig, axes = plt.subplots(1, 2, figsize=(8, 3.6))
    for ax, metric, title in ((axes[0], "ttft_s", "Time to first token"),
                              (axes[1], "total_s", "Total response time")):
        for x, cond in enumerate(conds):
            vals = [r[metric] for r in ok_rows(rows, cond)]
            n = len(vals)
            jitter = [(i - (n - 1) / 2) * (0.3 / max(n, 1)) for i in range(n)]
            ax.scatter([x + j for j in jitter], vals, s=36, color=CONDITION_COLORS[cond],
                       edgecolor="white", linewidth=1.5, zorder=3)
            med = statistics.median(vals)
            ax.hlines(med, x - 0.25, x + 0.25, color=TEXT, linewidth=2, zorder=4)
            ax.text(x + 0.28, med, f"median {med:.2f}s", va="center", fontsize=8.5, color=TEXT)
        ax.set_xticks(range(len(conds)), [LABELS[c].replace(", ", "\n") for c in conds])
        ax.set_xlim(-0.6, len(conds) - 0.1 + 0.6)
        ax.set_ylim(bottom=0)
        ax.set_ylabel("Seconds")
        ax.grid(axis="x", visible=False)
        ax.set_title(title)
    fig.tight_layout()
    save(fig, out_dir, "fig2_distribution", note)
    plt.close(fig)


def fig_vs_vllm(plt, rows, out_dir, note, base_ttft, base_total):
    """End-to-end vs the vLLM-only GuideLLM numbers, TTFT and total in separate panels."""
    conds = [c for c in ("with_rag", "without_rag") if ok_rows(rows, c)] + ["vllm_only"]
    fig, axes = plt.subplots(1, 2, figsize=(8, 3.6))
    for ax, metric, base, title in ((axes[0], "ttft_s", base_ttft, "Time to first token"),
                                    (axes[1], "total_s", base_total, "Total response time")):
        vals = []
        for cond in conds:
            vals.append(base if cond == "vllm_only"
                        else statistics.median([r[metric] for r in ok_rows(rows, cond)]))
        bars = ax.bar(range(len(conds)), vals, width=0.6,
                      color=[CONDITION_COLORS[c] for c in conds], edgecolor="white", linewidth=2)
        for b, v in zip(bars, vals):
            ax.text(b.get_x() + b.get_width() / 2, v, f"{v:.2f}s", ha="center",
                    va="bottom", fontsize=9, color=TEXT)
        ax.set_xticks(range(len(conds)), [LABELS[c].replace(", ", "\n").replace(" (", "\n(")
                                          for c in conds], fontsize=8.5)
        ax.set_ylabel("Median seconds")
        ax.set_ylim(0, max(vals) * 1.18)
        ax.grid(axis="x", visible=False)
        ax.set_title(title)
    fig.tight_layout()
    save(fig, out_dir, "fig3_vs_vllm",
         note + f"  vLLM-only baseline: GuideLLM, TTFT {base_ttft}s, total {base_total}s.")
    plt.close(fig)


def make_graphs(rows, args):
    plt = style()
    note = (f"Minerva end-to-end test via FastAPI /tutor/chat, {args.label}. "
            f"Medians of successful runs; one warm-up request per condition excluded.")
    fig_breakdown(plt, rows, args.out, note)
    fig_distribution(plt, rows, args.out, note)
    if args.baseline_ttft and args.baseline_total:
        fig_vs_vllm(plt, rows, args.out, note, args.baseline_ttft, args.baseline_total)


def compare_scaling(args):
    """fig4: latency and throughput vs concurrency, one line per number of inference VMs.
    Reads every e2e_runs.csv under --out/*/ (one folder per test)."""
    import glob
    plt = style()
    points = {}  # (vms, concurrency) -> dict
    for path in glob.glob(os.path.join(args.out, "*", "e2e_runs.csv")):
        for r in load_runs(path):
            if r["condition"] != "with_rag":
                continue
            key = (r["vms"], r["concurrency"])
            pt = points.setdefault(key, {"total": [], "ttft": [], "ok": 0, "wall": r["batch_wall_s"]})
            if r["status"] == "ok" and r["ttft_s"] is not None:
                pt["total"].append(r["total_s"]); pt["ttft"].append(r["ttft_s"]); pt["ok"] += 1
    if not points:
        print(f"No results found under {args.out}/*/e2e_runs.csv"); return

    vm_counts = sorted({v for v, _ in points})
    palette = ["#257de0", "#f47230", "#00b894"]  # fixed order: 1, 2, 3 VMs
    fig, axes = plt.subplots(1, 2, figsize=(8.5, 3.8))
    table = ["| Inference VMs | Concurrent users | Median total (s) | p95 total (s) | Median TTFT (s) | Throughput (req/min) | OK |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for i, vms in enumerate(vm_counts):
        conc = sorted(c for v, c in points if v == vms)
        lat, thr = [], []
        for c in conc:
            pt = points[(vms, c)]
            med = statistics.median(pt["total"]) if pt["total"] else float("nan")
            rpm = pt["ok"] / pt["wall"] * 60 if pt["wall"] else 0
            lat.append(med); thr.append(rpm)
            if pt["total"]:
                table.append(f"| {vms} | {c} | {med:.2f} | {pct(pt['total'], 95):.2f} | "
                             f"{statistics.median(pt['ttft']):.2f} | {rpm:.1f} | {pt['ok']} |")
        color = palette[i % len(palette)]
        name = f"{vms} inference VM" + ("s" if vms > 1 else "")
        for ax, ys in ((axes[0], lat), (axes[1], thr)):
            ax.plot(conc, ys, color=color, linewidth=2, marker="o", markersize=7,
                    markeredgecolor="white", markeredgewidth=1.5, label=name)
    for ax, title, ylabel in ((axes[0], "Median response time", "Seconds per request"),
                              (axes[1], "Throughput", "Completed requests per minute")):
        ax.set_title(title); ax.set_ylabel(ylabel); ax.set_xlabel("Concurrent users")
        ax.set_ylim(bottom=0)
        ax.set_xticks(sorted({c for _, c in points}))
    axes[1].legend(loc="upper left", fontsize=8.5)
    fig.tight_layout()
    save(fig, args.out, "fig4_horizontal_scaling",
         f"Minerva end-to-end via FastAPI /tutor/chat with RAG, {args.label}. "
         "Inference VMs behind a least-connections load balancer.")
    plt.close(fig)
    with open(os.path.join(args.out, "scaling_summary.md"), "w") as f:
        f.write("\n".join(table) + "\n")
    print("\n".join(table))


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--api", default="http://localhost:8000", help="FastAPI base URL")
    p.add_argument("--user", default="akincai", help="user_id that owns the uploaded materials")
    p.add_argument("--rag-course", default="ENGR-E516", help="course WITH uploaded materials")
    p.add_argument("--norag-course", default="", help="course with NO materials (optional)")
    p.add_argument("--question", default=DEFAULT_QUESTION)
    p.add_argument("--questions-file", default="",
                   help="text file, one question per line; request i uses line i (cycles)")
    p.add_argument("--runs", type=int, default=10, help="recorded runs per condition")
    p.add_argument("--requests", type=int, default=0,
                   help="recorded requests per condition (default: --runs)")
    p.add_argument("--concurrency", type=int, default=1, help="requests in flight at once")
    p.add_argument("--vms", type=int, default=1, help="inference VMs behind the load balancer (label only)")
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--pause", type=float, default=1.0, help="seconds between requests")
    p.add_argument("--label", default="Qwen-tiny on xl, 1 request at a time",
                   help="setup description printed under each graph")
    p.add_argument("--baseline-ttft", type=float, default=0.316,
                   help="vLLM-only TTFT from GuideLLM (s); 0 to skip fig3")
    p.add_argument("--baseline-total", type=float, default=6.3,
                   help="vLLM-only total latency from GuideLLM (s); 0 to skip fig3")
    p.add_argument("--out", default="e2e_results")
    p.add_argument("--plot-only", action="store_true", help="redraw graphs from e2e_runs.csv")
    p.add_argument("--compare", action="store_true",
                   help="draw fig4 from every --out/*/e2e_runs.csv (horizontal scaling)")
    args = p.parse_args()
    if args.compare:
        compare_scaling(args)
        return

    os.makedirs(args.out, exist_ok=True)
    runs_path = os.path.join(args.out, "e2e_runs.csv")
    if args.plot_only:
        rows = load_runs(runs_path)
    else:
        rows = measure(args)
        save_runs(rows, runs_path)
        print(f"saved {runs_path}")

    if not any(ok_rows(rows, c) for c in ("with_rag", "without_rag")):
        print("No successful runs - check the API, Langflow and vLLM logs. No graphs drawn.")
        return
    summary = summarize(rows)
    save_summary(summary, args.out)
    print(open(os.path.join(args.out, "e2e_summary.md")).read())
    make_graphs(rows, args)


if __name__ == "__main__":
    main()
