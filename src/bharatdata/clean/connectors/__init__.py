"""One module per dataset; each calls ``@register(<slug>)`` on its clean() function.

Modules here are imported automatically by ``bharatdata.clean.dispatch.load_connectors``.
A connector must ship with a golden test: ``tests/golden/<slug>/`` holds the raw
fixture, the expected cleaned records and the expected fix report, and
``tests/test_golden.py`` fails if a registered connector has none.
"""
