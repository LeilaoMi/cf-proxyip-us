from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import build_dataset as bd

ROOT = Path(__file__).resolve().parents[1]


class ValidateOutputsTest(unittest.TestCase):
    def test_validate_outputs_script_passes(self) -> None:
        result = subprocess.run(
            [sys.executable, "scripts/validate_outputs.py"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=True,
        )
        data = json.loads(result.stdout)
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(data["valid_count"], 5)


def _load_validate():
    spec = importlib.util.spec_from_file_location("validate_outputs", ROOT / "scripts" / "validate_outputs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RecordNameAlignmentTest(unittest.TestCase):
    def test_any_record_label_aligns(self) -> None:
        validate = _load_validate()
        for configured in (
            "proxyip.example.com",
            "px.example.com",
            "px.sub.example.com",
            "PX.example.com",
            "example.com",
        ):
            with mock.patch.dict(os.environ, {"PROXYIP_RECORD_NAME": configured}):
                written = bd.dns_record_name()
            self.assertEqual(written, configured.lower(), configured)
            self.assertTrue(validate.record_name_aligned(written, configured), configured)

    def test_legacy_first_label_and_mismatch(self) -> None:
        validate = _load_validate()
        self.assertTrue(validate.record_name_aligned("proxyip", "proxyip.example.com"))
        self.assertFalse(validate.record_name_aligned("proxyip", "px.example.com"))
        self.assertFalse(validate.record_name_aligned("", "px.example.com"))
        self.assertFalse(validate.record_name_aligned(123, "123.example.com"))
        self.assertFalse(validate.record_name_aligned(None, "px.example.com"))


if __name__ == "__main__":
    unittest.main()
