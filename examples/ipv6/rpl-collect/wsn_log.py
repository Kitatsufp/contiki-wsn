#!/usr/bin/env python3
"""
wsn_log.py - post-processing of a Cooja Log Listener dump (all motes, no filter).

  python3 wsn_log.py delay log.txt [--sink 1] [--from 0] [--to 1e9] [--maxdelay 30] [--uart]
  python3 wsn_log.py pchg  log.txt [--warmup 600]

Expected line format (Log Listener "copy all"):   mm:ss.mmm  ID:<mote>  <message>

Firmware lines used
  sender   : "TX <seqno>"            printed just before uip_udp_packet_sendto()
  sink     : the numeric line printed by collect_common_recv():
             len t_hi t_lo 0 <originator> <seqno> <hops> 0 ...   (originator = mote * 257)
  any node : "PCHG <old> <new>"      printed in rpl_select_dag() when the preferred
             parent changes (0 = no parent)

Delay = (sink log time of the packet) - (log time of the matching "TX" line).
Cooja's simulation time is global, so no clock synchronisation is needed.
Only packets that reach the sink have a delay (lost packets are invisible here).
"""
import argparse
import re
import sys

LINE = re.compile(r'^\s*(?:(\d+):)?(\d+):(\d+)\.(\d+)\s+ID:(\d+)\s+(.*?)\s*$')
UART_S_PER_CHAR = 10.0 / 115200.0      # 8N1 at 115200 baud, about 87 microseconds per char


def parse(path):
    """Yield (time_seconds, mote_id, message) for every well formed line."""
    with open(path, errors="replace") as f:
        for raw in f:
            m = LINE.match(raw)
            if not m:
                continue
            h, mi, s, ms, mote, msg = m.groups()
            t = (int(h) if h else 0) * 3600 + int(mi) * 60 + int(s)
            t += int(ms.ljust(3, "0")[:3]) / 1000.0
            yield t, int(mote), msg


def pct(sorted_vals, p):
    k = (len(sorted_vals) - 1) * p / 100.0
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def table(title, groups, key_name):
    print("\n%s" % title)
    print("%-8s %6s %8s %8s %8s %8s %8s %10s" %
          (key_name, "n", "min", "mean", "median", "p95", "max", "excess"))
    for key in sorted(groups):
        v = sorted(groups[key])
        mean = sum(v) / len(v)
        print("%-8s %6d %8.1f %8.1f %8.1f %8.1f %8.1f %10.1f" %
              (key, len(v), v[0] * 1000, mean * 1000, pct(v, 50) * 1000,
               pct(v, 95) * 1000, v[-1] * 1000, (mean - v[0]) * 1000))


def cmd_delay(a):
    pending = {}                       # (mote, seq) -> list of TX times
    rows = []                          # (t_rx, mote, hops, delay)
    n_tx = n_rx = n_unmatched = 0
    for t, mote, msg in parse(a.log):
        tok = msg.split()
        if len(tok) == 2 and tok[0] == "TX" and tok[1].isdigit():
            pending.setdefault((mote, int(tok[1])), []).append(t)
            n_tx += 1
        elif (mote == a.sink and len(tok) >= 8 and all(x.isdigit() for x in tok)
              and int(tok[0]) == len(tok)):
            n_rx += 1
            orig, seq, hops = int(tok[4]), int(tok[5]), int(tok[6])
            src = orig // 257 if orig % 257 == 0 else orig & 0xFF
            tr = t - (len(msg) + 1) * UART_S_PER_CHAR if a.uart else t
            lst = pending.get((src, seq), [])
            cand = [x for x in lst if x <= tr and tr - x <= a.maxdelay]
            if not cand:
                n_unmatched += 1
                continue
            tx = max(cand)
            lst[:] = [x for x in lst if x > tx]      # forget this TX and older copies
            if a.t_from <= tr <= a.t_to:
                rows.append((tr, src, hops, tr - tx))

    print("TX lines: %d   sink data lines: %d   matched: %d   unmatched sink lines: %d" %
          (n_tx, n_rx, len(rows), n_unmatched))
    if not rows:
        print("nothing to report: check that the log has TX lines and sink data lines,")
        print("that no filter was set, and that the Log Listener buffer did not overflow.")
        return 1
    by_node, by_hops = {}, {}
    for _, src, hops, d in rows:
        by_node.setdefault(src, []).append(d)
        by_hops.setdefault(hops, []).append(d)
    table("Delay per origin node (ms)", by_node, "node")
    table("Delay per hop count (ms)", by_hops, "hops")
    table("Delay, all packets (ms)", {"all": [r[3] for r in rows]}, "")
    print("\nexcess = mean - min of the same node: the part of the delay that is not the")
    print("fixed path cost (mostly queueing and retries). Report it with the PDR.")
    return 0


def cmd_pchg(a):
    events, tmax = [], 0.0
    for t, mote, msg in parse(a.log):
        tmax = max(tmax, t)
        tok = msg.split()
        if len(tok) == 3 and tok[0] == "PCHG" and tok[1].isdigit() and tok[2].isdigit():
            events.append((t, mote, int(tok[1]), int(tok[2])))
    if not events:
        print("no PCHG lines found")
        return 1
    per = {}
    for t, mote, old, new in events:
        d = per.setdefault(mote, {"join": 0, "start": 0, "steady": 0,
                                  "last_join": None, "last_switch": None})
        if old == 0:
            d["join"] += 1
            d["last_join"] = t
        else:
            d["last_switch"] = t
            d["start" if t < a.warmup else "steady"] += 1
    hours = max(tmax - a.warmup, 1e-9) / 3600.0
    print("log length %.0f s, warm-up %.0f s" % (tmax, a.warmup))
    print("\n%-6s %6s %12s %14s %12s %12s" %
          ("node", "joins", "sw(start-up)", "sw(steady)", "last join", "last switch"))
    tot = {"join": 0, "start": 0, "steady": 0}
    for mote in sorted(per):
        d = per[mote]
        for k in tot:
            tot[k] += d[k]
        print("%-6d %6d %12d %14d %12s %12s" %
              (mote, d["join"], d["start"], d["steady"],
               "-" if d["last_join"] is None else "%.0f s" % d["last_join"],
               "-" if d["last_switch"] is None else "%.0f s" % d["last_switch"]))
    print("%-6s %6d %12d %14d" % ("all", tot["join"], tot["start"], tot["steady"]))
    if tmax > a.warmup:
        print("\nsteady-state switches: %.1f per hour for the whole network" %
              (tot["steady"] / hours))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")          # no required=True: Python 3.4 lacks it
    d = sub.add_parser("delay")
    d.add_argument("log")
    d.add_argument("--sink", type=int, default=1)
    d.add_argument("--from", dest="t_from", type=float, default=0.0)
    d.add_argument("--to", dest="t_to", type=float, default=1e12)
    d.add_argument("--maxdelay", type=float, default=30.0)
    d.add_argument("--uart", action="store_true",
                   help="subtract the UART time of the sink line (about 87 us per character)")
    d.set_defaults(fn=cmd_delay)
    p = sub.add_parser("pchg")
    p.add_argument("log")
    p.add_argument("--warmup", type=float, default=600.0)
    p.set_defaults(fn=cmd_pchg)
    a = ap.parse_args()
    if not hasattr(a, "fn"):
        ap.error("choose a command: delay or pchg")
    sys.exit(a.fn(a))


if __name__ == "__main__":
    main()
