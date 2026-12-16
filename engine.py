#!/usr/bin/env python3
"""Own usage engine for the widget (replaces tokscale for stats and prices).

  engine.py stats    -> {days, hours, time} from the transcripts + a persistent ledger
  engine.py prices   -> per-token rates {model: {i,o,r,w,w1}} for usage.sh sessions

Transcripts are deleted by Claude Code after cleanupPeriodDays, so every day is
also kept in ledger.json (~/.local/share/mulm.claude-sessions) and never shrinks.
Days before the oldest transcript come from ~/.claude/stats-cache.json (tokens
and messages only; cost estimated from each model's average token mix, active
time unknown). Prices: https://platform.claude.com/docs/en/about-claude/pricing
"""
import glob, json, os, pickle, sys, time
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
CLAUDE = os.environ.get("CLAUDE_CONFIG_DIR", HOME + "/.claude")
CACHE = os.environ.get("XDG_CACHE_HOME", HOME + "/.cache") + "/mulm.claude-sessions"
DATA = os.environ.get("XDG_DATA_HOME", HOME + "/.local/share") + "/mulm.claude-sessions"
GAP = 300  # s: a pause longer than this ends an active stretch

# $/MTok: input, 5m cache write, 1h cache write, cache read, output. Longest prefix wins.
P = {
    "claude-fable-5-2": (8, 10, 16, .2, 40), "claude-mythos-5-2": (8, 10, 16, .2, 40),
    "claude-fable-5-1": (10, 12.5, 20, .25, 50), "claude-mythos-5-1": (10, 12.5, 20, .25, 50),
    "claude-fable-5": (10, 12.5, 20, 1, 50), "claude-mythos-5": (10, 12.5, 20, 1, 50),
    "claude-opus-5-5": (4, 5, 8, .2, 20), "claude-opus-5": (5, 6.25, 10, .5, 25),
    "claude-opus-4-8": (5, 6.25, 10, .5, 25), "claude-opus-4-7": (5, 6.25, 10, .5, 25),
    "claude-opus-4-6": (5, 6.25, 10, .5, 25), "claude-opus-4-5": (5, 6.25, 10, .5, 25),
    "claude-opus-4": (15, 18.75, 30, 1.5, 75),
    "claude-sonnet-5-5": (2, 2.5, 4, .1, 10), "claude-sonnet-5": (2, 2.5, 4, .2, 10),
    "claude-sonnet-4": (3, 3.75, 6, .3, 15),
    "claude-haiku-5-5": (.1, .125, .2, .01, .5), "claude-haiku-4-5": (1, 1.25, 2, .1, 5),
}
HAIKU55_LONG = (.5, .625, 1, .05, 2.5)  # prompts over 100k tokens
FAST = 2  # fast mode doubles every rate (Fable 5.2, Opus 5.5, Opus 5)


def norm(m):
    m = (m or "").split("[")[0]
    return m


def rates(model, prompt=0):
    m = norm(model)
    best = max((k for k in P if m.startswith(k)), key=len, default=None)
    if best is None:
        return None
    return HAIKU55_LONG if best == "claude-haiku-5-5" and prompt > 100_000 else P[best]


def cost(model, i, o, r, c5, c1, fast=False):
    q = rates(model, i + r + c5 + c1)
    if q is None:
        return None
    return (i * q[0] + c5 * q[1] + c1 * q[2] + r * q[3] + o * q[4]) / 1e6 * (FAST if fast else 1)


def ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def scan():
    """Per-file incremental parse: {path: [size, offset, msgs, stamps, sid]}."""
    os.makedirs(CACHE, exist_ok=True)
    cf = CACHE + "/engine.pkl"
    try:
        st = pickle.load(open(cf, "rb"))
    except Exception:
        st = {}
    files = glob.glob(CLAUDE + "/projects/**/*.jsonl", recursive=True)
    for f in files:
        try:
            size = os.path.getsize(f)
        except OSError:
            continue
        e = st.get(f)
        if e and e[0] == size:
            continue
        if not e or size < e[1]:
            e = [0, 0, {}, [], None]
        rel = f[len(CLAUDE + "/projects/"):].split("/")
        sid = rel[1] if len(rel) > 2 else rel[-1][:-6]  # subagents count for their session
        with open(f, "rb") as fh:
            fh.seek(e[1])
            buf = fh.read()
        end = buf.rfind(b"\n") + 1  # a half-written last line is read next time
        for line in buf[:end].splitlines():
            if b'"timestamp"' not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            t = ts(d.get("timestamp", ""))
            if t is None or d.get("type") not in ("user", "assistant"):
                continue
            e[3].append(t)
            u = (d.get("message") or {}).get("usage")
            if d["type"] == "assistant" and isinstance(u, dict):
                m = d["message"]
                c1 = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
                c5 = max((u.get("cache_creation_input_tokens") or 0) - c1, 0)
                # one record per API response: streamed blocks repeat its usage
                e[2][m.get("id") or d.get("uuid") or str(t)] = (
                    t, m.get("model") or "", u.get("input_tokens") or 0, u.get("output_tokens") or 0,
                    u.get("cache_read_input_tokens") or 0, c5, c1, u.get("speed") == "fast")
        e[0], e[1], e[4] = size, e[1] + end, sid
        st[f] = e
    for f in [f for f in st if f not in set(files)]:
        del st[f]
    tmp = cf + ".%d" % os.getpid()
    pickle.dump(st, open(tmp, "wb"))
    os.replace(tmp, cf)
    return st


def day(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d")


def active(stamps):
    """(total s, longest stretch s) of a sorted timestamp list."""
    tot = best = run = 0
    for a, b in zip(stamps, stamps[1:]):
        if b - a <= GAP:
            run += b - a
        else:
            best, run = max(best, run), 0
        tot += b - a if b - a <= GAP else 0
    return tot, max(best, run)


def compute(st):
    msgs = {}
    for e in st.values():
        msgs.update(e[2])
    days = {}
    for t, model, i, o, r, c5, c1, fast in msgs.values():
        d = days.setdefault(day(t), {"c": 0.0, "t": 0, "m": 0, "b": [0, 0, 0, 0], "mo": {}, "h": {}})
        c = cost(model, i, o, r, c5, c1, fast) or 0.0
        tk = i + o + r + c5 + c1
        d["c"] += c; d["t"] += tk; d["m"] += 1
        for k, v in enumerate((i, o, r, c5 + c1)):
            d["b"][k] += v
        x = d["mo"].setdefault(norm(model), {"c": 0.0, "t": 0, "m": 0})
        x["c"] += c; x["t"] += tk; x["m"] += 1
        hh = d["h"].setdefault(datetime.fromtimestamp(t).hour, [0.0, 0, 0])
        hh[0] += c; hh[1] += tk; hh[2] += 1
    stamps = {}
    sess = {}
    for e in st.values():
        stamps.setdefault(day(0), None)
        for t in e[3]:
            stamps.setdefault(day(t), []).append(t)
        if e[3]:
            sess.setdefault(e[4], []).extend(e[3])
    for k in list(stamps):
        if stamps[k] is None:
            del stamps[k]
        else:
            stamps[k].sort()
            days.setdefault(k, {"c": 0.0, "t": 0, "m": 0, "b": [0, 0, 0, 0], "mo": {}, "h": {}})
            days[k]["a"], days[k]["lg"] = (x * 1000 for x in active(stamps[k]))
    scount = {}
    spans = []
    for sid, ss in sess.items():
        ss.sort()
        for d in {day(t) for t in ss}:
            scount[d] = scount.get(d, 0) + 1
        s0 = ss[0]
        for a, b in zip(ss, ss[1:]):
            if b - a > GAP:
                spans.append((s0, a)); s0 = b
        spans.append((s0, ss[-1]))
    for d, n in scount.items():
        days[d]["sc"] = n
    ev = sorted([(a, 1) for a, _ in spans] + [(b + 1e-3, -1) for _, b in spans])
    cur = mx = 0
    for _, k in ev:
        cur += k; mx = max(mx, cur)
    return days, mx


def legacy(have):
    """Days from stats-cache.json that no transcript or ledger entry covers."""
    try:
        sc = json.load(open(CLAUDE + "/stats-cache.json"))
    except Exception:
        return {}
    avg = {}  # model -> ($/token, token mix) from the model's lifetime totals
    for m, u in (sc.get("modelUsage") or {}).items():
        v = [u.get("inputTokens", 0), u.get("outputTokens", 0), u.get("cacheReadInputTokens", 0),
             u.get("cacheCreationInputTokens", 0)]
        n = sum(v)
        c = cost(m, v[0], v[1], v[2], v[3], 0) if n else None
        if c is not None and n:
            avg[m] = (c / n, [x / n for x in v])
    act = {a["date"]: a for a in sc.get("dailyActivity", [])}
    out = {}
    for dm in sc.get("dailyModelTokens", []):
        d = dm["date"]
        if d in have:
            continue
        o = {"c": 0.0, "t": 0, "m": act.get(d, {}).get("messageCount", 0), "b": [0, 0, 0, 0], "mo": {},
             "h": {}, "a": 0, "lg": 0, "sc": act.get(d, {}).get("sessionCount", 0), "e": 1}
        for m, t in dm["tokensByModel"].items():
            c, mix = avg.get(m, (0, [0, 0, 0, 0]))
            o["c"] += c * t; o["t"] += t
            o["mo"][m] = {"c": c * t, "t": t, "m": 0}
            for k in range(4):
                o["b"][k] += round(t * mix[k])
        out[d] = o
    return out


def stats():
    st = scan()
    days, conc = compute(st)
    os.makedirs(DATA, exist_ok=True)
    lf = DATA + "/ledger.json"
    try:
        led = json.load(open(lf))
    except Exception:
        led = {"days": {}, "maxConc": 0, "longest": 0}
    ld = led["days"]
    for d, v in days.items():
        keep = {k: v[k] for k in ("c", "t", "m", "b", "mo", "a", "lg", "sc") if k in v}
        old = ld.get(d)
        # transcripts may be partly deleted: a day only ever grows
        if not old or old.get("e") or v["m"] >= old["m"]:
            ld[d] = keep
    for d, v in legacy(ld).items():
        ld[d] = v
    led["maxConc"] = max(led.get("maxConc", 0), conc)
    led["longest"] = max(led.get("longest", 0), *(v.get("lg", 0) for v in days.values()), 0)
    tmp = lf + ".%d" % os.getpid()
    json.dump(led, open(tmp, "w"), separators=(",", ":"))
    os.replace(tmp, lf)

    keys = sorted(ld)
    costs = sorted(ld[k]["c"] for k in keys if ld[k]["c"] > 0)
    def lvl(c):
        if c <= 0 or not costs:
            return 0
        return 1 + min(3, int(4 * sum(1 for x in costs if x < c) / len(costs)))
    today = day(time.time())
    hours = [{"h": h, "c": v[0], "t": v[1], "m": v[2]} for h, v in sorted(days.get(today, {}).get("h", {}).items())]
    first = keys[0] if keys else today
    return {
        "days": [{"d": k, "c": ld[k]["c"], "t": ld[k]["t"], "m": ld[k]["m"], "a": ld[k].get("a", 0),
                  "l": lvl(ld[k]["c"]), "b": ld[k]["b"], "mo": ld[k]["mo"]} for k in keys],
        "hours": hours,
        "time": {"totalActiveTimeMs": sum(ld[k].get("a", 0) for k in keys),
                 "longestContinuousMs": led["longest"], "maxConcurrentSessions": led["maxConc"],
                 "sessionCount": sum(ld[k].get("sc", 0) for k in keys),
                 "firstDay": first,
                 "loggedFrom": min((k for k in keys if ld[k].get("a")), default=today)},
    }


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "prices":
        print(json.dumps({k: {"i": v[0] / 1e6, "o": v[4] / 1e6, "r": v[3] / 1e6, "w": v[1] / 1e6, "w1": v[2] / 1e6}
                          for k, v in P.items()}))
    else:
        print(json.dumps(stats(), separators=(",", ":")))
