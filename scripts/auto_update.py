#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from _common import LIST_DOMAIN, PROXY_DOMAIN, fetch, hmac_token, wrangler_cmd

PUSH_ATTEMPTS = 3
DATA_FILES = [
    "docs/all.txt", "docs/base64.txt", "docs/best.txt", "docs/current.json", "docs/current.txt",
    "docs/dns-records.json", "docs/full.json", "docs/history.json", "docs/ip_history.json",
    "docs/kv-manifest.json", "docs/standby.txt", "docs/state.json", "docs/top5.txt", "docs/us.txt",
    "docs/v2ray.txt",
]


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    print("$", " ".join(cmd), flush=True)
    return subprocess.run(cmd, text=True, check=check)


def run_step(name: str, cmd: list[str]) -> tuple[str, int] | None:
    """跑一步同步；失败返回 (错误描述, 退出码) 而不是抛错，不连坐后续步骤。

    退出码 3 = 同步脚本确认一个字节都没写上线上；其余非零 = 可能已
    部分写入或结果未知。双路失败时只有双双为 3 才跳过 state 提交。
    """
    try:
        result = run(cmd, check=False)
    except OSError as exc:
        return f"{name} failed to start: {exc}", 3
    if result.returncode == 0:
        return None
    return f"{name} failed with exit code {result.returncode}", result.returncode


def current_primary() -> str | None:
    path = Path("docs/current.txt")
    if path.exists():
        rows = [x.strip() for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
        if rows:
            return rows[0]
    return None


def git_dirty() -> bool:
    out = subprocess.check_output(["git", "status", "--short"], text=True, stderr=subprocess.DEVNULL)
    return bool(out.strip())


def verify_live() -> None:
    """Wait for Cloudflare global sync then verify live endpoints."""
    print("⏳ Waiting 30s for Cloudflare global sync...", flush=True)
    time.sleep(30)

    primary = current_primary()
    if not primary:
        print("⚠️  No primary IP, skipping live verification", flush=True)
        return

    token = hmac_token()
    expected = [primary]
    # Wait up to 20 attempts × 10s for current.txt to match
    for attempt in range(1, 21):
        status, body = fetch(f"{LIST_DOMAIN}/current.txt?r={int(time.time())}", token, timeout=45)
        if status == 200:
            live = [x.strip() for x in body.splitlines() if x.strip()]
            if live == expected:
                print(f"✅ Live current.txt matches: {live}", flush=True)
                break
            print(f"  attempt {attempt}/20: got {live}, want {expected}", flush=True)
        else:
            print(f"  attempt {attempt}/20: HTTP {status}", flush=True)
        if attempt < 20:
            time.sleep(10)
    else:
        print("⚠️  Live current.txt verification timed out, DNS will sync in background", flush=True)

    # Verify health endpoint
    status, body = fetch(f"{LIST_DOMAIN}/health/full?r={int(time.time())}", token, timeout=45)
    if status == 200:
        print(f"✅ Health: {body.strip()[:500]}", flush=True)
    else:
        print(f"⚠️  Health endpoint not ready: {status}", flush=True)


def unpushed_commits() -> int:
    """本地领先 origin/main 的提交数；上一轮推送失败留下的提交也要在这一轮推上去。"""
    run(["git", "fetch", "origin", "main"], check=False)
    out = subprocess.run(["git", "rev-list", "--count", "origin/main..HEAD"], text=True, capture_output=True)
    if out.returncode != 0:
        # 比较失败时不能当作“没有要推送的提交”，否则遗留提交会被静默丢下
        raise RuntimeError(f"git rev-list origin/main..HEAD failed: {out.stderr.strip()}")
    return int(out.stdout.strip() or 0)


def commit_and_push(after: str | None) -> None:
    # “要不要提交”看暂存区，“要不要推送”看是否领先远端，两件事分开判断
    if git_dirty():
        run(["git", "config", "user.name", "github-actions[bot]"])
        run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
        run(["git", "add", *DATA_FILES])
        staged = subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode != 0
        if staged:
            valid_count = len([x for x in Path("docs/all.txt").read_text().splitlines() if x.strip()])
            # 有变更时提交失败（例如 hook 拒绝）必须让任务失败，不能当作“没有变更”
            run(["git", "commit", "-m", f"Auto refresh ProxyIP data: current={after} valid={valid_count}"])
    if unpushed_commits() == 0:
        print("Nothing to push", flush=True)
        return
    for attempt in range(1, PUSH_ATTEMPTS + 1):
        pulled = run(["git", "pull", "--rebase", "--autostash", "origin", "main"], check=False)
        if pulled.returncode == 0 and run(["git", "push"], check=False).returncode == 0:
            return
        if pulled.returncode != 0:
            run(["git", "rebase", "--abort"], check=False)
        print(f"push attempt {attempt}/{PUSH_ATTEMPTS} failed", flush=True)
        if attempt < PUSH_ATTEMPTS:
            time.sleep(5 * attempt)
    raise SystemExit(
        f"LIVE DATA UPDATED (current={after}) BUT STATE WAS NOT PUSHED; "
        "fix the repo and rerun, otherwise the next round starts from stale state.json"
    )


def main() -> None:
    before = current_primary()

    # Step 1: Generate fresh data
    if os.environ.get("PROXYIP_SKIP_GENERATE") == "1":
        print("Skipping build_dataset.py because PROXYIP_SKIP_GENERATE=1", flush=True)
    else:
        run([sys.executable, "build_dataset.py"])
    run([sys.executable, "scripts/validate_outputs.py"])

    after = current_primary()

    # Step 2: Deploy Worker first, then sync KV + DNS.
    # 先部署：wrangler/Node 等环境问题在写线上数据之前就暴露，避免线上已更新但 state 未提交。
    # KV / DNS 各自记录失败、不互相连坐：2026-12-22 一轮 KV 写 best_txt 时
    # Cloudflare 回 502，旧顺序下 DNS 同步和 state 提交全被跳过。
    run([wrangler_cmd(), "deploy"])
    sync_results = [
        result
        for result in (
            run_step("sync_kv", [sys.executable, "scripts/sync_kv.py"]),
            run_step("sync_dns", [sys.executable, "scripts/sync_dns.py"]),
        )
        if result
    ]
    sync_errors = [error for error, _code in sync_results]
    for error in sync_errors:
        print(f"⚠️ {error}", flush=True)

    # Step 3: 线上已经切换，立刻提交 state，再做验证/审计。
    # 以前是验证、审计都通过后才提交：任何一步失败，线上已切但 state.json 没进仓库，
    # 下一轮从旧状态出发，failure_count / last_switch_at 全错，可能重复切换或绕过冷却。
    # 单路同步失败时同样先提交：另一路已上线，下一轮全量覆盖自愈，state 不能陪葬。
    # KV / DNS 双双失败且双双确认没写上线上（退出码 3）时不提交快照，避免
    # state 把未确认的切换当已完成、提前启动切换冷却。任一路可能已部分
    # 写入或结果未知时照常提交：线上已有新数据，state 必须跟上，下一轮
    # 全量重同步对账收敛。
    if len(sync_results) == 2 and all(code == 3 for _error, code in sync_results):
        print(
            "⚠️ KV and DNS both failed before writing; skipping snapshot "
            "commit so the unconfirmed switch does not advance state",
            flush=True,
        )
    else:
        commit_and_push(after)

    summary = {
        "changed_current": before != after,
        "old_current": before,
        "new_current": after,
        "valid_count": len([x for x in Path("docs/all.txt").read_text().splitlines() if x.strip()]),
        "list_domain": LIST_DOMAIN,
        "proxy_domain": PROXY_DOMAIN,
        "sync_errors": sync_errors,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if sync_errors:
        # 线上可能是旧数据，验证/审计只会测到旧值并误导排障；直接降级退出，
        # CI 该红还是红，下一轮定时运行全量重同步。
        raise SystemExit(f"SYNC DEGRADED: {'; '.join(sync_errors)}")

    # Step 4: Verify
    verify_live()
    run([sys.executable, "scripts/audit.py"])


if __name__ == "__main__":
    main()
