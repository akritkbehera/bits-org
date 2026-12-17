# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

"""Compiler calls in a generated package build use an available sccache."""

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from bits import paths


def _setup_block():
  template = (Path(paths.SCRIPTS_DIR) / "build_template.sh").read_text()
  start = template.index("bits_enable_sccache() {")
  end = template.index("\n}\nbits_enable_sccache", start) + 2
  return template[start:end].replace("%%", "%") + "\nbits_enable_sccache\n"


class SccacheTemplateTest(unittest.TestCase):
  def test_generated_template_has_shell_syntax(self):
    template = (Path(paths.SCRIPTS_DIR) / "build_template.sh").read_text()
    values = {name: "" for name in re.findall(r"%\(([^)]+)\)s", template)}
    values["incremental_recipe"] = ":"
    generated = template % values
    result = subprocess.run(["bash", "-n"], input=generated,
                            capture_output=True, text=True)
    self.assertEqual(result.returncode, 0, result.stderr)

  def test_path_compiler_and_cmake_launcher_each_call_sccache_once(self):
    with tempfile.TemporaryDirectory() as root:
      root = Path(root)
      bindir = root / "bin"
      bindir.mkdir()
      log = root / "calls"
      compiler = bindir / "gcc"
      compiler.write_text("#!/bin/sh\nexit 0\n")
      compiler.chmod(0o755)
      cache = bindir / "sccache"
      cache.write_text('#!/bin/sh\necho "$1" >> "$CALLS"\nexec "$@"\n')
      cache.chmod(0o755)
      env = dict(os.environ, PATH=str(bindir) + ":/usr/bin:/bin", CALLS=str(log),
                 BUILDROOT=str(root / "build"), BUILDDIR=str(root / "build" / "p"),
                 INSTALLROOT=str(root / "install"), SOURCEDIR=str(root / "source"),
                 WORK_DIR=str(root))
      script = (_setup_block() +
                'gcc -c x.c\n"$CMAKE_C_COMPILER_LAUNCHER" '
                '"$BITS_SCCACHE_WRAPPER_DIR/gcc" -c x.c\n')
      result = subprocess.run(["bash", "-e", "-c", script], env=env,
                              capture_output=True, text=True)
      self.assertEqual(result.returncode, 0, result.stderr)
      self.assertEqual(log.read_text().splitlines(), [str(compiler), str(compiler)])
      self.assertEqual((root / "build" / ".sccache-wrappers" / "gcc").is_symlink(), True)

  def test_no_sccache_keeps_compiler_and_launcher_unchanged(self):
    with tempfile.TemporaryDirectory() as root:
      root = Path(root)
      bindir = root / "bin"
      bindir.mkdir()
      compiler = bindir / "gcc"
      compiler.write_text("#!/bin/sh\necho direct\n")
      compiler.chmod(0o755)
      env = dict(os.environ, PATH=str(bindir) + ":/usr/bin:/bin",
                 BUILDROOT=str(root / "build"), BUILDDIR=str(root / "build" / "p"),
                 INSTALLROOT=str(root / "install"), SOURCEDIR=str(root / "source"),
                 WORK_DIR=str(root), CMAKE_C_COMPILER_LAUNCHER="custom-launcher")
      script = _setup_block() + 'gcc\necho "$CMAKE_C_COMPILER_LAUNCHER"\n'
      result = subprocess.run(["bash", "-e", "-c", script], env=env,
                              capture_output=True, text=True)
      self.assertEqual(result.returncode, 0, result.stderr)
      self.assertEqual(result.stdout.splitlines(), ["direct", "custom-launcher"])

  @unittest.skipUnless(shutil.which("cmake") and shutil.which("cc"), "needs CMake and a C compiler")
  def test_cmake_compile_uses_real_compiler_through_one_cache_wrapper(self):
    with tempfile.TemporaryDirectory() as root:
      root = Path(root)
      bindir = root / "bin"
      bindir.mkdir()
      cache = bindir / "sccache"
      cache.write_text('#!/bin/sh\necho "$1" >> "$CALLS"\nexec "$@"\n')
      cache.chmod(0o755)
      project = root / "project"
      project.mkdir()
      (project / "CMakeLists.txt").write_text(
          'cmake_minimum_required(VERSION 3.17)\nproject(cache_check C)\nadd_library(check STATIC check.c)\n')
      (project / "check.c").write_text("int check(void) { return 1; }\n")
      log = root / "calls"
      env = dict(os.environ, PATH=str(bindir) + ":/usr/bin:/bin", CALLS=str(log),
                 BUILDROOT=str(root / "build"), BUILDDIR=str(root / "build" / "p"),
                 INSTALLROOT=str(root / "install"), SOURCEDIR=str(root / "source"),
                 WORK_DIR=str(root))
      command = "cmake -S {} -B {} >/dev/null && cmake --build {} >/dev/null".format(
          shlex.quote(str(project)), shlex.quote(str(root / "cmake-build")),
          shlex.quote(str(root / "cmake-build")))
      result = subprocess.run(["bash", "-e", "-c", _setup_block() + command],
                              env=env, capture_output=True, text=True)
      self.assertEqual(result.returncode, 0, result.stderr)
      self.assertTrue(log.exists())
      self.assertTrue(all(".sccache-wrappers" not in path for path in log.read_text().splitlines()))
