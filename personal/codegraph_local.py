"""Optional CodeGraph stdio server for explicitly indexed native IDE roots."""
import json
from pathlib import Path


def server(session):
    if not getattr(session, "native", False) or session.profile != "ide" or not session.path:
        return None
    try:
        config = json.loads((Path.home() / ".config/codegraph-local/projects.json").read_text())
        root = Path(session.path).resolve(strict=True)
        if str(root) not in config["projects"].values():
            return None
        binary = Path(config["command"])
        if not binary.is_absolute() or not binary.is_file() or not (root / ".codegraph/codegraph.db").is_file():
            return None
        return dict(name="codegraph", command=str(binary),
                    args=["serve", "--mcp", "--no-telemetry", "--path", str(root)], env=[])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
