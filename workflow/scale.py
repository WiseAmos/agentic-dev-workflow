"""DSA scaling benchmark: proof, not complexity claims.

Runs a callable or command at increasing n, estimates the growth exponent
(slope of log(time) vs log(n)), and compares it with a declared budget.
"""
import importlib
import math
import shlex
import statistics
import subprocess
import time
import tracemalloc

BUDGET_EXPONENT = {"o(1)": 0.3, "o(logn)": 0.5, "o(n)": 1.25,
                   "o(nlogn)": 1.4, "o(n^2)": 2.4, "o(n^3)": 3.4}


def normalise_budget(budget):
    b = budget.lower().replace(" ", "").replace("*", "")
    b = b.replace("o(nlog(n))", "o(nlogn)").replace("o(log(n))", "o(logn)")
    if b not in BUDGET_EXPONENT:
        raise ValueError(f"unknown budget {budget!r}; use one of "
                         f"{sorted(BUDGET_EXPONENT)} e.g. 'O(n log n)'")
    return b


def estimate_exponent(ns, times):
    pts = [(math.log(n), math.log(max(t, 1e-9))) for n, t in zip(ns, times) if n > 1]
    if len(pts) < 2:
        raise ValueError("need at least two n values > 1")
    mx = statistics.mean(p[0] for p in pts)
    my = statistics.mean(p[1] for p in pts)
    denom = sum((x - mx) ** 2 for x, _ in pts)
    return sum((x - mx) * (y - my) for x, y in pts) / denom


def _time_callable(fn, n, repeats):
    fn(n)  # warmup: caches/JIT-ish effects out of the measurement
    times = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        fn(n)
        times.append(time.perf_counter() - t0)
    # Memory measured separately: tracemalloc distorts timing superlinearly.
    tracemalloc.start()
    fn(n)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return statistics.median(times), peak


def _time_command(cmd_template, n, repeats):
    times = []
    for _ in range(repeats):
        argv = [a.replace("{n}", str(n)) for a in shlex.split(cmd_template)]
        t0 = time.perf_counter()
        subprocess.run(argv, check=True, capture_output=True, timeout=300)
        times.append(time.perf_counter() - t0)
    return statistics.median(times), None


def run_scale(ns, budget, fn=None, cmd=None, repeats=3):
    if (fn is None) == (cmd is None):
        raise ValueError("provide exactly one of fn / cmd")
    b = normalise_budget(budget)
    rows = []
    for n in ns:
        t, peak = _time_callable(fn, n, repeats) if fn else _time_command(cmd, n, repeats)
        rows.append({"n": n, "seconds_median": t, "peak_bytes": peak})
    exponent = estimate_exponent([r["n"] for r in rows],
                                 [r["seconds_median"] for r in rows])
    limit = BUDGET_EXPONENT[b]
    return {"budget": budget, "budget_exponent_limit": limit,
            "measured_exponent": round(exponent, 3),
            "passed": exponent <= limit, "rows": rows,
            "note": "Exponent is a log-log slope estimate; noisy at tiny n. "
                    "Use n large enough that times exceed ~10ms."}


def load_callable(spec):
    """spec = 'module:function' — function takes n."""
    mod_name, _, fn_name = spec.partition(":")
    if not fn_name:
        raise ValueError("use module:function, e.g. mymodule:hot_path")
    return getattr(importlib.import_module(mod_name), fn_name)
