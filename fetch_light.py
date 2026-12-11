# -*- coding: utf-8 -*-
"""fetch_light.py — збирає графіки відключень для всіх 12 черг (1.1 … 6.2) з API Тернопільобленерго
й зберігає їх в один файл light_snapshot.json. Запускається GitHub Actions за розкладом (див. light.yml);
бот на PythonAnywhere читає цей файл з raw.githubusercontent.com (змінна LIGHT_SNAPSHOT_URL).

v2: порожня відповідь API більше НЕ вважається успіхом і НЕ затирає старі дані; у лог виводиться діагностика
(статус, розмір, ключі відповіді); пробуються запасні варіанти запиту (без фільтра черги, ширше вікно дат).
Якщо жодна черга не отримала даних — скрипт завершується з помилкою (прогін у GitHub буде червоним)."""
import base64
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

API = os.environ.get('LIGHT_API', 'https://api-poweron.toe.com.ua/api').rstrip('/')
OUT = os.environ.get('LIGHT_OUT', 'light_snapshot.json')
CITY = os.environ.get('LIGHT_CITY_ID', '1')
STREET = os.environ.get('LIGHT_STREET_ID', '24')
BUILDING = os.environ.get('LIGHT_BUILDING', '37-Б')
GROUPS = [f"{a}.{b}" for a in range(1, 7) for b in (1, 2)]
KYIV = ZoneInfo('Europe/Kyiv')
HEADERS = {
    'Accept': 'application/json, text/plain, */*',
    'Origin': 'https://poweron.toe.com.ua',
    'Referer': 'https://poweron.toe.com.ua/',
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
                  'Chrome/158.0.0.0 Safari/537.36',
}


def members(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ('hydra:member', 'member', 'data', 'items', 'results'):
            if isinstance(data.get(k), list):
                return data[k]
    return []


def kyiv_date(s):
    """'2026-12-11' → як є; '2026-12-10T22:00:00Z' → 2026-12-11 (київська дата)."""
    s = str(s).strip()
    if len(s) > 10 and 'T' in s:
        try:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
            if dt.tzinfo:
                return dt.astimezone(KYIV).date().isoformat()
        except Exception:
            pass
    return s[:10]


def call(params, with_addr, grp=None, label=''):
    params = dict(params)
    headers = dict(HEADERS)
    if grp:
        params['group[]'] = grp
    if with_addr:
        params['time'] = f"{CITY}{STREET}{BUILDING}"
        headers['x-debug-key'] = base64.b64encode(f"{CITY}/{STREET}/{BUILDING}".encode('utf-8')).decode('ascii')
    r = requests.get(f"{API}/a_gpv_g", params=params, headers=headers, timeout=25)
    ms = []
    try:
        data = r.json()
    except Exception:
        data = None
    ms = members(data)
    top = list(data.keys())[:8] if isinstance(data, dict) else type(data).__name__
    print(f"[{label}] HTTP {r.status_code}, {len(r.content)} байт, записів: {len(ms)}, верхній рівень: {top}", flush=True)
    r.raise_for_status()
    return ms


def parse(ms, only_grp=None):
    """Записи API → {група: [{'date','created','times'}]}."""
    res = {}
    for m in ms:
        dj = m.get('dataJson') if isinstance(m, dict) else None
        if not isinstance(dj, dict):
            continue
        for g in ([only_grp] if only_grp else GROUPS):
            blk = dj.get(g)
            times = blk.get('times') if isinstance(blk, dict) else None
            if isinstance(times, dict):
                res.setdefault(g, []).append({'date': kyiv_date(m.get('dateGraph')),
                                              'created': m.get('dateCreate'), 'times': times})
    for g in res:
        res[g].sort(key=lambda x: x['date'])
    return res


def describe(ms):
    if not ms:
        return
    m0 = ms[0]
    print(f"   приклад запису: ключі={list(m0.keys())[:12]} dateGraph={m0.get('dateGraph')} "
          f"dataJson-ключі={list((m0.get('dataJson') or {}).keys())[:14] if isinstance(m0.get('dataJson'), dict) else type(m0.get('dataJson')).__name__}",
          flush=True)


def main():
    today = datetime.now(KYIV).date()
    win_std = {'after': f"{(today - timedelta(days=1)).isoformat()}T12:00:00+00:00",
               'before': f"{(today + timedelta(days=2)).isoformat()}T00:00:00+00:00"}
    win_wide = {'after': f"{(today - timedelta(days=3)).isoformat()}T00:00:00+00:00",
                'before': f"{(today + timedelta(days=4)).isoformat()}T00:00:00+00:00"}
    try:
        old = json.load(open(OUT, encoding='utf-8')).get('groups', {})
    except Exception:
        old = {}

    got = {}                                              # група → дні
    # 1) один запит без фільтра черги (всі групи в dataJson); потім запасні варіанти
    attempts = [('усі черги, вікно', win_std, False), ('усі черги, вікно, з адресою', win_std, True),
                ('усі черги, широке вікно', win_wide, False), ('усі черги, широке вікно, з адресою', win_wide, True)]
    for label, win, addr in attempts:
        try:
            ms = call(win, addr, None, label)
            describe(ms)
            got = parse(ms)
        except Exception as e:
            print(f"[{label}] ПОМИЛКА {e}", flush=True)
            continue
        if any(got.values()):
            print(f"   ✓ дані є для черг: {sorted(got)}", flush=True)
            break

    # 2) якщо не вийшло — по одній черзі (як раніше), але порожнє не рахуємо успіхом
    if not any(got.values()):
        print("Запит без фільтра черги даних не дав — пробую по одній черзі.", flush=True)
        for g in GROUPS:
            for win in (win_std, win_wide):
                for addr in (False, True):
                    try:
                        ms = call(win, addr, g, f"{g} {'addr' if addr else 'plain'}")
                        part = parse(ms, g)
                    except Exception as e:
                        print(f"   {g}: ПОМИЛКА {e}", flush=True)
                        continue
                    if part.get(g):
                        got[g] = part[g]
                        break
                if got.get(g):
                    break
            time.sleep(0.3)

    groups, ok = {}, 0
    for g in GROUPS:
        if got.get(g):
            groups[g] = got[g]
            ok += 1
        else:
            groups[g] = old.get(g, [])
            print(f"{g}: даних немає — лишаю попередні ({len(groups[g])} дн.)", flush=True)
    print(f"Черг з новими даними: {ok}/{len(GROUPS)}", flush=True)
    if ok == 0:
        print("API не віддало жодного графіка (порожні відповіді) — файл не змінено.", file=sys.stderr)
        sys.exit(1)
    snap = {'generated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'groups': groups}
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(snap, f, ensure_ascii=False, separators=(',', ':'))
    print(f"Готово: {ok}/{len(GROUPS)} черг, {snap['generated']}")


if __name__ == '__main__':
    main()
