"""Build the personal app source distribution from the checkout and its Mycelium dependency."""

import argparse
from pathlib import Path
import subprocess
import tarfile


ROOT = Path(__file__).resolve().parents[1]
PRODUCT = "control-room"
APP_PATHS = [
    "README.md", "AGENTS.md", "run.sh", "run.bat", "service.py", "setup.sh",
    "requirements.txt", "package.json", "package-lock.json", "personal", "control-room-memory-worker",
    "docs/architecture/CONTINUITY.md", "docs/architecture/IDENTITY-AND-CORES.md",
    "legacy/writing-ide/src/main/resources/public/styles.css",
    "legacy/writing-ide/src/main/resources/public/audio",
    "legacy/writing-ide/src/main/resources/public/assets/icons",
    "legacy/writing-ide/assets/icons", "legacy/writing-ide/node_modules/lucide/LICENSE",
]
STORE_MODULES = ("__init__.py", "store.py", "retrieval.py", "memory.py")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mycelium-source", required=True, type=Path, help="Mycelium CPU store source directory")
    parser.add_argument("output", type=Path, help="new .tar.gz file")
    args = parser.parse_args()
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", *APP_PATHS], cwd=ROOT)
    files = {Path(name): ROOT / name for name in tracked.decode().split("\0") if name}
    source = args.mycelium_source.resolve(strict=True)
    for name in STORE_MODULES:
        files[Path("dependencies/mycelium/mycelium") / name] = source / "mycelium" / name
    for notice in ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING", "NOTICE"):
        for base, prefix in ((source, Path("dependencies/mycelium")), (ROOT, Path())):
            if (base / notice).is_file():
                files[prefix / notice] = base / notice
    for path in files.values():
        if path.is_symlink() or not path.is_file():
            parser.error(f"Missing or unsupported package input: {path}")
    with args.output.open("xb") as output:
        try:
            with tarfile.open(fileobj=output, mode="w:gz") as archive:
                for name, path in sorted(files.items()):
                    entry = archive.gettarinfo(str(path), str(Path(PRODUCT) / name))
                    entry.uid = entry.gid = 0
                    entry.uname = entry.gname = ""
                    with path.open("rb") as file:
                        archive.addfile(entry, file)
        except BaseException:
            args.output.unlink()
            raise
    print(args.output)


if __name__ == "__main__":
    main()
