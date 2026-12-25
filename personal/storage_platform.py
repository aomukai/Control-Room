"""Local storage prerequisites. The filesystem type is a warning filter, not a refusal."""
import logging
import os
from pathlib import Path
import shutil
import sys

logger = logging.getLogger(__name__)


def capacity(path):
    from memories import InputError
    try:
        return shutil.disk_usage(path).free
    except (AttributeError, NotImplementedError, OSError) as error:
        raise InputError("Cannot measure free space. Check the mounted folder and permissions.") from error


def filesystem(path):
    from memories import InputError
    if sys.platform == "win32":
        import ctypes
        volume = ctypes.create_unicode_buffer(32768)
        name = ctypes.create_unicode_buffer(256)
        kernel = ctypes.windll.kernel32
        if (kernel.GetVolumePathNameW(str(path), volume, len(volume))
                and kernel.GetDriveTypeW(volume) == 3
                and kernel.GetVolumeInformationW(volume, None, 0, None, None, None, name, len(name))):
            return name.value.lower()
    elif sys.platform.startswith("linux"):
        fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            info = Path(f"/proc/self/fdinfo/{fd}").read_text()
            mount = next((s.split()[1] for s in info.splitlines() if s.startswith("mnt_id:")), None)
            with open("/proc/self/mountinfo", encoding="utf8", errors="replace") as lines:
                for line in lines:
                    if line.split()[0] == mount:
                        return line.split(" - ", 1)[1].split()[0]
        finally:
            os.close(fd)
    raise InputError("Cannot establish local filesystem guarantees. Choose a supported local disk.")


def check_folder(path, *, backup=False):
    from memories import InputError
    try:
        kind = filesystem(path)
    except OSError as error:
        raise InputError("Cannot inspect storage. Reconnect the volume and check folder permissions.") from error
    if not path.stat().st_mode & 0o222 or not os.access(path, os.W_OK):
        raise InputError("Read-only storage. Check mount options and folder permissions.")
    # The allowlist is advice: a filesystem outside it is reported, never refused,
    # so an operator can accept the risk. Only a target that cannot be inspected,
    # measured or written is refused.
    mode = "backup" if backup else "live"
    if kind == "exfat" and backup:
        if not sys.platform.startswith("linux"):
            logger.warning("exFAT %s storage %s may lack stable file identities. Continuing at the operator's risk.", mode, path)
    elif kind == "tmpfs":
        logger.warning("Volatile %s storage %s is tmpfs and may not survive a reboot. Continuing at the operator's risk.", mode, path)
    elif kind not in {"ext4", "ext3", "xfs", "btrfs", "zfs", "overlay", "ntfs"}:
        logger.warning("Unsupported %s filesystem %s at %s. Continuing at the operator's risk.", mode, kind, path)
    if sys.platform == "win32" and backup:
        logger.warning("Windows archive publication at %s is not durability-qualified. Continuing at the operator's risk.", path)
    return kind
