"""Smoke tests for the repository skeleton (step 1).

Step 7 will extend this file with real CLI tests.
"""

import importlib


def test_mail_server_package_imports():
    """The mail_server package must be importable."""
    module = importlib.import_module("mail_server")
    assert module is not None
