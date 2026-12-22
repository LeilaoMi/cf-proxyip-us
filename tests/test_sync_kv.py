from __future__ import annotations

import base64
import datetime
import email.message
import email.utils
import http.client
import io
import json
import os
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import auto_update  # noqa: E402
import sync_kv  # noqa: E402


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


class BrokenResponse(FakeResponse):
    """读响应体中途断掉。"""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    def read(self) -> bytes:
        raise self._error


def http_error(
    code: int, body: str, headers: dict[str, str] | None = None
) -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    for name, value in (headers or {}).items():
        hdrs[name] = value
    return urllib.error.HTTPError(
        "https://api.cloudflare.com/client/v4/accounts/a/storage/kv/namespaces/n/bulk",
        code,
        "error",
        hdrs=hdrs,
        fp=io.BytesIO(body.encode("utf-8")),
    )


class BrokenBodyError(urllib.error.HTTPError):
    """错误响应体读到一半断掉的 HTTPError。"""

    def read(
        self, n: int | None = None, decode_content: bool | None = None,
        cache_content: bool = False,
    ) -> bytes:
        raise ConnectionError("connection reset while reading error body")


def ok_payload(count: int, unsuccessful: list[str] | None = None) -> dict:
    return {
        "success": True,
        "errors": [],
        "messages": [],
        "result": {
            "successful_key_count": count,
            "unsuccessful_keys": unsuccessful or [],
        },
    }


class FakeUrlopen:
    """按脚本依次返回响应或抛错，并记录每次请求的 key 列表。"""

    def __init__(self, outcomes: list) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[dict] = []

    def __call__(self, request, timeout=None):
        entries = json.loads(request.data.decode("utf-8"))
        self.requests.append(
            {
                "url": request.full_url,
                "method": request.get_method(),
                "keys": [entry["key"] for entry in entries],
                "entries": entries,
            }
        )
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if hasattr(outcome, "read"):
            return outcome
        return FakeResponse(outcome)


ENTRIES = [
    {"key": "current_txt", "value": base64.b64encode(b"1.2.3.4\n").decode(), "base64": True},
    {"key": "best_txt", "value": base64.b64encode(b"5.6.7.8\n").decode(), "base64": True},
    {"key": "result_json", "value": base64.b64encode(b"{}").decode(), "base64": True},
]


class BuildBulkEntriesTest(unittest.TestCase):
    def test_entries_preserve_order_and_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "a.bin"
            second = Path(tmp) / "b.txt"
            first.write_bytes(b"\x00\xffbinary")
            second.write_text("hello\n", encoding="utf-8")
            entries = sync_kv.build_bulk_entries(
                {"a_bin": str(first), "b_txt": str(second)}
            )
        self.assertEqual([entry["key"] for entry in entries], ["a_bin", "b_txt"])
        self.assertEqual(base64.b64decode(entries[0]["value"]), b"\x00\xffbinary")
        self.assertEqual(base64.b64decode(entries[1]["value"]), b"hello\n")
        self.assertTrue(all(entry["base64"] for entry in entries))

    def test_real_manifest_has_exactly_the_13_expected_keys(self) -> None:
        manifest = json.loads(
            Path("docs/kv-manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            list(manifest),
            [
                "result_json", "current_json", "current_txt", "standby_txt",
                "top5_txt", "all_txt", "us_txt", "best_txt", "base64_txt",
                "v2ray_txt", "history_json", "ip_history_json", "state_json",
            ],
        )

    def test_main_hands_all_manifest_keys_to_bulk(self) -> None:
        captured: dict = {}

        def fake_put(account, namespace, token, entries):
            captured["keys"] = [entry["key"] for entry in entries]
            return captured["keys"]

        env = {
            "CLOUDFLARE_ACCOUNT_ID": "account",
            "CLOUDFLARE_API_TOKEN": "token",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(
            sync_kv, "get_kv_namespace_id", return_value="namespace"
        ), mock.patch.object(sync_kv, "put_kv_bulk", fake_put):
            sync_kv.main()
        manifest = json.loads(
            Path("docs/kv-manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(captured["keys"], list(manifest))
        self.assertEqual(len(captured["keys"]), 13)

    def test_missing_file_fails_before_any_request(self) -> None:
        with self.assertRaises(RuntimeError):
            sync_kv.build_bulk_entries({"gone": "docs/does-not-exist.txt"})


class PutKvBulkTest(unittest.TestCase):
    def put(self, outcomes: list):
        fake = FakeUrlopen(outcomes)
        sleeps: list[float] = []
        result = sync_kv.put_kv_bulk(
            "account", "namespace", "token", ENTRIES,
            urlopen=fake, sleep=sleeps.append,
        )
        return result, fake, sleeps

    def test_single_bulk_request_writes_all_keys(self) -> None:
        result, fake, sleeps = self.put([ok_payload(3)])
        self.assertEqual(result, ["current_txt", "best_txt", "result_json"])
        self.assertEqual(len(fake.requests), 1)
        self.assertTrue(fake.requests[0]["url"].endswith("/bulk"))
        self.assertEqual(fake.requests[0]["method"], "PUT")
        self.assertEqual(sleeps, [])

    def test_502_twice_then_success_retries_with_backoff(self) -> None:
        # 2026-12-22 18:25 北京时间一轮的真实故障形状：网关 502。
        result, fake, sleeps = self.put(
            [
                http_error(502, "<html><title>502 Bad Gateway</title></html>"),
                http_error(502, "<html><title>502 Bad Gateway</title></html>"),
                ok_payload(3),
            ]
        )
        self.assertEqual(result, ["current_txt", "best_txt", "result_json"])
        self.assertEqual(len(fake.requests), 3)
        self.assertEqual(sleeps, [2, 5])

    def test_unsuccessful_keys_retry_only_those_keys(self) -> None:
        result, fake, sleeps = self.put(
            [ok_payload(2, ["best_txt"]), ok_payload(1)]
        )
        self.assertEqual(result, ["current_txt", "best_txt", "result_json"])
        self.assertEqual(fake.requests[1]["keys"], ["best_txt"])
        self.assertEqual(sleeps, [2])

    def test_quota_429_does_not_retry(self) -> None:
        # 2026-12-22 05:08 北京时间一轮的真实故障形状：免费额度用满。
        body = json.dumps(
            {
                "result": None,
                "success": False,
                "errors": [
                    {
                        "code": 10048,
                        "message": "your account has reached the free usage "
                        "limit for this operation for today",
                    }
                ],
            }
        )
        fake = FakeUrlopen([http_error(429, body)])
        sleeps: list[float] = []
        with self.assertRaises(sync_kv.KvSyncError) as ctx:
            sync_kv.put_kv_bulk(
                "account", "namespace", "token", ENTRIES,
                urlopen=fake, sleep=sleeps.append,
            )
        self.assertTrue(ctx.exception.quota)
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(sleeps, [])

    def test_401_does_not_retry(self) -> None:
        fake = FakeUrlopen([http_error(401, '{"success":false,"errors":[]}')])
        with self.assertRaises(sync_kv.KvSyncError):
            sync_kv.put_kv_bulk(
                "account", "namespace", "token", ENTRIES,
                urlopen=fake, sleep=lambda _: None,
            )
        self.assertEqual(len(fake.requests), 1)

    def test_network_error_then_success(self) -> None:
        result, fake, sleeps = self.put(
            [urllib.error.URLError("connection reset"), ok_payload(3)]
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(sleeps, [2])

    def test_persistent_unsuccessful_keys_exhaust_attempts(self) -> None:
        fake = FakeUrlopen([ok_payload(2, ["best_txt"])] * sync_kv.MAX_ATTEMPTS)
        sleeps: list[float] = []
        with self.assertRaises(sync_kv.KvSyncError):
            sync_kv.put_kv_bulk(
                "account", "namespace", "token", ENTRIES,
                urlopen=fake, sleep=sleeps.append,
            )
        self.assertEqual(len(fake.requests), sync_kv.MAX_ATTEMPTS)
        self.assertEqual(sleeps, [2, 5, 15])

    def test_count_mismatch_is_not_claimed_as_success(self) -> None:
        # 计数对不上：整批重试，重试后一致才成功；持续矛盾则耗尽失败。
        result, fake, sleeps = self.put([ok_payload(2), ok_payload(3)])
        self.assertEqual(len(result), 3)
        self.assertEqual(fake.requests[1]["keys"], fake.requests[0]["keys"])
        self.assertEqual(sleeps, [2])

        fake = FakeUrlopen([ok_payload(2)] * sync_kv.MAX_ATTEMPTS)
        with self.assertRaises(sync_kv.KvSyncError):
            sync_kv.put_kv_bulk(
                "account", "namespace", "token", ENTRIES,
                urlopen=fake, sleep=lambda _: None,
            )
        self.assertEqual(len(fake.requests), sync_kv.MAX_ATTEMPTS)

    def test_count_mismatch_with_unsuccessful_keys_retries_whole_batch(self) -> None:
        # successful=0 但只报 1 个失败 key：另外 2 个不能被算成功。
        result, fake, _ = self.put(
            [ok_payload(0, ["best_txt"]), ok_payload(3)]
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(fake.requests[1]["keys"], fake.requests[0]["keys"])

    def test_duplicate_unsuccessful_keys_cannot_fake_the_count(self) -> None:
        # count=0、失败名单 ['best_txt','best_txt']：长度算术 0==3-2 不成立
        # 时靠重复凑对的形状（pending 2 个时 0==2-2）必须整批重试，
        # 不能只重试 best_txt 就宣称全部成功。
        entries = ENTRIES[:2]
        fake = FakeUrlopen(
            [ok_payload(0, ["best_txt", "best_txt"]), ok_payload(2)]
        )
        sleeps: list[float] = []
        result = sync_kv.put_kv_bulk(
            "account", "namespace", "token", entries,
            urlopen=fake, sleep=sleeps.append,
        )
        self.assertEqual(result, ["current_txt", "best_txt"])
        self.assertEqual(fake.requests[1]["keys"], fake.requests[0]["keys"])
        self.assertEqual(sleeps, [2])

    def test_boolean_count_is_not_a_count(self) -> None:
        fake = FakeUrlopen(
            [ok_payload(True), ok_payload(3)]  # type: ignore[arg-type]
        )
        result = sync_kv.put_kv_bulk(
            "account", "namespace", "token", ENTRIES,
            urlopen=fake, sleep=lambda _: None,
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(len(fake.requests), 2)

    def test_cloudflare_5xx_beyond_504_retries(self) -> None:
        result, fake, sleeps = self.put(
            [http_error(522, "origin unreachable"), ok_payload(3)]
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(sleeps, [2])

    def test_429_non_quota_retries_and_honors_retry_after(self) -> None:
        result, fake, sleeps = self.put(
            [
                http_error(429, '{"success":false,"errors":[]}',
                           headers={"Retry-After": "30"}),
                ok_payload(3),
            ]
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(sleeps, [30])

    def test_retry_after_http_date_is_honored(self) -> None:
        when = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            seconds=30
        )
        result, fake, sleeps = self.put(
            [
                http_error(
                    429, '{"success":false,"errors":[]}',
                    headers={"Retry-After": email.utils.format_datetime(when)},
                ),
                ok_payload(3),
            ]
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 20)
        self.assertLessEqual(sleeps[0], 30)

    def test_non_boolean_success_is_not_claimed_as_success(self) -> None:
        # {"success":"false"} 字符串 truthy 不能当成功；result 缺失/null
        # 没有成功证据也不能宣称。两者都整批重试。
        for payload in (
            {"success": "false"},
            {"success": True, "result": None},
            {"success": True},
        ):
            result, fake, sleeps = self.put([payload, ok_payload(3)])
            self.assertEqual(len(result), 3)
            self.assertEqual(len(fake.requests), 2)
            self.assertEqual(fake.requests[1]["keys"], fake.requests[0]["keys"])

    def test_retryable_statuses_cover_408_and_all_5xx(self) -> None:
        for code in (408, 500, 520, 524, 599):
            result, fake, sleeps = self.put(
                [http_error(code, "err"), ok_payload(3)]
            )
            self.assertEqual(len(result), 3, code)
            self.assertEqual(len(fake.requests), 2, code)

    def test_403_does_not_retry_and_wrote_nothing(self) -> None:
        fake = FakeUrlopen([http_error(403, '{"success":false,"errors":[]}')])
        with self.assertRaises(sync_kv.KvSyncError) as ctx:
            sync_kv.put_kv_bulk(
                "account", "namespace", "token", ENTRIES,
                urlopen=fake, sleep=lambda _: None,
            )
        self.assertEqual(len(fake.requests), 1)
        self.assertFalse(ctx.exception.may_have_written)

    def test_partial_write_then_failure_may_have_written(self) -> None:
        fake = FakeUrlopen(
            [ok_payload(2, ["best_txt"])]
            + [http_error(502, "err")] * 3
        )
        with self.assertRaises(sync_kv.KvSyncError) as ctx:
            sync_kv.put_kv_bulk(
                "account", "namespace", "token", ENTRIES,
                urlopen=fake, sleep=lambda _: None,
            )
        self.assertTrue(ctx.exception.may_have_written)

    def test_all_keys_unsuccessful_exhausted_wrote_nothing(self) -> None:
        fake = FakeUrlopen(
            [ok_payload(0, ["current_txt", "best_txt", "result_json"])]
            * sync_kv.MAX_ATTEMPTS
        )
        with self.assertRaises(sync_kv.KvSyncError) as ctx:
            sync_kv.put_kv_bulk(
                "account", "namespace", "token", ENTRIES,
                urlopen=fake, sleep=lambda _: None,
            )
        self.assertFalse(ctx.exception.may_have_written)

    def test_empty_entries_refused_before_any_request(self) -> None:
        fake = FakeUrlopen([])
        with self.assertRaises(sync_kv.KvSyncError) as ctx:
            sync_kv.put_kv_bulk(
                "account", "namespace", "token", [],
                urlopen=fake, sleep=lambda _: None,
            )
        self.assertEqual(fake.requests, [])
        self.assertFalse(ctx.exception.may_have_written)

    def test_malformed_errors_field_does_not_break_retry(self) -> None:
        # errors 不是列表时不能抛 TypeError 中断重试，按状态码分类。
        result, fake, sleeps = self.put(
            [http_error(502, '{"errors":1}'), ok_payload(3)]
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(sleeps, [2])

    def test_retry_after_nan_and_inf_are_bounded(self) -> None:
        for raw, expected in [("nan", 0.0), ("inf", 60.0), ("-5", 0.0)]:
            exc = http_error(429, "", headers={"Retry-After": raw})
            self.assertEqual(sync_kv._retry_after_seconds(exc), expected)

    def test_tls_and_broken_body_errors_retry(self) -> None:
        result, fake, sleeps = self.put(
            [
                ssl.SSLError("tls handshake reset"),
                BrokenResponse(http.client.IncompleteRead(b"partial")),
                BrokenBodyError(
                    "https://api.cloudflare.com/bulk", 502, "Bad Gateway",
                    hdrs=email.message.Message(), fp=io.BytesIO(b""),
                ),
                ok_payload(3),
            ]
        )
        self.assertEqual(len(result), 3)
        self.assertEqual(len(fake.requests), 4)
        self.assertEqual(sleeps, [2, 5, 15])

    def test_non_object_payload_is_kv_error_not_attribute_error(self) -> None:
        fake = FakeUrlopen([["not", "a", "dict"]])
        with self.assertRaises(sync_kv.KvSyncError):
            sync_kv.put_kv_bulk(
                "account", "namespace", "token", ENTRIES,
                urlopen=fake, sleep=lambda _: None,
            )


class AutoUpdateDecouplingTest(unittest.TestCase):
    def run_main(self, kv_returncode: int, dns_returncode: int = 0):
        calls: list[list[str]] = []

        def fake_run(cmd, check=True):
            calls.append(cmd)
            if "scripts/sync_kv.py" in cmd:
                returncode = kv_returncode
            elif "scripts/sync_dns.py" in cmd:
                returncode = dns_returncode
            else:
                returncode = 0
            return subprocess.CompletedProcess(cmd, returncode)

        with (
            mock.patch.dict(os.environ, {"PROXYIP_SKIP_GENERATE": "1"}),
            mock.patch.object(
                auto_update, "current_primary", side_effect=["1.1.1.1", "2.2.2.2"]
            ),
            mock.patch.object(auto_update, "run", side_effect=fake_run),
            mock.patch.object(auto_update, "wrangler_cmd", return_value="wrangler"),
            mock.patch.object(auto_update, "commit_and_push") as commit,
            mock.patch.object(auto_update, "verify_live") as verify,
        ):
            try:
                auto_update.main()
                exit_code = None
            except SystemExit as exc:
                exit_code = exc.code
        return calls, commit, verify, exit_code

    def test_kv_failure_still_syncs_dns_and_commits_state(self) -> None:
        calls, commit, verify, exit_code = self.run_main(kv_returncode=1)
        flat = [" ".join(cmd) for cmd in calls]
        self.assertTrue(any("sync_dns.py" in cmd for cmd in flat))
        commit.assert_called_once_with("2.2.2.2")
        verify.assert_not_called()
        self.assertIn("SYNC DEGRADED", str(exit_code))
        self.assertIn("sync_kv", str(exit_code))

    def test_dns_failure_alone_still_commits_and_degrades(self) -> None:
        calls, commit, verify, exit_code = self.run_main(
            kv_returncode=0, dns_returncode=1
        )
        commit.assert_called_once_with("2.2.2.2")
        verify.assert_not_called()
        self.assertIn("sync_dns", str(exit_code))

    def test_both_sync_failures_before_writing_skip_commit(self) -> None:
        # 双双失败且确认没写上（退出码 3）：不提交快照，未确认的切换
        # 不推进 state，下一轮从上次实际切换的状态重新选主。
        calls, commit, verify, exit_code = self.run_main(
            kv_returncode=3, dns_returncode=3
        )
        commit.assert_not_called()
        verify.assert_not_called()
        self.assertIn("sync_kv", str(exit_code))
        self.assertIn("sync_dns", str(exit_code))

    def test_both_sync_failures_with_partial_writes_still_commit(self) -> None:
        # 双双失败但可能已部分写入（退出码 1）：线上已有新数据，
        # state 必须跟上提交，下一轮全量重同步对账。
        calls, commit, verify, exit_code = self.run_main(
            kv_returncode=1, dns_returncode=1
        )
        commit.assert_called_once_with("2.2.2.2")
        verify.assert_not_called()
        self.assertIn("sync_kv", str(exit_code))
        self.assertIn("sync_dns", str(exit_code))

    def test_all_sync_ok_runs_verify(self) -> None:
        calls, commit, verify, exit_code = self.run_main(kv_returncode=0)
        commit.assert_called_once_with("2.2.2.2")
        verify.assert_called_once_with()
        self.assertIsNone(exit_code)
        flat = [" ".join(cmd) for cmd in calls]
        self.assertTrue(any("audit.py" in cmd for cmd in flat))


if __name__ == "__main__":
    unittest.main()
