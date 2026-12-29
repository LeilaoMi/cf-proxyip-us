from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HARNESS = textwrap.dedent(
    """
    const workerUrl = new URL(process.argv[2]);
    const cases = JSON.parse(process.argv[3]);
    let seq = 0;
    for (const c of cases) {
      seq += 1;
      const mod = await import(`${workerUrl.href}?case=${seq}`);
      const checkedAt = c.offset_hours === null
        ? c.checked_at
        : new Date(Date.now() - c.offset_hours * 3600_000).toISOString();
      const env = {
        PROXYIP_RECORD_NAME: c.record_name,
        PROXYIP_KV: {
          async get(key, type) {
            if (key !== "result_json" || type !== "json") return null;
            return { summary: { checked_at: checkedAt }, valid_ips: [{}, {}] };
          },
        },
      };
      const request = new Request(`https://list.example.test${c.path}`, {
        method: c.method || "GET",
        headers: { "cf-connecting-ip": `192.0.2.${seq}` },
      });
      const response = await mod.default.fetch(request, env);
      const body = await response.text();
      let parsed = null;
      try { parsed = JSON.parse(body); } catch {}
      console.log(JSON.stringify({
        name: c.name,
        status: response.status,
        cache_control: response.headers.get("cache-control"),
        body: parsed,
        body_length: body.length,
        body_text: c.include_text ? body : null,
      }));
    }
    """
)


@unittest.skipUnless(shutil.which("node"), "node is required for worker behavior tests")
class WorkerHealthTest(unittest.TestCase):
    def run_cases(self, cases: list[dict]) -> dict[str, dict]:
        with tempfile.TemporaryDirectory() as tmp:
            harness = Path(tmp) / "harness.mjs"
            harness.write_text(HARNESS, encoding="utf-8")
            proc = subprocess.run(
                ["node", str(harness), (ROOT / "worker.js").as_uri(), json.dumps(cases)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return {row["name"]: row for row in map(json.loads, proc.stdout.splitlines())}

    def test_health_and_strict_status_matrix(self) -> None:
        cases = []
        for label, offset in [
            ("fresh", 1),
            ("stale", 8),
            ("failed", 13),
            ("future_far", -1),
            ("future_skew", -0.05),
        ]:
            cases.append({"name": f"{label}_health", "path": "/health", "offset_hours": offset})
            cases.append({"name": f"{label}_strict", "path": "/health/strict", "offset_hours": offset})
        cases += [
            {"name": "missing_health", "path": "/health", "offset_hours": None, "checked_at": None},
            {"name": "missing_strict", "path": "/health/strict", "offset_hours": None, "checked_at": None},
            {"name": "invalid_strict", "path": "/health/strict", "offset_hours": None, "checked_at": "not-a-date"},
            {"name": "unknown_health", "path": "/health/strictt", "offset_hours": 1},
            {"name": "trailing_slash", "path": "/health/strict/", "offset_hours": 1},
            {"name": "head_failed_strict", "path": "/health/strict", "offset_hours": 13, "method": "HEAD"},
        ]
        rows = self.run_cases(cases)

        expected = {
            "fresh_health": (200, True, False),
            "fresh_strict": (200, True, False),
            "stale_health": (200, True, True),
            "stale_strict": (200, True, True),
            "failed_health": (200, False, True),
            "failed_strict": (503, False, True),
            "future_far_health": (200, False, True),
            "future_far_strict": (503, False, True),
            "future_skew_health": (200, True, False),
            "future_skew_strict": (200, True, False),
            "missing_health": (200, False, True),
            "missing_strict": (503, False, True),
            "invalid_strict": (503, False, True),
        }
        for name, (status, ok, stale) in expected.items():
            with self.subTest(name=name):
                self.assertEqual(rows[name]["status"], status)
                self.assertEqual(rows[name]["body"]["ok"], ok)
                self.assertEqual(rows[name]["body"]["stale"], stale)
                self.assertEqual(rows[name]["body"]["count"], 2)
                self.assertIn("max-age=0", rows[name]["cache_control"])

        self.assertIsNone(rows["missing_strict"]["body"]["age_minutes"])
        self.assertIsNone(rows["future_far_strict"]["body"]["age_minutes"])
        self.assertEqual(rows["unknown_health"]["status"], 404)
        self.assertEqual(rows["unknown_health"]["body"]["ok"], False)
        self.assertEqual(rows["trailing_slash"]["status"], 404)
        self.assertEqual(rows["head_failed_strict"]["status"], 503)
        self.assertEqual(rows["head_failed_strict"]["body_length"], 0)

    def test_homepage_uses_configured_domains(self) -> None:
        rows = self.run_cases([
            {
                "name": "home",
                "path": "/",
                "offset_hours": 1,
                "record_name": "proxyip.example.com",
                "include_text": True,
            }
        ])
        body = rows["home"]["body_text"]
        self.assertIn("proxyip.example.com", body)
        self.assertIn("https://list.example.test/current.txt", body)
        self.assertIn("/health/strict", body)
        self.assertNotIn("leilaomi.cc.cd", body)


if __name__ == "__main__":
    unittest.main()
