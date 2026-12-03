# -*- coding: utf-8 -*-
"""year_report_stats 的 HTML 渲染器：把统计结果渲染成单个自包含离线 HTML。

- 不依赖任何 CDN / 外部资源：CSS、JS、SVG 图表、明细数据全部内联，双击即开。
- 图表为服务端生成的内联 SVG；配色取 dataviz 参考调色板，light/dark 两套均已过
  validate_palette（类别色：adjacent 全 PASS；Lx 档位用单色相 ordinal 蓝阶，--ordinal 全 PASS）。
- 不画双轴图：任务量与成功率分成两张图。
- 每张图都有对应表格（无障碍 + 可直接抄进汇报）。
"""
from __future__ import annotations

import html
import json

LEVELS = ["L0", "L1", "L1.5", "L2", "L3"]

# 与 year_report_stats.MIN_INSTANCE_TASKS 保持一致（仅用于页面说明文案）
MIN_INSTANCE_TASKS = 10
LEVEL_DESC = {
    "L0": "有轨迹，未过门槛",
    "L1": "过门槛（有效多轮交互/工具调用）",
    "L1.5": "有评测分，completion < 0.5",
    "L2": "基本完成，0.5 ≤ completion < 1",
    "L3": "完全完成，completion = 1",
}


def esc(s) -> str:
    return html.escape("" if s is None else str(s))


def fmt(n) -> str:
    """整数千分位。"""
    if n is None:
        return "—"
    return f"{int(n):,}"


def wan(n) -> str:
    """汇报口径的「万」单位：1,194 万。小于 1 万时保留千分位原值。"""
    if n is None:
        return "—"
    return f"{n / 10000:,.0f} 万" if n >= 10000 else fmt(n)


def p(x, nd=1) -> str:
    return "—" if x is None else f"{x:.{nd}f}%"


def tip(*lines) -> str:
    """tooltip 文本，存在 data-tip 里，前端 JS 读取。"""
    return esc("\n".join(lines))


# ---------------------------------------------------------------- SVG 图表

def _bar_path(x, y, w, h, r=4.0) -> str:
    """只圆上端两角的柱子（数据端圆角，基线端直角）。"""
    if h <= 0:
        return ""
    r = min(r, w / 2, h)
    return (f"M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
            f"H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} "
            f"V{y + h:.1f} Z")


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1
    import math
    e = 10 ** math.floor(math.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * e:
            return m * e
    return 10 * e


def svg_month_bars(rows: list[dict], key: str, title: str, unit_wan=True) -> str:
    """月度单序列柱状图（单序列不需要图例，标题即名称）。直接标注峰值与最新月。"""
    W, H, L, R, T, B = 640, 260, 56, 16, 24, 32
    pw, ph = W - L - R, H - T - B
    vals = [r[key] or 0 for r in rows]
    vmax = _nice_max(max(vals) if vals else 1)
    n = len(rows)
    slot = pw / max(n, 1)
    bw = min(56, slot * 0.56)
    peak = vals.index(max(vals)) if vals else -1
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{esc(title)}">']
    for i in range(5):
        v = vmax * i / 4
        y = T + ph - ph * i / 4
        out.append(f'<line class="grid" x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}"/>')
        lab = f"{v / 10000:,.0f}万" if unit_wan else fmt(v)
        out.append(f'<text class="tick" x="{L - 8}" y="{y + 4:.1f}" text-anchor="end">{lab}</text>')
    for i, (r, v) in enumerate(zip(rows, vals)):
        cx = L + slot * (i + 0.5)
        h = ph * v / vmax
        y = T + ph - h
        out.append(f'<g class="hit" data-tip="{tip(r["m"], f"{title}：{fmt(v)}")}">'
                   f'<rect x="{cx - slot / 2:.1f}" y="{T}" width="{slot:.1f}" height="{ph}" fill="transparent"/>'
                   f'<path class="bar" d="{_bar_path(cx - bw / 2, y, bw, h)}"/></g>')
        if i in (peak, n - 1):
            out.append(f'<text class="vlab" x="{cx:.1f}" y="{y - 6:.1f}" text-anchor="middle">{wan(v)}</text>')
        out.append(f'<text class="tick" x="{cx:.1f}" y="{H - 10}" text-anchor="middle">{esc(r["m"][2:])}</text>')
    out.append(f'<line class="axis" x1="{L}" x2="{W - R}" y1="{T + ph}" y2="{T + ph}"/>')
    out.append("</svg>")
    return "".join(out)


def svg_rate_lines(rows: list[dict], series: list[tuple[str, str, str]], title: str) -> str:
    """月度百分比折线（同一 0–100% 轴，多序列）。series = [(key, 名称, css类)]。

    ≤4 序列：图例 + 末端直接标注。悬停按月份竖条显示该月全部序列数值（crosshair 等价）。
    """
    W, H, L, R, T, B = 640, 260, 44, 132, 20, 32
    pw, ph = W - L - R, H - T - B
    n = len(rows)
    xs = [L + (pw * i / (n - 1) if n > 1 else pw / 2) for i in range(n)]

    def yv(v):
        return T + ph - ph * (v or 0) / 100

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{esc(title)}">']
    for v in (0, 25, 50, 75, 100):
        y = yv(v)
        out.append(f'<line class="grid" x1="{L}" x2="{L + pw}" y1="{y:.1f}" y2="{y:.1f}"/>')
        out.append(f'<text class="tick" x="{L - 8}" y="{y + 4:.1f}" text-anchor="end">{v}%</text>')
    ends = []
    for key, name, cls in series:
        pts = [(x, yv(r[key])) for x, r in zip(xs, rows) if r.get(key) is not None]
        if not pts:
            continue
        d = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in pts)
        out.append(f'<path class="line {cls}" d="{d}"/>')
        for x, y in pts:
            out.append(f'<circle class="dot {cls}" cx="{x:.1f}" cy="{y:.1f}" r="4"/>')
        last = rows[-1].get(key)
        ends.append([pts[-1][1], f"{name} {p(last)}", cls])
    # 末端标注防重叠：按 y 排序后保证最小间距 16px，并整体夹在绘图区内
    ends.sort(key=lambda e: e[0])
    for i in range(1, len(ends)):
        if ends[i][0] - ends[i - 1][0] < 16:
            ends[i][0] = ends[i - 1][0] + 16
    if ends and ends[-1][0] > T + ph:
        shift = ends[-1][0] - (T + ph)
        for e in ends:
            e[0] -= shift
    for y, text, cls in ends:
        out.append(f'<text class="elab" x="{L + pw + 10}" y="{y + 4:.1f}">'
                   f'<tspan class="key {cls}">●</tspan> {esc(text)}</text>')
    step = pw / max(n - 1, 1)
    for x, r in zip(xs, rows):
        lines = [r["m"]] + [f"{name}：{p(r.get(key))}" for key, name, _ in series]
        out.append(f'<g class="hit col" data-tip="{tip(*lines)}">'
                   f'<rect x="{x - step / 2:.1f}" y="{T}" width="{step:.1f}" height="{ph}" fill="transparent"/>'
                   f'<line class="xhair" x1="{x:.1f}" x2="{x:.1f}" y1="{T}" y2="{T + ph}"/></g>')
        out.append(f'<text class="tick" x="{x:.1f}" y="{H - 10}" text-anchor="middle">{esc(r["m"][2:])}</text>')
    out.append(f'<line class="axis" x1="{L}" x2="{L + pw}" y1="{T + ph}" y2="{T + ph}"/>')
    out.append("</svg>")
    return "".join(out)


def svg_level_hbars(lv: dict) -> str:
    """全年 Lx 分布横向条形（含 failed / 未分级，灰色表示「不在漏斗内」）。"""
    items = [(x, lv["buckets"][x], f"lv{i}") for i, x in enumerate(LEVELS)]
    items += [("不可分级(failed)", lv["failed"], "nil"), ("未分级(NULL)", lv["unevaluated"], "nil")]
    W, rowh, L, R = 640, 30, 132, 150
    H = rowh * len(items) + 12
    vmax = max(v for _, v, _ in items) or 1
    pw = W - L - R
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="全年 Lx 分布">']
    for i, (name, v, cls) in enumerate(items):
        y = 6 + i * rowh
        w = pw * v / vmax
        share = 100 * v / lv["total"] if lv["total"] else 0
        out.append(f'<text class="tick" x="{L - 10}" y="{y + 19}" text-anchor="end">{esc(name)}</text>')
        out.append(f'<g class="hit" data-tip="{tip(name, f"{fmt(v)} 条", f"占全部任务 {share:.1f}%")}">'
                   f'<rect x="{L}" y="{y}" width="{pw + R}" height="{rowh}" fill="transparent"/>'
                   f'<rect class="{cls}" x="{L}" y="{y + 5}" width="{max(w, 1):.1f}" height="{rowh - 10}" rx="4"/></g>')
        out.append(f'<text class="vlab" x="{L + w + 8:.1f}" y="{y + 19}">{fmt(v)} · {share:.1f}%</text>')
    out.append("</svg>")
    return "".join(out)


# ---------------------------------------------------------------- 表格

def svg_funnel(stages: list[dict], width_basis: str = "n") -> str:
    """生产结果与质量分层漏斗（梯形逐级收窄）。

    stages = [{"name","n","note","cls"}]；宽度按 n 相对第一级等比收窄。
    每级都直接标注数值与占比（不依赖颜色传达信息）。
    """
    if not stages:
        return ""
    W, H_each, GAP, L, R = 640, 62, 10, 8, 150
    H = len(stages) * (H_each + GAP) + 8
    pw = W - L - R
    base = stages[0][width_basis] or 1
    # 最窄不小于 28%，否则末级会窄到放不下文字
    widths = [max(pw * (s[width_basis] or 0) / base, pw * 0.28) for s in stages]
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="生产结果与质量分层漏斗">']
    for i, (s, w) in enumerate(zip(stages, widths)):
        y = 4 + i * (H_each + GAP)
        w_next = widths[i + 1] if i + 1 < len(widths) else w
        cx = L + pw / 2
        x0, x1 = cx - w / 2, cx + w / 2
        nx0, nx1 = cx - w_next / 2, cx + w_next / 2
        # 梯形：上宽下窄，接下一级
        d = (f"M{x0:.1f},{y:.1f} H{x1:.1f} L{nx1:.1f},{y + H_each:.1f} "
             f"H{nx0:.1f} Z")
        t = tip(s["name"], f'{fmt(s["n"])} 条', s.get("note", ""))
        out.append(f'<g class="hit" data-tip="{t}">'
                   f'<path class="{s.get("cls", "lv2")}" d="{d}"/></g>')
        # 标签颜色按填充深浅选，不能一律用白字：实测白字在 lv0/lv1/lv2 上
        # 对比度只有 1.8–3.0:1（远低于正文 4.5:1），深色墨水则有 4.5–11:1。
        _cls = s.get("cls", "lv2")
        _ink = "fnl-n ondark" if _cls in ("lv3", "lv4") else "fnl-n onlight"
        out.append(f'<text class="{_ink}" x="{cx:.1f}" y="{y + H_each / 2 + 2:.1f}" '
                   f'text-anchor="middle">{esc(s["name"])} {wan(s["n"])}</text>')
        if s.get("note"):
            out.append(f'<text class="fnl-note" x="{W - R + 10}" y="{y + H_each / 2 + 5:.1f}">'
                       f'{esc(s["note"])}</text>')
    out.append("</svg>")
    return "".join(out)


def svg_daily_area(days: list[dict], key: str, title: str, cap: float | None = None,
                   unit="核") -> str:
    """按天资源曲线（单序列折线 + 容量参考线）。天数多，不画点只画线。"""
    W, H, L, R, T, B = 640, 260, 62, 16, 24, 34
    pw, ph = W - L - R, H - T - B
    n = len(days)
    if not n:
        return ""
    vals = [d[key] or 0 for d in days]
    vmax = _nice_max(max(vals + ([cap] if cap else [])))
    xs = [L + (pw * i / (n - 1) if n > 1 else pw / 2) for i in range(n)]

    def yv(v):
        return T + ph - ph * v / vmax

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{esc(title)}">']
    for i in range(5):
        v = vmax * i / 4
        y = yv(v)
        out.append(f'<line class="grid" x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}"/>')
        lab = f"{v / 10000:.1f}万" if vmax >= 20000 else f"{v:,.0f}"
        out.append(f'<text class="tick" x="{L - 8}" y="{y + 4:.1f}" text-anchor="end">{lab}</text>')
    d = "M" + " L".join(f"{x:.1f},{yv(v):.1f}" for x, v in zip(xs, vals))
    out.append(f'<path class="line s1" d="{d}"/>')
    if cap:
        y = yv(cap)
        out.append(f'<line class="caplin" x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}"/>')
        out.append(f'<text class="caplab" x="{W - R}" y="{y - 5:.1f}" text-anchor="end">'
                   f'集群容量 {cap:,.0f}{esc(unit)}</text>')
    # 峰值直接标注
    pi = vals.index(max(vals))
    out.append(f'<circle class="dot s1" cx="{xs[pi]:.1f}" cy="{yv(vals[pi]):.1f}" r="4"/>')
    out.append(f'<text class="vlab" x="{xs[pi]:.1f}" y="{yv(vals[pi]) - 8:.1f}" text-anchor="middle">'
               f'{vals[pi]:,.0f}</text>')
    step = pw / max(n - 1, 1)
    for x, dd, v in zip(xs, days, vals):
        t = tip(dd["date"], f"{title}：{v:,.0f}{unit}",
                f"沙箱 {dd['pods']:,} 个 · 实例 {dd['running']} 个")
        out.append(f'<g class="hit"><rect x="{x - step / 2:.1f}" y="{T}" '
                   f'width="{max(step, 2):.1f}" height="{ph}" fill="transparent" data-tip="{t}"/></g>')
    # x 轴只标每月第一天
    seen = set()
    for x, dd in zip(xs, days):
        m = dd["date"][:7]
        if m not in seen:
            seen.add(m)
            out.append(f'<text class="tick" x="{x:.1f}" y="{H - 12}" text-anchor="middle">{esc(m[2:])}</text>')
    out.append(f'<line class="axis" x1="{L}" x2="{W - R}" y1="{T + ph}" y2="{T + ph}"/>')
    out.append("</svg>")
    return "".join(out)


def svg_hbar_simple(items: list[tuple[str, float, str]], unit="") -> str:
    """通用横向条形（名称, 值, 右侧说明）。用于时长/工具调用分布。"""
    W, rowh, L, R = 640, 30, 110, 170
    H = rowh * len(items) + 12
    vmax = max((v for _, v, _ in items), default=1) or 1
    pw = W - L - R
    out = [f'<svg viewBox="0 0 {W} {H}" role="img">']
    for i, (name, v, note) in enumerate(items):
        y = 6 + i * rowh
        w = pw * v / vmax
        out.append(f'<text class="tick" x="{L - 10}" y="{y + 19}" text-anchor="end">{esc(name)}</text>')
        out.append(f'<g class="hit" data-tip="{tip(name, note)}">'
                   f'<rect x="{L}" y="{y}" width="{pw + R}" height="{rowh}" fill="transparent"/>'
                   f'<rect class="lv2" x="{L}" y="{y + 5}" width="{max(w, 1):.1f}" height="{rowh - 10}" rx="4"/></g>')
        out.append(f'<text class="vlab" x="{L + w + 8:.1f}" y="{y + 19}">{esc(note)}</text>')
    out.append("</svg>")
    return "".join(out)


def _delta(a_val, b_val) -> str:
    """长程 - 短任务 的差值，带符号与颜色（负 = 长程更差）。"""
    if a_val is None or b_val is None:
        return "—"
    v = a_val - b_val
    color = "var(--good)" if v > 0 else ("var(--warn-bd)" if v < 0 else "var(--muted)")
    return f'<b style="color:{color}">{v:+.1f}</b>'


def table(head: list[str], rows: list[list], num_cols: set[int] | None = None, cls="") -> str:
    num_cols = num_cols or set()
    th = "".join(f'<th class="{"num" if i in num_cols else ""}">{esc(h)}</th>' for i, h in enumerate(head))
    body = []
    for r in rows:
        tds = "".join(f'<td class="{"num" if i in num_cols else ""}">{c}</td>' for i, c in enumerate(r))
        body.append(f"<tr>{tds}</tr>")
    return f'<table class="{cls}"><thead><tr>{th}</tr></thead><tbody>{"".join(body)}</tbody></table>'


def harness_pivot(rows: list[dict], months: list[str], min_months=2) -> str:
    """harness × 月成功率交叉表；只保留出现在 ≥min_months 个月里的 harness。"""
    by_h: dict[str, dict] = {}
    tot: dict[str, int] = {}
    for r in rows:
        by_h.setdefault(r["harness"], {})[r["m"]] = r
        tot[r["harness"]] = tot.get(r["harness"], 0) + r["tasks"]
    hs = sorted((h for h in by_h if len(by_h[h]) >= min_months), key=lambda h: -tot[h])
    out = []
    for h in hs:
        cells = [esc(h)]
        for m in months:
            c = by_h[h].get(m)
            cells.append(f'{c["ok_rate"]:.1f}%<span class="sub">{wan(c["tasks"])}</span>' if c else "—")
        out.append(cells)
    return table(["harness"] + [m for m in months], out, set(range(1, len(months) + 1)))


# ---------------------------------------------------------------- 页面

CSS = """
.viz-root{color-scheme:light;
 --page:#f9f9f7;--surface-1:#fcfcfb;--text-primary:#0b0b0b;--text-secondary:#52514e;--muted:#898781;
 --grid:#e1e0d9;--axis:#c3c2b7;--border:rgba(11,11,11,.10);--good:#006300;
 --series-1:#2a78d6;--series-2:#eb6834;--series-3:#1baf7a;--series-4:#eda100;--series-5:#e87ba4;
 --lv0:#86b6ef;--lv1:#5598e7;--lv2:#2a78d6;--lv3:#1c5cab;--lv4:#104281;--nil:#c3c2b7;
 --warn-bg:#fff7e6;--warn-bd:#fab219;}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;
 --page:#0d0d0d;--surface-1:#1a1a19;--text-primary:#f0efec;--text-secondary:#c3c2b7;--muted:#898781;
 --grid:#2c2c2a;--axis:#383835;--border:rgba(255,255,255,.10);--good:#0ca30c;
 --series-1:#3987e5;--series-2:#d95926;--series-3:#199e70;--series-4:#c98500;--series-5:#d55181;
 --lv0:#9ec5f4;--lv1:#6da7ec;--lv2:#3987e5;--lv3:#256abf;--lv4:#184f95;--nil:#52514e;
 --warn-bg:#2a2210;--warn-bd:#fab219;}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;
 --page:#0d0d0d;--surface-1:#1a1a19;--text-primary:#f0efec;--text-secondary:#c3c2b7;--muted:#898781;
 --grid:#2c2c2a;--axis:#383835;--border:rgba(255,255,255,.10);--good:#0ca30c;
 --series-1:#3987e5;--series-2:#d95926;--series-3:#199e70;--series-4:#c98500;--series-5:#d55181;
 --lv0:#9ec5f4;--lv1:#6da7ec;--lv2:#3987e5;--lv3:#256abf;--lv4:#184f95;--nil:#52514e;
 --warn-bg:#2a2210;--warn-bd:#fab219;}
*{box-sizing:border-box}
body{margin:0}
.viz-root{background:var(--page);color:var(--text-primary);min-height:100vh;
 font:14px/1.65 system-ui,-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:32px 24px 80px}
header{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:8px}
h1{font-size:26px;margin:0 0 4px}
h2{font-size:19px;margin:44px 0 6px;padding-top:8px;border-top:1px solid var(--border)}
h3{font-size:15px;margin:22px 0 6px}
h4{font-size:14px;margin:18px 0 4px}
.meta{color:var(--text-secondary);font-size:13px}
.lead{font-size:16px;color:var(--text-secondary);margin:2px 0 14px}
nav{position:sticky;top:0;z-index:5;background:var(--page);border-bottom:1px solid var(--border);
 padding:8px 0;margin:16px 0 0;display:flex;flex-wrap:wrap;gap:4px 14px;font-size:13px}
nav a{color:var(--text-secondary);text-decoration:none}nav a:hover{color:var(--text-primary)}
button.theme{border:1px solid var(--border);background:var(--surface-1);color:var(--text-primary);
 border-radius:8px;padding:6px 12px;cursor:pointer;font:inherit;font-size:13px;white-space:nowrap}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:12px;margin:18px 0}
.tile{background:var(--surface-1);border:1px solid var(--border);border-radius:12px;padding:14px 16px}
.tile .k{color:var(--text-secondary);font-size:13px}
.tile .v{font-size:28px;font-weight:650;line-height:1.25;margin:4px 0 2px}
.tile .s{color:var(--muted);font-size:12px}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:12px;padding:16px 18px;margin:12px 0}
.card .ct{font-weight:600;margin-bottom:2px}.card .cs{color:var(--text-secondary);font-size:13px;margin-bottom:8px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media (max-width:860px){.grid2{grid-template-columns:1fr}}
svg{width:100%;height:auto;display:block;overflow:visible}
svg text{font-family:inherit}
.grid{stroke:var(--grid);stroke-width:1}.axis{stroke:var(--axis);stroke-width:1}
.tick{fill:var(--muted);font-size:11px;font-variant-numeric:tabular-nums}
.vlab{fill:var(--text-secondary);font-size:11px;font-variant-numeric:tabular-nums}
.elab{fill:var(--text-primary);font-size:12px}
path.bar{fill:var(--series-1)}
.line{fill:none !important;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.line.s1{stroke:var(--series-1)}.line.s2{stroke:var(--series-2)}
.line.s3{stroke:var(--series-3)}.line.s4{stroke:var(--series-4)}.line.s5{stroke:var(--series-5)}
.dot{stroke:var(--surface-1);stroke-width:2}.dot.s1{fill:var(--series-1)}.dot.s2{fill:var(--series-2)}
.dot.s3{fill:var(--series-3)}.dot.s4{fill:var(--series-4)}.dot.s5{fill:var(--series-5)}
.key.s1{fill:var(--series-1)}.key.s2{fill:var(--series-2)}
.key.s3{fill:var(--series-3)}.key.s4{fill:var(--series-4)}.key.s5{fill:var(--series-5)}
.lv0{fill:var(--lv0)}.lv1{fill:var(--lv1)}.lv2{fill:var(--lv2)}.lv3{fill:var(--lv3)}.lv4{fill:var(--lv4)}.nil{fill:var(--nil)}
.xhair{stroke:var(--axis);stroke-width:1;opacity:0}
.caplin{stroke:var(--series-2);stroke-width:2;stroke-dasharray:5 4}
.caplab{fill:var(--series-2);font-size:11px}
.fnl-n{font-size:14px;font-weight:650}
.fnl-n.ondark{fill:#fff}
.fnl-n.onlight{fill:#0b0b0b}
.fnl-note{fill:var(--text-secondary);font-size:12px}
.lvdim{fill:var(--nil)}
.hit{cursor:default}.hit:hover .xhair{opacity:1}.hit:hover path,.hit:hover rect:not([fill=transparent]){opacity:.82}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;color:var(--text-secondary);margin:4px 0 6px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:5px;vertical-align:-1px}
#tt{position:fixed;pointer-events:none;z-index:50;background:var(--surface-1);color:var(--text-primary);
 border:1px solid var(--border);border-radius:8px;padding:6px 10px;font-size:12px;white-space:pre;
 box-shadow:0 4px 16px rgba(0,0,0,.12);display:none;font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-size:13px;margin:6px 0}
th,td{padding:6px 8px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top}
th{color:var(--text-secondary);font-weight:600;white-space:nowrap}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td .sub{display:block;color:var(--muted);font-size:11px}
details{margin:6px 0}summary{cursor:pointer;color:var(--text-secondary);font-size:13px}
.callout{border-left:3px solid var(--series-1);background:var(--surface-1);border-radius:0 10px 10px 0;
 padding:12px 16px;margin:12px 0}
.callout.warn{border-left-color:var(--warn-bd);background:var(--warn-bg)}
.callout p{margin:4px 0}
.quote{background:var(--surface-1);border:1px dashed var(--axis);border-radius:10px;padding:12px 16px;margin:10px 0}
.quote p{margin:6px 0}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;
 background:var(--grid);padding:1px 5px;border-radius:4px}
ol li,ul li{margin:3px 0}
.filters{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:8px 0}
.filters input,.filters select{font:inherit;font-size:13px;padding:5px 8px;border-radius:8px;
 border:1px solid var(--border);background:var(--surface-1);color:var(--text-primary)}
.filters .cnt{color:var(--muted);font-size:12px;margin-left:auto}
#dt th{cursor:pointer;user-select:none}#dt th:hover{color:var(--text-primary)}
#dt th.asc::after{content:" ▲";font-size:9px}#dt th.desc::after{content:" ▼";font-size:9px}
#dt td.name{max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pager{display:flex;gap:6px;align-items:center;justify-content:flex-end;font-size:12px;color:var(--muted)}
.pager button{font:inherit;font-size:12px;padding:3px 10px;border-radius:6px;border:1px solid var(--border);
 background:var(--surface-1);color:var(--text-primary);cursor:pointer}
.tablewrap{overflow-x:auto}
@media print{nav,button.theme,.filters,.pager,#tt{display:none!important}
 .viz-root{background:#fff}.card,.tile{break-inside:avoid}h2{break-after:avoid}}
"""

JS = r"""
(function(){
  var root=document.documentElement, btn=document.getElementById('themeBtn');
  function label(){var d=root.dataset.theme||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light');
    btn.textContent=d==='dark'?'☀ 浅色':'☾ 深色';}
  btn.onclick=function(){var d=root.dataset.theme||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light');
    root.dataset.theme=d==='dark'?'light':'dark';label();};
  label();

  var tt=document.getElementById('tt');
  document.addEventListener('mousemove',function(e){
    var g=e.target.closest&&e.target.closest('[data-tip]');
    if(!g){tt.style.display='none';return;}
    tt.textContent=g.getAttribute('data-tip');tt.style.display='block';
    var x=e.clientX+14,y=e.clientY+14,r=tt.getBoundingClientRect();
    if(x+r.width>innerWidth-8)x=e.clientX-r.width-14;
    if(y+r.height>innerHeight-8)y=e.clientY-r.height-14;
    tt.style.left=x+'px';tt.style.top=y+'px';
  });

})();
"""


def render(d: dict) -> str:
    inst, tk, lv, mon, cal = d["instances"], d["tasks"], d["levels"], d["monthly"], d["caliber"]
    months = [r["m"] for r in mon]
    with_records = inst["count"]
    first, last = (mon[0], mon[-1]) if mon else ({}, {})
    peak = max(mon, key=lambda r: r["ok_rate"]) if mon else {}
    big = max(mon, key=lambda r: r["tasks"]) if mon else {}
    orphan = tk["total"] - sum(r["tasks"] for r in mon)
    oct_ = next((r for r in mon if r["m"].endswith("-10")), None)
    nov = next((r for r in mon if r["m"].endswith("-11")), None)
    l3 = lv["buckets"]["L3"]
    _pk = (d.get("daily") or {}).get("peak") or {}
    peak_cpu, peak_pods = _pk.get("cpu", 0), _pk.get("pods", 0)
    edesc = d.get("error_desc", {})
    infra = d.get("infra_codes", [])

    def code_label(c):
        return f'<code>{esc(c)}</code> {esc(edesc.get(c, ""))}'

    S = []   # 正文片段
    a = S.append

    # ---- 头部 + 导航
    nav = [("s1", "一、成果总览"), ("s2", "二、规模"), ("s3", "三、Lx 质量"),
           ("s4", "四、成功率趋势")]
    if d.get("duration"):
        nav.append(("s5", "五、长程任务"))
    if d.get("daily", {}).get("days"):
        nav.append(("s6", "六、资源与并发"))
    nav += [("s7", "七、口径说明"), ("s8", "八、汇报写法建议")]
    navhtml = "".join(f'<a href="#{i}">{esc(t)}</a>' for i, t in nav)
    a(f"""<header><div><h1>2026 年度任务产物与质量报告</h1>
<div class="meta">统计区间 {esc(d["span"])} · 生成于 {esc(d["generated_at"])} · 数据源 platform.db + task_data.db（只读快照）</div></div>
<button class="theme" id="themeBtn" type="button">☾ 深色</button></header>
<nav>{navhtml}</nav>""")

    a(f'<div class="callout"><p><b>统计范围</b>：已排除任务数少于 '
      f'{MIN_INSTANCE_TASKS} 条的实例（绝大多数是调试/试跑）。'
      f'本报告的全部数字都基于过滤后的 <b>{fmt(inst["count"])}</b> 个有效实例、'
      f'<b>{wan(tk["total"])}</b> 条任务。</p>'
      '<p class="meta">该过滤对任务级成功率几乎无影响（实测 59.37% → 59.37%），'
      '主要是避免调试实例虚增实例数、污染按实例聚合的指标。</p></div>')

    if d.get("warnings"):
        a('<div class="callout warn"><p><b>⚠ 数据自检提示</b></p>' +
          "".join(f"<p>{esc(w)}</p>" for w in d["warnings"]) + "</div>")

    # ---- 一、核心结论（成果总览）
    fn = d.get("funnel")
    a('<h2 id="s1">一、成果总览</h2>')
    a(f'<p class="lead">全年启动 <b>{fmt(inst["count"])}</b> 个任务实例，执行 <b>{wan(tk["total"])}</b> 条任务，'
      f'成功 <b>{wan(tk["ok"])}</b> 条（{p(tk["ok_rate"])}），沉淀 <b>{wan(lv["high"])}</b> 条 L2+L3 高质量轨迹，'
      f'其中完全完成（L3）<b>{wan(l3)}</b> 条。'
      + (f'剔除「没跑起来」的快速失败后，成功率为 <b>{p(fn["ok_rate_eff"])}</b>。' if fn else "")
      + '</p>')
    a('<div class="tiles">')
    tiles1 = [
        ("累计任务总量", wan(tk["total"]), f"{fmt(tk['total'])} 条 · 覆盖多场景"),
        ("成功任务", wan(tk["ok"]), f"成功率 {p(tk['ok_rate'])}"),
    ]
    if fn:
        tiles1.append(("有效口径成功率", p(fn["ok_rate_eff"]),
                       f"剔除快速失败 {wan(fn['fastfail'])} 条后"))
    tiles1 += [
        ("高质量轨迹 L2+L3", wan(lv["high"]), f"占已分级 {p(lv['high_rate_of_graded'])}"),
        ("L3 高价值数据", wan(l3), f"占已分级 {p(100 * l3 / lv['graded'] if lv['graded'] else 0)}"),
    ]
    if (d.get("daily") or {}).get("peak"):
        tiles1.append(("峰值资源承载", f"{peak_cpu:,.0f} 核",
                       f"{(d['daily']['peak'].get('mem', 0) / 1024):,.1f} TiB · {peak_pods:,} 沙箱"))
    tiles1.append(("启动任务实例", fmt(inst["count"]), f"其中 {fmt(with_records)} 个产生了任务记录"))
    for k, v, s in tiles1:
        a(f'<div class="tile"><div class="k">{esc(k)}</div><div class="v">{v}</div><div class="s">{esc(s)}</div></div>')
    a("</div>")

    if fn:
        a('<div class="grid2">')
        a('<div class="card"><div class="ct">生产结果与质量分层（全量口径）</div>'
          '<div class="cs">分母 = 全部任务，与平台页面口径一致</div>'
          + svg_funnel([
              {"name": "任务总量", "n": fn["total"], "cls": "lv0", "note": "100%"},
              {"name": "成功任务", "n": fn["ok"], "cls": "lv2",
               "note": f'成功率 {fn["ok_rate"]:.1f}%'},
              {"name": "L2+L3", "n": fn["hi"], "cls": "lv3",
               "note": f'占总量 {fn["hi_pct"]:.1f}%'},
              {"name": "L3", "n": fn["l3"], "cls": "lv4",
               "note": f'占总量 {fn["l3_pct"]:.1f}%'},
          ]) + "</div>")
        a('<div class="card"><div class="ct">有效口径（剔除快速失败）</div>'
          '<div class="cs">分母 = 真正跑起来的任务，反映模型实际能力</div>'
          + svg_funnel([
              {"name": "有效执行", "n": fn["effective"], "cls": "lv0",
               "note": f'已扣除 {wan(fn["fastfail"])} 条'},
              {"name": "成功任务", "n": fn["ok"], "cls": "lv2",
               "note": f'成功率 {fn["ok_rate_eff"]:.1f}%'},
              {"name": "L2+L3", "n": fn["hi"], "cls": "lv3",
               "note": f'占有效 {fn["hi_pct_eff"]:.1f}%'},
              {"name": "L3", "n": fn["l3"], "cls": "lv4",
               "note": f'占有效 {fn["l3_pct_eff"]:.1f}%'},
          ]) + "</div>")
        a("</div>")
        a('<div class="callout"><p><b>两个口径都要给</b></p>'
          f'<p><b>全量口径 {p(fn["ok_rate"])}</b>：分母是全部 {wan(fn["total"])} 条任务，'
          '与平台页面一致，是对外可核对的数字。</p>'
          f'<p><b>有效口径 {p(fn["ok_rate_eff"])}</b>：从分母里扣掉 {wan(fn["fastfail"])} 条'
          f'（{p(fn["fastfail_pct"])}）<b>没真正跑起来</b>的任务——'
          f'其中沙箱/网关/下载等执行前失败 {wan(fn["env"])} 条，'
          f'零工具调用失败 {wan(fn["zerotool"])} 条。这个数字反映模型本身的能力。</p>'
          '<p class="meta">产物（L2+L3、L3）两个口径下是同一批，只是分母不同——'
          '高质量轨迹本来就只可能出自跑起来的任务，不存在重复计算。详见第四节 4.1。</p></div>')

    a('<div class="callout"><p><b>三句话结论</b></p>'
      f'<p>① <b>规模</b>：月任务量从 {esc(first.get("m", ""))} 的 {wan(first.get("tasks"))} 增长到 '
      f'{esc(big.get("m", ""))} 峰值 {wan(big.get("tasks"))}；平均并发从 {fmt(first.get("avg_conc"))} 提升到 '
      f'{fmt(last.get("avg_conc"))}。'
      + (f'资源投入峰值 {peak_cpu:,.0f} 核 / {peak_pods:,} 个并发沙箱，'
         f'已达集群容量的 {p(d["daily"].get("peak_util"))}。'
         if d.get("daily", {}).get("peak") else "")
      + "</p>"
      f'<p>② <b>质量</b>：全年产出 {wan(lv["high"])} 条 L2+L3 可用轨迹，是最直接的有效产出。'
      + (f'且以长程任务为主——{p(d["duration"]["long_pct"])} 的任务单条耗时超过 1 小时。'
         if d.get("duration") else "")
      + ((lambda b: f'但<b>长程任务「跑得完、做不好」</b>：工具调用超过 100 次的轨迹，'
                    f'L3（完全完成）只有 {p(b[-1]["l3_rate"])}，'
                    f'而 4-10 次档是 {p(b[1]["l3_rate"])}。')(d["long_quality"]["bands"])
         if (d.get("long_quality") or {}).get("bands") else "")
      + "</p>"
      f'<p>③ <b>完成率不是逐月提升</b>：{esc(peak.get("m", ""))} 达到峰值 {p(peak.get("ok_rate"))}，'
      f'之后随规模扩张回落到 {esc(last.get("m", ""))} 的 {p(last.get("ok_rate"))}。'
      '10 月的回落中有一部分是基础设施容量问题（环境创建失败 C003 集中爆发），'
      '11 月的回落主要是任务侧失败（新接入的 harness 错误、API 调用失败），详见第五节。</p></div>')

    # ---- 二、规模
    a('<h2 id="s2">二、规模：启动了多少、跑了多少</h2>')
    a('<div class="grid2">')
    a(f'<div class="card"><div class="ct">每月任务条数</div><div class="cs">按实例创建月份归属</div>'
      f'{svg_month_bars(mon, "tasks", "任务条数")}</div>')
    a(f'<div class="card"><div class="ct">每月启动实例数</div><div class="cs">有任务记录的实例</div>'
      f'{svg_month_bars(mon, "instances", "实例数", unit_wan=False)}</div>')
    a("</div>")
    a('<div class="card"><div class="ct">月度明细</div>' + table(
        ["月份", "实例数", "任务条数", "成功", "成功率", "平均并发"],
        [[esc(r["m"]), fmt(r["instances"]), fmt(r["tasks"]), fmt(r["ok"]), p(r["ok_rate"]),
          fmt(r["avg_conc"])] for r in mon] +
        [["<b>合计</b>", f"<b>{fmt(sum(r['instances'] for r in mon))}</b>",
          f"<b>{fmt(sum(r['tasks'] for r in mon))}</b>", f"<b>{fmt(sum(r['ok'] for r in mon))}</b>",
          f"<b>{p(100 * sum(r['ok'] for r in mon) / max(sum(r['tasks'] for r in mon), 1))}</b>", ""]],
        {1, 2, 3, 4, 5}) + "</div>")
    st = ", ".join(f'{esc(s["status"])} {fmt(s["n"])}' for s in inst["by_status"])
    a(f'<p class="meta">实例状态分布：{st}。实例表登记的计划任务数合计 {fmt(inst["declared_tasks"])}；'
      f'上表统计的是实际落库的任务记录。</p>')

    # ---- 三、Lx
    a('<h2 id="s3">三、产物质量：Lx 分级</h2>')
    a('<p class="meta">Lx 是平台对每条轨迹的质量分级，口径来自 <code>src/offline_analysis.py</code> 的 '
      '<code>compute_level()</code>，与平台「会话漏斗」卡片一致。</p>')
    a(table(["档位", "含义", "全年条数", "占已分级"],
            [[f"<b>{x}</b>", esc(LEVEL_DESC[x]), fmt(lv["buckets"][x]),
              p(100 * lv["buckets"][x] / lv["graded"] if lv["graded"] else 0)] for x in LEVELS] +
            [["<b>L2+L3</b>", "<b>可用高质量产物</b>", f"<b>{fmt(lv['high'])}</b>",
              f"<b>{p(lv['high_rate_of_graded'])}</b>"]], {2, 3}))
    a('<div class="card"><div class="ct">全年 Lx 分布</div>'
      '<div class="cs">占比的分母是全部任务；灰色两项不进入漏斗（不可分级 / 尚未分级）</div>'
      f'{svg_level_hbars(lv)}</div>')
    # 每月各档占比（分母 = 当月已分级），供曲线图使用
    _lvkey = {"L0": "l0", "L1": "l1", "L1.5": "l15", "L2": "l2", "L3": "l3"}
    for r in mon:
        g = r.get("graded") or 0
        for lvn, k in _lvkey.items():
            r[f"pct_{k}"] = (100.0 * (r.get(k) or 0) / g) if g else None
    _lvseries = [(f"pct_{k}", lvn, f"s{i+1}") for i, (lvn, k) in enumerate(_lvkey.items())]
    lg = "".join(f'<span><i style="background:var(--series-{i+1})"></i>{x}</span>'
                 for i, x in enumerate(LEVELS))
    a('<div class="card"><div class="ct">每月 Lx 占比走势（分母 = 当月已分级）</div>'
      '<div class="cs">五条曲线之和为 100%；右侧直接标注最新月份的值</div>'
      f'<div class="legend">{lg}</div>'
      + svg_rate_lines(mon, _lvseries, "每月 Lx 占比走势")
      + 
      '<details><summary>查看数据表</summary>' + table(
          ["月份", "已分级", "L0", "L1", "L1.5", "L2", "L3", "L2+L3 占比", "未分级"],
          [[esc(r["m"]), fmt(r["graded"]), fmt(r["l0"]), fmt(r["l1"]), fmt(r["l15"]), fmt(r["l2"]),
            fmt(r["l3"]), p(r["high_rate"]), f'{fmt(r["ungraded"])}（{p(r["ungraded_pct"])}）'] for r in mon],
          set(range(1, 9))) + "</details></div>")
    if nov and nov["ungraded_pct"] > 5:
        a(f'<div class="callout warn"><p><b>⚠ {esc(nov["m"])} 的 Lx 比例还不是最终值</b>：'
          f'当月有 {fmt(nov["ungraded"])} 条（{p(nov["ungraded_pct"])}）尚未分级，分级队列还在消费。'
          '汇报时请注明「11 月数据截至统计时点、分级未完成」，不要直接和前几个月对比。</p></div>')

    # ---- 四、趋势
    a('<h2 id="s4">四、完成率趋势：是不是在逐步提升？</h2>')
    # 月度 fastfail 数据并进 mon，让趋势图与 5.5 用同一套口径（避免报告里两种剔除定义并存）
    _ffm = {r["m"]: r for r in ((d.get("fastfail") or {}).get("monthly") or [])}
    for r in mon:
        if r["m"] in _ffm:
            r["ok_rate_eff"] = _ffm[r["m"]]["ex_both"]
            r["fastfail_pct"] = _ffm[r["m"]]["fastfail_pct"]
    has_eff = any(r.get("ok_rate_eff") is not None for r in mon)
    _pk_m = peak.get("m", "")
    _pk_eff = next((r.get("ok_rate_eff") for r in mon if r["m"] == _pk_m), None)
    _last_eff = mon[-1].get("ok_rate_eff") if mon else None
    _drop_raw = (peak.get("ok_rate") or 0) - (last.get("ok_rate") or 0)
    _drop_eff = ((_pk_eff - _last_eff) if (_pk_eff is not None and _last_eff is not None) else None)
    a(f'<p class="lead"><b>全量口径下不是。</b>成功率在 {esc(_pk_m)} 达到 '
      f'{p(peak.get("ok_rate"))} 的峰值，之后回落到 {esc(last.get("m", ""))} 的 '
      f'{p(last.get("ok_rate"))}。'
      + ((f'但<b>剔除「没跑起来」的快速失败后，回落幅度从 {_drop_raw:.0f} 个百分点收窄到 '
          f'{_drop_eff:.0f} 个百分点</b>（{p(_pk_eff)} → {p(_last_eff)}）——'
          '橙线才是模型实际能力的走势，两条线之间的差距就是当月没能跑起来的任务。')
         if _drop_eff is not None else "")
      + '</p>')
    a('<div class="grid2">')
    series4 = [("ok_rate", "全量口径", "s1")]
    if has_eff:
        series4.append(("ok_rate_eff", "剔除快速失败", "s2"))
    a('<div class="card"><div class="ct">每月成功率</div>'
      '<div class="legend"><span><i style="background:var(--series-1)"></i>全量口径</span>'
      + ('<span><i style="background:var(--series-2)"></i>剔除快速失败（有效口径）</span>'
         if has_eff else "") + '</div>' +
      svg_rate_lines(mon, series4, "每月成功率") + "</div>")
    a('<div class="card"><div class="ct">每月 L2+L3 占比</div><div class="cs">分母 = 当月已分级</div>' +
      svg_rate_lines(mon, [("high_rate", "L2+L3", "s1")], "每月 L2+L3 占比") + "</div>")
    a("</div>")
    a('<div class="card"><div class="ct">趋势数据</div>'
      '<div class="cs">成功率均以 task_records 的 status 为准</div>' + table(
          ["月份", "全量成功率", "有效口径（剔除快速失败）", "快速失败占比",
           "C003 占比", "L2+L3 占比", "平均并发"],
          [[esc(r["m"]), p(r["ok_rate"]),
            (f'<b>{p(r.get("ok_rate_eff"))}</b>' if r.get("ok_rate_eff") is not None else "—"),
            p(r.get("fastfail_pct")), p(r.get("c003_pct"), 2), p(r["high_rate"]),
            fmt(r["avg_conc"])] for r in mon],
          set(range(1, 7))) + "</div>")
    if has_eff:
        a('<div class="callout"><p><b>这张图是全报告最重要的一张</b></p>'
          f'<p>全量口径看起来是「从 {p(peak.get("ok_rate"))} 一路跌到 {p(last.get("ok_rate"))}」，'
          f'跌了 {_drop_raw:.0f} 个百分点；但有效口径同期只从 {p(_pk_eff)} 跌到 {p(_last_eff)}，'
          f'跌幅 {_drop_eff:.0f} 个百分点。'
          '<b>也就是说，下滑主要来自「任务没能跑起来」，而不是模型把任务做砸了。</b>'
          '详细拆解见第五节 5.5。</p>'
          '<p class="meta">注：有效口径各月之间仍有波动（最低 '
          + f'{min(r["ok_rate_eff"] for r in mon if r.get("ok_rate_eff") is not None):.1f}%'
          + '、最高 '
          + f'{max(r["ok_rate_eff"] for r in mon if r.get("ok_rate_eff") is not None):.1f}%'
          + '），受当月任务集难度影响，不宜宣称「稳定在某个水平」。</p></div>')
        fm = (d.get("fastfail") or {}).get("monthly") or []
        last_f = fm[-1] if fm else None
        a('<h3>4.1 剔除「快速失败」后的成功率</h3>')
        a('<p>有两类失败在任务<b>真正开始执行之前</b>就发生了，把它们算进分母会低估模型本身的能力：</p>')
        a('<ul><li><b>执行前失败</b>：沙箱环境创建（<code>C003</code>）、网关启动'
          '（<code>S001/S002</code>）、技能/配置下载（<code>S005-S007</code>）等失败。'
          '这类任务连一次模型调用都没发生。</li>'
          '<li><b>零工具调用失败</b>：有轨迹记录但 <code>tool_calls = 0</code> 的失败，'
          '典型是首次 API 调用就失败，agent 没能发出任何一次工具调用。</li></ul>')
        a('<p class="meta">注意：「零工具调用」只在<b>有轨迹记录</b>时才判定。'
          '无轨迹记录的任务里有 254 万条是成功的（产物采集滞后），不能当作「没执行」。</p>')
        a('<div class="card"><div class="ct">三档口径对比</div>'
          '<div class="legend"><span><i style="background:var(--series-1)"></i>全量口径</span>'
          '<span><i style="background:var(--series-2)"></i>剔除两类快速失败</span></div>'
          + svg_rate_lines(fm, [("raw", "全量", "s1"), ("ex_both", "剔除快速失败", "s2")],
                           "剔除快速失败后的成功率") + "</div>")
        a('<div class="card">' + table(
            ["月份", "任务数", "全量成功率", "剔除执行前失败", "剔除两类后",
             "执行前失败", "零工具调用失败", "快速失败合计占比"],
            [[esc(r["m"]), fmt(r["tot"]), p(r["raw"]), p(r["ex_env"]), f'<b>{p(r["ex_both"])}</b>',
              fmt(r["env"]), fmt(r["zerotool"]), p(r["fastfail_pct"])] for r in fm],
            set(range(1, 8))) + "</div>")
        a('<div class="callout"><p><b>这组数字说明什么</b></p>'
          f'<p>剔除快速失败后，{esc(fm[-2]["m"] if len(fm) > 1 else "")} 的成功率从 '
          f'{p(fm[-2]["raw"]) if len(fm) > 1 else ""} 回到 <b>{p(fm[-2]["ex_both"]) if len(fm) > 1 else ""}</b>，'
          f'{esc(last_f["m"])} 从 {p(last_f["raw"])} 回到 <b>{p(last_f["ex_both"])}</b>——'
          '也就是说<b>在真正跑起来的任务上，成功率回到 70% 以上，下滑幅度远小于全量口径</b>。</p>'
          f'<p>但这不等于没有问题：<b>快速失败本身的占比从 {p(fm[0]["fastfail_pct"])} 涨到了 '
          f'{p(last_f["fastfail_pct"])}</b>。换句话说，下滑的不是模型能力，'
          '而是<b>有越来越多的任务根本没能跑起来</b>——这正是工程侧要解决的问题。</p>'
          '<p class="meta">汇报建议：两个数字都给。只给剔除后的数字会显得在粉饰，'
          '只给全量数字又会让人误以为是模型变差了。</p></div>')


    # ---- 六、任务时长 / 资源（可选：需 year_report_resource.py 并入数据）
    dur, daily = d.get("duration"), d.get("daily")
    if dur:
        a('<h2 id="s5">五、任务时长与长程任务占比</h2>')
        a(f'<p>库里没有单任务的开始时间，所以单任务耗时是<b>估算</b>：'
          f'用「实例运行时长 ÷ (任务数 ÷ 并发数)」，即实例跑完的时间摊到每一轮并发上。'
          f'只统计任务数 ≥ 50 的实例，共 {fmt(dur["sample_instances"])} 个实例、'
          f'{wan(dur["sample_tasks"])} 条任务。</p>')
        a('<div class="tiles">')
        for k, v, s in [
            ("单任务耗时中位数", f'{dur["p50"]:.0f} 分钟', "P50（估算）"),
            ("P90", f'{dur["p90"]:.0f} 分钟', "90% 的任务短于此"),
            ("长程任务占比", p(dur["long_pct"]), f'≥{dur["long_threshold_min"]} 分钟 · {wan(dur["long_tasks"])} 条'),
            ("长程（按工具调用）", p(dur["tc_long_pct"]), f'>{dur["tc_long_threshold"]} 次 · {wan(dur["tc_long"])} 条'),
        ]:
            a(f'<div class="tile"><div class="k">{esc(k)}</div><div class="v">{v}</div>'
              f'<div class="s">{esc(s)}</div></div>')
        a("</div>")
        a('<div class="grid2">')
        items = [(b["band"], b["tasks"],
                  f'{fmt(b["tasks"])} 条 · {100 * b["tasks"] / dur["sample_tasks"]:.1f}%')
                 for b in dur["bands"]]
        a('<div class="card"><div class="ct">单任务耗时分布（估算）</div>'
          '<div class="cs">按任务条数统计</div>' + svg_hbar_simple(items) + "</div>")
        items2 = [(b["band"], b["trajs"], f'{fmt(b["trajs"])} 条 · {b["pct"]:.1f}%')
                  for b in dur["tc_bands"]]
        a('<div class="card"><div class="ct">工具调用次数分布（真实值，非估算）</div>'
          f'<div class="cs">共 {wan(dur["tc_total"])} 条有记录的轨迹</div>'
          + svg_hbar_simple(items2) + "</div>")
        a("</div>")
        a('<div class="callout"><p><b>怎么讲这组数字</b></p>'
          f'<p>任务以长程为主：中位数 {dur["p50"]:.0f} 分钟，'
          f'<b>{p(dur["long_pct"])} 的任务单条耗时超过 1 小时</b>。'
          f'用不依赖估算的工具调用口径看也一致：{p(dur["tc_long_pct"])} 的轨迹工具调用超过 '
          f'{dur["tc_long_threshold"]} 次。这说明平台承载的不是简单问答，而是需要多轮工具'
          '交互的复杂任务——这一点本身就是汇报里的价值点。</p></div>')

        lt = d.get("long_trend")
        if lt and lt.get("monthly"):
            lm = lt["monthly"]
            minc = lt.get("min_coverage", 20)
            good = [r for r in lm if r["coverage"] >= minc and r["long_pct"] is not None]
            a('<h3>5.1 长程任务占比的月度变化</h3>')
            a(f'<p>长程定义：工具调用 &gt; {lt["threshold"]} 次（真实值，非估算）。'
              '<b>但各月的 tool_calls 回填覆盖率差异极大</b>，覆盖率低的月份样本不代表全月，'
              '下表已把覆盖率一并列出。</p>')
            if good:
                a('<div class="card"><div class="ct">长程任务占比（仅覆盖率达标的月份）</div>'
                  f'<div class="cs">只画覆盖率 ≥ {minc}% 的月份</div>'
                  + svg_rate_lines(good, [("long_pct", f">{lt['threshold']}次", "s1"),
                                          ("vlong_pct", ">100次", "s2")],
                                   "长程任务占比") + "</div>")
            a('<div class="card">' + table(
                ["月份", "有工具调用记录", "覆盖率", f'长程(>{lt["threshold"]}次)',
                 "长程占比", "超长(>100次)", "超长占比", "平均工具调用"],
                [[esc(r["m"]), fmt(r["has_tc"]),
                  (f'{p(r["coverage"])}' if r["coverage"] >= minc
                   else f'<b style="color:var(--warn-bd)">{p(r["coverage"])} ⚠</b>'),
                  fmt(r["long_n"]), p(r["long_pct"]), fmt(r["vlong_n"]), p(r["vlong_pct"]),
                  fmt(r["avg_tc"])] for r in lm], set(range(1, 8))) + "</div>")
            low = [r for r in lm if r["coverage"] < minc]
            trend_txt = ""
            if len(good) >= 2:
                trend_txt = (f'在覆盖率达标的月份里，长程占比从 {esc(good[0]["m"])} 的 '
                             f'{p(good[0]["long_pct"])} 上升到 {esc(good[-1]["m"])} 的 '
                             f'<b>{p(good[-1]["long_pct"])}</b>，平均工具调用从 '
                             f'{fmt(good[0]["avg_tc"])} 次增加到 {fmt(good[-1]["avg_tc"])} 次。')
            a('<div class="callout"><p><b>结论：任务确实在变长</b></p>'
              f'<p>{trend_txt}这与成功率下滑的时间线吻合——<b>任务越长，中途失败的机会越多</b>，'
              '所以成功率的下降有一部分来自任务难度本身的提升，而不只是工程问题。'
              '这是汇报里可以正面讲的：平台承接的任务复杂度在上升。</p>'
              + (f'<p class="meta">⚠ {"、".join(esc(r["m"]) for r in low)} 的覆盖率低于 {minc}%'
                 f'（最低 {min(r["coverage"] for r in low):.1f}%），'
                 '这些月份的数字只反映已回填的小样本，不要当作趋势拐点来解读。</p>' if low else "")
              + "</div>")


        lq = d.get("long_quality")
        if lq and lq.get("bands"):
            bands, lqm, lqh = lq["bands"], lq.get("monthly", []), lq.get("by_harness", [])
            a('<h3>5.2 长程任务的成功率与质量</h3>')
            a('<p><b>成功率和质量在这里给出相反的结论，必须分开看：</b>'
              '成功率只问「跑完没有」，质量（L2+L3 / completion）问「做得好不好」。</p>')
            a('<div class="card"><div class="ct">按工具调用次数分档</div>'
              '<div class="cs">成功率 = status 为「任务成功」；L2+L3 与 L3 的分母是已分级</div>'
              + table(["工具调用", "轨迹数", "成功率", "L2+L3 占比", "L3 占比", "平均 completion"],
                      [[esc(r["band"]), fmt(r["n"]), p(r["ok_rate"]), p(r["hi_rate"]),
                        p(r["l3_rate"]), f'{r["avg_comp"]:.3f}' if r["avg_comp"] is not None else "—"]
                       for r in bands], {1, 2, 3, 4, 5}) + "</div>")
            short_b = next((x for x in bands if x["band"] == "4-10 次"), bands[0])
            long_b = bands[-1]
            a('<div class="callout"><p><b>结论：长程任务跑得完，但做不好</b></p>'
              f'<p>从 {esc(short_b["band"])} 到 {esc(long_b["band"])}，'
              f'<b>成功率并没有下降</b>（{p(short_b["ok_rate"])} → {p(long_b["ok_rate"])}），'
              f'但<b>质量明显下滑</b>：L3（完全完成）从 {p(short_b["l3_rate"])} 掉到 '
              f'{p(long_b["l3_rate"])}，平均 completion 从 {short_b["avg_comp"]:.2f} 掉到 '
              f'{long_b["avg_comp"]:.2f}。</p>'
              '<p>也就是说，长程任务<b>很少崩溃退出，但越长越难把任务真正做完整</b>——'
              'agent 会一直调工具直到轮次用尽，最后交出一个「跑完了但没做对」的结果。'
              '这是长程能力的真实短板，也是最值得写进下一年规划的方向。</p>'
              f'<p class="meta">注：≤3 次那档成功率只有 {p(bands[0]["ok_rate"])}、L2+L3 仅 '
              f'{p(bands[0]["hi_rate"])}，是另一回事——那多半是刚启动就失败的任务'
              '（见 4.1 节的零工具调用失败），不代表「短任务做得差」。</p></div>')

            if lqh:
                a('<h4>⚠ 一个容易看错的地方：聚合数字有 Simpson 悖论</h4>')
                a('<p>上表里长程任务的成功率看起来不低，但那是因为<b>长程任务更多集中在 '
                  'claude-code 这类本身成功率就高的 harness 上</b>。'
                  '按 harness 分层后，在体量最大的 openclaw 内部，'
                  '<b>长程成功率其实是更低的</b>：</p>')
                a('<div class="card tablewrap">' + table(
                    ["harness", "长程轨迹数", "长程成功率", "短任务成功率", "差值",
                     "长程 L2+L3", "短任务 L2+L3", "差值"],
                    [[esc(r["h"]), fmt(r["long_n"]), p(r["long_ok"]), p(r["short_ok"]),
                      _delta(r["long_ok"], r["short_ok"]),
                      p(r["long_hi"]), p(r["short_hi"]),
                      _delta(r["long_hi"], r["short_hi"])] for r in lqh],
                    {1, 2, 3, 4, 5, 6, 7}) + "</div>")
                a('<p class="meta">汇报时不要只引用聚合那一行——会被懂行的人当场问住。'
                  '分层后的结论才是稳的：<b>质量差值在 4 个 harness 里有 3 个为负</b>，'
                  '长程任务的质量劣势是一致的。</p>')

            if lqm:
                ok_m = [r for r in lqm if r.get("reliable")]
                bad_m = [r for r in lqm if not r.get("reliable")]
                a('<h4>按月看：只有 3 个月的数据站得住</h4>')
                a('<p>月度对比最容易出错的地方不是覆盖率，而是<b>样本来自几个实例</b>。'
                  '这里的「实例」= <code>task_instances</code>，'
                  '即<b>在平台上创建的一次批量跑</b>（一个实例内含成百上千条沙箱任务），'
                  '不是单条任务。'
                  f'下表最后两列给出「当月有工具调用记录的实例 / 当月实际跑过的实例」——'
                  f'低于 {lq.get("min_inst_pct", 30):.0f}% 的月份，数字其实只反映那几个实例的性质，'
                  '不能当成全月表现。</p>')
                a('<p class="meta">分母用「实际跑过任务的实例」而非「创建的全部实例」：'
                  'created 但从未执行的实例不该拉低分母。</p>')
                a('<div class="card tablewrap">' + table(
                    ["月份", "长程轨迹数", "长程成功率", "短任务成功率", "差值",
                     "长程 L2+L3", "短任务 L2+L3", "样本实例/跑过的实例", "占比", "可信"],
                    [[esc(r["m"]), fmt(r["long_n"]), p(r["long_ok"]), p(r["short_ok"]),
                      _delta(r["long_ok"], r["short_ok"]),
                      p(r["long_hi"]), p(r["short_hi"]),
                      f'{fmt(r.get("inst_with_tc"))} / {fmt(r.get("inst_all"))}',
                      (p(r.get("inst_pct")) if r.get("reliable")
                       else f'<b style="color:var(--warn-bd)">{p(r.get("inst_pct"))}</b>'),
                      ('✓' if r.get("reliable")
                       else '<b style="color:var(--warn-bd)">✗ 样本偏倚</b>')]
                     for r in lqm], {1, 2, 3, 4, 5, 6, 8}) + "</div>")
                if ok_m:
                    a('<div class="callout"><p><b>只看可信的月份（'
                      + "、".join(esc(r["m"]) for r in ok_m) + '）</b></p>'
                      f'<p><b>长程成功率逐月下降</b>：{p(ok_m[0]["long_ok"])}（{esc(ok_m[0]["m"])}）'
                      f' → {p(ok_m[-1]["long_ok"])}（{esc(ok_m[-1]["m"])}）；'
                      f'长程 L2+L3 同步从 {p(ok_m[0]["long_hi"])} 掉到 {p(ok_m[-1]["long_hi"])}。'
                      '也就是说<b>长程任务的质量下滑是真实趋势，不只是某个月的波动</b>。</p>'
                      f'<p>另一个关键变化：{esc(ok_m[0]["m"])} 时长程任务的 L2+L3 还明显<b>高于</b>短任务'
                      f'（{p(ok_m[0]["long_hi"])} vs {p(ok_m[0]["short_hi"])}），'
                      f'到 {esc(ok_m[-1]["m"])} 已经<b>反超为劣势</b>'
                      f'（{p(ok_m[-1]["long_hi"])} vs {p(ok_m[-1]["short_hi"])}）。'
                      '这说明随着任务越接越长、越接越难，长程能力的短板才真正暴露出来。</p></div>')
                if bad_m:
                    a('<p class="meta">⚠ '
                      + "、".join(f'{esc(r["m"])}（样本仅 {fmt(r.get("inst_with_tc"))} 个实例，'
                                  f'占 {p(r.get("inst_pct"))}）' for r in bad_m)
                      + ' 不纳入趋势判断。尤其 2026-11 的长程成功率显示为 '
                      + p(bad_m[-1]["long_ok"]) + '，那是少数几个实例的结果，'
                      '绝不能写进汇报当成「长程能力大幅提升」。</p>')

            lqhm = lq.get("by_harness_month")
            if lqhm:
                a('<h4>同一 harness 内部跨月对比（最稳的口径）</h4>')
                a('<p>这是排除了 harness 构成变化之后的结果，'
                  f'只列长程样本 ≥ {fmt(lq.get("min_long_n", 10000))} 条的格子：</p>')
                a('<div class="card tablewrap">' + table(
                    ["harness", "月份", "长程轨迹数", "长程成功率", "短任务成功率", "差值",
                     "长程 L3"],
                    [[esc(r["h"]), esc(r["m"]), fmt(r["long_n"]), p(r["long_ok"]),
                      p(r["short_ok"]), _delta(r["long_ok"], r["short_ok"]), p(r["long_l3"])]
                     for r in lqhm], {2, 3, 4, 5, 6}) + "</div>")
                oc = [r for r in lqhm if r["h"] == "openclaw"]
                if len(oc) >= 2:
                    a('<div class="callout"><p><b>openclaw 自身的变化最能说明问题</b></p>'
                      f'<p>长程成功率 {p(oc[0]["long_ok"])}（{esc(oc[0]["m"])}）→ '
                      f'{p(oc[-1]["long_ok"])}（{esc(oc[-1]["m"])}），'
                      f'长程 L3 从 {p(oc[0]["long_l3"])} 掉到 {p(oc[-1]["long_l3"])}。'
                      f'而且在 {esc(oc[0]["m"])} 时长程还<b>略优于</b>短任务'
                      f'（{_delta(oc[0]["long_ok"], oc[0]["short_ok"])}），'
                      f'到 {esc(oc[-1]["m"])} 变成<b>劣于</b>短任务'
                      f'（{_delta(oc[-1]["long_ok"], oc[-1]["short_ok"])}）。'
                      '同一个 harness、同一套口径，差异只能来自任务本身变难和规模压力。</p></div>')

    if daily and daily.get("days"):
        cap = daily.get("capacity") or {}
        peak = daily.get("peak") or {}
        a('<h2 id="s6">六、资源投入与并发：按天的核数、内存、沙箱数</h2>')
        a('<p class="meta">口径与平台首页「当前资源使用情况」一致：'
          '单实例占用 = 并发数 × 单沙箱规格，只计 running/preparing 的实例，每天取当天峰值。'
          '曲线由实例的起止时间重建（复用平台 <code>reconstruct_trend</code>），'
          '沙箱规格从每个实例的配置快照解析（0.5–2 核不等，Windows 沙箱 16 核）。</p>')
        a('<div class="tiles">')
        tiles = [("峰值 CPU", f'{peak.get("cpu", 0):,.0f} 核', f'{esc(peak.get("date", ""))}'),
                 ("峰值内存", f'{peak.get("mem", 0) / 1024:,.1f} TiB', f'{peak.get("mem", 0):,.0f} GiB'),
                 ("峰值沙箱数", fmt(peak.get("pods")), "同日并发沙箱"),
                 ("集群总容量", f'{cap.get("total_cpu", 0):,.0f} 核', f'{cap.get("max_sandboxes", 0):,.0f} 沙箱槽位')]
        if daily.get("peak_util"):
            tiles.append(("峰值申请/容量", p(daily["peak_util"]), "超过 100% 即为超订"))
        for k, v, s in tiles:
            a(f'<div class="tile"><div class="k">{esc(k)}</div><div class="v">{v}</div>'
              f'<div class="s">{esc(s)}</div></div>')
        a("</div>")
        a('<div class="card"><div class="ct">每日 CPU 申请量（核）</div>'
          '<div class="cs">橙色虚线为集群物理容量</div>'
          + svg_daily_area(daily["days"], "cpu", "CPU 申请量", cap.get("total_cpu"), "核") + "</div>")
        a('<div class="grid2">')
        a('<div class="card"><div class="ct">每日内存申请量（GiB）</div>'
          + svg_daily_area(daily["days"], "mem", "内存", cap.get("total_memory_gb"), "GiB") + "</div>")
        a('<div class="card"><div class="ct">每日并发沙箱数</div>'
          + svg_daily_area(daily["days"], "pods", "沙箱数", cap.get("max_sandboxes"), "个") + "</div>")
        a("</div>")
        if daily.get("monthly"):
            a('<div class="card"><div class="ct">按月资源投入</div>'
              '<div class="cs">日均 = 当月各天峰值的平均；峰值 = 当月最高的一天</div>' + table(
                  ["月份", "统计天数", "日均 CPU(核)", "峰值 CPU(核)", "日均内存(GiB)",
                   "峰值内存(GiB)", "日均沙箱", "峰值沙箱"],
                  [[esc(r["m"]), fmt(r["days"]), fmt(r["avg_cpu"]), fmt(r["max_cpu"]),
                    fmt(r["avg_mem"]), fmt(r["max_mem"]), fmt(r["avg_pods"]), fmt(r["max_pods"])]
                   for r in daily["monthly"]], set(range(1, 8))) + "</div>")
        lo, hi = daily.get("plateau_band", [0.55, 0.95])
        if daily.get("plateaus"):
            a(f'<h3>平台期（连续 3 天以上，日峰值维持在最高值的 {lo:.0%}–{hi:.0%}）</h3>')
            a('<div class="card">' + table(
                ["区间", "持续天数", "日均 CPU(核)", "日均内存(GiB)", "日均沙箱数"],
                [[f'{esc(r["start"])} ~ {esc(r["end"])}', fmt(r["days"]), fmt(r["avg_cpu"]),
                  fmt(r["avg_mem"]), fmt(r["avg_pods"])] for r in daily["plateaus"]],
                {1, 2, 3, 4}) + "</div>")
        over = daily.get("over_days") or []
        if over:
            a('<div class="callout warn"><p><b>⚠ 有 '
              f'{len(over)} 天的资源申请量超过了集群物理容量</b>（峰值达容量的 '
              f'{p(daily.get("peak_util"))}）：'
              + "、".join(esc(x["date"]) for x in over) +
              '。</p><p>注意 <code>concurrent_num</code> 是实例<b>配置</b>的并发，不是实际被调度到的数量，'
              '所以申请量可以超过物理容量——<b>超出的部分就会排队或环境创建失败</b>。'
              '这正好解释了第五节里 10 月 C003（环境创建失败）飙到 7.04% 的原因：'
              '同一时段的资源申请持续顶在容量上限。</p>'
              '<p>汇报时这是个<b>正面材料</b>：说明平台已经把集群吃满，下一步的瓶颈是扩容而不是调度效率。</p></div>')

    # ---- 口径
    a('<h2 id="s7">七、口径说明：哪些任务没有计入成功率</h2>')
    a('<p>你的直觉是对的，平台上不同位置展示的成功率口径不完全一样。有以下几类差异，汇报前最好统一说明：</p>')
    a('<div class="card">' + table(
        ["#", "差异", "影响规模", "本报告的处理"],
        [["1", "<b>任务缺少完成时间戳 finished_at</b><br>平台详情页的「成功率时序图」只统计有时间戳的任务",
          f"{fmt(cal['missing_finished'])} 条（{p(cal['missing_pct'])}）<br>"
          f"只看有时间戳的任务，成功率是 {p(cal['rate_finished_subset'])}；全量是 {p(cal['rate_full'])}",
          "改用实例创建时间做时间轴，覆盖全部任务"],
         ["2", "<b>两套成功率口径并存</b><br>详情页顶部卡片按 complete/failed.jsonl 行数统计，不单独计「任务异常」；"
               "环形图和时序图把「任务异常」算作失败",
          "有异常任务的实例，两个数字一定不同",
          "统一用 <code>status = 任务成功</code> 判定成功，「任务异常」算失败"],
         ["3", "<b>Lx 未分级 / 残差</b><br>traj_level 为空或为 none 的任务，既不算已分级也不算失败",
          f"未分级 {fmt(cal['unevaluated'])} 条，none {fmt(cal['level_none'])} 条"
          + (f"<br>其中 {esc(nov['m'])} 占 {fmt(nov['ungraded'])} 条" if nov else ""),
          "Lx 占比的分母只用已分级任务；未分级单独列出"],
         ["4", "<b>实例已删除的任务</b><br>任务库里有记录，但对应实例已经从平台库删除",
          f"{fmt(orphan)} 条", "计入任务总数，但无法归到具体月份"],
         ], {}) + "</div>")
    a('<p class="meta">任务状态只有「任务成功」和「任务异常」两种（「任务失败」在库中为 0 条），'
      f'所以 <b>成功 + 异常 = 总数</b>：{fmt(tk["ok"])} + {fmt(tk["bad"])} = {fmt(tk["total"])}。</p>')
    if fn:
        a('<h3>本报告的两套成功率口径（务必统一对外）</h3>')
        a('<div class="card">' + table(
            ["口径", "定义", "分母", "全年结果", "适用场合"],
            [["<b>全量口径</b>", "成功 ÷ 全部任务", f'{fmt(fn["total"])} 条',
              f'<b>{p(fn["ok_rate"])}</b>', "对外汇报主数字，与平台页面可核对"],
             ["<b>有效口径</b>", "成功 ÷（全部任务 − 快速失败）", f'{fmt(fn["effective"])} 条',
              f'<b>{p(fn["ok_rate_eff"])}</b>', "评估模型实际能力，需同时说明剔除规则"]],
            {}) + "</div>")
        a(f'<p class="meta">快速失败合计 {fmt(fn["fastfail"])} 条（{p(fn["fastfail_pct"])}）= '
          f'执行前失败 {fmt(fn["env"])} 条（错误码 '
          + "、".join(f'<code>{esc(c)}</code>' for c in
                      ((d.get("fastfail") or {}).get("pre_exec_codes") or []))
          + f'）+ 零工具调用失败 {fmt(fn["zerotool"])} 条'
          '（有轨迹记录但 tool_calls=0 的失败）。'
          '两者都表示任务没真正跑起来，不反映模型能力。</p>')

    # ---- 七、汇报写法
    a('<h2 id="s8">八、年终汇报写法建议</h2>')
    a('<p>核心思路：<b>以产出规模和高质量轨迹作为主线，如实讲完成率，并给出归因和下一步计划</b>。'
      '主动说明完成率回落和口径差异，比被听众追问时再解释要好得多。</p>')
    a('<ol>'
      '<li><b>开篇讲结果</b>：用第一节的三个数字（实例数、任务条数、L2+L3 条数）开场。</li>'
      '<li><b>讲规模化能力</b>：任务量增长了多少倍、并发提升到多少、支持了多少种 harness、'
      f'做了 {fmt(d["batches"]["experiments"])} 组批量对比实验。这些是平台建设的成果。</li>'
      '<li><b>讲产出质量</b>：用 Lx 分级说明「成功」不只是跑完，L3 代表评测满分。'
      '如果听众不熟悉 Lx，用一句话解释：L2 是基本完成，L3 是完全完成。</li>'
      '<li><b>如实讲完成率</b>：8 月是峰值，之后回落；接着给出归因：10 月有基础设施容量问题，'
      '11 月是新接入 harness 和 API 失败带来的任务侧问题。</li>'
      '<li><b>讲下一步</b>：根据归因提出改进项（见下）。</li>'
      '<li><b>附录放口径说明</b>：说明本报告与平台页面数字不一致的原因。</li></ol>')
    a('<div class="quote"><p><b>可以直接参考的表述</b></p>'
      f'<p>「2026 年平台累计启动 {fmt(inst["count"])} 个任务实例，执行 {wan(tk["total"])} 条任务，'
      f'成功 {wan(tk["ok"])} 条，产出 L2+L3 高质量轨迹 {wan(lv["high"])} 条，其中完全完成（L3）{wan(l3)} 条。」</p>'
      + ((f'<p>「整体成功率 {p(fn["ok_rate"])}；若剔除沙箱创建失败、首次 API 调用失败等'
          f'{wan(fn["fastfail"])} 条未真正执行的任务，有效成功率为 {p(fn["ok_rate_eff"])}。」</p>')
         if fn else "")
      + f'<p>「月任务量从 {wan(first.get("tasks"))} 增长到峰值 {wan(big.get("tasks"))}，平均并发从 '
      f'{fmt(first.get("avg_conc"))} 提升到 {fmt(last.get("avg_conc"))}。」</p>'
      f'<p>「成功率在 {esc(peak.get("m", ""))} 达到 {p(peak.get("ok_rate"))}，规模扩大后有所回落。'
      + ((lambda o: (f'其中 10 月约 {o["ex_env"] - o["raw"]:.0f} 个百分点的损失'
                     '来自环境创建等基础设施问题，') if o else "")(_ffm.get("2026-10")))
      + '11 月主要来自新接入 harness 的适配问题，这两项是下一阶段的重点改进方向。」</p></div>')
    a('<h3>建议列入的下一步计划（由归因推出）</h3><ul>'
      + ((lambda b: '<li><b>长程任务的完成质量</b>：长程任务不是跑不完，而是做不完整'
                    f'（&gt;100 次工具调用的轨迹 L3 仅 {p(b[-1]["l3_rate"])}，'
                    f'平均 completion {b[-1]["avg_comp"]:.2f}）。'
                    '需要的是上下文管理、中途自检与收敛策略，而不是放宽轮次上限。</li>'
         )(d["long_quality"]["bands"]) if (d.get("long_quality") or {}).get("bands") else "")
      + ((f'<li><b>降低「没跑起来」的任务</b>：快速失败占比已达 '
          f'{p(d["fastfail"]["monthly"][-1]["fastfail_pct"])}，'
          '是当前拉低整体成功率的最大单项，优先级高于模型侧优化。</li>')
         if (d.get("fastfail") or {}).get("monthly") else "")
      + ('<li><b>集群扩容</b>：资源申请峰值已达物理容量的 '
         f'{p(d["daily"].get("peak_util"))}，有 {len(d["daily"].get("over_days") or [])} 天处于超订状态。'
         '超订直接表现为排队和 C003 失败，扩容是提升成功率最直接的手段。</li>'
         if (d.get("daily") or {}).get("peak_util") else "")
      + '<li><b>环境创建容量</b>：C003 随并发升高，需要容量规划或自适应限流'
      '（<code>prepare_config.py</code> 中已有 throttle 策略，可以总结上线效果）。</li>'
      '<li><b>新 harness 适配</b>：T008 HarnessError 集中在新接入的 harness 上，需要建立接入前的稳定性验收。</li>'
      '<li><b>上游 API 稳定性</b>：T006 API 调用失败持续存在，需要重试或备用线路。</li>'
      '<li><b>统一统计口径</b>：补齐 finished_at，并统一详情页上两个成功率的计算方式。</li></ul>')
    a('<div class="callout warn"><p><b>不建议的写法</b></p>'
      '<p>× 「完成率逐月提升」：与数据不符，会被直接质疑。</p>'
      '<p>× 「成功率下降全部是基础设施问题」：11 月的数据不支持这个说法。</p>'
      '<p>× 引用平台详情页的单个实例截图当作全年数字：那个口径漏掉了 37% 的任务。</p></div>')

    # ---- 八、明细
    a('<h2>附：数据来源与复现</h2><p class="meta">'
      '① 主统计：<code>python platform/offline/year_report_stats.py --json</code>；'
      '② 时长与资源：<code>python platform/offline/year_report_resource.py '
      '--merge-into doc/year_report_2026.json</code>；'
      '③ 重新渲染页面（不查库）：<code>python platform/offline/year_report_stats.py '
      '--from-json doc/year_report_2026.json</code>。两个脚本都以只读方式打开数据库。'
      '成功判定：<code>task_records.status = 任务成功</code>；'
      'Lx 归类规则与 <code>api/services/task_export.py</code> 的 <code>collect_funnel_counts</code> 一致；'
      '资源曲线复用 <code>api/services/stats.py</code> 的 <code>reconstruct_trend</code>，'
      '沙箱规格复用 <code>api/routers/instances.py</code> 的 <code>_sandbox_resources</code>；'
      '时间轴：<code>task_instances.created_at</code>。</p>')

    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>2026 年度任务产物与质量报告</title><style>{CSS}</style></head>'
            f'<body><div class="viz-root"><div class="wrap">{"".join(S)}</div><div id="tt"></div></div>'
            f'<script>{JS}</script></body></html>')
