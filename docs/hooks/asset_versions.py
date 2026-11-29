"""MkDocs hook: link extra_css and extra_javascript with a version, `stylesheets/brand.css?v=<hash>`.

GitHub Pages lets a browser reuse a file for 10 minutes, so right after a deploy a returning visitor could get the
new pages with the old brand.css. Material versions its own bundles, but not these, so this adds `?v=` and the first
10 hex of each file's sha256 to their URLs: a changed file gets a URL no browser has cached. Only the standard
library is used, so tests/test_docs.py can import this file without MkDocs installed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any


def versioned(path: str, docs_dir: Path) -> str:
    """`path?v=<hash>` for a file under docs/; a URL (or a path already versioned) as it is."""
    if "://" in path or path.startswith("//") or "?" in path:
        return path
    digest = hashlib.sha256((docs_dir / path).read_bytes()).hexdigest()[:10]
    return f"{path}?v={digest}"


def on_config(config: Any) -> Any:
    docs_dir = Path(config["docs_dir"])
    config["extra_css"] = [versioned(path, docs_dir) for path in config["extra_css"]]
    for i, script in enumerate(config["extra_javascript"]):
        if isinstance(script, str):
            config["extra_javascript"][i] = versioned(script, docs_dir)
        else:  # MkDocs 1.5+: a script with attributes (type: module, async, defer)
            script.path = versioned(script.path, docs_dir)
    return config
