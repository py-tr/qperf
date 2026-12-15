"""Renderers: folded stacks (FlameGraph / inferno format), a text summary, and a self-contained HTML report.

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import html
import json
from collections import Counter

from .profile import Path, Stats


def folded(paths: list[Path]) -> str:
    c = Counter()
    for p in paths:
        c[";".join(f.replace(";", ":") for f in p.frames)] += p.weight
    return "".join(f"{k} {v}\n" for k, v in sorted(c.items()))


def top_functions(paths: list[Path], top: int = 15) -> list[tuple[str, float, float]]:
    self_c, total_c = Counter(), Counter()
    for p in paths:
        real = [f for f, k in zip(p.frames, p.kinds) if k in ("fn", "system") and f != "[QNX system code]"]
        if real:
            self_c[real[-1]] += p.weight
        for f in set(real):
            total_c[f] += p.weight
    n = sum(p.weight for p in paths) or 1
    return [(f, 100 * v / n, 100 * total_c[f] / n) for f, v in self_c.most_common(top)]


def summary_lines(paths: list[Path], st: Stats) -> list[str]:
    unwound = sum(st.stop_reasons.values()) or 1
    lines = [
        f"samples read: {st.samples}   counted in this view: {st.counted}   on-CPU source: {st.oncpu_source}"
        + (f" (incl. {st.oncpu_displaced} whose CPU qps itself took)" if st.oncpu_displaced else ""),
        f"avg frames per stack: {st.frames_total / unwound:.1f}"
        + (f"   kernel-trace buffers lost: {st.trace_dropped} (join and CPU times incomplete)" if st.trace_dropped else "")
        + (f"   qjoin thread table full: {st.thread_table_full} thread events not counted" if getattr(st, "thread_table_full", 0) else ""),
        "unwind stop reasons: " + (", ".join(f"{k}={v}" for k, v in st.stop_reasons.most_common()) or "-"),
        f"server samples shown under their client: {st.server_samples_for_client} "
        f"(hops joined {st.joined_hops}, client not sampled {st.client_not_sampled}, "
        f"client read outside the request {st.client_other_instant})",
    ]
    if st.reply_blocked or st.send_queued:   # wall view
        lines.append(f"REPLY-blocked joined: {st.reply_joined}/{st.reply_blocked}   SEND-blocked (queued): {st.send_queued}")
    lines += [
        f"on a CPU when sampled, but blocked before it was read (stack shows the blocking call; labelled): {st.oncpu_captured_blocked}",
    ] + ([f"samples outside the kernel trace's time span (not counted): {st.outside_trace}"] if getattr(st, "outside_trace", 0) else []) + [
        f"messages whose server thread was raised in priority while serving: {st.boosted}   served below the client's priority: {st.served_below_client}",
    ]
    if getattr(st, "above_sampler", None):
        lines.append("WARNING: these threads ran above the sampler's priority, so their running stacks are under-counted "
                     "(start qps above them, --prio): " + ", ".join(f"{c} ({p}) tid {t} prio {pr}" for c, p, t, pr in st.above_sampler))
    return lines


def summary(paths: list[Path], st: Stats, top: int = 15) -> str:
    lines = summary_lines(paths, st) + ["", f"{'self%':>6} {'total%':>7}  function"]
    for f, s, t in top_functions(paths, top):
        lines.append(f"{s:6.1f} {t:7.1f}  {f}")
    return "\n".join(lines) + "\n"


def tree(paths: list[Path]) -> dict:
    root = {"n": "all", "k": "root", "v": 0, "c": {}}
    for p in paths:
        root["v"] += p.weight
        node = root
        for f, k in zip(p.frames, p.kinds):
            ch = node["c"].get(f)
            if ch is None:
                ch = node["c"][f] = {"n": f, "k": k, "v": 0, "c": {}}
            ch["v"] += p.weight
            node = ch

    def fix(n):
        n["c"] = sorted((fix(c) for c in n["c"].values()), key=lambda c: c["n"])
        return n
    return fix(root)


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>%(title)s</title>
<style>
body{font:14px/1.4 system-ui,sans-serif;margin:16px;color:#1d1d1f;background:#fff}
h1{font-size:20px;margin:0 0 4px} h2{font-size:16px;margin:20px 0 6px}
.meta{color:#555;margin-bottom:10px} pre{background:#f5f5f7;padding:8px;overflow:auto}
#fg{position:relative;width:100%%;border:1px solid #ddd;overflow:hidden}
.fr{position:absolute;height:18px;box-sizing:border-box;border:1px solid #fff;overflow:hidden;white-space:nowrap;
 font:12px/16px ui-monospace,monospace;padding:0 3px;cursor:pointer}
.fn{background:#f3b36b}.system{background:#c9c9c9}.seam{background:#5b8def;color:#fff}.proc{background:#8fc98f}
.note{background:#e8e0f5}.root{background:#ddd}.hit{outline:2px solid #d0021b}
#tip{position:fixed;background:#222;color:#fff;padding:4px 8px;font-size:12px;pointer-events:none;display:none;max-width:60%%}
table{border-collapse:collapse} td,th{padding:2px 10px 2px 0;text-align:left} td.r{text-align:right}
.legend span{display:inline-block;padding:1px 6px;margin-right:6px;font-size:12px}
</style></head><body>
<h1>%(title)s</h1>
<div class="meta">%(meta)s</div>
%(findings)s
%(timelines)s
<h2>Flame graph</h2>
<div class="legend"><span class="proc">process</span><span class="fn">function</span>
<span class="seam">message seam: the server thread that served the request</span><span class="system">system code</span>
<span class="note">note</span> &nbsp; click a box to zoom, click the bottom bar to reset &nbsp;
<input id="q" placeholder="search function"></div>
<div id="fg"></div><div id="tip"></div>
<h2>Summary</h2><pre>%(summary)s</pre>
<h2>Top functions (self)</h2><table><tr><th>self %%</th><th>total %%</th><th>function</th></tr>%(top)s</table>
%(seams)s
%(cpu)s
<script>
const T=%(tree)s, H=18, fg=document.getElementById('fg'), tip=document.getElementById('tip');
let zoom=T;
function depth(n){return 1+Math.max(0,...n.c.map(depth))}
function draw(){
  fg.innerHTML=''; const W=fg.clientWidth, D=depth(T); fg.style.height=(D*H)+'px';
  const q=document.getElementById('q').value.toLowerCase();
  function path(n,t){ if(n===t) return [n]; for(const c of n.c){const p=path(c,t); if(p) return [n,...p];} return null; }
  const anc=path(T,zoom)||[T];
  anc.forEach((n,i)=>box(n,0,W,i,true));
  function box(n,x,w,d,isAnc){
    const e=document.createElement('div'); e.className='fr '+n.k+(q&&n.n.toLowerCase().includes(q)?' hit':'');
    e.style.left=x+'px'; e.style.width=Math.max(w,1)+'px'; e.style.top=((D-1-d)*H)+'px';
    e.textContent=w>30?n.n:''; e.onclick=()=>{zoom=n;draw()};
    e.onmousemove=ev=>{tip.style.display='block';tip.style.left=(ev.clientX+12)+'px';tip.style.top=(ev.clientY+12)+'px';
      tip.textContent=n.n+' — '+n.v+' samples ('+(100*n.v/T.v).toFixed(1)+'%%)'};
    e.onmouseleave=()=>tip.style.display='none'; fg.appendChild(e);
    if(isAnc && n!==zoom) return;
    let cx=x; for(const c of n.c){const cw=w*c.v/n.v; if(cw>=0.5) box(c,cx,cw,d+1,false); cx+=cw;}
  }
}
document.getElementById('q').oninput=draw; window.onresize=draw; draw();
</script></body></html>
"""


def seam_table(paths: list[Path], top: int = 20) -> str:
    """Samples per message seam: which server thread served the requests, and at what priority."""
    c = Counter()
    for p in paths:
        root = p.frames[0] if p.frames else ""
        for f, k in zip(p.frames, p.kinds):
            if k == "seam":
                c[(root, f)] += p.weight
    if not c:
        return ""
    rows = "".join(f"<tr><td>{html.escape(r)}</td><td>{html.escape(s)}</td><td class=r>{n}</td></tr>" for (r, s), n in c.most_common(top))
    return ("<h2>Where the requests were served</h2><table><tr><th>stack root</th><th>seam (server thread, priority during the request)</th>"
            "<th>samples</th></tr>" + rows + "</table>")


def html_report(paths: list[Path], st: Stats, title: str, meta: str, cpu_rows=None, top: int = 20, fs=None, bd=None,
                timelines=None, cps: float = 0) -> str:
    rows = "".join(f"<tr><td class=r>{s:.1f}</td><td class=r>{t:.1f}</td><td>{html.escape(f)}</td></tr>"
                   for f, s, t in top_functions(paths, top))
    cpu = ""
    if cpu_rows:
        cpu = ("<h2>Time on a CPU per thread (from the kernel trace)</h2><table><tr><th>process</th><th>pid</th>"
               "<th>tid</th><th>share of trace</th></tr>" +
               "".join(f"<tr><td>{html.escape(c)}</td><td class=r>{p}</td><td class=r>{t}</td><td class=r>{100 * s:.1f} %</td></tr>"
                       for c, p, t, s in cpu_rows) + "</table>")
    return _PAGE % {
        "title": html.escape(title), "meta": html.escape(meta), "summary": html.escape("\n".join(summary_lines(paths, st))),
        "top": rows, "cpu": cpu, "seams": seam_table(paths), "timelines": timeline_html(timelines or [], cps),
        "findings": findings_html(fs or [], bd or {}, cps), "tree": json.dumps(tree(paths)).replace("<", "\\u003c"),
    }


def write(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


GAP_GROUP = {"READY": "CPU wait", "MUTEX": "lock", "MUON_MUTEX": "lock", "CONDVAR": "lock",
             "SEM": "lock", "RWLOCK_READ": "lock", "RWLOCK_WRITE": "lock",
             "REPLY": "server", "SEND": "server", "STOPPED": "held by qps"}
GAP_COLOUR = {"CPU wait": "#f2c14e", "lock": "#d64545", "server": "#9fa8da",
              "held by qps": "#bdbdbd"}


def timeline_html(timelines: list[dict], cps: float) -> str:
    """One SVG per slow request: a row per thread, a bar where that thread served the request (the seam),
    and a tick per sample (orange: executing, grey: blocked) with the function in the tooltip."""
    if not timelines or not cps:
        return ""
    us = 1e6 / cps
    parts = ["<h2>Slowest requests, as timelines</h2><p>Each row is a thread. A blue bar is the time that thread "
             "spent on this request (from receiving the message to replying); the green line inside it is when that thread was "
             "actually running on a CPU, and the coloured gaps say why it was not (red: waiting for a lock, yellow: waiting "
             "for a CPU, lilac: waiting on the next server), from the kernel trace; ticks are samples (orange: running "
             "or ready, grey: blocked); hover for the function and state.</p>"]
    W, L, RH = 1200, 200, 22
    for i, t in enumerate(timelines, 1):
        dur = (t["t1"] - t["t0"]) or 1
        x = lambda c: L + (c - t["t0"]) / dur * (W - L - 330)  # noqa: E731
        h = RH * len(t["rows"]) + 24
        svg = [f'<svg width="{W}" height="{h}" style="font:12px ui-monospace,monospace">']
        for j, row in enumerate(t["rows"]):
            y = 6 + j * RH
            svg.append(f'<text x="4" y="{y + 14}">{html.escape(row["comm"])} tid {row["tid"]}</text>')
            svg.append(f'<line x1="{L}" y1="{y + 10}" x2="{W - 330}" y2="{y + 10}" stroke="#eee"/>')
            for a, b, seam in row["bars"]:
                svg.append(f'<rect x="{x(a):.1f}" y="{y + 3}" width="{max(1.0, x(b) - x(a)):.1f}" height="14" fill="#5b8def">'
                           f'<title>{html.escape(seam)}: {(b - a) * us:.0f} us</title></rect>')
            # running time inside this thread's own bars (time it ran while working on THIS request)
            ran = sum(max(0, min(b, bb) - max(a, ba)) for a, b in row.get("runs", []) for ba, bb, _ in row["bars"])
            for a, b in row.get("runs", []):
                svg.append(f'<rect x="{x(a):.1f}" y="{y + 8}" width="{max(1.0, x(b) - x(a)):.1f}" height="5" fill="#2e7d32">'
                           f'<title>running {(b - a) * us:.0f} us</title></rect>')
            # gaps: why the thread was not running (colour by state), inside this thread's own bars only
            bd = {"run": ran}
            for a, b, st in row.get("gaps", []):
                for ba, bb, _ in row["bars"]:
                    lo, hi = max(a, ba), min(b, bb)
                    if hi <= lo:
                        continue
                    grp = GAP_GROUP.get(st, st.lower())
                    bd[grp] = bd.get(grp, 0) + (hi - lo)
                    svg.append(f'<rect x="{x(lo):.1f}" y="{y + 8}" width="{max(1.0, x(hi) - x(lo)):.1f}" height="5" '
                               f'fill="{GAP_COLOUR.get(grp, "#9e9e9e")}"><title>{html.escape(st)} {(hi - lo) * us:.0f} us</title></rect>')
            if row.get("bars"):
                parts_t = " · ".join(f"{k} {v * us / 1000:.1f}" for k, v in sorted(bd.items(), key=lambda kv: -kv[1]) if v * us >= 50)
                svg.append(f'<text x="{W - 322}" y="{y + 14}" fill="#333">{html.escape(parts_t)} ms</text>')
            for c, leaf, state in row["marks"]:
                colr = "#f39c34" if state in ("STOPPED", "READY", "RUNNING") else "#8a8a8a"
                svg.append(f'<rect x="{x(c) - 1:.1f}" y="{y + 1}" width="3" height="18" fill="{colr}">'
                           f'<title>{html.escape(leaf)} ({html.escape(state)}), +{(c - t["t0"]) * us:.0f} us</title></rect>')
        svg.append(f'<text x="{L}" y="{h - 4}" fill="#555">0</text>'
                   f'<text x="{W - 400}" y="{h - 4}" fill="#555">{dur * us:.0f} us</text></svg>')
        parts.append(f"<h3>{i}. {html.escape(t['client'])}: {dur * us:.0f} us</h3>" + "".join(svg))
    return "".join(parts)


def findings_html(fs: list[str], bd: dict, cps: float) -> str:
    """Findings (rules over exact trace numbers) and, per server process, how its threads spent their requests."""
    if not fs and not bd:
        return ""
    us = 1e6 / cps if cps else 0
    out = ["<h2>Findings</h2><ul>" + "".join(f"<li>{html.escape(f)}</li>" for f in fs) + "</ul>"] if fs else []
    if bd:
        cols = ["run", "lock", "server", "CPU wait", "held by qps", "other"]
        rows = []
        for pid, d in sorted(bd.items(), key=lambda kv: -kv[1]["held"]):
            durs = sorted(d["durs"])
            med = durs[len(durs) // 2] * us if durs else 0
            cells = "".join(f"<td class=r>{100 * d['parts'].get(c, 0) / d['held']:.0f} %</td>" if d["held"] else "<td></td>"
                            for c in cols)
            rows.append(f"<tr><td>{html.escape(d['comm'])} ({pid})</td><td class=r>{d['n']}</td><td class=r>{med:.0f}</td>{cells}</tr>")
        out.append("<h3>How each server spent its requests (from the kernel trace)</h3><table><tr><th>server</th>"
                   "<th>requests</th><th>median us</th>" + "".join(f"<th>{c}</th>" for c in cols) + "</tr>" + "".join(rows) +
                   "</table><p>run: on a CPU; lock: blocked on a mutex, condvar or semaphore; server: waiting for the "
                   "next server's reply; CPU wait: ready but not running; held by qps: the sampler's hold.</p>")
    return "".join(out)
