# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Opt-in local host and package timeline; independent of the metrics endpoint."""
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import threading
import time
import uuid
import zlib

from bits.log import warning

LOG_LIMIT = 65536
PS_FIELDS = "pid,ppid,rss,%mem,%cpu,etime,args"


def _component(value):
  return re.sub(r"[^a-zA-Z0-9._+-]", "_", str(value)).strip(".") or "_"


def _pack(value):
  return zlib.compress(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode())


def unpack(value):
  return json.loads(zlib.decompress(value))


def regular_open(path, max_size=None):
  """Open only regular, nonsymlink files; never wait on a FIFO."""
  fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or (max_size is not None and st.st_size > max_size):
      raise OSError("not a supported regular file")
    return os.fdopen(fd, "rb")
  except BaseException:
    os.close(fd)
    raise


class HostSampler:
  def __init__(self):
    self.previous_cpu = None
    self.user = str(os.geteuid())

  def sample(self):
    result = {"cpu": None, "memory": None, "memory_total": None, "load": [],
              "cpus": os.cpu_count() or 1, "ps": None}
    try:
      with open("/proc/stat") as f:
        ticks = list(map(int, f.readline().split()[1:9]))
      current = (sum(ticks), ticks[3] + ticks[4])
      if self.previous_cpu is not None:
        total = current[0] - self.previous_cpu[0]
        idle = current[1] - self.previous_cpu[1]
        if total > 0:
          result["cpu"] = max(0, min(100, 100 * (total - idle) / total))
      self.previous_cpu = current
    except (OSError, ValueError, IndexError):
      pass
    try:
      with open("/proc/meminfo") as f:
        mem = {line.split(":")[0]: int(line.split()[1]) for line in f}
      result["memory_total"] = mem["MemTotal"] * 1024
      result["memory"] = (mem["MemTotal"] - mem["MemAvailable"]) * 1024
    except (OSError, ValueError, IndexError, KeyError):
      pass
    try:
      result["load"] = list(os.getloadavg())
    except (OSError, AttributeError):
      pass
    try:
      ps = subprocess.run(["ps", "-ww", "-u", self.user, "-o", PS_FIELDS, "--forest"],
                          capture_output=True, text=True, errors="replace", timeout=2,
                          env=dict(os.environ, LC_ALL="C"))
      result["ps"] = ps.stdout if ps.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
      pass
    return result


class _LogBuffer:
  """Bounded first and last bytes of observed output per sampling interval."""
  def __init__(self):
    self.head = bytearray()
    self.tail = bytearray()
    self.total = 0

  def add(self, line):
    content = (line + "\n").encode("utf-8", errors="replace")
    self.total += len(content)
    n = min(len(content), LOG_LIMIT // 2 - len(self.head))
    self.head.extend(content[:n])
    self.tail.extend(content[n:][-LOG_LIMIT // 2:])
    if len(self.tail) > LOG_LIMIT // 2:
      del self.tail[:-LOG_LIMIT // 2]

  def take(self):
    missing = self.total - len(self.head) - len(self.tail)
    result = self.head + (("\n[... %d bytes omitted ...]\n" % missing).encode() if missing else b"") + self.tail
    self.__init__()
    return result.decode("utf-8", errors="replace")


class _LogTail:
  def __init__(self, path):
    self.path = path
    self.identity = None
    self.offset = 0
    self.prefix = b""
    try:
      with regular_open(path) as f:
        st = os.fstat(f.fileno())
        self.identity = (st.st_dev, st.st_ino)
        self.offset = st.st_size
        self.prefix = f.read(64)
    except OSError:
      pass

  def take(self):
    try:
      with regular_open(self.path) as f:
        st = os.fstat(f.fileno())
        identity = (st.st_dev, st.st_ino)
        prefix = f.read(64)
        if (self.identity != identity or st.st_size < self.offset
            or prefix[:len(self.prefix)] != self.prefix):
          self.offset = 0
        self.prefix = prefix
        self.identity = identity
        n = st.st_size - self.offset
        f.seek(self.offset)
        if n > LOG_LIMIT:
          beginning = f.read(LOG_LIMIT // 2)
          f.seek(st.st_size - LOG_LIMIT // 2)
          data = beginning + ("\n[... %d bytes omitted ...]\n" % (n - LOG_LIMIT)).encode() + f.read(LOG_LIMIT // 2)
        else:
          data = f.read(n)
        self.offset = st.st_size
        return data.decode("utf-8", errors="replace")
    except OSError:
      return ""


class Timeline:
  def __init__(self, log_dir, interval=2, source_log_dir=None):
    if not math.isfinite(interval) or interval <= 0:
      raise ValueError("timeline interval must be finite and positive")
    self.interval = interval
    self.log_dir = Path(log_dir).absolute()
    self.source_log_dir = Path(source_log_dir or self.log_dir).absolute()
    self.run_dir = self.log_dir / "timeline" / uuid.uuid4().hex
    self.run_dir.mkdir(parents=True, mode=0o700)
    self.database = self.run_dir / "timeline.sqlite"
    self.db = sqlite3.connect(str(self.database), check_same_thread=False)
    self.db.executescript("""
      CREATE TABLE samples (ts INTEGER PRIMARY KEY, data BLOB NOT NULL);
      CREATE TABLE packages (id TEXT PRIMARY KEY, name TEXT, version TEXT, hash TEXT,
        arch TEXT, start INTEGER, end INTEGER, result TEXT, code INTEGER, directory TEXT, resource_file TEXT,
        mode TEXT, source_directory TEXT);
      CREATE TABLE logs (package TEXT, ts INTEGER, source TEXT, data BLOB);
      CREATE INDEX log_time ON logs(package, ts);
      CREATE TABLE stages (package TEXT, ts INTEGER, stage TEXT);
    """)
    self.lock = threading.Lock()
    self.stop_event = threading.Event()
    self.ready = threading.Event()
    self.sampler = HostSampler()
    self.active = {}
    self.thread = threading.Thread(target=self._loop, name="bits-timeline", daemon=True)
    self.failed = False

  def start(self):
    self.thread.start()
    self.ready.wait(timeout=3)
    return self

  def _failure(self, exc):
    if not self.failed:
      self.failed = True
      warning("Build timeline monitoring failed: %s", exc)

  def package_started(self, spec, arch, resource_file=None, cached=False):
    try:
      with self.lock:
        key = uuid.uuid4().hex
        name, version, package_hash = (str(spec[k]) for k in ("package", "version", "hash"))
        directory = self.log_dir / ("%s-%s_%s" % tuple(map(_component, (name, version, package_hash))))
        source_directory = self.source_log_dir / directory.name
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        ts = time.time_ns()
        self.db.execute("INSERT INTO packages VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?)",
                        (key, name, version, package_hash, arch, ts, str(directory),
                         str(resource_file) if resource_file else None, "cached" if cached else "source",
                         str(source_directory)))
        self.active[key] = (_LogBuffer(), _LogTail(source_directory / "sccache.log"))
        self.db.commit()
        return key
    except Exception as exc:
      self._failure(exc)
      return None

  def output(self, key, line):
    if not key:
      return
    try:
      with self.lock:
        if key not in self.active:
          return
        if line.strip().startswith("bits:stage:"):
          self.db.execute("INSERT INTO stages VALUES (?, ?, ?)", (key, time.time_ns(), line.strip()[11:]))
        self.active[key][0].add(line)
    except Exception as exc:
      self._failure(exc)

  def _flush_logs(self, key, ts):
    output, cache = self.active[key]
    for source, text in (("build.log", output.take()), ("sccache.log", cache.take())):
      if text:
        self.db.execute("INSERT INTO logs VALUES (?, ?, ?, ?)", (key, ts, source, _pack(text)))

  def package_finished(self, key, code, aborted=False):
    if not key:
      return
    try:
      with self.lock:
        if key not in self.active:
          return
        ts = time.time_ns()
        self._flush_logs(key, ts)
        self.db.execute("UPDATE packages SET end=?, result=?, code=? WHERE id=?",
                        (ts, "aborted" if aborted else "failed" if code else "success", code, key))
        del self.active[key]
        self.db.commit()
    except Exception as exc:
      self._failure(exc)

  def _sample(self):
    ts = time.time_ns()
    sample = self.sampler.sample()
    with self.lock:
      self.db.execute("INSERT OR REPLACE INTO samples VALUES (?, ?)", (ts, _pack(sample)))
      for key in self.active:
        self._flush_logs(key, time.time_ns())
      self.db.commit()

  def _loop(self):
    while True:
      start = time.monotonic()
      try:
        self._sample()
      except Exception as exc:
        self._failure(exc)
      finally:
        self.ready.set()
      if self.stop_event.wait(max(0, self.interval - (time.monotonic() - start))):
        break
    try:
      self._sample()
    except Exception as exc:
      self._failure(exc)

  def finish(self):
    self.stop_event.set()
    self.thread.join(timeout=5)
    if self.thread.is_alive():
      warning("Build timeline sampler did not stop; skipping HTML reports")
      return
    try:
      for key in list(self.active):
        self.package_finished(key, None, aborted=True)
      self.db.close()
      from bits.monitoring.timeline_report import generate_reports
      generate_reports(self.database)
    except Exception as exc:
      self._failure(exc)


def start_timeline(args, work_dir):
  if getattr(args, "buildTimeline", False) is not True:
    return None
  try:
    root = getattr(args, "timelineLogDir", None) or Path(work_dir).parent / "LOGS"
    return Timeline(root, getattr(args, "timelineInterval", 2), Path(work_dir).parent / "LOGS").start()
  except Exception as exc:
    warning("Build timeline could not start: %s", exc)
    return None
