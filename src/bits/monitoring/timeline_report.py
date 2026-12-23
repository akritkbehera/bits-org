# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build standalone per-package reports from the indexed local timeline."""
import base64
import gzip
import json
import os
from pathlib import Path
import sqlite3

from bits.log import warning
from bits.monitoring.timeline import regular_open, unpack


def _resources(package):
  path = package["resource_file"]
  if not path:
    return []
  try:
    with regular_open(path, 64 * 1024**2) as f:
      raw = f.read(64 * 1024**2 + 1)
      if len(raw) > 64 * 1024**2:
        return []
      rows = json.loads(raw)
    return [{"t": x["timestamp_ns"] / 1e9, "cpu": x["cpu"],
             "rss": x["rss"] / 1024**3, "pss": x.get("pss", 0) / 1024**3}
            for x in rows if package["start"] <= x.get("timestamp_ns", 0) <= package["end"]]
  except (OSError, ValueError, TypeError, KeyError):
    return []


def report_data(db, target):
  start, end = target["start"], target["end"]
  rows = db.execute("SELECT * FROM packages WHERE start<? AND end>? ORDER BY start", (end, start))
  packages = []
  count = db.execute("SELECT count(*) FROM logs WHERE ts BETWEEN ? AND ?", (start, end)).fetchone()[0]
  budget = max(256, 64 * 1024**2 // max(1, count))

  def log_excerpt(data):
    text = unpack(data)
    if len(text) <= budget:
      return text
    half = budget // 2
    return text[:half] + "\n[... report excerpt shortened ...]\n" + text[-half:]

  for row in rows:
    p = dict(row)
    p["resources"] = [x for x in _resources(p) if start / 1e9 <= x["t"] <= end / 1e9]
    p["logs"] = [{"t": ts / 1e9, "source": source, "text": log_excerpt(data)}
                 for ts, source, data in db.execute(
                   "SELECT ts,source,data FROM logs WHERE package=? AND ts BETWEEN ? AND ? ORDER BY ts",
                   (p["id"], start, end))]
    p["stages"] = [{"t": ts / 1e9, "stage": stage} for ts, stage in db.execute(
      "SELECT ts,stage FROM stages WHERE package=? AND ts<=? ORDER BY ts", (p["id"], end))]
    p["start"] /= 1e9
    p["end"] /= 1e9
    # Paths are implementation details, not report data.
    del p["directory"], p["resource_file"], p["source_directory"]
    packages.append(p)
  samples = [{"t": ts / 1e9, **unpack(data)} for ts, data in db.execute(
    "SELECT ts,data FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ts", (start, end))]
  if not samples:
    # Very short builds may finish between host ticks; label the nearest observation honestly.
    row = db.execute("SELECT ts,data FROM samples ORDER BY abs(ts-?) LIMIT 1", (start,)).fetchone()
    if row:
      samples.append({"t": row[0] / 1e9, **unpack(row[1])})
  stats = None
  try:
    path = Path(target["source_directory"]) / "stats.json"
    if path.stat().st_mtime_ns >= start:
      with regular_open(path, 8 * 1024**2) as f:
        raw = f.read(8 * 1024**2 + 1)
        if len(raw) <= 8 * 1024**2:
          stats = json.loads(raw)
  except (OSError, ValueError):
    pass
  return {"start": start / 1e9, "end": end / 1e9, "target": target["id"],
          "packages": packages, "samples": samples, "sccache_stats": stats}


def generate_reports(database):
  template = Path(__file__).with_name("timeline.html").read_text(encoding="utf-8")
  db = sqlite3.connect(str(database))
  db.row_factory = sqlite3.Row
  try:
    targets = list(db.execute("SELECT * FROM packages WHERE end IS NOT NULL ORDER BY start"))
    for target in targets:
      try:
        data = report_data(db, target)
        payload = base64.b64encode(gzip.compress(json.dumps(data, ensure_ascii=True,
          separators=(",", ":"), allow_nan=False).encode(), compresslevel=5)).decode()
        directory = Path(target["directory"])
        if directory.is_symlink():
          raise OSError("refusing to write a report through a symlinked directory")
        output = directory / "index.html"
        temporary = directory / (".timeline-%s.html" % target["id"])
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
          with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(template.replace("__TIMELINE_PAYLOAD__", payload))
          temporary.replace(output)
        finally:
          if temporary.exists():
            temporary.unlink()
      except Exception as exc:
        warning("Could not generate timeline for %s: %s", target["name"], exc)
  finally:
    db.close()
