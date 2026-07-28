#!/usr/bin/env python3
"""Create privileged OCI data-volume directories without following symlinks."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import time
from pathlib import Path, PurePosixPath


STAMP_RE = re.compile(r"^bootstrap-[0-9]{8}T[0-9]{6}Z-[0-9]+$")
RELEASE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
DIRECTORY_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def _identity(user: str, group: str) -> tuple[int, int]:
    import grp
    import pwd

    return pwd.getpwnam(user).pw_uid, grp.getgrnam(group).gr_gid


def ensure_relative_directory(
    root_fd: int,
    relative: str,
    *,
    uid: int,
    gid: int,
    mode: int,
    exclusive: bool = False,
) -> None:
    path = PurePosixPath(relative)
    parts = path.parts
    if not parts or path.is_absolute() or any(part in {"", ".", ".."} for part in parts):
        raise RuntimeError(f"unsafe persistent directory path: {relative}")
    current_fd = os.dup(root_fd)
    try:
        for index, part in enumerate(parts):
            final = index == len(parts) - 1
            created = False
            try:
                os.mkdir(part, 0o700 if final else 0o755, dir_fd=current_fd)
                created = True
                os.fsync(current_fd)
            except FileExistsError:
                if final and exclusive:
                    raise RuntimeError(f"persistent directory already exists: {relative}")
            child_fd = os.open(part, DIRECTORY_FLAGS, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = child_fd
            metadata = os.fstat(current_fd)
            if not stat.S_ISDIR(metadata.st_mode):
                raise RuntimeError(f"persistent path is not a directory: {relative}")
            if final:
                os.fchown(current_fd, uid, gid)
                os.fchmod(current_fd, mode)
                os.fsync(current_fd)
            elif created:
                # Intermediate directories are fixed by their own explicit
                # layout entries before any child path is prepared.
                os.fsync(current_fd)
    finally:
        os.close(current_fd)


def ensure_relative_regular_file(
    root_fd: int,
    relative: str,
    *,
    uid: int,
    gid: int,
    mode: int,
) -> None:
    path = PurePosixPath(relative)
    parts = path.parts
    if len(parts) < 2 or path.is_absolute() or any(part in {"", ".", ".."} for part in parts):
        raise RuntimeError(f"unsafe persistent file path: {relative}")
    current_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            child_fd = os.open(part, DIRECTORY_FLAGS, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = child_fd
        name = parts[-1]
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        created = False
        try:
            descriptor = os.open(name, flags, dir_fd=current_fd)
        except FileNotFoundError:
            descriptor = os.open(
                name,
                flags | os.O_CREAT | os.O_EXCL,
                mode,
                dir_fd=current_fd,
            )
            created = True
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise RuntimeError(f"persistent path is not a single-link regular file: {relative}")
            if created:
                os.fchown(descriptor, uid, gid)
                os.fchmod(descriptor, mode)
            elif (
                metadata.st_uid != uid
                or metadata.st_gid != gid
                or stat.S_IMODE(metadata.st_mode) != mode
            ):
                raise RuntimeError(f"persistent file identity is invalid: {relative}")
            os.fsync(descriptor)
            os.fsync(current_fd)
        finally:
            os.close(descriptor)
    finally:
        os.close(current_fd)


def prepare_bootstrap_layout(root: Path) -> dict[str, object]:
    root = root.resolve(strict=True)
    root_fd = os.open(root, DIRECTORY_FLAGS)
    try:
        twnstock_uid, twnstock_gid = _identity("twnstock", "twnstock")
        specs = (
            ("db", twnstock_uid, twnstock_gid, 0o755),
            ("db/releases", twnstock_uid, twnstock_gid, 0o755),
            ("site", twnstock_uid, twnstock_gid, 0o755),
            ("site/releases", twnstock_uid, twnstock_gid, 0o755),
            ("state", twnstock_uid, twnstock_gid, 0o755),
            ("restore-drills", twnstock_uid, twnstock_gid, 0o750),
            ("state/backup-verifications", twnstock_uid, twnstock_gid, 0o750),
            ("bootstrap-sealed", 0, 0, 0o700),
            ("locks", 0, twnstock_gid, 0o750),
        )
        for relative, uid, gid, mode in specs:
            ensure_relative_directory(root_fd, relative, uid=uid, gid=gid, mode=mode)
        for name in ("pipeline.lock", "backup.lock"):
            ensure_relative_regular_file(
                root_fd,
                f"locks/{name}",
                uid=twnstock_uid,
                gid=twnstock_gid,
                mode=0o660,
            )
        os.fsync(root_fd)
    finally:
        os.close(root_fd)
    return {"status": "success", "root": str(root), "prepared": [row[0] for row in specs]}


def _current_release_name(root_fd: int, authority: str) -> str | None:
    authority_fd = os.open(authority, DIRECTORY_FLAGS, dir_fd=root_fd)
    try:
        try:
            metadata = os.stat("current", dir_fd=authority_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISLNK(metadata.st_mode):
            raise RuntimeError(f"{authority}/current is not a symbolic link")
        target = PurePosixPath(os.readlink("current", dir_fd=authority_fd))
    finally:
        os.close(authority_fd)
    expected_length = 3 if authority == "site" else 2
    if (
        target.is_absolute()
        or len(target.parts) != expected_length
        or target.parts[0] != "releases"
        or not RELEASE_COMPONENT_RE.fullmatch(target.parts[1])
        or (authority == "site" and target.parts[2] != "dist")
    ):
        raise RuntimeError(f"{authority}/current has an unsafe bootstrap target")
    return target.parts[1]


def scavenge_bootstrap_releases(root: Path) -> dict[str, object]:
    """Quarantine and delete only unreferenced crash-left bootstrap releases."""

    root = root.resolve(strict=True)
    root_fd = os.open(root, DIRECTORY_FLAGS)
    removed: list[str] = []
    try:
        referenced = {
            "db": _current_release_name(root_fd, "db"),
            "site": _current_release_name(root_fd, "site"),
        }
        sealed_fd = os.open("bootstrap-sealed", DIRECTORY_FLAGS, dir_fd=root_fd)
        try:
            for authority in ("db", "site"):
                authority_fd = os.open(authority, DIRECTORY_FLAGS, dir_fd=root_fd)
                try:
                    releases_fd = os.open("releases", DIRECTORY_FLAGS, dir_fd=authority_fd)
                finally:
                    os.close(authority_fd)
                try:
                    for name in sorted(os.listdir(releases_fd)):
                        if not STAMP_RE.fullmatch(name) or name == referenced[authority]:
                            continue
                        quarantine = (
                            f".orphan-{authority}-{name}-{os.getpid()}-{time.time_ns()}"
                        )
                        os.rename(
                            name,
                            quarantine,
                            src_dir_fd=releases_fd,
                            dst_dir_fd=sealed_fd,
                        )
                        os.fsync(releases_fd)
                        os.fsync(sealed_fd)
                        quarantined_path = root / "bootstrap-sealed" / quarantine
                        metadata = quarantined_path.lstat()
                        if stat.S_ISDIR(metadata.st_mode) and not stat.S_ISLNK(metadata.st_mode):
                            shutil.rmtree(quarantined_path)
                        else:
                            quarantined_path.unlink()
                        os.fsync(sealed_fd)
                        removed.append(f"{authority}/releases/{name}")
                finally:
                    os.close(releases_fd)
        finally:
            os.close(sealed_fd)
        os.fsync(root_fd)
    finally:
        os.close(root_fd)
    return {"status": "success", "root": str(root), "removed": removed}


def bootstrap_marker_status(root: Path) -> dict[str, object]:
    root = root.resolve(strict=True)
    root_fd = os.open(root, DIRECTORY_FLAGS)
    try:
        state_fd = os.open("state", DIRECTORY_FLAGS, dir_fd=root_fd)
        try:
            try:
                metadata = os.stat(
                    "bootstrap-complete",
                    dir_fd=state_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                return {"status": "success", "root": str(root), "complete": False}
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or metadata.st_uid != 0
                or metadata.st_gid != 0
                or stat.S_IMODE(metadata.st_mode) != 0o644
                or metadata.st_size != 0
            ):
                raise RuntimeError("bootstrap completion marker identity is invalid")
            return {"status": "success", "root": str(root), "complete": True}
        finally:
            os.close(state_fd)
    finally:
        os.close(root_fd)


def mark_bootstrap_complete(root: Path) -> dict[str, object]:
    root = root.resolve(strict=True)
    root_fd = os.open(root, DIRECTORY_FLAGS)
    try:
        state_fd = os.open("state", DIRECTORY_FLAGS, dir_fd=root_fd)
        try:
            descriptor = os.open(
                "bootstrap-complete",
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
                0o644,
                dir_fd=state_fd,
            )
            try:
                os.fchown(descriptor, 0, 0)
                os.fchmod(descriptor, 0o644)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.fsync(state_fd)
        finally:
            os.close(state_fd)
        os.fsync(root_fd)
    finally:
        os.close(root_fd)
    return {"status": "success", "root": str(root), "complete": True}


def create_bootstrap_release(root: Path, stamp: str) -> dict[str, str]:
    if not STAMP_RE.fullmatch(stamp):
        raise RuntimeError("bootstrap release stamp is invalid")
    root = root.resolve(strict=True)
    root_fd = os.open(root, DIRECTORY_FLAGS)
    try:
        uid, gid = _identity("twnstock", "twnstock")
        database_relative = f"db/releases/{stamp}"
        site_root_relative = f"site/releases/{stamp}"
        site_dist_relative = f"{site_root_relative}/dist"
        ensure_relative_directory(
            root_fd,
            database_relative,
            uid=uid,
            gid=gid,
            mode=0o750,
            exclusive=True,
        )
        ensure_relative_directory(
            root_fd,
            site_root_relative,
            uid=uid,
            gid=gid,
            mode=0o750,
            exclusive=True,
        )
        ensure_relative_directory(
            root_fd,
            site_dist_relative,
            uid=uid,
            gid=gid,
            mode=0o750,
            exclusive=True,
        )
        os.fsync(root_fd)
    finally:
        os.close(root_fd)
    return {
        "status": "success",
        "database_release": str(root / database_relative),
        "site_release_root": str(root / site_root_relative),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/srv/twn-stock"))
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("prepare-bootstrap-layout")
    subparsers.add_parser("scavenge-bootstrap-releases")
    subparsers.add_parser("bootstrap-marker-status")
    subparsers.add_parser("mark-bootstrap-complete")
    release = subparsers.add_parser("create-bootstrap-release")
    release.add_argument("--stamp", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if os.geteuid() != 0:
        raise SystemExit("secure data-directory preparation must run as root")
    if args.command == "prepare-bootstrap-layout":
        report = prepare_bootstrap_layout(args.root)
    elif args.command == "create-bootstrap-release":
        report = create_bootstrap_release(args.root, args.stamp)
    elif args.command == "scavenge-bootstrap-releases":
        report = scavenge_bootstrap_releases(args.root)
    elif args.command == "bootstrap-marker-status":
        report = bootstrap_marker_status(args.root)
    else:
        report = mark_bootstrap_complete(args.root)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("complete", True) else 3


if __name__ == "__main__":
    raise SystemExit(main())
