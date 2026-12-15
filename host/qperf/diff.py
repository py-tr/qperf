"""qperf diff: compare two profiles (folded stacks from `qperf report --folded`), before and after a change.

  qperf diff before.folded after.folded -o diff.html [--title T]

Each stack's weight is turned into a share of its own profile, so runs of different length compare. The flame
graph is drawn from the "after" profile plus any stacks that disappeared; each box is coloured by the change in its
share: red = more of the profile than before, blue = less. A table lists the largest changes.

Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import html
import re
import json
from collections import Counter


_IDS = [(re.compile(r" \(\d+\)"), ""), (re.compile(r" tid \d+"), ""), (re.compile(r" · · "), " · ")]


def normalise(frame: str) -> str:
    """Drop process ids and thread numbers, which differ between runs; keep names and priorities."""
    for rx, rep in _IDS:
        frame = rx.sub(rep, frame)
    return frame


def load_folded(path: str, keep_ids: bool = False) -> Counter:
    c = Counter()
    with open(path, encoding="utf-8") as f:
        for i, ln in enumerate(f, 1):
            ln = ln.rstrip("\n")
            if not ln.strip():
                continue
            stack, _, n = ln.rpartition(" ")
            try:
                weight = int(n)
            except ValueError:
                raise SystemExit(f"qperf: {path}: line {i} is not 'stack count'") from None
            if not keep_ids:
                stack = ";".join(normalise(x) for x in stack.split(";"))
            c[stack] += weight
    return c


def shares(c: Counter) -> dict[str, float]:
    tot = sum(c.values()) or 1
    return {k: v / tot for k, v in c.items()}


def tree(before: dict[str, float], after: dict[str, float]) -> dict:
    root = {"n": "all", "a": 0.0, "b": 0.0, "c": {}}
    for which, d in (("b", before), ("a", after)):
        for stack, v in d.items():
            node = root
            node[which] += v
            for f in stack.split(";"):
                ch = node["c"].get(f)
                if ch is None:
                    ch = node["c"][f] = {"n": f, "a": 0.0, "b": 0.0, "c": {}}
                ch[which] += v
                node = ch

    def fix(n):
        n["c"] = sorted((fix(c) for c in n["c"].values()), key=lambda c: c["n"])
        n["v"] = max(n["a"], n["b"])          # box width: the larger of the two shares, so vanished stacks still show
        return n
    return fix(root)


def changes(before: dict[str, float], after: dict[str, float], top: int = 15) -> list[tuple[str, float, float]]:
    """Per frame name: share of samples whose stack contains it, before and after."""
    def per_frame(d):
        c = Counter()
        for stack, v in d.items():
            for f in set(stack.split(";")):
                c[f] += v
        return c
    b, a = per_frame(before), per_frame(after)
    rows = [(f, b.get(f, 0.0), a.get(f, 0.0)) for f in set(a) | set(b)]
    rows.sort(key=lambda r: -abs(r[2] - r[1]))
    return rows[:top]


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>%(title)s</title>
<style>
body{font:14px/1.4 system-ui,sans-serif;margin:16px;color:#1d1d1f}
h1{font-size:20px;margin:0 0 4px} h2{font-size:16px;margin:20px 0 6px}
#fg{position:relative;width:100%%;border:1px solid #ddd;overflow:hidden}
.fr{position:absolute;height:18px;box-sizing:border-box;border:1px solid #fff;overflow:hidden;white-space:nowrap;
 font:12px/16px ui-monospace,monospace;padding:0 3px;cursor:pointer}
#tip{position:fixed;background:#222;color:#fff;padding:4px 8px;font-size:12px;pointer-events:none;display:none}
table{border-collapse:collapse} td,th{padding:2px 10px 2px 0;text-align:left} td.r{text-align:right}
.up{color:#b3261e}.down{color:#1a56b8}
</style></head><body>
<h1>%(title)s</h1>
<div>Box colour: <span class="up">red = larger share of the profile after the change</span>,
<span class="down">blue = smaller</span>, grey = about the same. Box width: the larger of the two shares.
Click a box to zoom, the bottom bar to reset.</div>
<div>Samples: before %(nb)d, after %(na)d. A change of a few tenths of a point may be a handful of samples.</div>
<div id="fg"></div><div id="tip"></div>
<h2>Largest changes (share of samples whose stack contains the frame)</h2>
<table><tr><th>frame</th><th>before</th><th>after</th><th>change</th></tr>%(rows)s</table>
<script>
const T=%(tree)s, H=18, fg=document.getElementById('fg'), tip=document.getElementById('tip');
let zoom=T;
function depth(n){return 1+Math.max(0,...n.c.map(depth))}
function col(n){const d=n.a-n.b, s=Math.min(1,Math.abs(d)/0.05);
  if(Math.abs(d)<0.002) return '#d8d8d8';
  return d>0?`rgb(${220},${Math.round(200-120*s)},${Math.round(200-120*s)})`:`rgb(${Math.round(200-120*s)},${Math.round(200-80*s)},230)`}
function draw(){
  fg.innerHTML=''; const W=fg.clientWidth, D=depth(T); fg.style.height=(D*H)+'px';
  function path(n,t){ if(n===t) return [n]; for(const c of n.c){const p=path(c,t); if(p) return [n,...p];} return null; }
  const anc=path(T,zoom)||[T];
  anc.forEach((n,i)=>box(n,0,W,i,true));
  function box(n,x,w,d,isAnc){
    const e=document.createElement('div'); e.className='fr'; e.style.background=col(n);
    e.style.left=x+'px'; e.style.width=Math.max(w,1)+'px'; e.style.top=((D-1-d)*H)+'px';
    e.textContent=w>30?n.n:''; e.onclick=()=>{zoom=n;draw()};
    e.onmousemove=ev=>{tip.style.display='block';tip.style.left=(ev.clientX+12)+'px';tip.style.top=(ev.clientY+12)+'px';
      tip.textContent=n.n+' — before '+(100*n.b).toFixed(1)+'%%, after '+(100*n.a).toFixed(1)+'%%'};
    e.onmouseleave=()=>tip.style.display='none'; fg.appendChild(e);
    if(isAnc && n!==zoom) return;
    const tot=Math.max(n.c.reduce((s,c)=>s+c.v,0),n.v)||1; let cx=x;   // children never wider than their parent
    for(const c of n.c){const cw=w*c.v/tot; if(cw>=0.5) box(c,cx,cw,d+1,false); cx+=cw;}
  }
}
window.onresize=draw; draw();
</script></body></html>
"""


def html_diff(before: Counter, after: Counter, title: str, top: int = 15) -> str:
    b, a = shares(before), shares(after)
    rows = "".join(
        f"<tr><td>{html.escape(f)}</td><td class=r>{100 * x:.1f} %</td><td class=r>{100 * y:.1f} %</td>"
        f"<td class='r {'up' if y > x else 'down'}'>{100 * (y - x):+.1f}</td></tr>" for f, x, y in changes(b, a, top))
    return _PAGE % {"title": html.escape(title), "rows": rows, "nb": sum(before.values()), "na": sum(after.values()), "tree": json.dumps(tree(b, a)).replace("<", "\\u003c")}


def cmd_diff(args) -> int:
    before, after = load_folded(args.before, args.keep_ids), load_folded(args.after, args.keep_ids)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(html_diff(before, after, args.title, args.top))
    b, a = shares(before), shares(after)
    print(f"{'before':>8} {'after':>8} {'change':>8}  frame")
    for fr, x, y in changes(b, a, args.top):
        print(f"{100 * x:7.1f}% {100 * y:7.1f}% {100 * (y - x):+7.1f}   {fr}")
    print(f"qperf: diff written to {args.output}")
    return 0


def add_parser(sub) -> None:
    r = sub.add_parser("diff", help="compare two folded profiles (before/after) as a differential flame graph")
    r.add_argument("before")
    r.add_argument("after")
    r.add_argument("-o", "--output", default="qperf-diff.html")
    r.add_argument("--title", default="qperf diff")
    r.add_argument("--top", type=int, default=12)
    r.add_argument("--keep-ids", action="store_true", help="keep process ids and thread numbers (default: dropped, they differ between runs)")
    r.set_defaults(func=cmd_diff)
