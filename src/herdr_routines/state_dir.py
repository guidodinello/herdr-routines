"""Where herdr-routines keeps its state. A leaf module: any module can import it."""

import os
from pathlib import Path


def state_dir() -> Path:
    """`$HERDR_PLUGIN_STATE_DIR` if set and not empty, else `~/.local/state/herdr-routines`.

    The value is used as given: a leading `~` is not expanded."""
    plugin_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if plugin_dir:
        return Path(plugin_dir)
    return Path.home() / ".local" / "state" / "herdr-routines"
