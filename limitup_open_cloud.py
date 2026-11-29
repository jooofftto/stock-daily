# -*- coding: utf-8 -*-
"""
昨日涨停股 · 次日开盘监控（云端版 / GitHub Actions）
=====================================================
与本地版区别：
  1. 强制使用北京时间（GitHub runner 是 UTC，不处理会导致「今日」判断错一天）
  2. 无本地缓存，纯内存运行
  3. 结果推送到微信（PushPlus 或 Server酱），通过环境变量传 token
  4. 失败时也推送一条，避免「没收到消息却不知道挂了」

环境变量：
  PUSHPLUS_TOKEN     PushPlus 的 token（pushplus.plus 注册后获取）
  SERVERCHAN_KEY     Server酱 SendKey（可选，二选一）
  GITHUB_REPOSITORY  自动注入，用于生成报告链接（可选）
"""
import json, os, ssl, sys, time, urllib.request, urllib.parse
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

# ---------------- 推送 ----------------
def push(title, content):
    ok = []
    token = os.environ.get('PUSHPLUS_TOKEN', '').strip()
    if token:
        try:
            data = json.dumps({'token': token, 'title': title,
                               'content': content, 'template': 'txt'}).encode('utf-8')
            req = urllib.request.Request('https://www.pushplus.plus/send', data=data,
                                         headers={'Content-Type': 'application/json'})
            r = json.loads(urllib.request.urlopen(req, timeout=20, context=ctx).read().decode('utf-8'))
            ok.append('PushPlus:%s' % r.get('msg'))
        except Exception as e:
            ok.append('PushPlus失败:%s' % str(e)[:60])
    key = os.environ.get('SERVERCHAN_KEY', '').strip()
    if key:
        try:
            body = urllib.parse.urlencode({'title': title, 'desp': content}).encode('utf-8')
            req = urllib.request.Request('https://sctapi.ftqq.com/%s.send' % key, data=body)
            r = json.loads(urllib.request.urlopen(req, timeout=20, context=ctx).read().decode('utf-8'))
            ok.append('ServerChan:%s' % r.get('message'))
        except Exception as e:
            ok.append('ServerChan失败:%s' % str(e)[:60])
    if not ok:
        ok.append('未配置推送渠道（缺少 PUSHPLUS_TOKEN / SERVERCHAN_KEY）')
    return ' | '.join(ok)

# ---------------- main ----------------
def main():
    today = today_bj()
    print('北京日期:', today, '交易日:', is_trading_day(today))
    if not is_trading_day(today):
        print('今天不是交易日，跳过')
        return

    yday = prev_trading_day(today)
    now = datetime.now(BJ)
    live = (now.hour * 100 + now.minute) >= 925      # 9:25 后视为已有开盘价

    print('昨日:', yday, '今日:', today, '实时模式:', live)
    A = analyze(yday, today, live)

    if not A:
        msg = '【昨日涨停开盘监控】%s 数据获取失败\n昨日涨停池为空或行情接口异常，请检查。' % today
        print(msg); print(push('涨停开盘监控-失败', msg))
        sys.exit(1)

    txt = make_text(A)
    print(txt)
    print('推送:', push('昨日涨停开盘 %s' % today, txt))

if __name__ == '__main__':
    main()
