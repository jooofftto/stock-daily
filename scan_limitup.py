#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
涨停抢筹扫描器 —— 早盘 9:25-9:35 快速分级
用法:
    python scan_limitup.py              # 扫今天
    python scan_limitup.py 20261127     # 扫指定交易日
输出:
    终端表格 + 同目录 zt_scan_<date>.html 看板
逻辑:
    封单比 = 封单额 / 流通市值
    A档: 9:25一字封板  且 封单比>=2%   最强,通常买不到
    B档: <=9:35首封    且 封单比>=1%   可交易最强档,主战场
    C档: <=10:00首封                   降级,只做板块龙头
    D档: 10:00后                       不做连板
    排除: 封单比<0.2% / 炸板>=6次 / 成交额<5000万
"""
import json, sys, os, time, ssl, urllib.request
from datetime import datetime, timedelta, timezone
BJ = timezone(timedelta(hours=8))


def bj_now():
    return datetime.now(BJ)
from collections import defaultdict

ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
UT = "7eea3edcaed734bea9cbfc24409ed989"


def http_json(url, tries=3, wait=0.8):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Referer": "https://quote.eastmoney.com/"})
            with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except Exception as e:
            last = e
            if i < tries - 1:
                time.sleep(wait)
    raise RuntimeError(f"请求失败: {url[:70]}... {last}")


def fetch_zt(date):
    url = (f"https://push2ex.eastmoney.com/getTopicZTPool?ut={UT}&dpt=wz.ztzt"
           f"&Pageindex=0&pagesize=600&sort=fbt%3Aasc&date={date}")
    d = http_json(url).get("data") or {}
    return d.get("pool") or []


def fetch_broken(date):
    """炸板池,用于算封板率"""
    url = (f"https://push2ex.eastmoney.com/getTopicZBPool?ut={UT}&dpt=wz.ztzt"
           f"&Pageindex=0&pagesize=600&sort=fbt%3Aasc&date={date}")
    try:
        d = http_json(url).get("data") or {}
        return d.get("pool") or []
    except Exception:
        return []


def cw(s):
    return sum(2 if ord(c) > 127 else 1 for c in str(s))


def pad(s, n, align="l"):
    s = str(s)
    d = n - cw(s)
    if d <= 0:
        return s
    return s + " " * d if align == "l" else " " * d + s


def fm(v):
    v = float(v or 0)
    if v >= 1e8:
        return f"{v/1e8:.2f}亿"
    if v >= 1e4:
        return f"{v/1e4:.0f}万"
    return f"{v:.0f}"


def tstr(t):
    t = str(t or 0).zfill(6)
    return f"{t[:2]}:{t[2:4]}"


def push_ntfy(topic, title, message, click=None, priority=4, tags=None, server="https://ntfy.sh"):
    """用 ntfy 的 JSON 接口推送，避免 HTTP header 对中文的编码限制"""
    if not topic:
        return None
    payload = {"topic": topic, "title": title, "message": message, "priority": priority}
    if click:
        payload["click"] = click
    if tags:
        payload["tags"] = tags
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        server.rstrip("/") + "/", data=data,
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
        return r.status


def build_summary(date, rows, live, n, nb, seal, link=None):
    """生成适合手机通知的短摘要"""
    A = sorted([r for r in live if r["grade"] == "A"], key=lambda x: (-x["ratio"], x["fbt"]))
    B = sorted([r for r in live if r["grade"] == "B"], key=lambda x: (-x["ratio"], x["fbt"]))
    C = [r for r in live if r["grade"] == "C"]
    lb = sum(1 for r in rows if r["lbc"] >= 2)

    ttl = f"{date} 涨停{n} 候选{len(live)}"
    if A:
        ttl = f"{date} A档{len(A)} B档{len(B)}"
    elif B:
        ttl = f"{date} B档{len(B)} 只看这些"

    L = [f"涨停 {n} · 炸板 {nb} · 封板率 {seal:.1f}% · 连板 {lb}",
         f"有效 {len(live)} 只 / 已排除 {len(rows)-len(live)} 只", ""]
    if A:
        L.append(f"■ A档 {len(A)} 只（一字+高封单，多买不到）")
        for r in A[:4]:
            L.append(f"  {r['name']} {r['lbc']}板 {r['ratio']:.2f}% {tstr(r['fbt'])}")
        L.append("")
    if B:
        L.append(f"■ B档 {len(B)} 只（9:35前封+封单比≥1%，主战场）")
        for r in B[:12]:
            L.append(f"  {r['name']} {r['lbc']}板 {r['ratio']:.2f}% {tstr(r['fbt'])} {r['hy'][:6]}")
        L.append("")
    if not A and not B:
        L.append("■ 今日无 A/B 档，空仓等信号")
        L.append("")
    L.append(f"C档 {len(C)} 只降级，其余不参与")
    if link:
        L.append("")
        L.append(f"完整看板 → {link}")
    return ttl, "\n".join(L)


def grade(r):
    """返回 (档位, 是否排除, 原因)"""
    fbt, ratio, zbc, amt = r["fbt"], r["ratio"], r["zbc"], r["amt"]
    # 大市值封单比天然偏低，不能用同一把尺子量，单列 E 档
    if ratio < 0.2 and r["ltsz"] >= 200e8 and r["fund"] >= 1e8:
        return "E", False, "大市值封板"
    if ratio < 0.2:
        return "X", True, "封单比<0.2%"
    if zbc >= 6:
        return "X", True, f"炸板{zbc}次"
    if amt < 5e7:
        return "X", True, "成交<5000万"
    if fbt <= 92500 and ratio >= 2:
        return "A", False, "一字+高封单"
    if fbt <= 93500 and ratio >= 1:
        return "B", False, "早封+强封单"
    if fbt <= 93500:
        return "C", False, "早封但封单弱"
    if fbt <= 100000:
        return "C", False, "10点前封板"
    return "D", False, "10点后封板"


def parse(pool):
    rows = []
    for x in pool:
        ltsz = float(x.get("ltsz") or 0)
        fund = float(x.get("fund") or 0)
        rows.append({
            "code": str(x.get("c", "")), "name": x.get("n", ""),
            "hy": x.get("hybk", ""), "lbc": x.get("lbc", 0),
            "fbt": int(x.get("fbt") or 999999), "zbc": x.get("zbc", 0),
            "fund": fund, "ltsz": ltsz,
            "ratio": fund / ltsz * 100 if ltsz else 0.0,
            "amt": float(x.get("amount") or 0),
            "hs": float(x.get("hs") or 0),
            "zdp": float(x.get("zdp") or 0),
            "days": (x.get("zttj") or {}).get("days"),
        })
    return rows


def scan(date):
    t0 = time.time()
    dt = datetime.strptime(date, "%Y%m%d")
    note = ""
    if dt.weekday() >= 5:
        back = dt.weekday() - 4
        date = (dt - timedelta(days=back)).strftime("%Y%m%d")
        note = f"  [原请求 {dt:%Y%m%d} 为周末，已自动回退至最近交易日]"
    pool = fetch_zt(date)
    if not pool:
        print(f"[!] {date} 无涨停数据（非交易日，或当日尚未开盘）")
        return
    broken = fetch_broken(date)
    rows = parse(pool)
    for r in rows:
        r["grade"], r["skip"], r["why"] = grade(r)

    n = len(rows)
    nb = len(broken)
    seal = n / (n + nb) * 100 if (n + nb) else 0

    print("=" * 96)
    print(f"  涨停抢筹扫描  {date}{note}    生成于 {bj_now():%Y-%m-%d %H:%M:%S}（北京时间）    耗时 {time.time()-t0:.2f}s")
    print("=" * 96)
    print(f"  涨停 {n} 只   炸板 {nb} 只   封板率 {seal:.2f}%   "
          f"连板 {sum(1 for r in rows if r['lbc']>=2)} 只   "
          f"封单总额 {fm(sum(r['fund'] for r in rows))}")

    live = [r for r in rows if not r["skip"]]
    dead = [r for r in rows if r["skip"]]
    print(f"  有效候选 {len(live)} 只   已排除 {len(dead)} 只 "
          f"({len(dead)/n*100:.0f}% 的涨停不值得看)")

    hdr = (pad("档", 4) + pad("首封", 8) + pad("名称", 10) + pad("板", 4)
           + pad("封单比", 9, "r") + pad("封单额", 10, "r")
           + pad("流通", 10, "r") + pad("成交额", 10, "r")
           + pad("换手", 9, "r") + "  " + pad("行业", 14))
    for g, title in [("A", "A 档 · 一字 + 高封单（最强，通常买不到）"),
                     ("B", "B 档 · 9:35 前首封 + 封单比≥1%（主战场，能买到）"),
                     ("C", "C 档 · 降级（只做板块龙头，不做跟风）"),
                     ("E", "E 档 · 大市值封板（封单比天然低，属于趋势票不是连板票）")]:
        sel = [r for r in live if r["grade"] == g]
        sel.sort(key=(lambda x: -x["fund"]) if g == "E"
                 else (lambda x: (-x["ratio"], x["fbt"])))
        if not sel:
            continue
        print("\n  " + title + f"   [{len(sel)} 只]")
        print("  " + hdr)
        print("  " + "-" * 94)
        for r in sel:
            print("  " + pad(g, 4) + pad(tstr(r["fbt"]), 8) + pad(r["name"], 10)
                  + pad(r["lbc"], 4) + pad(f"{r['ratio']:.2f}%", 9, "r")
                  + pad(fm(r["fund"]), 10, "r") + pad(fm(r["ltsz"]), 10, "r")
                  + pad(fm(r["amt"]), 10, "r") + pad(f"{r['hs']:.1f}%", 9, "r")
                  + "  " + pad(r["hy"][:12], 14))

    # 板块聚合
    agg = defaultdict(lambda: [0, 0.0, 0.0])
    for r in live:
        a = agg[r["hy"]]
        a[0] += 1; a[1] += r["fund"]; a[2] += r["amt"]
    print("\n  资金沉淀 TOP10 板块（按有效候选封单额）")
    print("  " + pad("行业", 16) + pad("候选数", 8, "r") + pad("封单额", 12, "r") + pad("成交额", 12, "r"))
    print("  " + "-" * 48)
    for hy, (c, fu, am) in sorted(agg.items(), key=lambda kv: -kv[1][1])[:10]:
        print("  " + pad(hy[:14], 16) + pad(c, 8, "r") + pad(fm(fu), 12, "r") + pad(fm(am), 12, "r"))

    print("\n  已排除样例（前 8 只，说明为什么不用看）")
    for r in sorted(dead, key=lambda x: -x["amt"])[:8]:
        print(f"  {pad(r['name'],10)}{pad(tstr(r['fbt']),8)}封单比{r['ratio']:>6.2f}%  "
              f"{pad(fm(r['amt']),10,'r')}  ← {r['why']}")
    print()
    now_bj = bj_now()
    morning_ok = (date == now_bj.strftime("%Y%m%d")
                  and 925 <= now_bj.hour * 100 + now_bj.minute <= 1000)
    p = write_html(date, rows, live, dead, n, nb, seal, morning_ok=morning_ok)
    print(f"  HTML 看板: {p}\n")
    return {"date": date, "rows": rows, "live": live, "n": n, "nb": nb, "seal": seal}


HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>涨停抢筹扫描 {date}</title><style>
:root{{--bg:#f6f8fa;--panel:#fff;--ink:#1f2328;--sub:#59636e;--red:#cf222e;--green:#1a7f37;
--gold:#9a6700;--blue:#0969da;--line:#d0d7de;--muted:#eaeef2;--orange:#d95a0f}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);
font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.7}}
.wrap{{max-width:1120px;margin:0 auto;padding:32px 24px 60px}}
.hero{{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:26px 30px;margin-bottom:20px}}
h1{{font-size:23px;margin:0 0 8px;font-weight:600}}.sub{{color:var(--sub);font-size:13px}}
.kpirow{{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin:18px 0 0}}
.kpi{{background:#fafbfc;border:1px solid var(--line);border-radius:10px;padding:12px 14px}}
.kpi .l{{font-size:12px;color:var(--sub)}}.kpi .v{{font-size:20px;font-weight:600;margin-top:2px}}
section{{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:22px 26px;margin-bottom:18px}}
h2{{font-size:16px;margin:0 0 4px;font-weight:600}}.tag{{font-size:12px;padding:2px 9px;border-radius:5px;font-weight:600;margin-left:8px}}
.tA{{background:#fdf0f0;color:var(--red)}}.tB{{background:#fff4e6;color:var(--orange)}}
.tC{{background:#eef2f6;color:var(--sub)}}.tX{{background:#f2f4f6;color:#8b949e}}.tE{{background:#eaf3fd;color:var(--blue)}}
table{{width:100%;border-collapse:collapse;font-size:13px;margin-top:12px}}
th{{text-align:left;font-size:12px;color:var(--sub);font-weight:600;padding:8px 9px;
border-bottom:1px solid var(--line);background:#fafbfc;white-space:nowrap}}
td{{padding:8px 9px;border-bottom:1px solid #eef1f4;white-space:nowrap}}
tr:last-child td{{border-bottom:none}}.n{{text-align:right;font-variant-numeric:tabular-nums}}
.mono{{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}}
.up{{color:var(--red)}}.dim{{color:var(--sub)}}
.note{{font-size:12.5px;color:var(--sub);border-left:2px solid var(--line);padding-left:12px;margin-top:14px}}
.foot{{text-align:center;color:var(--sub);font-size:12px;margin-top:26px;line-height:1.9}}
</style></head><body><div class="wrap">
{banner}<div class="hero"><h1>涨停抢筹扫描 · {date}</h1>
<div class="sub">封单比 = 封单额 ÷ 流通市值　|　生成时间 {now}　|　耗时 {cost:.2f}s</div>
<div class="kpirow">
<div class="kpi"><div class="l">涨停家数</div><div class="v up">{n}</div></div>
<div class="kpi"><div class="l">炸板家数</div><div class="v">{nb}</div></div>
<div class="kpi"><div class="l">封板率</div><div class="v">{seal:.2f}%</div></div>
<div class="kpi"><div class="l">有效候选</div><div class="v">{nlive}</div></div>
<div class="kpi"><div class="l">直接排除</div><div class="v dim">{ndead}（{pdead:.0f}%）</div></div>
</div></div>
{sections}
<section><h2>资金沉淀 TOP10 板块</h2>
<div class="sub">只统计有效候选，按封单额排序 —— 这才是钱真正停住的地方</div>
{hy_table}</section>
<section><h2>已排除清单（按成交额取前 12）</h2>
<div class="sub">这些涨停不值得占用你的注意力</div>
{x_table}</section>
<div class="foot">分级规则：A=9:25一字且封单比≥2% · B=9:35前首封且封单比≥1% ·
C=10:00前首封 · D=10:00后 · E=大市值封板<br>
排除规则：封单比&lt;0.2% 或 炸板≥6次 或 成交额&lt;5000万<br>
数据来源：东方财富涨停池／炸板池接口。本工具为结构筛选，不构成投资建议。</div>
</div></body></html>"""


def out_path(fn):
    """优先写入 docs/（GitHub Pages 根目录），本地无 docs 时写当前目录"""
    d = os.environ.get("OUT_DIR", "").strip()
    if not d and os.path.isdir("docs"):
        d = "docs"
    if d:
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, fn)
    return fn


def write_html(date, rows, live, dead, n, nb, seal, morning_ok=True):
    def tbl(sel, g):
        if not sel:
            return ""
        tr = []
        for r in sel:
            tr.append(
                f"<tr><td class='mono'>{tstr(r['fbt'])}</td><td><b>{r['name']}</b></td>"
                f"<td class='n'>{r['lbc']}</td><td class='n up'>{r['ratio']:.2f}%</td>"
                f"<td class='n'>{fm(r['fund'])}</td><td class='n'>{fm(r['ltsz'])}</td>"
                f"<td class='n'>{fm(r['amt'])}</td><td class='n'>{r['hs']:.1f}%</td>"
                f"<td class='dim'>{r['hy']}</td></tr>")
        return ("<table><thead><tr><th>首封</th><th>名称</th><th class='n'>板</th>"
                "<th class='n'>封单比</th><th class='n'>封单额</th><th class='n'>流通市值</th>"
                "<th class='n'>成交额</th><th class='n'>换手</th><th>行业</th></tr></thead>"
                "<tbody>" + "".join(tr) + "</tbody></table>")

    titles = {
        "A": ("A 档 · 一字 + 高封单", "最强的一档，但多数买不到，等开板回封" if morning_ok else "9:25一字标签为历史首封时间，封单额为生成时刻快照", "tA"),
        "B": ("B 档 · 早封 + 强封单", "能买到的最强档，主战场" if morning_ok else "非早盘时点生成：封单比/炸板次数为快照值，不代表 09:35 可买强度", "tB"),
        "C": ("C 档 · 降级", "只做板块龙头，不做跟风", "tC"),
        "D": ("D 档 · 10 点后封板", "不做连板，只当趋势票看", "tC"),
        "E": ("E 档 · 大市值封板", "封单比天然低，看的是资金体量不是连板潜力", "tE"),
    }
    secs = []
    for g in ["A", "B", "C", "D", "E"]:
        sel = [r for r in live if r["grade"] == g]
        sel.sort(key=(lambda x: -x["fund"]) if g == "E"
                 else (lambda x: (-x["ratio"], x["fbt"])))
        if not sel:
            continue
        ti, de, cl = titles[g]
        secs.append(f"<section><h2>{ti}<span class='tag {cl}'>{len(sel)} 只</span></h2>"
                    f"<div class='sub'>{de}</div>{tbl(sel, g)}</section>")

    agg = defaultdict(lambda: [0, 0.0, 0.0])
    for r in live:
        a = agg[r["hy"]]; a[0] += 1; a[1] += r["fund"]; a[2] += r["amt"]
    htr = []
    for hy, (c, fu, am) in sorted(agg.items(), key=lambda kv: -kv[1][1])[:10]:
        htr.append(f"<tr><td><b>{hy}</b></td><td class='n'>{c}</td>"
                   f"<td class='n'>{fm(fu)}</td><td class='n'>{fm(am)}</td></tr>")
    hy_table = ("<table><thead><tr><th>行业</th><th class='n'>候选数</th>"
                "<th class='n'>封单额</th><th class='n'>成交额</th></tr></thead><tbody>"
                + "".join(htr) + "</tbody></table>")

    xtr = []
    for r in sorted(dead, key=lambda x: -x["amt"])[:12]:
        xtr.append(f"<tr><td><b>{r['name']}</b></td><td class='mono'>{tstr(r['fbt'])}</td>"
                   f"<td class='n'>{r['ratio']:.2f}%</td><td class='n'>{fm(r['amt'])}</td>"
                   f"<td class='dim'>{r['why']}</td><td class='dim'>{r['hy']}</td></tr>")
    x_table = ("<table><thead><tr><th>名称</th><th>首封</th><th class='n'>封单比</th>"
               "<th class='n'>成交额</th><th>排除原因</th><th>行业</th></tr></thead><tbody>"
               + "".join(xtr) + "</tbody></table>")

    now_s = f"{bj_now():%Y-%m-%d %H:%M:%S}（北京时间）"
    banner = ""
    if not morning_ok:
        banner = (f'<div style="max-width:1120px;margin:0 auto;padding:14px 18px 0;">'
                  f'<div style="background:#fff8f0;border:1px solid #f0d9a8;border-left:4px solid #d95a0f;'
                  f'border-radius:10px;padding:12px 16px;font-size:13.5px;color:#7a4b00;line-height:1.8;">'
                  f'<b>⚠ 非早盘时段补跑（生成时间 {now_s}）：</b>本页拉取的是当前/收盘涨停池，封单额与累计炸板次数为'
                  f'<b>生成时刻快照而非 09:35 时点值</b>，因此下方 A/B 档分级已受盘后数据影响，'
                  f'<b>仅作历史首封结构参考，不可当作早盘可买强度依据</b>。早盘真实抢筹强度请以 09:35 封单强度、09:40 抢筹扫描云函数邮件为准。</div></div>')
    html = HTML.format(date=date, now=now_s, banner=banner,
                       cost=0.0, n=n, nb=nb, seal=seal, nlive=len(live), ndead=len(dead),
                       pdead=len(dead) / n * 100 if n else 0,
                       sections="\n".join(secs), hy_table=hy_table, x_table=x_table)
    p = out_path(f"zt_{date}.html")
    with open(p, "w", encoding="utf-8") as f:
        f.write(html)
    return p


if __name__ == "__main__":
    d = sys.argv[1] if len(sys.argv) > 1 else bj_now().strftime("%Y%m%d")
    res = scan(d)
    if not res:
        topic = os.environ.get("NTFY_TOPIC", "").strip()
        if topic:
            push_ntfy(topic, f"{d} 无涨停数据",
                      "非交易日或接口未更新，本次未生成报告。", priority=2)
        sys.exit(0)

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        pages = os.environ.get("PAGES_URL", "").strip().rstrip("/")
        link = f"{pages}/zt_{res['date']}.html" if pages else None
        title, body = build_summary(res["date"], res["rows"], res["live"],
                                    res["n"], res["nb"], res["seal"], link)
        try:
            code = push_ntfy(topic, title, body, click=link, priority=4,
                             tags=["chart_with_upwards_trend"])
            print(f"  ntfy 推送成功 (HTTP {code}) -> {topic}")
        except Exception as e:
            print(f"  [!] ntfy 推送失败: {e}")
            sys.exit(1)
