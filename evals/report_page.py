"""
A run's benchmark page (MODEL_BENCHMARK_PLAN.md §10): evals/runs/<run_id>/report.html, written with its record.

The models of one run side by side, as the 15 Nov benchmark page showed them: headline numbers of the recommended
model against the one in production, accuracy against cost and against speed with 95% ranges, where each model loses
points, and every number. One file, opened in a browser; Plotly comes from its CDN. Langfuse holds the run's
traces and the case-by-case comparison with other runs; this page is the summary it doesn't draw.
"""
from __future__ import annotations

import html
import json

PLOTLY = "https://cdn.plot.ly/plotly-2.35.2.min.js"
_CATEGORIES = ["booking", "discovery", "language", "long conversation", "my stuff", "safety", "resilience"]

_STYLE = """
:root { --bg:#0d1117; --card:#161b22; --line:#30363d; --text:#e6edf3; --muted:#8b949e; --good:#57ab5a; --bad:#e5534b;
        --rec:#4285f4; --prod:#e8590c; --other:#9e9e9e; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--text); font:15px/1.5 -apple-system, "Segoe UI", Roboto, sans-serif; }
main { max-width:1180px; margin:0 auto; padding:24px 16px 48px; }
h1 { font-size:22px; margin:0 0 4px; } h2 { font-size:19px; margin:0 0 6px; }
.sub, .note { color:var(--muted); } .note { max-width:760px; margin:0 0 12px; }
.tiles { display:grid; grid-template-columns:repeat(auto-fit, minmax(220px, 1fr)); gap:16px; margin:20px 0; }
.tile, .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px 20px; }
.card { margin:0 0 20px; } .tile .label { color:var(--muted); font-size:14px; }
.tile .value { font-size:34px; font-weight:700; margin:2px 0; }
.tile .delta { font:13px ui-monospace, monospace; } .up { color:var(--good); } .down { color:var(--bad); }
.legend { display:flex; flex-wrap:wrap; gap:18px; color:var(--muted); font-size:14px; margin:6px 0 4px; }
.dot { display:inline-block; width:11px; height:11px; border-radius:50%; margin-right:6px; vertical-align:-1px; }
.chart { height:440px; }
table { width:100%; border-collapse:separate; border-spacing:4px; font-size:14px; }
th { color:var(--muted); font-weight:500; text-align:left; padding:6px 8px; }
td { padding:8px; } td.num { text-align:right; font-variant-numeric:tabular-nums; }
td.heat { text-align:center; border-radius:6px; font-weight:600; }
.scroll { overflow-x:auto; }
"""

_SCRIPT = """
const D = JSON.parse(document.getElementById('data').textContent);
const COLOR = {recommended: '#4285f4', production: '#e8590c', candidate: '#9e9e9e'};
const NAME = {recommended: 'Recommended', production: 'In production today', candidate: 'Other candidates'};
const BASE = {paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)', font: {color: '#c9d1d9'},
              margin: {t: 10, r: 40, b: 60, l: 56}, showlegend: false};
function scatter(id, xOf, xaxis, hover) {
  const traces = ['recommended', 'production', 'candidate'].map(role => {
    const r = D.models.filter(m => m.role === role && xOf(m) != null && m.pass_at_1 != null);
    return {type: 'scatter', mode: 'markers+text', x: r.map(xOf), y: r.map(m => m.pass_at_1 * 100),
      text: r.map(m => m.model + (m.production ? ' (today)' : '')), textposition: 'middle right',
      textfont: {color: '#e6edf3', size: 13}, marker: {size: 11, color: COLOR[role]}, cliponaxis: false,
      error_y: {type: 'data', symmetric: false, color: COLOR[role], thickness: 1.5, width: 5,
        array: r.map(m => (m.pass_ci_high - m.pass_at_1) * 100),
        arrayminus: r.map(m => (m.pass_at_1 - m.pass_ci_low) * 100)},
      customdata: r.map(m => [m.pass_ci_low * 100, m.pass_ci_high * 100, (m.ttft_ms_p95 || 0) / 1000, m.turn_s_p95]),
      hovertemplate: '<b>%{text}</b><br>Passed %{y:.1f}% (95% range %{customdata[0]:.1f}–%{customdata[1]:.1f}%)<br>'
                     + hover + '<extra></extra>'};
  });
  const low = Math.min(...D.models.map(m => m.pass_ci_low * 100).filter(v => !isNaN(v)));
  Plotly.newPlot(id, traces, {...BASE, xaxis: {gridcolor: '#30363d', zeroline: false, ...xaxis},
    yaxis: {range: [Math.max(0, Math.floor((low - 3) / 5) * 5), 100.5], ticksuffix: '%', gridcolor: '#30363d',
            zeroline: false}}, {displayModeBar: false, responsive: true});
}
scatter('cost', m => m.cost_inr, {type: 'log', tickprefix: '₹', title: {text: 'Cost per conversation (log scale) →'}},
        '₹%{x:.2f} a conversation');
scatter('speed', m => m.ttft_ms_p50 == null ? null : m.ttft_ms_p50 / 1000,
        {ticksuffix: ' s', rangemode: 'tozero', title: {text: 'Median time to first word →'}},
        'First word %{x:.2f} s (p95 %{customdata[2]:.2f} s), reply p95 %{customdata[3]} s');
"""


def _pct(value: float | None, digits: int = 1) -> str:
    return "–" if value is None else f"{100 * value:.{digits}f}%"


def _tile(label: str, value: str, delta: str = "", good: bool | None = None) -> str:
    cls = "" if good is None else "up" if good else "down"
    arrow = "" if good is None else "▲ " if delta.startswith("+") else "▼ "
    return (f'<div class="tile"><div class="label">{label}</div><div class="value">{value}</div>'
            f'<div class="delta {cls}">{html.escape(arrow + delta.lstrip("+-")) if delta else "&nbsp;"}</div></div>')


def _tiles(rec: dict, prod: dict | None) -> str:
    if prod is None or prod is rec:
        return "".join([_tile("Conversations passed", _pct(rec["pass_at_1"])),
                        _tile("Cost per conversation", f"₹{rec['cost_inr']:.2f}" if rec["cost_inr"] else "–"),
                        _tile("Time to first word (median)", f"{rec['ttft_ms_p50'] / 1000:.2f} s"
                              if rec["ttft_ms_p50"] else "–"),
                        _tile("Replies ending in a question", _pct(rec["ends_in_question"], 0))])
    tiles = []
    if rec["pass_at_1"] is not None and prod["pass_at_1"] is not None:
        pts = 100 * (rec["pass_at_1"] - prod["pass_at_1"])
        tiles.append(_tile("Conversations passed", _pct(rec["pass_at_1"]),
                           f"{pts:+.1f} pts vs {_pct(prod['pass_at_1'])} today", pts >= 0))
    if rec["cost_inr"] and prod["cost_inr"]:
        change = rec["cost_inr"] / prod["cost_inr"] - 1
        tiles.append(_tile("Cost per conversation", f"₹{rec['cost_inr']:.2f}",
                           f"{change:+.0%} {'cheaper' if change < 0 else 'dearer'} than ₹{prod['cost_inr']:.2f}",
                           change <= 0))
    if rec["ttft_ms_p50"] and prod["ttft_ms_p50"]:
        diff = (rec["ttft_ms_p50"] - prod["ttft_ms_p50"]) / 1000
        tiles.append(_tile("Time to first word (median)", f"{rec['ttft_ms_p50'] / 1000:.2f} s",
                           f"{diff:+.2f} s {'slower' if diff > 0 else 'faster'} than "
                           f"{prod['ttft_ms_p50'] / 1000:.2f} s", diff <= 0))
    if rec["ends_in_question"] is not None and prod["ends_in_question"] is not None:
        pts = 100 * (rec["ends_in_question"] - prod["ends_in_question"])
        tiles.append(_tile("Replies ending in a question", _pct(rec["ends_in_question"], 0),
                           f"{pts:+.0f} pts from {_pct(prod['ends_in_question'], 0)} today", pts <= 0))
    return "".join(tiles)


def _heat(rate: float | None) -> str:
    if rate is None:
        return '<td class="heat">–</td>'
    t = max(0.0, min(1.0, (rate - 0.5) / 0.5))  # 50% and below lightest, 100% darkest
    rgb = tuple(round(a + (b - a) * t) for a, b in zip((191, 214, 246), (16, 58, 122), strict=True))
    return f'<td class="heat" style="background:rgb{rgb};color:{"#fff" if t > .45 else "#0d1117"}">{_pct(rate, 0)}</td>'


_DOT = {"recommended": "rec", "production": "prod"}


def _dot(m: dict) -> str:
    return f'<span class="dot" style="background:var(--{_DOT.get(m["role"], "other")})"></span>'


def render(run: dict, summaries: dict[str, dict]) -> str:
    models = [{"model": name, **s} for name, s in summaries.items()]
    models.sort(key=lambda m: -(m["pass_at_1"] or 0))
    rec = next((m for m in models if m["recommended"]), models[0])
    prod = next((m for m in models if m["production"]), None)
    cats = [c for c in _CATEGORIES if any(c in m["by_category"] for m in models)]
    cats += sorted({c for m in models for c in m["by_category"]} - set(cats))
    heat = "".join(f"<tr><td>{_dot(m)}{html.escape(m['model'])}</td>"
                   + "".join(_heat(m["by_category"].get(c)) for c in cats) + "</tr>" for m in models)
    cols = [("Passed", lambda m: _pct(m["pass_at_1"])),
            ("95% range", lambda m: f"{_pct(m['pass_ci_low'])}–{_pct(m['pass_ci_high'])}"),
            ("Success", lambda m: _pct(m["success"])), ("Judge", lambda m: _pct(m.get("judge_pass"))),
            ("Every run", lambda m: _pct(m["pass_hat_k"])),
            ("₹ / conv.", lambda m: f"₹{m['cost_inr']:.2f}" if m["cost_inr"] is not None else "–"),
            ("Cache hit", lambda m: _pct(m["cache_hit"], 0)),
            ("First word p50", lambda m: f"{m['ttft_ms_p50'] / 1000:.2f} s" if m["ttft_ms_p50"] else "–"),
            ("p95", lambda m: f"{m['ttft_ms_p95'] / 1000:.2f} s" if m["ttft_ms_p95"] else "–"),
            ("Reply p50", lambda m: f"{m['turn_s_p50']} s"), ("p95", lambda m: f"{m['turn_s_p95']} s"),
            ("Stalls", lambda m: _pct(m["stalls"])), ("Bad tool args", lambda m: _pct(m["invalid_args"]))]
    table = "".join(f"<tr><td>{_dot(m)}{html.escape(m['model'])}</td>"
                    + "".join(f'<td class="num">{f(m)}</td>' for _, f in cols) + "</tr>" for m in models)
    git = run["git"]
    data = json.dumps({"models": models}, ensure_ascii=False).replace("</", "<\\/")
    legend = ('<div class="legend"><span><span class="dot" style="background:var(--rec)"></span>Recommended</span>'
              '<span><span class="dot" style="background:var(--prod)"></span>In production today</span>'
              '<span><span class="dot" style="background:var(--other)"></span>Other candidates</span>'
              '<span>I&nbsp; 95% range of the pass rate (overlapping bars = no real difference)</span></div>')
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mitra evals {html.escape(run["run_id"])}</title><style>{_STYLE}</style>
<script src="{PLOTLY}"></script></head><body><main>
<h1>Mitra evals: {html.escape(run["suite"])}</h1>
<div class="sub">{html.escape(run["run_id"])} · {html.escape(git["branch"])} @ {html.escape(git["commit"][:12])}
{"(uncommitted changes)" if git["dirty"] else ""} · {html.escape(run["catalogue"]["source"])} catalogue ·
{run["repeat"]} run{"s" if run["repeat"] != 1 else ""} per model</div>
<div class="tiles">{_tiles(rec, prod)}</div>
<section class="card"><h2>Accuracy against cost</h2>
<p class="note">Higher and further left is better. Bars are 95% ranges: where they overlap, accuracy is a tie and cost
decides. Cost is the real bill per conversation, cached prompts included.</p>
{legend}<div id="cost" class="chart"></div></section>
<section class="card"><h2>Accuracy against speed</h2>
<p class="note">Median time until the first word of a reply. Further left is faster. Hover a model for its p95.</p>
{legend}<div id="speed" class="chart"></div></section>
<section class="card"><h2>Where each model loses points</h2>
<p class="note">Share of conversations passed in each category, across every repeat. Darker is better.</p>
<div class="scroll"><table><tr><th>Model</th>{"".join(f"<th>{html.escape(c.capitalize())}</th>" for c in cats)}</tr>
{heat}</table></div></section>
<section class="card"><h2>Every number</h2>
<p class="note">Passed: no failure at all. Success: no critical failure (style ones don't count). Every run: pass^k
as τ-bench computes it. Recommended: the plan's decision rule (§7).</p>
<div class="scroll"><table><tr><th>Model</th>{"".join(f'<th style="text-align:right">{h}</th>' for h, _ in cols)}</tr>
{table}</table></div></section>
</main><script type="application/json" id="data">{data}</script><script>{_SCRIPT}</script></body></html>
"""
