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
import re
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

def _get(url, retry=3, timeout=20, headers=None):
    for i in range(retry):
        try:
            req = urllib.request.Request(url, headers=headers or HDR)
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
_CAL = {'days': set(), 'at': 0.0}


class CalUnavailable(Exception):
    """交易日历取不到（所有源都失败，或取到的数据过期）"""
    pass


def _cal_sources(days):
    """依次尝试多个数据源取上证日K日期，返回 [(源名, 日期集合), ...]"""
    out = []
    # 1. 东财（首选，最快）
    try:
        raw = _get('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=1.000001'
                   '&fields1=f1,f2&fields2=f51&klt=101&fqt=1&lmt=%d' % days,
                   retry=2, timeout=10)
        if raw:
            ks = (json.loads(raw).get('data') or {}).get('klines') or []
            got = {k.split(',')[0].replace('-', '') for k in ks if k}
            if got:
                out.append(('东财', got))
    except Exception as e:
        print('  东财日历失败:', str(e)[:60])
    # 2. 腾讯
    try:
        raw = _get('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
                   '?param=sh000001,day,,,%d,qfq' % days, retry=2, timeout=10)
        if raw:
            node = (json.loads(raw).get('data') or {}).get('sh000001') or {}
            ks = node.get('qfqday') or node.get('day') or []
            got = {str(k[0]).replace('-', '') for k in ks if k}
            if got:
                out.append(('腾讯', got))
    except Exception as e:
        print('  腾讯日历失败:', str(e)[:60])
    # 3. 新浪
    try:
        raw = _get('https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
                   'CN_MarketData.getKLineData?symbol=sh000001&scale=240&ma=no&datalen=%d' % days,
                   retry=2, timeout=10,
                   headers={'User-Agent': HDR['User-Agent'],
                            'Referer': 'https://finance.sina.com.cn/'})
        if raw:
            got = {str(d['day']).replace('-', '') for d in json.loads(raw) if d.get('day')}
            if got:
                out.append(('新浪', got))
    except Exception as e:
        print('  新浪日历失败:', str(e)[:60])
    return out


def _calendar(days=60):
    """交易日集合：多源兜底 + 新鲜度校验。
    任一源可用即采用；全部失败或数据过期则抛 CalUnavailable ——
    绝不把「取不到数据」当成「今天休市」，那是过去静默跳过、错推旧数据的根源。
    原先 prev_trading_day 在长假期间会连发 8~12 个单日请求，这里一次拿够。"""
    if _CAL['days'] and time.time() - _CAL['at'] < 1800:
        return _CAL['days']
    # 长假最多连休 9 天，日历最新日期必须落在这条线之后，否则视为残缺
    fresh_after = (datetime.now(BJ) - timedelta(days=12)).strftime('%Y%m%d')
    tried = []
    for name, got in _cal_sources(days):
        newest = max(got)
        tried.append('%s %d天(最新%s)' % (name, len(got), newest))
        if newest < fresh_after:
            print('  日历过期，丢弃:', tried[-1])
            continue
        _CAL['days'] = got
        _CAL['at'] = time.time()
        print('交易日历来源:', tried[-1])
        return got
    raise CalUnavailable('三个源都不可用或数据过期: %s' % ('; '.join(tried) or '全部请求失败'))


def is_trading_day(d):
    return d in _calendar()


def prev_trading_day(d):
    x = datetime.strptime(d, '%Y%m%d')
    cal = _calendar()
    for _ in range(40):
        x -= timedelta(days=1)
        k = x.strftime('%Y%m%d')
        if k in cal:
            return k
    return None


def latest_trading_day():
    d = datetime.now(BJ)
    cal = _calendar()
    for i in range(40):
        k = (d - timedelta(days=i)).strftime('%Y%m%d')
        if k in cal:
            return k
    return None

def today_bj():
    return datetime.now(BJ).strftime('%Y%m%d')

# ---------------- 数据 ----------------
_POOL_STATE = {'date': '', 'tc': 0, 'got': 0}


def limitup_pool(date):
    """昨日涨停池。东财单页上限 200，全部取完后按接口自报的 tc 校验完整性，
    取不全就整轮重试 —— 旧版拿到半截池子也当完整用，会静默产出残缺报告。"""
    items, tc = [], 0
    for attempt in range(3):
        items, seen = [], set()
        for page in range(0, 8):
            url = ('https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989'
                   '&dpt=wz.ztzt&Pageindex=%d&pagesize=200&sort=fbt%%3Aasc&date=%s' % (page, date))
            raw = _get(url, retry=2, timeout=15)
            if not raw:
                print('  涨停池第 %d 页请求失败，重试整轮' % page)
                break
            try:
                data = json.loads(raw).get('data')
            except Exception:
                print('  涨停池第 %d 页解析失败，重试整轮' % page)
                break
            if not data or not data.get('pool'):
                break
            tc = data.get('tc') or tc
            new = 0
            for it in data['pool']:
                if it['c'] in seen:
                    continue
                seen.add(it['c']); items.append(it); new += 1
            if new == 0 or (tc and len(items) >= tc):
                break
            time.sleep(0.1)
        if tc and len(items) >= tc:
            break
        print('  涨停池不完整: %d/%d（第 %d 轮）' % (len(items), tc, attempt + 1))
        time.sleep(0.6)
    if tc and len(items) < tc:
        print('!! 涨停池最终仍不完整: %d/%d' % (len(items), tc))
    _POOL_STATE.update({'date': date, 'tc': tc, 'got': len(items)})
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
def _rows_from_kline(pool, tday):
    """用日K（开盘价）+ 前一交易日收盘价拼出开盘涨幅；不依赖实时行情接口。"""
    codes = [x['c'] for x in pool]
    with ThreadPoolExecutor(max_workers=8) as ex:
        kl = dict(zip(codes, ex.map(lambda c: kline_day(c, tday), codes)))
        pcs = dict(zip(codes, ex.map(lambda c: prev_close(c, tday), codes)))
    rows = []
    for it in pool:
        c = it['c']; k = kl.get(c); pc = pcs.get(c)
        if not k or not pc: continue
        rows.append({'c': c, 'n': it['n'], 'b': board(c), 'lbc': it.get('lbc') or 1,
                     'open': k['open'], 'prev': pc, 'gap': (k['open']/pc-1)*100, 'pct': k['pct']})
    return rows


def analyze(yday, tday, live):
    pool = limitup_pool(yday)
    if not pool: return None
    codes = [x['c'] for x in pool]

    rows = []
    src = '实时行情' if live else '日K'
    if live:
        q = realtime_quotes(codes)
        for it in pool:
            c = it['c']; r = q.get(c)
            if not r or r.get('open') in (None, '-') or not r.get('prev'): continue
            gap = (r['open']/r['prev']-1)*100
            rows.append({'c': c, 'n': it['n'], 'b': board(c), 'lbc': it.get('lbc') or 1,
                         'open': r['open'], 'prev': r['prev'], 'gap': gap, 'pct': r.get('pct')})
        # 2026-12-29：延迟补跑时 GitHub runner 的东财实时行情（push2 ulist）偶发返回空，
        # 旧逻辑直接 rows=[] → analyze 返回 None → 「数据获取失败」exit 1，docs 一页不出。
        # 实时行情覆盖不足 60% 时改用日K（开盘价来自日K，与实时口径一致）兜底。
        need = max(1, int(len(pool) * 0.6))
        if len(rows) < need:
            live_n = len(rows)
            print('!! 实时行情只覆盖 %d/%d 只（<60%%），改用日K兜底' % (live_n, len(pool)))
            krows = _rows_from_kline(pool, tday)
            if len(krows) > live_n:
                rows = krows
                src = '日K兜底'
                print('   日K兜底得到 %d/%d 只' % (len(rows), len(pool)))
    else:
        rows = _rows_from_kline(pool, tday)
    if not rows: return None

    gaps = sorted(r['gap'] for r in rows)
    n = len(gaps)
    lbg = defaultdict(list)
    for r in rows:
        k = '首板' if r['lbc'] == 1 else ('2板' if r['lbc'] == 2 else '3板+')
        lbg[k].append(r['gap'])
    rows.sort(key=lambda x: -x['gap'])
    return {'yday': yday, 'tday': tday, 'n': n, 'pool_n': len(pool),
            'avg': sum(gaps)/n, 'median': gaps[n//2],
            'hi': sum(1 for g in gaps if g >= 1), 'lo': sum(1 for g in gaps if g < 0),
            'strong': sum(1 for g in gaps if g >= 4),
            'rows': rows, 'src': src, 'fallback': (src == '日K兜底'),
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


def _with_banner(h, note):
    if not note:
        return h
    import html as _html
    bar = ('<div style="max-width:1120px;margin:12px auto 0;padding:12px 16px;background:#fff8f0;'
           'border:1px solid #f0d9a8;border-left:4px solid #d95a0f;border-radius:8px;'
           'font-size:13px;color:#7a4b00;line-height:1.7;"><b>⚠ 非早盘实时数据提示：</b>%s</div>'
           ) % _html.escape(note)
    if '<body>' in h:
        return h.replace('<body>', '<body>' + bar, 1)
    return re.sub(r'(<body[^>]*>)', lambda m: m.group(1) + bar, h, count=1)


def publish_pages(A, D=None, run_note=''):
    """写入三个页面，返回 (昨日涨停开盘, 开盘速览, 开盘前热点) 三个链接"""
    link1 = link2 = link3 = ''
    try:
        root = os.path.dirname(os.path.abspath(__file__))
        docs = os.path.join(root, 'docs')
        os.makedirs(docs, exist_ok=True)

        html = _with_banner(make_report_html(A), run_note)
        fn = A['tday'] + '.html'
        open(os.path.join(docs, fn), 'w', encoding='utf-8').write(html)
        open(os.path.join(docs, 'index.html'), 'w', encoding='utf-8').write(html)
        print('① 昨日涨停开盘 → docs/%s' % fn)

        ofn = nfn = None
        # 非早盘补跑且竞价数据为空（盘后接口无法还原集合竞价）：保留已存在的 _open.html 不覆盖
        ofn_path = os.path.join(docs, A['tday'] + '_open.html')
        skip_open = bool(run_note and D and not (D.get('open_limit') or []) and os.path.exists(ofn_path))
        if skip_open:
            print('② 非早盘补跑竞价数据为空，保留已有 %s 不覆盖' % (A['tday'] + '_open.html'))
        if D and not skip_open:
            ofn = A['tday'] + '_open.html'
            open(os.path.join(docs, ofn), 'w', encoding='utf-8').write(_with_banner(make_open_html(D, A['yday'], A['tday']), run_note))
            print('② 开盘速览 → docs/%s（竞价封板 %d 只）' % (ofn, len(D['open_limit'])))

        try:
            gl, news = fetch_global(), fetch_news(20)
            nfn = A['tday'] + '_news.html'
            open(os.path.join(docs, nfn), 'w', encoding='utf-8').write(_with_banner(make_news_html(gl, news, A['tday']), run_note))
            print('③ 开盘前热点 → docs/%s（外盘 %d 个，快讯 %d 条）' % (nfn, len(gl), len(news)))
        except Exception as e:
            print('开盘前热点生成失败:', str(e)[:100])

        # 清理过期报告：按日期前缀分组，只留最近 45 个交易日
        try:
            dates = sorted({f[:8] for f in os.listdir(docs)
                            if len(f) > 8 and f[:8].isdigit() and f.endswith('.html')})
            for d0 in dates[:-45]:
                for f in [x for x in os.listdir(docs) if x.startswith(d0)]:
                    try:
                        os.remove(os.path.join(docs, f))
                    except OSError:
                        pass
            if len(dates) > 45:
                print('已清理过期报告 %d 个交易日' % (len(dates) - 45))
        except Exception as e:
            print('清理过期报告失败:', str(e)[:80])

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
            if ofn: link2 = base + ofn
            if nfn: link3 = base + nfn
    except Exception as e:
        print('发布报告失败:', str(e)[:100])
    return link1, link2, link3


# ---------------- 开盘速览：开盘涨停股 + 板块开盘涨幅 ----------------
def _open_limit_ratio(o, pc):
    """开盘价是否等于某一档理论涨停价。返回命中的档位，未命中返回 None。
    不依赖 ST 标识判断——低价股四舍五入后涨幅会偏离名义值，用价格比对最准。"""
    if not pc or pc <= 0: return None
    for r in (0.05, 0.10, 0.20, 0.30):
        if abs(o - round(pc * (1 + r), 2)) < 0.005:
            return r
    return None

def fetch_openboard(tday):
    """开盘速览数据。
    开盘涨停的判定（全市场扫描，含开板个股）：
      ① 开盘价 == 当日最高价（开盘即涨停时，盘中不可能出现更高价）
      ② 且开盘价精确等于某一档理论涨停价（5/10/20/30%）
    两个条件同时满足，误判率极低。另外用涨停池补充「是否最终封住、封板时间、连板数」。"""
    FS = 'm:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048'
    FIELDS = 'f2,f12,f14,f15,f17,f18,f100'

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

    # 涨停池：用于标注「最终是否封住」「封板时间」「连板数」
    pool = {it['c']: it for it in limitup_pool(tday)}

    gaps, open_limit = {}, []
    for r in rows:
        c, nm = r.get('f12'), r.get('f14')
        o, pc, hi = r.get('f17'), r.get('f18'), r.get('f15')
        hy = (r.get('f100') or '').strip()
        if not c or not isinstance(o, (int, float)) or not isinstance(pc, (int, float)) or pc <= 0:
            continue
        gap = (o / pc - 1) * 100
        if hy:
            gaps.setdefault(hy, []).append(gap)

        if not isinstance(hi, (int, float)): continue
        if abs(o - hi) > 0.005:            # 条件①：开盘即当日最高
            continue
        hit_ratio = None
        for rt in (0.05, 0.10, 0.20, 0.30):
            if abs(o - round(pc * (1 + rt), 2)) < 0.005:
                hit_ratio = rt; break
        if hit_ratio is None:              # 条件②：开盘价精确等于某档涨停价
            continue

        it = pool.get(c)
        last = r.get('f2')
        limit_price = round(pc * (1 + hit_ratio), 2)
        # 是否收盘仍封住：直接比价格，不依赖涨停池（池子不收 ST 等特殊标的）
        held = isinstance(last, (int, float)) and abs(last - limit_price) < 0.005
        open_limit.append({
            'c': c, 'n': nm, 'b': board(c), 'hy': hy,
            'open': o, 'prev': pc, 'gap': gap, 'lim_pct': round(hit_ratio * 100),
            'last': last,
            'held': held,                                            # 收盘是否仍在涨停价
            'fbt': ('%s:%s' % (str(it.get('fbt')).zfill(6)[:2], str(it.get('fbt')).zfill(6)[2:4])) if it and it.get('fbt') else '',
            'lbc': (it.get('lbc') or 1) if it else 1,
            'pct': ((last / pc - 1) * 100) if isinstance(last, (int, float)) else None,
        })

    # 排序：最终封住的优先，其次连板高的、涨幅大的
    open_limit.sort(key=lambda x: (not x['held'], -x['lbc'], -(x['gap'] or 0)))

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
            'total': sum(len(v) for v in gaps.values()), 'pool_n': len(pool)}

def make_open_html(D, yday, tday):
    def c(v): return '#cf222e' if v >= 0 else '#1a7f37'
    def sg(v): return '%+.2f%%' % v

    ol = D['open_limit']
    held_n = sum(1 for r in ol if r.get('held'))
    ol_rows = ''.join(
      '<tr><td class="m">%s</td><td><b>%s</b></td><td class="dim">%s</td><td class="dim">%s</td>'
      '<td class="n">%d%%</td><td class="n">%d板</td><td class="n dim">%s</td>'
      '<td class="n">%s</td><td class="n" style="color:%s">%s</td></tr>' % (
        r['c'], r['n'], r['b'], r['hy'], r['lim_pct'], r['lbc'] or 1,
        r['fbt'] or '—',
        ('<span style="color:#1a7f37;font-weight:700">封住</span>' if r['held']
         else '<span style="color:#9a6700;font-weight:700">开板</span>'),
        '#cf222e' if (r.get('pct') or 0) >= 0 else '#1a7f37',
        sg(r['pct']) if r.get('pct') is not None else '—')
      for r in ol) or '<tr><td colspan="9" class="dim" style="text-align:center;padding:16px">今日无开盘即涨停的个股</td></tr>'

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
  <h2>开盘即涨停 <span class="cnt">开盘价即涨停价，共 __OLN__ 只（其中 __HELD__ 只收盘仍封住）</span></h2>
  <div class="tw"><table><thead><tr><th>代码</th><th>名称</th><th>市场</th><th>行业</th>
  <th class="n">涨停幅度</th><th class="n">连板</th><th class="n">封板时间</th><th class="n">状态</th><th class="n">当日涨跌</th></tr></thead>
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
              .replace('__OLN__', str(len(ol))).replace('__HELD__', str(held_n)) \
              .replace('__OLROWS__', ol_rows) \
              .replace('__SECROWS__', sec_rows).replace('__HYROWS__', hy_rows) \
              .replace('__GEN__', datetime.now(BJ).strftime('%Y-%m-%d %H:%M'))


# ---------------- 开盘前热点：外盘 + 财联社/东财快讯 ----------------
HIGH_KW = ['国常会', '国务院', '降准', '降息', '证监会', '央行', '财政部', '发改委',
           '关税', '美联储', '议息', '重组', '并购', '中标', '订单', '涨价', '停牌',
           '复牌', '回购', '增持', '减持', '业绩预告', 'IPO', '退市', '监管']

def fetch_global():
    """隔夜外盘指数"""
    u = ('https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2'
         '&secids=100.DJIA,100.NDX,100.SPX,100.HSI,100.N225&fields=f2,f3,f12,f14')
    raw = _get(u, timeout=12)
    out = []
    if raw:
        try:
            for it in (json.loads(raw).get('data') or {}).get('diff') or []:
                out.append({'n': it.get('f14'), 'p': it.get('f2'), 'pct': it.get('f3')})
        except Exception:
            pass
    return out

def fetch_news(limit=20):
    """东财 7×24 快讯（JSONP）"""
    raw = _get('https://newsapi.eastmoney.com/kuaixun/v1/getlist_102_ajaxResult_50_1_.html', timeout=15)
    if not raw or '=' not in raw:
        return []
    try:
        js = json.loads(raw.split('=', 1)[1].rstrip(';').strip())
        lst = js.get('LivesList') or []
    except Exception:
        return []
    out = []
    for it in lst[:limit]:
        title = (it.get('title') or '').strip()
        if not title: continue
        out.append({'t': (it.get('showtime') or '')[11:16],
                    'title': title,
                    'url': it.get('url_w') or '',
                    'hot': any(k in title for k in HIGH_KW),
                    'date': (it.get('showtime') or '')[:10]})
    return out

def make_news_html(gl, news, tday):
    def c(v): return '#cf222e' if v >= 0 else '#1a7f37'
    def sg(v): return '%+.2f%%' % v

    gl_cards = ''.join(
      '<td style="padding:9px 6px;text-align:center;background:#fafbfc;border-radius:8px;width:19%%">'
      '<div style="font-size:11px;color:#59636e">%s</div>'
      '<div style="font-size:15px;font-weight:800;color:%s">%s</div>'
      '<div style="font-size:11px;font-weight:700;color:%s">%s</div></td>'
      % (g['n'], c(g.get('pct') or 0), ('%.2f' % g['p']) if g.get('p') else '-',
         c(g.get('pct') or 0), sg(g.get('pct') or 0))
      for g in gl) if gl else '<td style="padding:12px;color:#8b949e;font-size:12px">外盘数据暂不可用</td>'

    dz = []
    for x in news:
        mark = ('<span style="display:inline-block;background:#fdf0ee;color:#cf222e;font-size:10px;'
                'font-weight:700;padding:1px 5px;border-radius:3px;margin-right:6px">重点</span>') if x['hot'] else ''
        link = ('<a href="%s" style="color:#1f2328;text-decoration:none">%s</a>' % (x['url'], x['title'])) \
               if x['url'] else x['title']
        dz.append(
          '<tr><td style="padding:7px 9px;font-size:11.5px;color:#8b949e;white-space:nowrap;'
          'border-bottom:1px solid #eef1f4;vertical-align:top">%s</td>'
          '<td style="padding:7px 9px;font-size:12.5px;line-height:1.6;border-bottom:1px solid #eef1f4">%s%s</td></tr>'
          % (x['t'], mark, link))
    news_rows = ''.join(dz) or ('<tr><td colspan="2" style="padding:16px;text-align:center;'
                                'color:#8b949e;font-size:12px">暂无快讯</td></tr>')

    return '''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>开盘前热点 __TDAY__</title>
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
table{width:100%;border-collapse:collapse;background:var(--panel)}
.note{background:#fffdf5;border:1px solid #e8dfb8;border-left:4px solid #9a6700;border-radius:8px;
padding:11px 14px;margin:14px 0;font-size:12px;line-height:1.8}
footer{margin-top:22px;padding-top:13px;border-top:1px solid var(--line);font-size:11px;color:var(--sub);line-height:1.7}
</style></head><body><div class="wrap">
<h1>开盘前热点</h1>
<div class="sub">__TDAY__ · 隔夜外盘与最新快讯（含开盘前消息）</div>

<div class="card">
  <h2>隔夜外盘 <span class="cnt">对 A 股开盘情绪有直接影响</span></h2>
  <table cellpadding="0" cellspacing="0" style="border-collapse:separate;border-spacing:6px 0"><tr>__GLOBAL__</tr></table>
</div>

<div class="card">
  <h2>最新快讯 <span class="cnt">标「重点」的含政策/资金/订单类关键词</span></h2>
  <table><tbody>__NEWS__</tbody></table>
</div>

<div class="note"><b>怎么用：</b>外盘大涨 + 早间政策类快讯 → 开盘情绪偏强，昨日涨停股溢价通常更高。
外盘大跌（尤其纳指、费半）→ 科技股承压，昨日高位连板要警惕低开。
快讯里的「订单/中标/涨价/重组」直接对应个股，可在开盘前挂单；「降准降息/国常会」这类影响的是全市场情绪。</div>

<footer>数据源：东方财富快讯与全球行情接口 ｜ 生成时间 __GEN__<br>
快讯为平台自动发布，未经人工核实；不构成投资建议</footer>
</div></body></html>'''.replace('__TDAY__', tday) \
   .replace('__GLOBAL__', gl_cards).replace('__NEWS__', news_rows) \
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
    try:
        if force:
            tday = latest_trading_day()
            if not tday:
                print('!! 找不到最近交易日'); sys.exit(1)
            yday = prev_trading_day(tday)
            live = False
            print('[--force] 强制测试模式：%s 涨停 → %s 开盘（历史数据）' % (yday, tday))
        else:
            today = today_bj()
            td = is_trading_day(today)
            print('北京日期:', today, '交易日:', td)
            if not td:
                print('今天不是交易日，跳过（不推送）')
                print('   想现在测试可加 --force 参数')
                return
            tday = today
            yday = prev_trading_day(today)
            now = datetime.now(BJ)
            live = (now.hour * 100 + now.minute) >= 925      # 9:25 后视为已有开盘价
    except CalUnavailable as e:
        msg = ('【涨停监控·数据源异常】\n交易日历取不到，本次无法判断交易日，已中止。\n'
               '注意：这不是"今天休市"，是数据源（东财/腾讯/新浪）都不可用。\n%s' % str(e)[:300])
        print(msg)
        if not no_push:
            print('推送:', push('涨停监控-数据源异常', msg)[0])
        sys.exit(2)

    print('昨日:', yday, '今日:', tday, '实时模式:', live)
    A = analyze(yday, tday, live)

    if not A:
        msg = '【昨日涨停开盘监控】%s 数据获取失败\n昨日涨停池为空或行情接口异常，请检查。' % tday
        print(msg)
        if not no_push:
            print('推送:', push('涨停开盘监控-失败', msg)[0])
        sys.exit(1)

    # 合理性校验：上一交易日离得太远、或样本数离谱 → 数据不可信，只告警不推正文
    try:
        gap_days = (datetime.strptime(tday, '%Y%m%d') - datetime.strptime(yday, '%Y%m%d')).days
    except Exception:
        gap_days = 99
    # 弱市涨停基数小（如 24 只）属正常行情，不能按固定 <30 误杀；
    # 真正异常是日期跨度过大、样本近零（<5）或有效行情覆盖率不足涨停池 60%。
    if gap_days > 12 or A['n'] < 5 or (A.get('pool_n') and A['n'] < A['pool_n'] * 0.6):
        msg = ('【涨停监控·数据异常已拦截】\n%s 任务已中止，未推送正文。\n'
               '上一交易日 %s 距今 %d 个自然日，有效样本 %d/%d 只（覆盖率不足60%%或不足5只）。\n'
               '疑似交易日历残缺或行情接口异常，请检查东财/腾讯/新浪接口。'
               % (tday, yday, gap_days, A['n'], A.get('pool_n') or 0))
        print(msg)
        if not no_push:
            print('推送:', push('涨停监控-数据异常', msg)[0])
        sys.exit(3)

    txt = make_text(A)
    now_bj = datetime.now(BJ)
    hm_bj = now_bj.hour * 100 + now_bj.minute
    run_note = ''
    if not (925 <= hm_bj <= 1000):
        run_note = ('本页/本条推送生成于北京时间 %s（非 09:25–10:00 早盘窗口，属 GitHub 延迟或手动补跑）。'
                    '开盘涨幅仍为真实开盘价，但「最新涨幅」及涨停封单相关统计为生成时刻/收盘快照，'
                    '不代表早盘竞价与开盘强度，早盘结论请以云函数定时推送为准。' % now_bj.strftime('%Y-%m-%d %H:%M'))
        txt = '⚠️ ' + run_note + '\n\n' + txt
    # 2026-12-29：实时行情为空时已改用日K兜底（analyze 里回退），在正文与页面横幅顶部说明，避免误读为实时快照
    if A.get('fallback'):
        fb_note = ('本次实时行情接口返回为空（覆盖不足 60%），开盘价/昨收改用日K历史数据兜底；'
                   '开盘价=当日开盘价、昨收=前一交易日收盘价，口径与实时一致。')
        txt = '⚠️ ' + fb_note + '\n\n' + txt
        run_note = (run_note + ' ' + fb_note) if run_note else fb_note
        print('!! 已使用日K兜底：' + fb_note)
    # 数据完整性提示：池子或行情取不全时，在正文顶部明示，避免把残缺样本当结论
    warn = []
    if _POOL_STATE['tc'] and _POOL_STATE['got'] < _POOL_STATE['tc'] * 0.95:
        warn.append('涨停池只取到 %d/%d 只' % (_POOL_STATE['got'], _POOL_STATE['tc']))
    if A.get('pool_n') and A['n'] < A['pool_n'] * 0.9:
        warn.append('行情只覆盖 %d/%d 只' % (A['n'], A['pool_n']))
    if warn:
        txt = '⚠️ 数据不完整：%s，以下结论仅供参考\n\n%s' % ('；'.join(warn), txt)
        print('!! 数据不完整:', '；'.join(warn))
    print(txt)

    # 开盘速览（开盘涨停股 + 板块开盘涨幅）
    D = None
    try:
        D = fetch_openboard(tday)
        print('开盘速览：竞价封板 %d 只（当日涨停池 %d 只），行业 %d 个，板块 %d 个'
              % (len(D['open_limit']), D.get('pool_n', 0), len(D['hy_gap']), len(D['sec'])))
    except Exception as e:
        print('开盘速览数据获取失败:', str(e)[:100])

    # 生成三个页面并拿到 Pages 链接（workflow 会提交到仓库）
    link1, link2, link3 = publish_pages(A, D, run_note=run_note)
    if link1:
        txt = txt + '\n\n① 完整明细（%d 只全列）：\n%s' % (A['n'], link1)
    if link2 and D:
        txt = txt + '\n② 开盘速览（竞价封板 %d 只 + 板块开盘涨幅）：\n%s' % (len(D['open_limit']), link2)
    if link3:
        txt = txt + '\n③ 开盘前热点（外盘 + 快讯）：\n%s' % link3
    if link1 or link2 or link3:
        print('报告链接:', link1, link2, link3)

    if no_push:
        print('\n[--no-push] 已跳过推送')
        return
    # 主题带关键数字，手机锁屏就能看到结论
    subject = '%s昨日涨停开盘 %s｜平均%+.2f%% 高开%d只' % (
        '⚠️ 数据不完整｜' if warn else '', A['tday'], A['avg'], A['hi'])
    desc, hit = push(subject, txt, make_mail_html(A))
    print('推送:', desc)
    if not hit:
        print('!! 所有渠道推送失败，请检查邮箱授权码 / token')
        sys.exit(1)

if __name__ == '__main__':
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        print(tb)
        # 主流程崩溃时也发一条，避免「没收到消息却不知道挂了」
        if '--no-push' not in sys.argv:
            try:
                d, _ = push('涨停监控-异常退出', '脚本崩溃：%s\n\n%s' % (str(e)[:200], tb[-800:]))
                print('异常通知:', d)
            except Exception as pe:
                print('异常通知也发送失败:', str(pe)[:120])
        sys.exit(1)
