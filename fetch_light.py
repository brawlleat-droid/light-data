# -*- coding: utf-8 -*-
"""fetch_light.py — збирає графіки відключень для всіх 12 черг (1.1 … 6.2) з API Тернопільобленерго
й зберігає їх в один файл light_snapshot.json. Запускається GitHub Actions за розкладом (див. light.yml);
бот на PythonAnywhere читає цей файл з raw.githubusercontent.com (змінна LIGHT_SNAPSHOT_URL).

Якщо звернутися до API не вдалося (жодна черга) — скрипт завершується з помилкою й НЕ перезаписує старий файл.
Якщо не вдалося лише деякі черги — для них лишаються попередні дані з файлу."""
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
# «Еталонна» адреса: сайт додає її до запиту (параметр time і заголовок x-debug-key). Спершу пробуємо без неї.
CITY = os.environ.get('LIGHT_CITY_ID', '1')
STREET = os.environ.get('LIGHT_STREET_ID', '24')
BUILDING = os.environ.get('LIGHT_BUILDING', '37-Б')
GROUPS = [f"{a}.{b}" for a in range(1, 7) for b in (1, 2)]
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


def request(grp, params_base, with_addr):
    params = dict(params_base, **{'group[]': grp})
    headers = dict(HEADERS)
    if with_addr:
        params['time'] = f"{CITY}{STREET}{BUILDING}"
        headers['x-debug-key'] = base64.b64encode(f"{CITY}/{STREET}/{BUILDING}".encode('utf-8')).decode('ascii')
    r = requests.get(f"{API}/a_gpv_g", params=params, headers=headers, timeout=25)
    r.raise_for_status()
    out = []
    for m in members(r.json()):
        dj = m.get('dataJson')
        blk = dj.get(grp) if isinstance(dj, dict) else None
        times = blk.get('times') if isinstance(blk, dict) else None
        if isinstance(times, dict):
            out.append({'date': str(m.get('dateGraph'))[:10], 'created': m.get('dateCreate'), 'times': times})
    return sorted(out, key=lambda x: x['date'])


def main():
    today = datetime.now(ZoneInfo('Europe/Kyiv')).date()
    params = {'after': f"{(today - timedelta(days=1)).isoformat()}T12:00:00+00:00",
              'before': f"{(today + timedelta(days=2)).isoformat()}T00:00:00+00:00"}
    try:
        old = json.load(open(OUT, encoding='utf-8')).get('groups', {})
    except Exception:
        old = {}
    groups, ok, use_addr = {}, 0, False
    for g in GROUPS:
        days, err = None, None
        for with_addr in ((use_addr,) if use_addr else (False, True)):
            try:
                days = request(g, params, with_addr)
            except Exception as e:
                err = e
                days = None
                continue
            if days:
                use_addr = with_addr
                break
        if days is None:                                  # обидві спроби — помилка запиту
            print(f"{g}: ПОМИЛКА {err} — лишаю попередні дані", flush=True)
            groups[g] = old.get(g, [])
        else:
            ok += 1
            groups[g] = days
            print(f"{g}: днів {len(days)} ({'з адресою' if use_addr else 'без адреси'})", flush=True)
        time.sleep(0.4)
    if ok == 0:
        print("Жодну чергу не вдалося отримати — файл не змінено.", file=sys.stderr)
        sys.exit(1)
    snap = {'generated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'groups': groups}
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(snap, f, ensure_ascii=False, separators=(',', ':'))
    print(f"Готово: {ok}/{len(GROUPS)} черг, {snap['generated']}")


if __name__ == '__main__':
    main()
