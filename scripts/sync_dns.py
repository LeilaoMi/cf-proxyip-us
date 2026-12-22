#!/usr/bin/env python3
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API = "https://api.cloudflare.com/client/v4"
ZONE_NAME = os.environ.get("PROXYIP_ZONE_NAME", "leilaomi.cc.cd")
RECORD_NAME = os.environ.get("PROXYIP_RECORD_NAME", "proxyip.leilaomi.cc.cd")
DOCS_DNS = Path("docs/dns-records.json")


def cf(method: str, path: str, payload: dict | None = None, params: dict | None = None) -> dict:
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if not token:
        raise RuntimeError("Missing CLOUDFLARE_API_TOKEN")
    url = API + path
    if params:
        url += "?" + urlencode(params)
    body = None if payload is None else json.dumps(payload).encode()
    req = Request(url, data=body, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    })
    with urlopen(req, timeout=45) as res:
        data = json.loads(res.read().decode("utf-8"))
    if data.get("success") is not True:
        raise RuntimeError(f"Cloudflare API failed: {data}")
    return data


def zone_id() -> str:
    data = cf("GET", "/zones", params={"name": ZONE_NAME, "per_page": 1})
    result = data.get("result") or []
    if not result:
        raise RuntimeError(f"Zone not found: {ZONE_NAME}")
    return result[0]["id"]


def desired_records() -> list[dict]:
    rows = json.loads(DOCS_DNS.read_text(encoding="utf-8"))
    ips: list[str] = []
    for row in rows:
        ip = row["content"]
        if ip not in ips:
            ips.append(ip)
    if len(ips) != 1:
        raise RuntimeError(f"Expected exactly 1 stable current IP, got {len(ips)}: {ips}")
    return [{"type": "A", "name": RECORD_NAME, "content": ips[0], "ttl": 300, "proxied": False}]


def same_record(record: dict, desired: dict) -> bool:
    return (
        record.get("type") == desired["type"]
        and record.get("name") == desired["name"]
        and record.get("content") == desired["content"]
        and record.get("proxied") is False
        and record.get("ttl") == 300
    )


_write_attempted = False


def main() -> None:
    global _write_attempted
    zid = zone_id()
    desired = desired_records()
    current = cf("GET", f"/zones/{zid}/dns_records", params={"name": RECORD_NAME, "type": "A", "per_page": 100}).get("result") or []
    current_by_ip = {r["content"]: r for r in current}
    desired_by_ip = {r["content"]: r for r in desired}
    old_ips = sorted(current_by_ip)
    new_ips = sorted(desired_by_ip)

    for ip, record in desired_by_ip.items():
        existing = current_by_ip.get(ip)
        if not existing:
            _write_attempted = True
            cf("POST", f"/zones/{zid}/dns_records", record)
        elif not same_record(existing, record):
            _write_attempted = True
            cf("PATCH", f"/zones/{zid}/dns_records/{existing['id']}", record)

    after_create = cf("GET", f"/zones/{zid}/dns_records", params={"name": RECORD_NAME, "type": "A", "per_page": 100}).get("result") or []
    after_ips = {r["content"] for r in after_create if r.get("proxied") is False}
    if set(new_ips) - after_ips:
        raise RuntimeError(f"Refusing to delete old DNS records; desired records were not all created: {sorted(set(new_ips) - after_ips)}")

    for record in after_create:
        if record["content"] not in desired_by_ip:
            _write_attempted = True
            cf("DELETE", f"/zones/{zid}/dns_records/{record['id']}")

    print(json.dumps({"changed": old_ips != new_ips, "old": old_ips, "new": new_ips}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    # 退出码契约与 sync_kv 一致：0 成功；3 失败且确认没写过 DNS；
    # 1 失败且已尝试写入（可能部分生效）。
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print(f"DNS sync failed: {exc}", flush=True)
        raise SystemExit(1 if _write_attempted else 3) from exc
