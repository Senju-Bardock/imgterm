"""
Builds the optional native engine (imgterm_native/imgterm_core.c) while installing.

The engine is compiled with the very same routine imgterm uses at run time and that
`python build_native.py` uses (imgterm._compile_native: cc / gcc / clang, or $CC), so there
is a single, tested way to build it. It is a PLAIN shared library loaded with ctypes, not a
Python extension, therefore:

* the wheel is tagged  py3-none-<platform>  : one wheel per operating system / CPU that works
  with every Python 3 version (not one per Python version);
* if there is no C compiler the installation still succeeds and imgterm runs in pure Python
  (same output, slower), unless IMGTERM_REQUIRE_NATIVE=1 is set (the release builds set it so
  that a wheel can never be published without its engine).
"""
import os
import sys
from pathlib import Path

from setuptools import setup
from setuptools.command.bdist_wheel import bdist_wheel
from setuptools.command.build_py import build_py
from setuptools.dist import Distribution

HERE = Path(__file__).resolve().parent


class BuildPyWithEngine(build_py):
    def run(self):
        super().run()
        if self.dry_run:
            return
        sys.path.insert(0, str(HERE))
        import imgterm

        source = HERE / "imgterm_native" / "imgterm_core.c"
        target = Path(self.build_lib) / "imgterm_native" / imgterm._lib_name()
        target.parent.mkdir(parents=True, exist_ok=True)
        if imgterm._compile_native(source, target):
            print("imgterm: built the native engine ->", target.name)
        elif os.environ.get("IMGTERM_REQUIRE_NATIVE", "").strip().lower() in ("1", "true", "yes", "on"):
            raise RuntimeError("IMGTERM_REQUIRE_NATIVE is set but the C engine could not be built "
                               "(no working C compiler found: tried $CC, cc, gcc, clang)")
        else:
            print("WARNING: no working C compiler found (tried $CC, cc, gcc, clang): imgterm will "
                  "run in pure Python (same output, slower).", file=sys.stderr)


class BinaryDistribution(Distribution):
    """Says "this package contains compiled code": the wheel is platform-specific and its files go to
    the platform library folder (there are no Extension objects, the engine is built by BuildPyWithEngine)."""

    def has_ext_modules(self):
        return True


class PlatformWheel(bdist_wheel):
    """A wheel that depends on the operating system and CPU, but not on the Python version."""

    def get_tag(self):
        _python, _abi, platform = super().get_tag()
        return "py3", "none", platform


setup(distclass=BinaryDistribution, cmdclass={"build_py": BuildPyWithEngine, "bdist_wheel": PlatformWheel})
