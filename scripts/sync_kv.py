#!/usr/bin/env python3
"""把 docs/kv-manifest.json 里的文件一次性 bulk 写入 Cloudflare KV。

以前逐 key PUT：13 次请求任意一次撞上 Cloudflare 网关抖动（2026-12-22
18:25 北京时间一轮写 best_txt 时回 502），整轮失败且 KV 里留下新旧混杂
的半套数据。现在改 bulk 接口一次写全部 key，瞬时错误退避重试，
响应里报 unsuccessful_keys 时只重试那几个 key。

重试分类：
- 408 / 429（非额度）/ 全部 5xx（含 Cloudflare 自家 520/522/524）/
  网络错误：退避重试；可重试状态带 Retry-After 时等满该窗口（上限 60s）。
- 429 且错误码 10048：当日免费额度用满，00:00 UTC 才重置，当场重试
  没有意义，立即失败等下一轮。
- 其余 4xx（401/403 等）：配置或权限问题，立即失败。
"""
from __future__ import annotations

import base64
import datetime
import email.utils
import http.client
import json
import math
import os
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from _common import kv_namespace_id

MAX_ATTEMPTS = 4
RETRY_DELAYS = (2, 5, 15)
MAX_RETRY_AFTER = 60
QUOTA_ERROR_CODE = 10048
# 网关抖动时的常见形状不止 URLError：TLS 断、读响应体中途断都算网络错误。
NETWORK_ERRORS = (
    urllib.error.URLError,
    TimeoutError,
    ConnectionError,
    ssl.SSLError,
    http.client.HTTPException,
)


def _is_retryable_status(code: int) -> bool:
    return code in (408, 429) or 500 <= code < 600


class KvSyncError(RuntimeError):
    """KV 同步失败；quota=True 表示当日免费额度用满。

    may_have_written=False 只在确认一个 key 都没写上时为假（请求发出前
    失败、额度/权限被服务端拒绝、或响应明确报全部 key 失败）。其余情况
    （部分 key 已成功、5xx/网络错误结果未知、响应畸形）一律为真，
    auto_update 据此决定双路失败时能不能跳过 state 提交。
    """

    def __init__(
        self, message: str, *, quota: bool = False, may_have_written: bool = True
    ) -> None:
        super().__init__(message)
        self.quota = quota
        self.may_have_written = may_have_written


def get_kv_namespace_id() -> str:
    return kv_namespace_id()


def get_account_id() -> str:
    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    if not account_id:
        raise RuntimeError("Missing CLOUDFLARE_ACCOUNT_ID environment variable")
    return account_id


def get_api_token() -> str:
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing CLOUDFLARE_API_TOKEN environment variable")
    return token


def build_bulk_entries(manifest: Mapping[str, str]) -> list[dict[str, Any]]:
    """按 manifest 顺序组装 bulk 载荷；base64 保文件字节原样。"""
    entries: list[dict[str, Any]] = []
    for key, source in manifest.items():
        path = Path(source)
        if not path.exists():
            raise RuntimeError(f"Missing KV source file: {path}")
        # docs/full.json 生成时已剔除 all_results / throughput_by_ip，直接上传即可
        data = path.read_bytes()
        print(f"KV {key} <- {path} ({len(data)} bytes)", flush=True)
        entries.append(
            {
                "key": key,
                "value": base64.b64encode(data).decode("ascii"),
                "base64": True,
            }
        )
    return entries


def _error_codes(body: str) -> set[int]:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return set()
    if not isinstance(payload, dict):
        return set()
    errors = payload.get("errors")
    if not isinstance(errors, list):
        return set()
    codes: set[int] = set()
    for error in errors:
        if isinstance(error, dict) and isinstance(error.get("code"), int):
            codes.add(error["code"])
    return codes


def _retry_after_seconds(exc: urllib.error.HTTPError) -> float:
    raw = exc.headers.get("Retry-After") if exc.headers else None
    if not raw:
        return 0.0
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        # Retry-After 也可能是 HTTP-date 格式。
        try:
            when = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return 0.0
        if when is None:
            return 0.0
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.UTC)
        seconds = (when - datetime.datetime.now(datetime.UTC)).total_seconds()
    if math.isnan(seconds):
        return 0.0
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


def _bulk_request(
    account_id: str, namespace_id: str, token: str, entries: list[dict[str, Any]]
) -> urllib.request.Request:
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/{account_id}"
        f"/storage/kv/namespaces/{namespace_id}/bulk"
    )
    return urllib.request.Request(
        url,
        data=json.dumps(entries).encode("utf-8"),
        method="PUT",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )


def put_kv_bulk(
    account_id: str,
    namespace_id: str,
    token: str,
    entries: list[dict[str, Any]],
    *,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """bulk 写入全部 entries，返回成功写入的 key（保持 manifest 顺序）。"""
    if not entries:
        raise KvSyncError(
            "Refusing to sync an empty KV manifest", may_have_written=False
        )

    pending = list(entries)
    last_error = "no attempt made"
    confirmed_written = False
    outcome_unknown = False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        keys = [entry["key"] for entry in pending]
        print(
            f"PUT KV bulk attempt {attempt}/{MAX_ATTEMPTS}: {len(keys)} keys",
            flush=True,
        )
        retry_after = 0.0
        try:
            with urlopen(
                _bulk_request(account_id, namespace_id, token, pending), timeout=60
            ) as res:
                body = res.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "ignore")
            except NETWORK_ERRORS:
                # 错误响应体读到一半断了：按状态码分类，502 仍走重试。
                body = ""
            if QUOTA_ERROR_CODE in _error_codes(body):
                raise KvSyncError(
                    "Cloudflare KV daily free quota exhausted "
                    f"(HTTP {exc.code}, code {QUOTA_ERROR_CODE}); "
                    "quota resets at 00:00 UTC, not retrying",
                    quota=True,
                    may_have_written=confirmed_written or outcome_unknown,
                ) from exc
            last_error = f"HTTP {exc.code} {body[:500]}"
            if not _is_retryable_status(exc.code):
                raise KvSyncError(
                    f"Cloudflare KV bulk PUT failed for {keys}: {last_error}",
                    may_have_written=confirmed_written or outcome_unknown,
                ) from exc
            # 5xx/408/429：请求可能已落盘，结果未知。
            outcome_unknown = True
            retry_after = _retry_after_seconds(exc)
        except NETWORK_ERRORS as exc:
            outcome_unknown = True
            last_error = f"network error: {exc}"
        else:
            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                raise KvSyncError(
                    f"Cloudflare KV bulk PUT returned non-JSON: {body[:500]}"
                ) from exc
            if not isinstance(payload, dict):
                raise KvSyncError(
                    f"Cloudflare KV bulk PUT returned non-object JSON: {body[:500]}"
                )
            if payload.get("success") is not True:
                if payload.get("success") is False:
                    if QUOTA_ERROR_CODE in _error_codes(body):
                        raise KvSyncError(
                            "Cloudflare KV daily free quota exhausted "
                            f"(code {QUOTA_ERROR_CODE}); "
                            "quota resets at 00:00 UTC, not retrying",
                            quota=True,
                            may_have_written=confirmed_written or outcome_unknown,
                        )
                    raise KvSyncError(
                        f"Cloudflare KV bulk PUT failed for {keys}: {body[:500]}",
                        may_have_written=confirmed_written or outcome_unknown,
                    )
                # success 不是布尔 true（如字符串 "false"、缺失）：畸形响应，
                # 不能按 truthiness 当成功。整批重试，结果未知。
                outcome_unknown = True
                last_error = (
                    f"inconsistent bulk result: success={payload.get('success')!r} "
                    "is not boolean true"
                )
                result = None
            else:
                result = payload.get("result")
                if not isinstance(result, dict):
                    # 声称成功却没有 result 证据：不宣称成功，整批重试。
                    outcome_unknown = True
                    last_error = (
                        f"inconsistent bulk result: result={result!r} "
                        "is not an object"
                    )
                    result = None
            if result is None:
                unsuccessful = []
                successful = None
                inconsistent = True
            else:
                unsuccessful = result.get("unsuccessful_keys") or []
                successful = result.get("successful_key_count")
                inconsistent = False
                if not isinstance(unsuccessful, list) or not all(
                    isinstance(key, str) for key in unsuccessful
                ):
                    outcome_unknown = True
                    last_error = (
                        "inconsistent bulk result: malformed "
                        f"unsuccessful_keys={unsuccessful!r}"
                    )
                    inconsistent = True
                    unsuccessful = []
                else:
                    unknown = [key for key in unsuccessful if key not in keys]
                    if unknown:
                        outcome_unknown = True
                        last_error = (
                            "inconsistent bulk result: unknown failed "
                            f"keys={unknown}"
                        )
                        inconsistent = True
            # successful_key_count 在官方 schema 里是 optional：缺失时以
            # success + unsuccessful_keys 为准；给了就必须与失败名单对得上，
            # 对不上说明响应自相矛盾，整批重试，绝不宣称成功。失败名单有
            # 重复 key 时长度算术会被凑对（如 count=0、['b','b']、pending
            # 2 个），同样按自相矛盾处理；布尔值不是计数。
            if inconsistent:
                pass  # last_error 已在上面写明，整批重试
            elif len(set(unsuccessful)) != len(unsuccessful) or (
                successful is not None
                and (
                    isinstance(successful, bool)
                    or successful != len(pending) - len(unsuccessful)
                )
            ):
                outcome_unknown = True
                last_error = (
                    f"inconsistent bulk result: successful_key_count={successful}, "
                    f"unsuccessful_keys={unsuccessful}, requested={len(pending)}"
                )
            elif not unsuccessful:
                return [entry["key"] for entry in entries]
            else:
                if len(unsuccessful) < len(pending):
                    confirmed_written = True
                last_error = f"unsuccessful_keys={unsuccessful}"
                pending = [entry for entry in pending if entry["key"] in unsuccessful]

        if attempt < MAX_ATTEMPTS:
            delay = max(RETRY_DELAYS[attempt - 1], retry_after)
            print(
                f"KV bulk attempt {attempt} failed ({last_error}); "
                f"retrying in {delay}s",
                flush=True,
            )
            sleep(delay)

    raise KvSyncError(
        f"Cloudflare KV bulk PUT failed after {MAX_ATTEMPTS} attempts: {last_error}",
        may_have_written=confirmed_written or outcome_unknown,
    )


def main() -> None:
    # 退出码契约（auto_update 据此判断双路失败能不能跳过 state 提交）：
    # 0 成功；3 失败且确认一个 key 都没写上；1 失败且可能已部分写入。
    try:
        account_id = get_account_id()
        token = get_api_token()
        namespace_id = get_kv_namespace_id()
        manifest = json.loads(
            Path("docs/kv-manifest.json").read_text(encoding="utf-8")
        )
        entries = build_bulk_entries(manifest)
    except Exception as exc:
        print(f"KV sync failed before any write: {exc}", flush=True)
        raise SystemExit(3) from exc
    try:
        synced = put_kv_bulk(account_id, namespace_id, token, entries)
    except KvSyncError as exc:
        print(f"KV sync failed: {exc}", flush=True)
        raise SystemExit(1 if exc.may_have_written else 3) from exc

    print(
        json.dumps(
            {
                "synced_keys": sorted(synced),
                "namespace_id": namespace_id,
                "account_id": account_id,
            },
            ensure_ascii=False,
        )
    )

if __name__ == "__main__":
    main()
