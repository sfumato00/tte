"""The optional game adapter of the harness (task 10-09-oss-c1-decouple S11).

`e2e/ttekit/adapter.py` is private: it holds the game data the public harness modules need (the fake
MUD's answer to an unknown command, the sample values of pattern variables) and the subcommands of
the real-server capture and MAP toolchain. A public tree has no adapter: every `value()` is its
neutral default and no subcommand is added. That is the normal public case, not an error. The
private tree pins the adapter's values (`e2e/selftest/test_adapter_profile.py`), so a broken adapter
import there cannot fall back to the defaults unnoticed.
"""

from __future__ import annotations

import functools
import importlib
from types import ModuleType

ADAPTER_MODULE = f"{__package__}.adapter"


@functools.cache
def adapter() -> ModuleType | None:
    """The adapter module, or None when the tree has none. An error inside the adapter propagates."""
    try:
        return importlib.import_module(ADAPTER_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name != ADAPTER_MODULE:
            raise
        return None


def value(name: str, default):
    """The adapter's `name`, else `default`."""
    mod = adapter()
    return getattr(mod, name, default) if mod is not None else default
