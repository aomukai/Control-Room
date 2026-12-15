"""Build the personal app source distribution from the checkout and its Mycelium dependency."""

import argparse
from pathlib import Path
import subprocess
import tarfile
import zipfile


ROOT = Path(__file__).resolve().parents[1]
PRODUCT = "control-room"
APP_PATHS = [
    "README.md", "AGENTS.md", "run.sh", "run.bat", "setup.bat", "setup.sh", "service.py",
    "requirements.txt", "package.json", "package-lock.json", "personal", "control-room-memory-worker",
    "docs/architecture/CONTINUITY.md", "docs/architecture/IDENTITY-AND-CORES.md",
    "docs/architecture/CORE-PROVENANCE-AND-DREAMING.md",
    "personal/public/original/styles.css",
    "personal/public/original/audio",
    "personal/public/original/assets/icons",
    "personal/public/original/icons",
]
STORE_MODULES = ("__init__.py", "store.py", "retrieval.py", "memory.py", "engram.py", "associations.py")
EXECUTABLE = ("run.sh", "setup.sh", "control-room-memory-worker")


def collect(mycelium_source):
    """Gather the tracked app files plus the vendored Mycelium store and any licenses."""
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", *APP_PATHS], cwd=ROOT)
    files = {Path(name): ROOT / name for name in tracked.decode().split("\0") if name}
    source = mycelium_source.resolve(strict=True)
    for name in STORE_MODULES:
        files[Path("dependencies/mycelium/mycelium") / name] = source / "mycelium" / name
    for notice in ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING", "NOTICE"):
        for base, prefix in ((source, Path("dependencies/mycelium")), (ROOT, Path())):
            if (base / notice).is_file():
                files[prefix / notice] = base / notice
    return files


def write_tar(files, output):
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, path in sorted(files.items()):
            entry = archive.gettarinfo(str(path), str(Path(PRODUCT) / name))
            entry.uid = entry.gid = 0
            entry.uname = entry.gname = ""
            if str(name) in EXECUTABLE:
                entry.mode = 0o755
            with path.open("rb") as file:
                archive.addfile(entry, file)


def write_zip(files, output):
    """Zip archive, forcing CRLF line endings for the Windows launchers."""
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, path in sorted(files.items()):
            arcname = str(Path(PRODUCT) / name)
            if name.suffix == ".bat":
                text = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n")
                archive.writestr(arcname, text.encode("utf-8"))
            else:
                archive.write(path, arcname)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mycelium-source", required=True, type=Path, help="Mycelium CPU store source directory")
    parser.add_argument("--format", choices=("tar.gz", "zip"), default="tar.gz", help="archive format (default: tar.gz)")
    parser.add_argument("output", type=Path, help="new archive file")
    args = parser.parse_args()
    files = collect(args.mycelium_source)
    for path in files.values():
        if path.is_symlink() or not path.is_file():
            parser.error(f"Missing or unsupported package input: {path}")
    with args.output.open("xb") as output:
        try:
            (write_zip if args.format == "zip" else write_tar)(files, output)
        except BaseException:
            args.output.unlink()
            raise
    print(args.output)


if __name__ == "__main__":
    main()
