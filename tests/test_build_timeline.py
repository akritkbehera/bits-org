# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
import base64
import gzip
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from bits.monitoring.timeline import Timeline, LOG_LIMIT, _LogBuffer, _LogTail, start_timeline
from bits.monitoring.timeline_report import report_data
from argparse import Namespace
import sqlite3


def read_report(path):
  match = re.search(r'<script id="data" type="application/octet-stream">([^<]+)</script>', path.read_text())
  return json.loads(gzip.decompress(base64.b64decode(match.group(1))))


class TestBuildTimeline(unittest.TestCase):
  def test_disabled_does_not_create_directory(self):
    with tempfile.TemporaryDirectory() as tmp:
      self.assertIsNone(start_timeline(Namespace(), Path(tmp) / "sw"))
      self.assertFalse((Path(tmp) / "LOGS").exists())

  def test_overlapping_packages_and_embedded_logs(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      t = Timeline(root, interval=60)
      sample = {"cpu": 25, "memory": 1024, "memory_total": 2048, "load": [1, 2, 3], "cpus": 4,
                "ps": "123 1 4 0 0 1:00 \\_ cc1plus </script>"}
      with patch.object(t.sampler, "sample", return_value=sample):
        t.start()
        self.assertTrue(t.ready.is_set())
        gcc = t.package_started({"package": "gcc", "version": "14", "hash": "a"}, "el9")
        sherpa = t.package_started({"package": "sherpa", "version": "2", "hash": "b"}, "el9")
        t.output(sherpa, "bits:stage:recipe")
        t.output(sherpa, "compiling </script>")
        (root / "sherpa-2_b" / "sccache.log").write_text("cache hit\n")
        t._sample()
        t.package_finished(gcc, 0)
        t.package_finished(sherpa, 7)
        other = t.package_started({"package": "other", "version": "1", "hash": "c"}, "el9")
        t.package_finished(other, 0)
        t.finish()
      data = read_report(root / "sherpa-2_b" / "index.html")
      self.assertEqual({p["name"] for p in data["packages"]}, {"gcc", "sherpa"})
      primary = next(p for p in data["packages"] if p["id"] == sherpa)
      self.assertEqual(primary["result"], "failed")
      self.assertEqual(primary["code"], 7)
      self.assertEqual(primary["stages"][0]["stage"], "recipe")
      self.assertTrue(any("compiling </script>" in x["text"] for x in primary["logs"]))
      self.assertTrue(any("cache hit" in x["text"] for x in primary["logs"]))
      self.assertEqual(data["samples"][0]["ps"], sample["ps"])
      self.assertTrue(t.database.exists())
      with sqlite3.connect(t.database) as db:
        db.row_factory = sqlite3.Row
        target = db.execute("SELECT * FROM packages WHERE id=?", (sherpa,)).fetchone()
        self.assertEqual(report_data(db, target)["target"], sherpa)

  def test_nonregular_logs_and_truncated_old_file(self):
    with tempfile.TemporaryDirectory() as tmp:
      path = Path(tmp) / "sccache.log"
      os.mkfifo(path)
      self.assertEqual(_LogTail(path).take(), "")
      path.unlink()
      path.write_text("old" * 100)
      tail = _LogTail(path)
      path.write_text("new" * 200)
      self.assertEqual(tail.take(), "new" * 200)

  def test_runner_records_real_failed_command(self):
    from bits.build import run
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      timeline = Timeline(root, interval=60).start()
      spec = {"package": "A", "version": "1", "revision": "1", "hash": "a",
              "is_devel_pkg": False, "requires": []}
      args = Namespace(builders=1, debug=False, resourceMonitoring=False,
                       workDir=tmp, architecture="slc7_x86-64", _build_timeline=timeline)
      with patch.object(run, "report_build_failure", return_value="failed") as fail:
        result = run.run_build_command(None, "A", {"A": spec}, args,
          ["/bin/bash", "-c", "echo bits:stage:recipe; echo compiler-error; exit 7"],
          None, tmp, tmp, None)
        self.assertEqual(result, "failed")
        self.assertEqual(fail.call_args.args[5], 7)
      timeline.finish()
      data = read_report(root / "A-1_a" / "index.html")
      self.assertEqual(data["packages"][0]["code"], 7)
      self.assertIn("compiler-error", data["packages"][0]["logs"][0]["text"])
      self.assertEqual((root / "A-1_a" / "index.html").stat().st_mode & 0o777, 0o600)

  def test_log_budget_preserves_head_and_tail(self):
    buffer = _LogBuffer()
    buffer.add("first")
    buffer.add("x" * LOG_LIMIT * 3)
    buffer.add("last")
    out = buffer.take()
    self.assertTrue(out.startswith("first"))
    self.assertTrue(out.endswith("last\n"))
    self.assertIn("bytes omitted", out)
    self.assertLess(len(out), LOG_LIMIT + 100)
    self.assertEqual(buffer.take(), "")


if __name__ == "__main__":
  unittest.main()
