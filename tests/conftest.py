# tests/conftest.py
#
# Environment setup shared by all test suites.  In particular, make the ACL2
# community books discoverable (Homebrew installs them under libexec, which
# ACL2 does not find on its own) so ACL2 unit tests run instead of failing on
# `(include-book "arithmetic-5/top")`.

import os
from pathlib import Path


def pytest_configure(config):
    # Resolve the project-built toolchain without requiring PATH setup: the
    # venv (iverilog/vvp/bison/m4) and third_party/bin (ACL2's saved image)
    # come before anything the shell already had, so the tests never fall
    # back to a broken system ACL2 or skip for a tool that IS installed.
    _root = Path(__file__).resolve().parent.parent
    for _bindir in (_root / ".venv" / "bin", _root / "third_party" / "bin"):
        if _bindir.is_dir():
            _existing = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{_bindir}{os.pathsep}{_existing}"
    try:
        from isir.backends.acl2_client import acl2_loadable_books_path
        books = acl2_loadable_books_path()
        if books:
            os.environ.setdefault("ACL2_SYSTEM_BOOKS", books)
    except Exception:
        pass
