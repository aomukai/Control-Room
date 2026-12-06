"""Read-only SDK installation mounted into the projectless Workbench process."""

from pathlib import Path
import shutil


def sdk_launch(omp_command):
    root = Path(__file__).resolve().parent
    modules = root / "omp-sdk" / "node_modules"
    if not (modules / "@oh-my-pi/pi-coding-agent/src/sdk.ts").is_file():
        raise RuntimeError("Install the Workbench SDK with npm ci --prefix personal/omp-sdk --ignore-scripts.")
    mounts = [(modules, "/runtime/node_modules"), (root / "omp_workbench.mjs", "/runtime/omp_workbench.mjs")]
    # The distributed standalone omp is a Bun executable. Ordinary Bun also
    # supports installations where omp itself is a script or package launcher.
    bun = shutil.which("bun")
    if bun:
        return bun, {}, mounts
    with Path(omp_command).open("rb") as executable:
        if executable.read(4) != b"\x7fELF":
            raise RuntimeError("Oh My Pi Workbench chat requires Bun 1.4.4+ or the standalone omp executable.")
    return str(omp_command), {"BUN_BE_BUN": "1"}, mounts
