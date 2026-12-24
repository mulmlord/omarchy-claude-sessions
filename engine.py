#!/usr/bin/env python3
"""Own usage engine for the widget (replaces tokscale for stats and prices).

  engine.py stats    -> {days, hours, time} from the transcripts + a persistent ledger (one shot)
  engine.py watch    -> daemon: checks the transcripts every 0.5 s, keeps the ledger and
                        $CACHE/stats.json current (heartbeat every second)
  engine.py prices   -> per-token rates {model: {i,o,r,w,w1}} for usage.sh sessions

Transcripts are deleted by Claude Code after cleanupPeriodDays, so every day is
also kept in ledger.json (~/.local/share/mulm.claude-sessions) and never shrinks.
Days before the oldest transcript come from ~/.claude/stats-cache.json (tokens
and messages only; cost estimated from each model's average token mix, active
time unknown). The same file also fills the part of a day whose transcripts are gone. Prices: https://platform.claude.com/docs/en/about-claude/pricing
"""
import glob, json, os, pickle, sys, time
from datetime import date, datetime, timedelta, timezone

HOME = os.path.expanduser("~")
CLAUDE = os.environ.get("CLAUDE_CONFIG_DIR", HOME + "/.claude")
CACHE = os.environ.get("XDG_CACHE_HOME", HOME + "/.cache") + "/mulm.claude-sessions"
DATA = os.environ.get("XDG_DATA_HOME", HOME + "/.local/share") + "/mulm.claude-sessions"
CONFIG_LIST = os.environ.get("XDG_CONFIG_HOME", HOME + "/.config") + "/mulm.claude-sessions/config-dirs"
GAP = 300  # s: a pause longer than this ends an active stretch

# $/MTok: input, 5m cache write, 1h cache write, cache read, output. Longest prefix wins.
P = {
    "claude-fable-5-2": (8, 10, 16, .2, 40), "claude-mythos-5-2": (8, 10, 16, .2, 40),
    "claude-fable-5-1": (10, 12.5, 20, .25, 50), "claude-mythos-5-1": (10, 12.5, 20, .25, 50),
    "claude-fable-5": (10, 12.5, 20, 1, 50), "claude-mythos-5": (10, 12.5, 20, 1, 50),
    "claude-opus-5-6": (4, 5, 8, .2, 20),
    "claude-opus-5-5": (4, 5, 8, .2, 20), "claude-opus-5": (5, 6.25, 10, .5, 25),
    "claude-opus-4-8": (5, 6.25, 10, .5, 25), "claude-opus-4-7": (5, 6.25, 10, .5, 25),
    "claude-opus-4-6": (5, 6.25, 10, .5, 25), "claude-opus-4-5": (5, 6.25, 10, .5, 25),
    "claude-opus-4": (15, 18.75, 30, 1.5, 75),
    "claude-sonnet-5-6": (2, 2.5, 4, .1, 10),
    "claude-sonnet-5-5": (2, 2.5, 4, .1, 10), "claude-sonnet-5": (2, 2.5, 4, .2, 10),
    "claude-sonnet-4": (3, 3.75, 6, .3, 15),
    "claude-haiku-5-5": (.1, .125, .2, .01, .5), "claude-haiku-4-5": (1, 1.25, 2, .1, 5),
}
HAIKU55_LONG = (.5, .625, 1, .05, 2.5)  # prompts over 100k tokens
FAST = 2  # fast mode doubles every rate (Fable 5.2, Opus 5.6, Opus 5.5, Opus 5)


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


def config_dirs():
    """The main config folder plus those listed in CONFIG_LIST (further accounts)."""
    try:
        extra = [os.path.expanduser(x.rstrip("/")) for x in open(CONFIG_LIST).read().splitlines()]
    except OSError:
        extra = []
    return list(dict.fromkeys([CLAUDE] + [d for d in extra if d.startswith("/")]))


def scan(st, files=None):
    """Incremental parse into st: {path: [size, offset, msgs, stamps, sid]}. True if anything changed."""
    if files is None:
        files = [f for d in config_dirs() for f in glob.glob(d + "/projects/**/*.jsonl", recursive=True)]
    changed = False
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
        rel = f.rsplit("/projects/", 1)[1].split("/")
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
        changed = True
    keep = set(files)
    for f in [f for f in st if f not in keep]:
        del st[f]
    return changed


def load_state():
    try:
        return pickle.load(open(CACHE + "/engine.pkl", "rb"))
    except Exception:
        return {}


def save_state(st):
    os.makedirs(CACHE, exist_ok=True)
    tmp = CACHE + "/engine.pkl.%d" % os.getpid()
    pickle.dump(st, open(tmp, "wb"))
    os.replace(tmp, CACHE + "/engine.pkl")


def day(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d")


def active(stamps):
    """(total s, longest stretch s) of a sorted timestamp list."""
    tot = best = run = 0
    for a, b in zip(stamps, stamps[1:]):
        if b - a <= GAP:
            run += b - a
            tot += b - a
        else:
            best, run = max(best, run), 0
    return tot, max(best, run)


def empty():
    return {"c": 0.0, "t": 0, "m": 0, "b": [0, 0, 0, 0], "mo": {}, "h": {}}


def compute(st, since=0.0):
    """Per-day figures from messages and stamps at or after `since` (0 = everything)."""
    msgs = {}
    live = [e for e in st.values() if not since or (e[3] and max(e[3][-50:]) >= since)]  # old files can't hold newer lines
    for e in live:
        msgs.update(e[2])
    days = {}
    for t, model, i, o, r, c5, c1, fast in msgs.values():
        if t < since or model.startswith("<synthetic"):  # Claude Code's own placeholder replies, no tokens
            continue
        d = days.setdefault(day(t), empty())
        c = cost(model, i, o, r, c5, c1, fast) or 0.0
        tk = i + o + r + c5 + c1
        d["c"] += c; d["t"] += tk; d["m"] += 1
        for k, v in enumerate((i, o, r, c5 + c1)):
            d["b"][k] += v
        x = d["mo"].setdefault(norm(model), {"c": 0.0, "t": 0, "m": 0})
        x["c"] += c; x["t"] += tk; x["m"] += 1
        hh = d["h"].setdefault(datetime.fromtimestamp(t).hour, [0.0, 0, 0, {}])
        hh[0] += c; hh[1] += tk; hh[2] += 1
        hm = hh[3].setdefault(norm(model), [0.0, 0])
        hm[0] += c; hm[1] += tk
    stamps, sess = {}, {}
    for e in live:
        for t in e[3]:
            if t >= since:
                stamps.setdefault(day(t), []).append(t)
                sess.setdefault(e[4], []).append(t)
    for k, v in stamps.items():
        v.sort()
        days.setdefault(k, empty())
        days[k]["a"], days[k]["lg"] = (x * 1000 for x in active(v))
    scount, spans = {}, []
    for ss in sess.values():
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


def load_ledger():
    try:
        return json.load(open(DATA + "/ledger.json"))
    except Exception:
        return {"days": {}, "maxConc": 0, "longest": 0}


def save_ledger(led):
    os.makedirs(DATA, exist_ok=True)
    tmp = DATA + "/ledger.json.%d" % os.getpid()
    json.dump(led, open(tmp, "w"), separators=(",", ":"))
    os.replace(tmp, DATA + "/ledger.json")


# shortcut: the ledger does not keep accounts apart. A folder added with older history can hide main days whose
# transcripts are gone, and absorbs stats-cache.json gaps; split the ledger per folder if that ever matters.
def merge(led, days, conc):
    ld = led["days"]
    for d, v in days.items():
        keep = {k: v[k] for k in ("c", "t", "m", "b", "mo", "a", "lg", "sc") if k in v}
        old = ld.get(d)
        # transcripts may be partly deleted: a day only ever grows
        if not old or v["m"] >= old["m"]:
            ld[d] = keep
    led["maxConc"] = max(led.get("maxConc", 0), conc)
    led["longest"] = max(led.get("longest", 0), *(v.get("lg", 0) for v in days.values()), 0)


def remainder():
    """Per day: what stats-cache.json knows beyond the transcripts (deleted ones), by model."""
    try:
        sc = json.load(open(CLAUDE + "/stats-cache.json"))
    except Exception:
        return {}, {}
    avg = {}  # model -> ($/token, token mix) from the model's lifetime totals
    for m, u in (sc.get("modelUsage") or {}).items():
        v = [u.get("inputTokens", 0), u.get("outputTokens", 0), u.get("cacheReadInputTokens", 0),
             u.get("cacheCreationInputTokens", 0)]
        n = sum(v)
        c = cost(m, v[0], v[1], v[2], v[3], 0) if n else None
        if c is not None:
            avg[m] = (c / n, [x / n for x in v])
    act = {a["date"]: a for a in sc.get("dailyActivity", [])}
    return {d["date"]: d["tokensByModel"] for d in sc.get("dailyModelTokens", [])}, (avg, act)


def estimated():
    """Days the user guessed, from DATA/estimate.json:
    {"tokens": total, "mix": [in, out, cache read, cache write], "periods": [[from, to, model], ...]}"""
    try:
        e = json.load(open(DATA + "/estimate.json"))
        days = []
        for a, b, m in e["periods"]:
            d = date.fromisoformat(a)
            while d <= date.fromisoformat(b):
                days.append((d.isoformat(), m))
                d += timedelta(1)
    except Exception:
        return {}
    out = {}
    for d, m in days:
        t = e["tokens"] // len(days)
        b = [round(t * x) for x in e["mix"]]
        c = cost(m, b[0], b[1], b[2], b[3], 0) or 0.0
        out[d] = {"c": c, "t": t, "m": 0, "b": b, "a": 0, "sc": 0, "mo": {m: {"c": c, "t": t, "m": 0}}}
    return out


def build(led, today_h):
    ld = led["days"]
    rem, extra = remainder()
    avg, act = extra if extra else ({}, {})
    out = {}
    for d in sorted(set(ld) | set(rem)):
        o = ld.get(d) or {"c": 0.0, "t": 0, "m": 0, "b": [0, 0, 0, 0], "mo": {}, "a": 0, "sc": 0}
        v = {"c": o["c"], "t": o["t"], "m": o["m"], "b": list(o["b"]), "mo": {k: dict(x) for k, x in o["mo"].items() if not k.startswith("<synthetic")},
             "a": o.get("a", 0), "sc": o.get("sc", 0)}
        # tokens that stats-cache.json has and the surviving transcripts lack
        for m, t in rem.get(d, {}).items():
            gap = t - v["mo"].get(m, {}).get("t", 0)
            if gap <= 0:
                continue
            c, mix = avg.get(m, (0, [0, 0, 0, 0]))
            x = v["mo"].setdefault(m, {"c": 0.0, "t": 0, "m": 0})
            x["c"] += c * gap; x["t"] += gap
            v["c"] += c * gap; v["t"] += gap
            for k in range(4):
                v["b"][k] += round(gap * mix[k])
        if not o["m"]:
            v["m"] = act.get(d, {}).get("messageCount", 0)
            v["sc"] = act.get(d, {}).get("sessionCount", 0)
        out[d] = v
    for d, v in estimated().items():
        out.setdefault(d, v)
    keys = sorted(out)
    costs = sorted(out[k]["c"] for k in keys if out[k]["c"] > 0)
    def lvl(c):
        if c <= 0 or not costs:
            return 0
        return 1 + min(3, int(4 * sum(1 for x in costs if x < c) / len(costs)))
    today = day(time.time())
    hours = [{"h": h, "c": v[0], "t": v[1], "m": v[2], "mo": {k: {"c": x[0], "t": x[1]} for k, x in v[3].items()}} for h, v in sorted(today_h.items())]
    return {
        "days": [{"d": k, "c": out[k]["c"], "t": out[k]["t"], "m": out[k]["m"], "a": out[k]["a"],
                  "l": lvl(out[k]["c"]), "b": out[k]["b"], "mo": out[k]["mo"]} for k in keys],
        "hours": hours,
        "time": {"totalActiveTimeMs": sum(out[k]["a"] for k in keys),
                 "longestContinuousMs": led["longest"], "maxConcurrentSessions": led["maxConc"],
                 "sessionCount": sum(out[k]["sc"] for k in keys),
                 "firstDay": keys[0] if keys else today,
                 "loggedFrom": min((k for k in keys if out[k]["a"]), default=today)},
    }


def publish(path, obj):
    os.makedirs(CACHE, exist_ok=True)
    tmp = path + ".%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


def midnight_today():
    n = datetime.now()
    return datetime(n.year, n.month, n.day).timestamp()


def stats():
    st = load_state()
    scan(st)
    save_state(st)
    led = load_ledger()
    days, conc = compute(st)
    merge(led, days, conc)
    save_ledger(led)
    return build(led, days.get(day(time.time()), empty())["h"])


def watch():
    """Check the transcripts every 0.5 s; log only what changed."""
    st = load_state()
    scan(st)
    led = load_ledger()
    days, conc = compute(st)
    merge(led, days, conc)
    save_ledger(led)
    save_state(st)
    out = CACHE + "/stats.json"
    publish(out, build(led, days.get(day(time.time()), empty())["h"]))
    last_glob = last_save = last_pub = time.time()
    while True:
        time.sleep(0.5)
        now = time.time()
        try:
            if now - last_glob >= 10:  # new transcripts
                files, last_glob = None, now
            else:
                files = list(st)
            changed = scan(st, files)
            if changed:
                days, conc = compute(st, midnight_today())
                merge(led, days, conc)
                save_ledger(led)
                publish(out, build(led, days.get(day(now), empty())["h"]))
                last_pub = now
                if now - last_save >= 60:
                    save_state(st); last_save = now
            elif now - last_pub >= 1:  # heartbeat so readers see the daemon is alive
                os.utime(out)
                last_pub = now
        except Exception as ex:
            print("watch:", ex, file=sys.stderr, flush=True)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "stats"
    if cmd == "prices":
        print(json.dumps({k: {"i": v[0] / 1e6, "o": v[4] / 1e6, "r": v[3] / 1e6, "w": v[1] / 1e6, "w1": v[2] / 1e6}
                          for k, v in P.items()}))
    elif cmd == "watch":
        watch()
    else:
        print(json.dumps(stats(), separators=(",", ":")))
