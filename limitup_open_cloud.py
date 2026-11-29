# -*- coding: utf-8 -*-
"""
昨日涨停股 · 次日开盘监控（云端版 / GitHub Actions）
=====================================================
与本地版区别：
  1. 强制使用北京时间（GitHub runner 是 UTC，不处理会导致「今日」判断错一天）
  2. 无本地缓存，纯内存运行
  3. 结果推送到邮箱（SMTP），也兼容 PushPlus / Server酱
  4. 失败时也推送一条，避免「没收到消息却不知道挂了」

环境变量（任选一组）：
  邮件（推荐，无需实名）：
    MAIL_USER         发件邮箱，如 yourname@qq.com
    MAIL_PASS         SMTP 授权码（不是登录密码）
    MAIL_TO           收件邮箱，留空则发给 MAIL_USER 自己
    MAIL_HOST/MAIL_PORT  可选，留空按邮箱后缀自动识别
  微信：
    PUSHPLUS_TOKEN    PushPlus 的 token
    SERVERCHAN_KEY    Server酱 SendKey
"""
import json, os, ssl, sys, time, urllib.request, urllib.parse
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import Header
from email.utils import formataddr
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict

BJ = timezone(timedelta(hours=8))
ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
       'Referer': 'https://quote.eastmoney.com/'}

def _get(url, retry=3, timeout=20):
    for i in range(retry):
        try:
            req = urllib.request.Request(url, headers=HDR)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                return r.read().decode('utf-8', 'ignore')
        except Exception:
            if i == retry - 1: return None
            time.sleep(1.0)
    return None

def secid(c):
    return ('1.' if c.startswith(('6', '9')) else '0.') + c

def board(c):
    if c.startswith(('688', '689')): return '科创'
    if c.startswith(('300', '301')): return '创业'
    if c.startswith(('8', '4', '92')): return '北交'
    return '主板'

# ---------------- 交易日 ----------------
def is_trading_day(d):
    raw = _get('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=1.000001'
               '&fields1=f1,f2&fields2=f51,f53&klt=101&fqt=1&beg=%s&end=%s' % (d, d))
    if not raw: return False
    try:
        return len((json.loads(raw).get('data') or {}).get('klines') or []) > 0
    except Exception:
        return False

def prev_trading_day(d):
    x = datetime.strptime(d, '%Y%m%d')
    for _ in range(15):
        x -= timedelta(days=1)
        s = x.strftime('%Y%m%d')
        if is_trading_day(s): return s
    return None

def latest_trading_day():
    d = datetime.now(BJ)
    for i in range(15):
        s = (d - timedelta(days=i)).strftime('%Y%m%d')
        if is_trading_day(s): return s
    return None

def today_bj():
    return datetime.now(BJ).strftime('%Y%m%d')

# ---------------- 数据 ----------------
def limitup_pool(date):
    items, seen = [], set()
    for page in range(0, 8):
        url = ('https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989'
               '&dpt=wz.ztzt&Pageindex=%d&pagesize=200&sort=fbt%%3Aasc&date=%s' % (page, date))
        raw = _get(url)
        if not raw: break
        try:
            data = json.loads(raw).get('data')
        except Exception:
            break
        if not data or not data.get('pool'): break
        new = 0
        for it in data['pool']:
            if it['c'] in seen: continue
            seen.add(it['c']); items.append(it); new += 1
        if new == 0 or len(items) >= (data.get('tc') or 0): break
        time.sleep(0.1)
    return items

def realtime_quotes(codes):
    out = {}
    for i in range(0, len(codes), 80):
        chunk = codes[i:i+80]
        ids = ','.join(secid(c) for c in chunk)
        url = ('https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2'
               '&secids=%s&fields=f2,f3,f12,f14,f17,f18,f15,f16,f5,f6,f10' % ids)
        raw = _get(url)
        if not raw: continue
        try:
            for r in (json.loads(raw).get('data') or {}).get('diff') or []:
                out[r.get('f12')] = {'open': r.get('f17'), 'prev': r.get('f18'),
                                     'last': r.get('f2'), 'pct': r.get('f3'),
                                     'high': r.get('f15'), 'low': r.get('f16'),
                                     'amt': r.get('f6'), 'vr': r.get('f10')}
        except Exception:
            pass
        time.sleep(0.2)
    return out

def kline_day(code, date):
    url = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s'
           '&fields1=f1,f2&fields2=f51,f52,f53,f54,f55,f59&klt=101&fqt=1&beg=%s&end=%s'
           % (secid(code), date, date))
    raw = _get(url)
    if not raw: return None
    try:
        ks = (json.loads(raw).get('data') or {}).get('klines') or []
        if ks:
            f = ks[0].split(',')
            return {'open': float(f[1]), 'close': float(f[2]), 'pct': float(f[5])}
    except Exception:
        pass
    return None

def prev_close(code, date):
    url = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s'
           '&fields1=f1,f2&fields2=f51,f53&klt=101&fqt=1&end=%s&lmt=2' % (secid(code), date))
    raw = _get(url)
    if not raw: return None
    try:
        ks = (json.loads(raw).get('data') or {}).get('klines') or []
        if len(ks) >= 2: return float(ks[-2].split(',')[1])
    except Exception:
        pass
    return None

# ---------------- 分析 ----------------
def analyze(yday, tday, live):
    pool = limitup_pool(yday)
    if not pool: return None
    codes = [x['c'] for x in pool]

    rows = []
    if live:
        q = realtime_quotes(codes)
        for it in pool:
            c = it['c']; r = q.get(c)
            if not r or r.get('open') in (None, '-') or not r.get('prev'): continue
            gap = (r['open']/r['prev']-1)*100
            rows.append({'c': c, 'n': it['n'], 'b': board(c), 'lbc': it.get('lbc') or 1,
                         'open': r['open'], 'prev': r['prev'], 'gap': gap, 'pct': r.get('pct')})
    else:
        with ThreadPoolExecutor(max_workers=8) as ex:
            kl = dict(zip(codes, ex.map(lambda c: kline_day(c, tday), codes)))
            pcs = dict(zip(codes, ex.map(lambda c: prev_close(c, tday), codes)))
        for it in pool:
            c = it['c']; k = kl.get(c); pc = pcs.get(c)
            if not k or not pc: continue
            rows.append({'c': c, 'n': it['n'], 'b': board(c), 'lbc': it.get('lbc') or 1,
                         'open': k['open'], 'prev': pc, 'gap': (k['open']/pc-1)*100, 'pct': k['pct']})
    if not rows: return None

    gaps = sorted(r['gap'] for r in rows)
    n = len(gaps)
    lbg = defaultdict(list)
    for r in rows:
        k = '首板' if r['lbc'] == 1 else ('2板' if r['lbc'] == 2 else '3板+')
        lbg[k].append(r['gap'])
    rows.sort(key=lambda x: -x['gap'])
    return {'yday': yday, 'tday': tday, 'n': n,
            'avg': sum(gaps)/n, 'median': gaps[n//2],
            'hi': sum(1 for g in gaps if g >= 1), 'lo': sum(1 for g in gaps if g < 0),
            'strong': sum(1 for g in gaps if g >= 4),
            'rows': rows,
            'lbg': {k: (len(v), sum(v)/len(v)) for k, v in lbg.items()}}

def make_text(A):
    n = A['n']
    L = ['【昨日涨停 · 今日开盘】%s → %s' % (A['yday'], A['tday']),
         '样本 %d 只｜开盘平均 %+.2f%%｜中位 %+.2f%%' % (n, A['avg'], A['median']),
         '高开(≥+1%%) %d只(%.0f%%)｜低开 %d只(%.0f%%)｜大幅高开(≥+4%%) %d只(%.0f%%)'
         % (A['hi'], A['hi']/n*100, A['lo'], A['lo']/n*100, A['strong'], A['strong']/n*100),
         '',
         '按连板：' + '｜'.join('%s %d只 %+.2f%%' % (k, v[0], v[1]) for k, v in
                  sorted(A['lbg'].items(), key=lambda x: {'首板':0,'2板':1,'3板+':2}.get(x[0], 9))),
         '',
         '▼ 高开前10']
    for r in A['rows'][:10]:
        L.append('%s %s %+.2f%% 开%.2f' % (r['n'], r['b'], r['gap'], r['open']))
    L.append('')
    L.append('▼ 低开前5')
    for r in A['rows'][-5:][::-1]:
        L.append('%s %s %+.2f%% 开%.2f' % (r['n'], r['b'], r['gap'], r['open']))

    # 一句判断
    if n >= 20:
        if A['avg'] >= 2: L.append('\n判断：接力氛围偏强，可参与主线核心')
        elif A['avg'] >= 0: L.append('\n判断：溢价中性，谨慎追高')
        else: L.append('\n判断：打板者普遍亏损，次日慎接')
    else:
        L.append('\n判断：样本仅 %d 只，涨停基数小，统计意义有限' % n)
    return '\n'.join(L)

def make_report_html(A):
    """完整版 HTML 报告：全部个股按高开幅度分组，供 GitHub Pages 展示"""
    n = A['n']
    def c(v): return '#cf222e' if v >= 0 else '#1a7f37'
    def sg(v): return '%+.2f%%' % v

    def bucket(g):
        if g >= 7: return ('高开 > 7%', '#cf222e')
        if g >= 4: return ('高开 4% ~ 7%', '#d95a0f')
        if g >= 1: return ('高开 1% ~ 4%', '#9a6700')
        if g >= -1: return ('平开 ±1%', '#59636e')
        if g >= -4: return ('低开 1% ~ 4%', '#4a9c5f')
        return ('低开 > 4%', '#1a7f37')

    groups = {}
    for r in A['rows']:
        k = bucket(r['gap'])[0]
        groups.setdefault(k, []).append(r)

    order = ['高开 > 7%', '高开 4% ~ 7%', '高开 1% ~ 4%', '平开 ±1%', '低开 1% ~ 4%', '低开 > 4%']
    blocks = []
    for name in order:
        lst = groups.get(name) or []
        if not lst: continue
        col = bucket(lst[0]['gap'])[1]
        trs = ''.join(
          '<tr><td class="m">%s</td><td><b>%s</b></td><td class="dim">%s</td>'
          '<td class="n">%d</td><td class="n">%.2f</td><td class="n">%.2f</td>'
          '<td class="n" style="color:%s;font-weight:700">%s</td>'
          '<td class="n" style="color:%s">%s</td></tr>' % (
            r['c'], r['n'], r['b'], r['lbc'], r['open'], r['prev'],
            c(r['gap']), sg(r['gap']), c(r.get('pct') or 0),
            sg(r['pct']) if r.get('pct') is not None else '-')
          for r in lst)
        blocks.append(
          '<h2 style="color:%s">%s <span class="cnt">%d 只 · 均 %s</span></h2>'
          '<div class="tw"><table><thead><tr><th>代码</th><th>名称</th><th>市场</th>'
          '<th class="n">昨连板</th><th class="n">今开</th><th class="n">昨收</th>'
          '<th class="n">开盘涨幅</th><th class="n">当日涨跌</th></tr></thead><tbody>%s</tbody></table></div>'
          % (col, name, len(lst), sg(sum(x['gap'] for x in lst)/len(lst)), trs))

    lb = ''.join('<div class="lbi"><span>%s</span><b>%d 只</b><i style="color:%s">%s</i></div>'
                 % (k, v[0], c(v[1]), sg(v[1]))
                 for k, v in sorted(A['lbg'].items(),
                    key=lambda x: {'首板':0,'2板':1,'3板+':2}.get(x[0], 9)))

    return '''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>昨日涨停开盘 %s</title>
<style>
:root{--bg:#f6f8fa;--panel:#fff;--ink:#1f2328;--sub:#59636e;--line:#d0d7de;--soft:#eaeef2}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--ink);font:13.5px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:900px;margin:0 auto;padding:20px 16px 50px}
h1{font-size:20px;font-weight:800;letter-spacing:-.3px}
.sub{color:var(--sub);font-size:12.5px;margin:3px 0 16px}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:14px 0}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:11px 13px}
.kpi .v{font-size:20px;font-weight:800;font-variant-numeric:tabular-nums}
.kpi .l{font-size:11px;color:var(--sub)}
.lbg{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0 18px}
.lbi{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:7px 12px;font-size:11.5px;color:var(--sub)}
.lbi b{color:var(--ink);margin:0 6px}
.lbi i{font-style:normal;font-weight:800}
h2{font-size:14px;font-weight:750;margin:20px 0 7px}
h2 .cnt{font-size:11.5px;font-weight:400;color:var(--sub)}
.tw{overflow-x:auto;border:1px solid var(--line);border-radius:9px}
table{width:100%;border-collapse:collapse;font-size:12px;background:var(--panel);min-width:520px}
th{background:#f2f5f8;text-align:left;padding:6px 9px;font-size:11px;color:#424a53;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:5px 9px;border-bottom:1px solid #eef1f4;white-space:nowrap}
tr:last-child td{border-bottom:none}
.n{text-align:right;font-variant-numeric:tabular-nums}
.m{font-family:Consolas,monospace;font-size:11px;color:#8b949e}
.dim{color:#8b949e;font-size:11px}
.note{background:#fffdf5;border:1px solid #e8dfb8;border-left:4px solid #9a6700;border-radius:8px;
padding:11px 14px;margin:18px 0;font-size:12px;line-height:1.8}
footer{margin-top:26px;padding-top:14px;border-top:1px solid var(--line);font-size:11px;color:var(--sub);line-height:1.7}
@media(max-width:640px){.kpis{grid-template-columns:repeat(2,1fr)}}
</style></head><body><div class="wrap">
<h1>昨日涨停股 · 今日开盘</h1>
<div class="sub">__YDAY__ 涨停 __N__ 只 → __TDAY__ 开盘表现（完整明细）</div>
<div class="kpis">
  <div class="kpi"><div class="v" style="color:__AVGC__">__AVG__</div><div class="l">开盘平均涨幅</div></div>
  <div class="kpi"><div class="v" style="color:__MEDC__">__MED__</div><div class="l">开盘涨幅中位数</div></div>
  <div class="kpi"><div class="v" style="color:#cf222e">__HIN__</div><div class="l">高开 ≥+1%</div></div>
  <div class="kpi"><div class="v" style="color:#1a7f37">__LON__</div><div class="l">低开</div></div>
</div>
<div class="lbg">__LB__</div>
__BLOCKS__
<div class="note"><b>怎么读：</b>开盘平均涨幅是昨日涨停股的整体溢价，≥+2% 说明接力氛围好，≤0% 说明打板者普遍亏损。
高开≥4% 的票若开盘后快速回落多为出货；低开票里若属当日主线且昨日是首板，常是错杀低吸机会。
按连板分组的均值最有信息量：3 板以上明显低于首板，说明高位接力断路。</div>
<footer>数据源：东方财富涨停池 / 历史行情接口 ｜ 开盘涨幅 =（今开 − 昨收）÷ 昨收<br>
生成时间 __GEN__ ｜ 不构成投资建议</footer>
</div></body></html>'''.replace('__YDAY__', A['yday']).replace('__TDAY__', A['tday']) \
   .replace('__N__', str(n)) \
   .replace('__AVG__', sg(A['avg'])).replace('__AVGC__', c(A['avg'])) \
   .replace('__MED__', sg(A['median'])).replace('__MEDC__', c(A['median'])) \
   .replace('__HIN__', '%d 只' % A['hi']).replace('__LON__', '%d 只' % A['lo']) \
   .replace('__LB__', lb).replace('__BLOCKS__', '\n'.join(blocks)) \
   .replace('__GEN__', datetime.now(BJ).strftime('%Y-%m-%d %H:%M'))


def publish_pages(A, D=None):
    """把完整报告写入 docs/，返回 (昨日涨停开盘链接, 开盘速览链接)"""
    link1 = link2 = ''
    try:
        root = os.path.dirname(os.path.abspath(__file__))
        docs = os.path.join(root, 'docs')
        os.makedirs(docs, exist_ok=True)
        html = make_report_html(A)
        fn = A['tday'] + '.html'
        open(os.path.join(docs, fn), 'w', encoding='utf-8').write(html)
        open(os.path.join(docs, 'index.html'), 'w', encoding='utf-8').write(html)
        print('报告已写入 docs/%s' % fn)

        if D:
            ofn = A['tday'] + '_open.html'
            open(os.path.join(docs, ofn), 'w', encoding='utf-8').write(make_open_html(D, A['yday'], A['tday']))
            print('开盘速览已写入 docs/%s（开盘涨停 %d 只）' % (ofn, len(D['open_limit'])))

        files = sorted([f for f in os.listdir(docs) if f.endswith('.html')
                        and f not in ('index.html', 'list.html')], reverse=True)
        items = ''.join('<li><a href="%s">%s</a></li>' % (f, f.replace('.html', '')) for f in files[:60])
        open(os.path.join(docs, 'list.html'), 'w', encoding='utf-8').write(
            '<!DOCTYPE html><meta charset="utf-8"><title>历史报告</title>'
            '<body style="font-family:system-ui;padding:20px;line-height:2"><h2>历史报告</h2><ul>%s</ul></body>' % items)

        repo = os.environ.get('GITHUB_REPOSITORY', '').strip()
        if '/' in repo:
            owner, name = repo.split('/')[:2]
            base = 'https://%s.github.io/%s/' % (owner.lower(), name)
            link1 = base + fn
            if D: link2 = base + ofn
    except Exception as e:
        print('发布报告失败:', str(e)[:100])
    return link1, link2


# ---------------- 开盘速览：开盘涨停股 + 板块开盘涨幅 ----------------
def _limit_ratio(code, name):
    """涨停幅度：ST 主板 5%，双创 20%，北交所 30%，其余 10%（仅用于展示说明）"""
    nm = (name or '').upper()
    is_st = 'ST' in nm
    if code.startswith(('300', '301', '688', '689')):
        return 0.20
    if code.startswith(('8', '4', '92')):
        return 0.30
    return 0.05 if is_st else 0.10

def _open_limit_ratio(o, pc):
    """开盘价是否等于某一档理论涨停价。返回命中的档位，未命中返回 None。
    不依赖 ST 标识判断——低价股四舍五入后涨幅会偏离名义值，用价格比对最准。"""
    if not pc or pc <= 0: return None
    for r in (0.05, 0.10, 0.20, 0.30):
        if abs(o - round(pc * (1 + r), 2)) < 0.005:
            return r
    return None

def _board(code):
    if code.startswith(('688', '689')): return '科创'
    if code.startswith(('300', '301')): return '创业'
    if code.startswith(('8', '4', '92')): return '北交'
    return '主板'

def fetch_open_board(tday):
    """开盘速览数据。
    开盘涨停用「涨停池的首次封板时间 fbt ≤ 09:30」判定——这是交易所口径的封板时刻，
    比任何价格推算都可靠（不受 ST 档位、除权、新股无限制等干扰）。
    行业/板块开盘涨幅则用行情源的今开与昨收计算。"""
    FS = 'm:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048'
    FIELDS = 'f12,f14,f17,f18,f100'

    def page(pn):
        url = ('https://push2.eastmoney.com/api/qt/clist/get?pn=%d&pz=100&po=1&np=1&fltt=2&invt=2'
               '&fid=f3&fs=%s&fields=%s' % (pn, urllib.parse.quote(FS, safe='+,:'), FIELDS))
        raw = _get(url, timeout=12)
        if not raw: return []
        try:
            return (json.loads(raw).get('data') or {}).get('diff') or []
        except Exception:
            return []

    rows = []
    with ThreadPoolExecutor(max_workers=10) as ex:
        for r in ex.map(page, range(1, 62)):
            rows.extend(r)

    gaps = {}
    for r in rows:
        o, pc, hy = r.get('f17'), r.get('f18'), (r.get('f100') or '').strip()
        if not isinstance(o, (int, float)) or not isinstance(pc, (int, float)) or pc <= 0:
            continue
        if hy:
            gaps.setdefault(hy, []).append((o / pc - 1) * 100)
    total = sum(len(v) for v in gaps.values())

    # 开盘涨停：涨停池中首次封板时间早于 09:30
    open_limit = []
    pool = limitup_pool(tday)
    for it in pool:
        fbt = it.get('fbt') or 0
        if not fbt or fbt > 93000:
            continue
        pc = None
        for r in rows:
            if r.get('f12') == it['c']:
                pc = r.get('f18'); o = r.get('f17'); break
        else:
            o = pc = None
        gap = ((o / pc - 1) * 100) if (o and pc) else None
        open_limit.append({'c': it['c'], 'n': it['n'], 'b': _board(it['c']),
                           'hy': (it.get('hybk') or '').strip(),
                           'open': o, 'prev': pc, 'gap': gap,
                           'fbt': '%s:%s' % (str(fbt).zfill(6)[:2], str(fbt).zfill(6)[2:4]),
                           'lbc': it.get('lbc') or 1,
                           'pct': it.get('zdp')})
    open_limit.sort(key=lambda x: (-(x['lbc'] or 0), -(x['gap'] or -99)))

    hy_gap = [(k, sum(v)/len(v), len(v)) for k, v in gaps.items() if len(v) >= 3]
    hy_gap.sort(key=lambda x: -x[1])

    sec = []
    raw2 = _get('https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=120&po=1&np=1&fltt=2&invt=2'
                '&fid=f3&fs=m:90+t:2&fields=f12,f14,f3,f17,f18,f104,f105', timeout=15)
    if raw2:
        try:
            for it in (json.loads(raw2).get('data') or {}).get('diff') or []:
                o, pc = it.get('f17'), it.get('f18')
                if not isinstance(o, (int, float)) or not isinstance(pc, (int, float)) or pc <= 0:
                    continue
                sec.append({'n': it.get('f14'), 'open_gap': (o/pc-1)*100,
                            'close_gap': it.get('f3'), 'up': it.get('f104'), 'dn': it.get('f105')})
        except Exception:
            pass

    return {'open_limit': open_limit, 'hy_gap': hy_gap, 'sec': sec,
            'total': total, 'pool_n': len(pool)}

def make_open_html(D, yday, tday):
    def c(v): return '#cf222e' if v >= 0 else '#1a7f37'
    def sg(v): return '%+.2f%%' % v

    ol = D['open_limit']
    ol_rows = ''.join(
      '<tr><td class="m">%s</td><td><b>%s</b></td><td class="dim">%s</td><td class="dim">%s</td>'
      '<td class="n">%d</td><td class="n dim">%s</td>'
      '<td class="n" style="color:#cf222e;font-weight:700">%s</td>'
      '<td class="n" style="color:#cf222e">%s</td></tr>' % (
        r['c'], r['n'], r['b'], r['hy'], r['lbc'] or 1, r['fbt'],
        sg(r['gap']) if r['gap'] is not None else '-',
        sg(r['pct']) if r.get('pct') is not None else '-')
      for r in ol) or '<tr><td colspan="8" class="dim" style="text-align:center;padding:16px">今日无竞价即封板的个股</td></tr>'

    # 板块去重（Ⅱ/Ⅲ 变体只留第一个）
    seen, sec_top = set(), []
    for s in sorted(D['sec'], key=lambda x: -x['open_gap']):
        key = (s['n'] or '').replace('Ⅱ', '').replace('Ⅲ', '').strip()
        if key in seen: continue
        seen.add(key); sec_top.append(s)
        if len(sec_top) >= 10: break
    sec_rows = ''.join(
      '<tr><td class="n dim">%d</td><td><b>%s</b></td>'
      '<td class="n" style="color:#cf222e;font-weight:700">%s</td>'
      '<td class="n" style="color:%s">%s</td>'
      '<td class="n dim">%s / %s</td></tr>' % (
        i+1, s['n'], sg(s['open_gap']), c(s.get('close_gap') or 0),
        sg(s['close_gap']) if s.get('close_gap') is not None else '-',
        s.get('up', '-'), s.get('dn', '-'))
      for i, s in enumerate(sec_top))

    hy_top = D['hy_gap'][:12]
    hy_rows = ''.join(
      '<tr><td class="n dim">%d</td><td><b>%s</b></td><td class="n">%d</td>'
      '<td class="n" style="color:#cf222e;font-weight:700">%s</td></tr>' % (
        i+1, k, cnt, sg(v))
      for i, (k, v, cnt) in enumerate(hy_top))

    tpl = '''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>开盘速览 __TDAY__</title>
<style>
:root{--bg:#f6f8fa;--panel:#fff;--ink:#1f2328;--sub:#59636e;--line:#d0d7de}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--ink);font:13.5px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:900px;margin:0 auto;padding:20px 16px 50px}
h1{font-size:20px;font-weight:800;letter-spacing:-.3px}
.sub{color:var(--sub);font-size:12.5px;margin:3px 0 16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:14px 16px;margin-bottom:14px}
h2{font-size:14px;font-weight:750;margin-bottom:9px;display:flex;align-items:center;gap:7px}
h2 .cnt{font-size:11.5px;font-weight:400;color:var(--sub)}
.tw{overflow-x:auto;border:1px solid var(--line);border-radius:8px}
table{width:100%;border-collapse:collapse;font-size:12px;background:var(--panel);min-width:520px}
th{background:#f2f5f8;text-align:left;padding:6px 9px;font-size:11px;color:#424a53;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:5px 9px;border-bottom:1px solid #eef1f4;white-space:nowrap}
tr:last-child td{border-bottom:none}
.n{text-align:right;font-variant-numeric:tabular-nums}
.m{font-family:Consolas,monospace;font-size:11px;color:#8b949e}
.dim{color:#8b949e;font-size:11px}
.note{background:#fffdf5;border:1px solid #e8dfb8;border-left:4px solid #9a6700;border-radius:8px;
padding:11px 14px;margin:14px 0;font-size:12px;line-height:1.8}
footer{margin-top:22px;padding-top:13px;border-top:1px solid var(--line);font-size:11px;color:var(--sub);line-height:1.7}
</style></head><body><div class="wrap">
<h1>开盘速览</h1>
<div class="sub">__TDAY__ 开盘时点 · 全市场 __TOTAL__ 只有效报价</div>

<div class="card">
  <h2>竞价即封板 <span class="cnt">首次封板时间 ≤ 09:30，共 __OLN__ 只</span></h2>
  <div class="tw"><table><thead><tr><th>代码</th><th>名称</th><th>市场</th><th>行业</th>
  <th class="n">昨连板</th><th class="n">封板时间</th><th class="n">开盘涨幅</th><th class="n">当日涨跌</th></tr></thead>
  <tbody>__OLROWS__</tbody></table></div>
</div>

<div class="card">
  <h2>板块开盘涨幅 TOP10 <span class="cnt">板块指数口径，右侧为当前/收盘涨幅</span></h2>
  <div class="tw"><table><thead><tr><th class="n">#</th><th>板块</th>
  <th class="n">开盘涨幅</th><th class="n">当前/收盘涨幅</th><th class="n">涨/跌家数</th></tr></thead>
  <tbody>__SECROWS__</tbody></table></div>
</div>

<div class="card">
  <h2>行业开盘涨幅 TOP12 <span class="cnt">等权均值，仅统计成分≥3只</span></h2>
  <div class="tw"><table><thead><tr><th class="n">#</th><th>行业</th><th class="n">成分数</th>
  <th class="n">开盘涨幅</th></tr></thead><tbody>__HYROWS__</tbody></table></div>
</div>

<div class="note"><b>怎么读：</b>开盘涨幅和收盘涨幅差距越大，说明当天是<b>盘中拉升</b>而非竞价抢筹。
开盘涨停股如果同时属于开盘涨幅靠前的板块，是最强的「板块+个股」共振信号。
反之，开盘涨停但所在板块开盘平平，多为个股独立事件，持续性差。</div>

<footer>数据源：东方财富实时行情接口 ｜ 生成时间 __GEN__<br>不构成投资建议</footer>
</div></body></html>'''
    return tpl.replace('__TDAY__', tday).replace('__TOTAL__', str(D['total'])) \
              .replace('__OLN__', str(len(ol))).replace('__OLROWS__', ol_rows) \
              .replace('__SECROWS__', sec_rows).replace('__HYROWS__', hy_rows) \
              .replace('__GEN__', datetime.now(BJ).strftime('%Y-%m-%d %H:%M'))


# ---------------- 推送 ----------------
def make_mail_html(A):
    """HTML 邮件：用 table 布局（邮件客户端不认 flex/grid），红涨绿跌"""
    n = A['n']
    def c(v): return '#cf222e' if v >= 0 else '#1a7f37'
    def sgn(v): return ('%+.2f%%' % v)
    lb = ''.join(
      '<td style="padding:6px 10px;text-align:center;border-right:1px solid #eaeef2">'
      '<div style="font-size:11px;color:#59636e">%s</div>'
      '<div style="font-size:15px;font-weight:700;color:#1f2328">%d 只</div>'
      '<div style="font-size:12px;font-weight:700;color:%s">%s</div></td>'
      % (k, v[0], c(v[1]), sgn(v[1]))
      for k, v in sorted(A['lbg'].items(), key=lambda x: {'首板':0,'2板':1,'3板+':2}.get(x[0], 9)))

    def rows(lst):
        out = []
        for i, r in enumerate(lst):
            bg = '#ffffff' if i % 2 == 0 else '#fafbfc'
            out.append(
              '<tr style="background:%s">'
              '<td style="padding:6px 10px;font-size:12px;color:#1f2328;border-bottom:1px solid #eef1f4">%s</td>'
              '<td style="padding:6px 10px;font-size:11px;color:#8b949e;border-bottom:1px solid #eef1f4">%s</td>'
              '<td style="padding:6px 10px;font-size:13px;font-weight:700;color:%s;text-align:right;border-bottom:1px solid #eef1f4">%s</td>'
              '<td style="padding:6px 10px;font-size:12px;color:#59636e;text-align:right;border-bottom:1px solid #eef1f4">%.2f</td>'
              '</tr>' % (bg, r['n'], r['b'], c(r['gap']), sgn(r['gap']), r['open']))
        return ''.join(out)

    hi_rows = rows(A['rows'][:10])
    lo_rows = rows(A['rows'][-5:][::-1])

    judge = ('接力氛围偏强，可参与主线核心' if A['avg'] >= 2 else
             ('溢价中性，谨慎追高' if A['avg'] >= 0 else '打板者普遍亏损，次日慎接')) if n >= 20 \
            else ('样本仅 %d 只，涨停基数小，统计意义有限' % n)

    return '''<div style="background:#f6f8fa;padding:18px 10px;font-family:-apple-system,BlinkMacSystemFont,'Microsoft YaHei',sans-serif">
<div style="max-width:660px;margin:0 auto">

  <div style="background:#fff;border:1px solid #d0d7de;border-radius:12px;padding:18px 20px;margin-bottom:12px">
    <div style="font-size:19px;font-weight:800;color:#1f2328;letter-spacing:-.4px">昨日涨停股 · 今日开盘</div>
    <div style="font-size:12.5px;color:#59636e;margin-top:3px">__YDAY__ 涨停 __N__ 只 → __TDAY__ 开盘表现</div>

    <table width="100%" cellpadding="0" cellspacing="0" style="margin-top:14px;border-collapse:collapse">
      <tr>
        <td style="padding:10px;text-align:center;background:#fafbfc;border-radius:8px;width:25%">
          <div style="font-size:20px;font-weight:800;color:__AVGC__">__AVG__</div>
          <div style="font-size:11px;color:#59636e">开盘平均</div></td>
        <td style="width:6px"></td>
        <td style="padding:10px;text-align:center;background:#fafbfc;border-radius:8px;width:25%">
          <div style="font-size:20px;font-weight:800;color:__MEDC__">__MED__</div>
          <div style="font-size:11px;color:#59636e">中位数</div></td>
        <td style="width:6px"></td>
        <td style="padding:10px;text-align:center;background:#fafbfc;border-radius:8px;width:25%">
          <div style="font-size:20px;font-weight:800;color:#cf222e">__HIN__</div>
          <div style="font-size:11px;color:#59636e">高开≥1%</div></td>
        <td style="width:6px"></td>
        <td style="padding:10px;text-align:center;background:#fafbfc;border-radius:8px;width:25%">
          <div style="font-size:20px;font-weight:800;color:#1a7f37">__LON__</div>
          <div style="font-size:11px;color:#59636e">低开</div></td>
      </tr>
    </table>
  </div>

  <div style="background:#fff;border:1px solid #d0d7de;border-radius:12px;padding:14px 16px;margin-bottom:12px">
    <div style="font-size:12px;color:#59636e;margin-bottom:8px">按连板分组</div>
    <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse"><tr>__LB__</tr></table>
  </div>

  <div style="background:#fff;border:1px solid #d0d7de;border-radius:12px;padding:14px 16px;margin-bottom:12px">
    <div style="font-size:13px;font-weight:700;color:#cf222e;margin-bottom:6px">开盘涨幅前 10</div>
    <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">
      <tr style="background:#f2f5f8">
        <td style="padding:6px 10px;font-size:11px;color:#424a53;font-weight:700">名称</td>
        <td style="padding:6px 10px;font-size:11px;color:#424a53;font-weight:700">市场</td>
        <td style="padding:6px 10px;font-size:11px;color:#424a53;font-weight:700;text-align:right">开盘涨幅</td>
        <td style="padding:6px 10px;font-size:11px;color:#424a53;font-weight:700;text-align:right">开盘价</td>
      </tr>
      __HROWS__
    </table>
  </div>

  <div style="background:#fff;border:1px solid #d0d7de;border-radius:12px;padding:14px 16px;margin-bottom:12px">
    <div style="font-size:13px;font-weight:700;color:#1a7f37;margin-bottom:6px">低开前 5</div>
    <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">
      <tr style="background:#f2f5f8">
        <td style="padding:6px 10px;font-size:11px;color:#424a53;font-weight:700">名称</td>
        <td style="padding:6px 10px;font-size:11px;color:#424a53;font-weight:700">市场</td>
        <td style="padding:6px 10px;font-size:11px;color:#424a53;font-weight:700;text-align:right">开盘涨幅</td>
        <td style="padding:6px 10px;font-size:11px;color:#424a53;font-weight:700;text-align:right">开盘价</td>
      </tr>
      __LOROWS__
    </table>
  </div>

  <div style="background:#fffdf5;border:1px solid #e8dfb8;border-left:4px solid #9a6700;border-radius:8px;padding:12px 15px;font-size:13px;color:#3d444d;line-height:1.7">
    <b>判断：</b>__JUDGE__<br>
    <span style="font-size:11.5px;color:#59636e">参考：平均开盘涨幅 ≥+2% 接力强；0~+2% 中性；&lt;0 打板者普遍亏损。高开≥4% 若开盘后快速回落多为出货。</span>
  </div>

  <div style="text-align:center;font-size:11px;color:#8b949e;margin-top:14px;line-height:1.7">
    数据源：东方财富公开接口 ｜ 开盘涨幅 =（今开 − 昨收）÷ 昨收<br>
    自动生成，不构成投资建议
  </div>
</div></div>'''.replace('__YDAY__', A['yday']).replace('__TDAY__', A['tday']) \
   .replace('__N__', str(n)) \
   .replace('__AVG__', sgn(A['avg'])).replace('__AVGC__', c(A['avg'])) \
   .replace('__MED__', sgn(A['median'])).replace('__MEDC__', c(A['median'])) \
   .replace('__HIN__', '%d 只' % A['hi']).replace('__LON__', '%d 只' % A['lo']) \
   .replace('__LB__', lb).replace('__HROWS__', hi_rows).replace('__LOROWS__', lo_rows) \
   .replace('__JUDGE__', judge)


def _send_mail(subject, text, html):
    user = os.environ.get('MAIL_USER', '').strip()
    pwd = os.environ.get('MAIL_PASS', '').strip()
    if not user or not pwd:
        return '邮件:未配置', False
    to = os.environ.get('MAIL_TO', '').strip() or user
    host = os.environ.get('MAIL_HOST', '').strip()
    try:
        port = int(os.environ.get('MAIL_PORT', '0') or 0)
    except Exception:
        port = 0
    if not host:
        domain = user.split('@')[-1].lower()
        M = {'qq.com': ('smtp.qq.com', 465), 'foxmail.com': ('smtp.qq.com', 465),
             'vip.qq.com': ('smtp.qq.com', 465),
             '163.com': ('smtp.163.com', 465), '126.com': ('smtp.126.com', 465),
             'yeah.net': ('smtp.yeah.net', 465), 'sina.com': ('smtp.sina.com', 465),
             '139.com': ('smtp.139.com', 465), 'aliyun.com': ('smtp.aliyun.com', 465),
             'gmail.com': ('smtp.gmail.com', 587),
             'outlook.com': ('smtp.office365.com', 587), 'hotmail.com': ('smtp.office365.com', 587)}
        host, port = M.get(domain, ('smtp.' + domain, 465))
    if not port: port = 465

    msg = MIMEMultipart('alternative')
    msg['Subject'] = Header(subject, 'utf-8')
    msg['From'] = formataddr((str(Header('涨停开盘监控', 'utf-8')), user))
    msg['To'] = to
    msg.attach(MIMEText(text, 'plain', 'utf-8'))
    if html:
        msg.attach(MIMEText(html, 'html', 'utf-8'))
    try:
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            s = smtplib.SMTP(host, port, timeout=30)
            s.starttls()
        s.login(user, pwd)
        s.sendmail(user, [to], msg.as_string())
        s.quit()
        return '邮件:已发至 %s' % to, True
    except Exception as e:
        return '邮件失败:%s' % str(e)[:90], False


def _send_webhooks(title, text):
    """Bark / ntfy / 企业微信 / 钉钉 / 飞书 / Telegram —— 配了哪个就发哪个"""
    out = []
    q = urllib.parse.quote

    # Bark（iOS，装 App 拿一个 key，零注册）
    bark = os.environ.get('BARK_KEY', '').strip()
    if bark:
        try:
            if bark.startswith('http'):
                url = bark.rstrip('/')
            else:
                url = 'https://api.day.app/' + bark
            data = json.dumps({'title': title, 'body': text, 'group': '涨停监控',
                               'icon': ''}).encode('utf-8')
            req = urllib.request.Request(url, data=data,
                                         headers={'Content-Type': 'application/json'})
            r = json.loads(urllib.request.urlopen(req, timeout=20, context=ctx).read().decode('utf-8'))
            ok = r.get('code') == 200
            out.append(('Bark:%s' % ('已送达' if ok else r.get('message')), ok))
        except Exception as e:
            out.append(('Bark失败:%s' % str(e)[:60], False))

    # ntfy（全平台，网页/APP 都能看，零注册）
    topic = os.environ.get('NTFY_TOPIC', '').strip()
    if topic:
        try:
            base = os.environ.get('NTFY_SERVER', 'https://ntfy.sh').strip().rstrip('/')
            # 中文标题不走 header（避免编码问题），直接放进正文首行
            req = urllib.request.Request(
                '%s/%s' % (base, q(topic)),
                data=(title + '\n\n' + text).encode('utf-8'),
                headers={'Tags': 'chart_with_upwards_trend', 'Priority': 'default'})
            urllib.request.urlopen(req, timeout=20, context=ctx).read()
            out.append(('ntfy:%s' % topic, True))
        except Exception as e:
            out.append(('ntfy失败:%s' % str(e)[:60], False))

    # 企业微信群机器人
    wx = os.environ.get('WECOM_WEBHOOK', '').strip()
    if wx:
        try:
            data = json.dumps({'msgtype': 'text', 'text': {'content': title + '\n' + text}}).encode('utf-8')
            req = urllib.request.Request(wx, data=data, headers={'Content-Type': 'application/json'})
            r = json.loads(urllib.request.urlopen(req, timeout=20, context=ctx).read().decode('utf-8'))
            ok = r.get('errcode') == 0
            out.append(('企业微信:%s' % ('已送达' if ok else r.get('errmsg')), ok))
        except Exception as e:
            out.append(('企业微信失败:%s' % str(e)[:60], False))

    # 钉钉群机器人
    dd = os.environ.get('DINGTALK_WEBHOOK', '').strip()
    if dd:
        try:
            data = json.dumps({'msgtype': 'text', 'text': {'content': title + '\n' + text}}).encode('utf-8')
            req = urllib.request.Request(dd, data=data, headers={'Content-Type': 'application/json'})
            r = json.loads(urllib.request.urlopen(req, timeout=20, context=ctx).read().decode('utf-8'))
            ok = r.get('errcode') == 0
            out.append(('钉钉:%s' % ('已送达' if ok else r.get('errmsg')), ok))
        except Exception as e:
            out.append(('钉钉失败:%s' % str(e)[:60], False))

    # 飞书群机器人
    fs = os.environ.get('FEISHU_WEBHOOK', '').strip()
    if fs:
        try:
            data = json.dumps({'msg_type': 'text', 'content': {'text': title + '\n' + text}}).encode('utf-8')
            req = urllib.request.Request(fs, data=data, headers={'Content-Type': 'application/json'})
            r = json.loads(urllib.request.urlopen(req, timeout=20, context=ctx).read().decode('utf-8'))
            ok = (r.get('code') == 0) or (r.get('StatusCode') == 0)
            out.append(('飞书:%s' % ('已送达' if ok else r.get('msg')), ok))
        except Exception as e:
            out.append(('飞书失败:%s' % str(e)[:60], False))

    # Telegram Bot
    tg_token = os.environ.get('TELEGRAM_TOKEN', '').strip()
    tg_chat = os.environ.get('TELEGRAM_CHAT_ID', '').strip()
    if tg_token and tg_chat:
        try:
            data = json.dumps({'chat_id': tg_chat, 'text': title + '\n' + text}).encode('utf-8')
            req = urllib.request.Request('https://api.telegram.org/bot%s/sendMessage' % tg_token,
                                         data=data, headers={'Content-Type': 'application/json'})
            r = json.loads(urllib.request.urlopen(req, timeout=20, context=ctx).read().decode('utf-8'))
            out.append(('Telegram:%s' % ('已送达' if r.get('ok') else '失败'), bool(r.get('ok'))))
        except Exception as e:
            out.append(('Telegram失败:%s' % str(e)[:60], False))

    return out


def push(title, content, html=None):
    """返回 (结果描述, 是否至少成功一个渠道)"""
    ok, hit = [], False
    d, h = _send_mail(title, content, html)
    if not d.startswith('邮件:未配置'):
        ok.append(d); hit = hit or h
    for desc, good in _send_webhooks(title, content):
        ok.append(desc); hit = hit or good
    token = os.environ.get('PUSHPLUS_TOKEN', '').strip()
    if token:
        try:
            data = json.dumps({'token': token, 'title': title,
                               'content': content, 'template': 'txt'}).encode('utf-8')
            req = urllib.request.Request('https://www.pushplus.plus/send', data=data,
                                         headers={'Content-Type': 'application/json'})
            r = json.loads(urllib.request.urlopen(req, timeout=20, context=ctx).read().decode('utf-8'))
            ok.append('PushPlus:%s' % r.get('msg'))
            hit = hit or (r.get('code') == 200)
        except Exception as e:
            ok.append('PushPlus失败:%s' % str(e)[:60])
    key = os.environ.get('SERVERCHAN_KEY', '').strip()
    if key:
        try:
            body = urllib.parse.urlencode({'title': title, 'desp': content}).encode('utf-8')
            req = urllib.request.Request('https://sctapi.ftqq.com/%s.send' % key, data=body)
            r = json.loads(urllib.request.urlopen(req, timeout=20, context=ctx).read().decode('utf-8'))
            ok.append('ServerChan:%s' % r.get('message'))
            hit = hit or (r.get('code') == 0)
        except Exception as e:
            ok.append('ServerChan失败:%s' % str(e)[:60])
    if not ok:
        ok.append('未配置推送渠道')
    return ' | '.join(ok), hit

# ---------------- main ----------------
def main():
    no_push = '--no-push' in sys.argv          # 本地只看数据、不推送
    CHANNELS = [
        ('MAIL_USER', 'MAIL_PASS'), ('BARK_KEY',), ('NTFY_TOPIC',),
        ('WECOM_WEBHOOK',), ('DINGTALK_WEBHOOK',), ('FEISHU_WEBHOOK',),
        ('TELEGRAM_TOKEN', 'TELEGRAM_CHAT_ID'), ('PUSHPLUS_TOKEN',), ('SERVERCHAN_KEY',),
    ]
    has_channel = any(all(os.environ.get(k, '').strip() for k in grp) for grp in CHANNELS)

    if not has_channel and not no_push:
        print('!! 未检测到任何推送渠道，请任选一个配置：')
        print('   Bark（iOS）      BARK_KEY')
        print('   ntfy（全平台）    NTFY_TOPIC')
        print('   企业微信机器人    WECOM_WEBHOOK')
        print('   钉钉机器人        DINGTALK_WEBHOOK')
        print('   飞书机器人        FEISHU_WEBHOOK')
        print('   邮件             MAIL_USER / MAIL_PASS / MAIL_TO')
        print('   微信             PUSHPLUS_TOKEN')
        print('   本地只查看数据可加 --no-push 参数')
        sys.exit(1)

    force = '--force' in sys.argv            # 强制测试：非交易日也发一次
    if force:
        tday = latest_trading_day()
        if not tday:
            print('!! 找不到最近交易日'); sys.exit(1)
        yday = prev_trading_day(tday)
        live = False
        print('[--force] 强制测试模式：%s 涨停 → %s 开盘（历史数据）' % (yday, tday))
    else:
        today = today_bj()
        print('北京日期:', today, '交易日:', is_trading_day(today))
        if not is_trading_day(today):
            print('今天不是交易日，跳过（不推送）')
            print('   想现在测试可加 --force 参数')
            return
        tday = today
        yday = prev_trading_day(today)
        now = datetime.now(BJ)
        live = (now.hour * 100 + now.minute) >= 925      # 9:25 后视为已有开盘价

    print('昨日:', yday, '今日:', tday, '实时模式:', live)
    A = analyze(yday, tday, live)

    if not A:
        msg = '【昨日涨停开盘监控】%s 数据获取失败\n昨日涨停池为空或行情接口异常，请检查。' % tday
        print(msg)
        if not no_push:
            print('推送:', push('涨停开盘监控-失败', msg)[0])
        sys.exit(1)

    txt = make_text(A)
    print(txt)

    # 开盘速览（开盘涨停股 + 板块开盘涨幅）
    D = None
    try:
        D = fetch_open_board(tday)
        print('开盘速览：竞价封板 %d 只（当日涨停池 %d 只），行业 %d 个，板块 %d 个'
              % (len(D['open_limit']), D.get('pool_n', 0), len(D['hy_gap']), len(D['sec'])))
    except Exception as e:
        print('开盘速览数据获取失败:', str(e)[:100])

    # 生成完整报告并拿到 Pages 链接（workflow 会把它提交到仓库）
    link1, link2 = publish_pages(A, D)
    if link1:
        txt = txt + '\n\n① 完整明细（%d 只全列）：\n%s' % (A['n'], link1)
    if link2:
        txt = txt + '\n② 开盘速览（开盘涨停 %d 只 + 板块开盘涨幅）：\n%s' % (len(D['open_limit']), link2)
    if link1 or link2:
        print('报告链接:', link1, link2)

    if no_push:
        print('\n[--no-push] 已跳过推送')
        return
    # 主题带关键数字，手机锁屏就能看到结论
    subject = '昨日涨停开盘 %s｜平均%+.2f%% 高开%d只' % (A['tday'], A['avg'], A['hi'])
    desc, hit = push(subject, txt, make_mail_html(A))
    print('推送:', desc)
    if not hit:
        print('!! 所有渠道推送失败，请检查邮箱授权码 / token')
        sys.exit(1)

if __name__ == '__main__':
    main()
