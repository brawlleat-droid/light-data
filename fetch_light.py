# -*- coding: utf-8 -*-
"""fetch_light.py v3 — збирає графіки відключень усіх 12 черг (1.1 … 6.2) з API Тернопільобленерго
і зберігає їх у light_snapshot.json (бот читає його через LIGHT_SNAPSHOT_URL).

Що змінилось у API: без адреси відповідь порожня, а з адресою приходить графік ЛИШЕ тієї черги, до якої належить
адреса, і ключ у dataJson має вигляд «4.2#Пд» (черга + «#» + суфікс). Тому:
  • ключі розбираються з відкиданням суфікса після «#»;
  • для кожної черги потрібна «еталонна» адреса: скрипт сам шукає по одній адресі для кожної черги
    (вулиці → будинки → building-groups) і зберігає їх у light_snapshot.json → 'addrs', тож наступні запуски швидкі;
  • порожня відповідь не затирає старі дані; якщо жодної черги не отримано — код виходу 1.
"""
import base64
import json
import os
import random
import re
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
DISCOVER_SEC = int(os.environ.get('LIGHT_DISCOVER_SEC', '120'))      # скільки секунд за запуск шукати адреси черг
GROUPS = [f"{a}.{b}" for a in range(1, 7) for b in (1, 2)]
KYIV = ZoneInfo('Europe/Kyiv')
HEADERS = {
    'Accept': 'application/json, text/plain, */*',
    'Origin': 'https://poweron.toe.com.ua',
    'Referer': 'https://poweron.toe.com.ua/',
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
                  'Chrome/158.0.0.0 Safari/537.36',
}
_KEY_RE = re.compile(r'^\s*(\d{1,2}\.\d{1,2})\s*(?:#.*)?$')
_NAME_KEYS = ('name', 'title', 'fullName', 'label', 'streetName', 'buildingName', 'text', 'value')


# ---------- розбір відповідей ----------
def members(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ('hydra:member', 'member', 'data', 'items', 'results'):
            if isinstance(data.get(k), list):
                return data[k]
    return []


def _name(it):
    if isinstance(it, str):
        return it.strip()
    if isinstance(it, (int, float)):
        return str(it)
    if isinstance(it, dict):
        for k in _NAME_KEYS:
            v = it.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for k, v in it.items():
            if isinstance(v, str) and v.strip() and not k.startswith('@') and not v.startswith('/'):
                return v.strip()
    return ''


def _walk_strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _walk_strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _walk_strings(v)


def groups_in(data):
    seen = []
    for s in _walk_strings(data):
        m = _KEY_RE.match(s)
        if m and m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def kyiv_date(s):
    s = str(s).strip()
    if len(s) > 10 and 'T' in s:
        try:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
            if dt.tzinfo:
                return dt.astimezone(KYIV).date().isoformat()
        except Exception:
            pass
    return s[:10]


def parse(ms):
    """Записи a_gpv_g → {черга: [{'date','created','times'}]}; ключ «4.2#Пд» → «4.2»."""
    res = {}
    for m in ms:
        dj = m.get('dataJson') if isinstance(m, dict) else None
        if not isinstance(dj, dict):
            continue
        for k, blk in dj.items():
            km = _KEY_RE.match(str(k))
            times = blk.get('times') if isinstance(blk, dict) else None
            if km and isinstance(times, dict):
                res.setdefault(km.group(1), []).append(
                    {'date': kyiv_date(m.get('dateGraph')), 'created': m.get('dateCreate'), 'times': times})
    for g in res:
        by_date = {}
        for d in res[g]:                                   # на одну дату — запис із найновішим «created»
            if d['date'] not in by_date or str(d['created']) > str(by_date[d['date']]['created']):
                by_date[d['date']] = d
        res[g] = sorted(by_date.values(), key=lambda x: x['date'])
    return res


# ---------- HTTP ----------
def api_get(path, params, addr=None, label='', timeout=25):
    headers = dict(HEADERS)
    params = dict(params)
    if addr:
        c, s, b = addr
        params['time'] = f"{c}{s}{b}"
        headers['x-debug-key'] = base64.b64encode(f"{c}/{s}/{b}".encode('utf-8')).decode('ascii')
    r = requests.get(f"{API}/{path}", params=params, headers=headers, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    if label:
        print(f"[{label}] HTTP {r.status_code}, {len(r.content)} байт, записів: {len(members(data))}", flush=True)
    return data


def fetch_addr(addr, win, label):
    """Графіки за адресою → {черга: дні}."""
    return parse(members(api_get('a_gpv_g', win, addr, label)))


# ---------- пошук еталонних адрес для черг ----------
def discover(known, cities_first):
    """Додає в known адреси для черг, яких ще немає. Обмежено часом DISCOVER_SEC (прогрес зберігається між запусками)."""
    t0 = time.time()
    missing = lambda: [g for g in GROUPS if g not in known]
    if not missing():
        return
    print(f"Шукаю адреси для черг: {missing()}", flush=True)
    errs = [0]

    def safe(path, params, what):
        try:
            return api_get(path, params, timeout=10)
        except Exception as e:
            errs[0] += 1
            if errs[0] <= 8:
                print(f"   ! {what}: {type(e).__name__}: {str(e)[:160]}", flush=True)
            return None

    city_ids = [str(c) for c in cities_first]
    calls = n_streets = n_names = 0
    for city in city_ids:
        data = safe('pw_streets', {'pagination': 'false', 'city.id': city}, f"вулиці міста {city}")
        streets = [(it.get('id'), _name(it)) for it in members(data)
                   if isinstance(it, dict) and it.get('id') is not None] if data is not None else []
        n_streets += len(streets)
        print(f"   місто {city}: вулиць {len(streets)}", flush=True)
        random.shuffle(streets)
        # --- діагностика: сира відповідь building-names/building-groups і варіанти параметрів ---
        variants = [lambda c, s_: {'cityId': c, 'streetId': s_},
                    lambda c, s_: {'cityId': c, 'streetId': s_, 'pagination': 'false'},
                    lambda c, s_: {'city.id': c, 'street.id': s_, 'pagination': 'false'},
                    lambda c, s_: {'cityId': c, 'streetId': s_, 'page': 1, 'itemsPerPage': 500}]
        use_var = 0
        for k, (sid, sname) in enumerate(streets[:3]):
            for vi, vf in enumerate(variants):
                d = safe('pw-accounts/building-names', vf(city, sid), f"діагн. variant {vi}")
                raw = json.dumps(d, ensure_ascii=False)[:350] if d is not None else 'None'
                print(f"   building-names «{sname}» (id {sid}) variant {vi}: {raw}", flush=True)
                if d is not None and members(d) and use_var == 0 and k == 0:
                    use_var = vi
        d = safe('pw-accounts/building-groups', {'cityId': CITY, 'streetId': STREET, 'buildingNames': BUILDING},
                 'діагн. building-groups еталон')
        print(f"   building-groups еталонної адреси: {json.dumps(d, ensure_ascii=False)[:400] if d is not None else 'None'}", flush=True)
        for sid, sname in streets:
            if time.time() - t0 > DISCOVER_SEC or not missing():
                break
            data = safe('pw-accounts/building-names', variants[use_var](city, sid), f"будинки «{sname}»")
            names = []
            for it in members(data) if data is not None else []:
                n = _name(it)
                if n and 'немає в списку' not in n.lower() and n not in names:
                    names.append(n)
            n_names += len(names)
            if not names:
                continue
            for b in {names[0], names[len(names) // 2], names[-1]}:
                if time.time() - t0 > DISCOVER_SEC:
                    break
                data = safe('pw-accounts/building-groups',
                            {'cityId': city, 'streetId': sid, 'buildingNames': b}, f"черги «{sname}» {b}")
                if data is None:
                    continue
                calls += 1
                gs = groups_in(data)
                if calls <= 3:
                    print(f"   приклад building-groups «{sname}» {b}: {json.dumps(data, ensure_ascii=False)[:300]} → {gs}", flush=True)
                for g in gs:
                    if g in GROUPS and g not in known:
                        known[g] = [str(city), str(sid), b]
                        print(f"   + черга {g}: місто {city}, «{sname}», буд. {b}", flush=True)
                time.sleep(0.15)
        if time.time() - t0 > DISCOVER_SEC or not missing():
            break
    print(f"Пошук завершено: вулиць {n_streets}, будинків {n_names}, запитів building-groups {calls}, помилок {errs[0]}, "
          f"{int(time.time() - t0)} с. Ще без адреси: {missing()}", flush=True)


def main():
    today = datetime.now(KYIV).date()
    win = {'after': f"{(today - timedelta(days=2)).isoformat()}T00:00:00+00:00",
           'before': f"{(today + timedelta(days=3)).isoformat()}T00:00:00+00:00"}
    try:
        prev = json.load(open(OUT, encoding='utf-8'))
    except Exception:
        prev = {}
    old = prev.get('groups', {}) or {}
    known = {g: a for g, a in (prev.get('addrs', {}) or {}).items() if g in GROUPS and isinstance(a, list) and len(a) == 3}

    got = {}
    # 1) еталонна адреса (з неї дізнаємось її чергу)
    default = [CITY, STREET, BUILDING]
    try:
        part = fetch_addr(default, win, 'еталонна адреса')
        for g, days in part.items():
            got.setdefault(g, days)
            if g in GROUPS and g not in known:
                known[g] = default
        print(f"   еталонна адреса дала черги: {sorted(part)}", flush=True)
    except Exception as e:
        print(f"[еталонна адреса] ПОМИЛКА {e}", flush=True)

    # 2) адреси для решти черг
    try:
        discover(known, [CITY])
    except Exception as e:
        print(f"Пошук адрес перервано: {e}", flush=True)

    # 3) по одному запиту на унікальну адресу
    seen_addr = {tuple(default)}
    for g in GROUPS:
        a = known.get(g)
        if not a or tuple(a) in seen_addr:
            continue
        seen_addr.add(tuple(a))
        try:
            part = fetch_addr(a, win, f"черга {g}")
            for gg, days in part.items():
                got.setdefault(gg, days)
        except Exception as e:
            print(f"[черга {g}] ПОМИЛКА {e}", flush=True)
        time.sleep(0.3)

    groups, ok = {}, 0
    for g in GROUPS:
        if got.get(g):
            groups[g] = got[g]
            ok += 1
        else:
            groups[g] = old.get(g, [])
            print(f"{g}: нових даних немає — лишаю попередні ({len(groups[g])} дн.)", flush=True)
    print(f"Черг з новими даними: {ok}/{len(GROUPS)}", flush=True)
    if ok == 0:
        print("API не віддало жодного графіка — файл не змінено.", file=sys.stderr)
        sys.exit(1)
    snap = {'generated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'groups': groups, 'addrs': known}
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(snap, f, ensure_ascii=False, separators=(',', ':'))
    print(f"Готово: {ok}/{len(GROUPS)} черг, {snap['generated']}")


if __name__ == '__main__':
    main()
