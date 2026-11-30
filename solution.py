#!/usr/bin/env python3
"""
Объединение клиентов CRM + 1С без дублей.

Пайплайн:
1. Забираем все страницы обоих API (токен в заголовке X-Auth-Token,
   источник total_pages).
2. Нормализуем телефоны -> +7XXXXXXXXXX (невалидные отбрасываем),
   email -> trim + lowercase.
3. Отбрасываем ДО объединения: лиды CRM со status="spam" (боты с форм)
   и записи, у которых нет ни валидного телефона, ни валидного email.
4. Служебные (общие) контакты: контакт-кандидат, у которого 3+ записей,
   считается служебным, если без него (и без других уже найденных
   служебных) его записи оказываются в 3+ РАЗНЫХ связных компонентах
   (т.е. у 3+ разных клиентов). Служебные не участвуют ни в объединении,
   ни в итоговых phones/emails.
5. Транзитивное объединение записей (Union-Find) по оставшимся контактам:
   общий телефон ИЛИ общий email => один человек, в т.ч. по цепочке
   и между источниками CRM <-> 1С.
6. Агрегация клиента:
   - amount = сумма amount (CRM) + balance (1С);
   - name   = из записи с самым свежим updated_at/changed;
   - phones/emails = все уникальные, кроме служебных;
   - sources = ["crm"] / ["erp"] / ["crm","erp"].

Токен берётся из env OOOBS_TOKEN (по умолчанию — из условия задачи).
Запуск идемпотентен: повторный run отдаёт тот же result.json.
"""
import json
import os
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

API = "https://test.ooobs.ru/api/v3"
TOKEN = os.environ.get("OOOBS_TOKEN", "ooobs-task-2026")
ROOT = os.path.dirname(os.path.abspath(__file__))


# ---------- нормализация ----------

def norm_phone(raw):
    """-> '+7XXXXXXXXXX' или None, если невалидно."""
    if not raw:
        return None
    d = re.sub(r"\D", "", str(raw))
    if len(d) == 11 and d[0] == "7":
        return "+" + d
    if len(d) == 11 and d[0] == "8":
        return "+7" + d[1:]
    if len(d) == 10 and d[0] in "23456789":
        return "+7" + d
    return None


def norm_email(raw):
    """-> trim + lowercase или None."""
    if not raw:
        return None
    e = str(raw).strip().lower()
    if e.count("@") == 1 and "." in e.split("@")[1]:
        return e
    return None


def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


# ---------- загрузка ----------

def fetch_pages(path):
    """Все страницы эндпоинта, по total_pages."""
    items, page, total_pages = [], 1, 1
    while page <= total_pages:
        req = urllib.request.Request(
            f"{API}/{path}?page={page}",
            headers={"X-Auth-Token": TOKEN},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        total_pages = data["total_pages"]
        items.extend(data["items"])
        page += 1
    return items


def build_records(crm_items, erp_items):
    records = []
    for it in crm_items:
        rec = {
            "id": "crm:" + str(it.get("id")),
            "source": "crm",
            "name": it.get("name") or "",
            "ts": it.get("updated_at") or "",
            "amount": it.get("amount") or 0,
            "phones": [],
            "emails": [],
            "spam": str(it.get("status", "")).strip().lower() == "spam",
        }
        p = norm_phone(it.get("phone"))
        if p:
            rec["phones"].append(p)
        e = norm_email(it.get("email"))
        if e:
            rec["emails"].append(e)
        records.append(rec)
    for it in erp_items:
        c = it.get("contacts") or {}
        records.append({
            "id": "erp:" + str(it.get("code")),
            "source": "erp",
            "name": it.get("full_name") or "",
            "ts": it.get("changed") or "",
            "amount": it.get("balance") or 0,
            "phones": [p for p in map(norm_phone, c.get("phones") or []) if p],
            "emails": [e for e in map(norm_email, c.get("emails") or []) if e],
            "spam": False,
        })
    return records


# ---------- Union-Find ----------

class DSU:
    def __init__(self, keys):
        self.parent = {k: k for k in keys}

    def find(self, k):
        p = self.parent
        while p[k] != k:
            p[k] = p[p[k]]
            k = p[k]
        return k

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def components(records, contact_map, exclude):
    """DSU по контактам, исключая `exclude`; возвращает DSU."""
    dsu = DSU([r["id"] for r in records])
    for contact, ids in contact_map.items():
        if contact in exclude:
            continue
        ids = sorted(ids)
        for other in ids[1:]:
            dsu.union(ids[0], other)
    return dsu


# ---------- пайплайн ----------

def process(crm_items, erp_items):
    records = build_records(crm_items, erp_items)

    # спам и записи без контактов — не участвуют в объединении
    valid = [r for r in records if not r["spam"] and (r["phones"] or r["emails"])]
    dropped = len(records) - len(valid)

    # контакт -> записи
    contact_map = defaultdict(set)
    for r in valid:
        for p in r["phones"]:
            contact_map[p].add(r["id"])
        for e in r["emails"]:
            contact_map[e].add(r["id"])

    candidates = {c for c, ids in contact_map.items() if len(ids) >= 3}

    # служебные: итеративно — контакт, связывающий 3+ разных клиентов.
    # Компоненты считаются БЕЗ самого кандидата: сколько бы разных людей
    # осталось, если бы мы не склеивали по этому контакту.
    service = set()
    progress = True
    while progress:
        progress = False
        for c in candidates - service:
            dsu = components(valid, contact_map, service | {c})
            comps = {dsu.find(i) for i in contact_map[c]}
            if len(comps) >= 3:
                service.add(c)
                progress = True

    # транзитивное объединение по «чистым» контактам
    dsu = components(valid, contact_map, service)
    groups = defaultdict(list)
    for r in valid:
        groups[dsu.find(r["id"])].append(r)

    clients = []
    for recs in groups.values():
        newest = max(recs, key=lambda r: parse_ts(r["ts"]))
        phones = sorted({p for r in recs for p in r["phones"]} - service)
        emails = sorted({e for r in recs for e in r["emails"]} - service)
        clients.append({
            "name": newest["name"],
            "phones": phones,
            "emails": emails,
            "amount": sum(r["amount"] for r in recs),
            "sources": sorted({r["source"] for r in recs}),
        })
    clients.sort(key=lambda c: (-c["amount"], c["name"]))

    result = {
        "clients": clients,
        "stats": {
            "crm_fetched": len(crm_items),
            "erp_fetched": len(erp_items),
            "records_dropped": dropped,
            "duplicates_merged": len(valid) - len(clients),
            "unique_clients": len(clients),
        },
    }
    return result, sorted(service)


def main():
    crm_items = fetch_pages("crm")
    erp_items = fetch_pages("erp")
    result, service = process(crm_items, erp_items)
    out = os.path.join(ROOT, "result.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"result.json: {out}")
    print(f"служебные контакты: {', '.join(service) if service else '—'}")
    print(json.dumps(result["stats"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
