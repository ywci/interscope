# tests/conftest.py
#
# Environment setup shared by all test suites.  In particular, make the ACL2
# community books discoverable (Homebrew installs them under libexec, which
# ACL2 does not find on its own) so ACL2 unit tests run instead of failing on
# `(include-book "arithmetic-5/top")`.

import os


def pytest_configure(config):
    try:
        from isir.backends.acl2_client import acl2_loadable_books_path
        books = acl2_loadable_books_path()
        if books:
            os.environ.setdefault("ACL2_SYSTEM_BOOKS", books)
    except Exception:
        pass
