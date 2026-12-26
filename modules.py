#!/usr/bin/env python3
"""Builds Pingu Launcher's pingu_policy module for Valve's SteamOS kernels.

plan    records the kernels Valve lists and prints those without a current module, as a job matrix.
build   builds the module for one kernel of that matrix, tests it in a VM and writes its metadata.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MIRROR = "https://steamdeck-packages.steamos.cloud/archlinux-mirror"
# Stable (jupiter-3.9), then beta (jupiter-3.10), then the development one.
REPOS = ("jupiter-3.9", "jupiter-3.10", "jupiter-main")
# The module build refuses older kernels.
OLDEST_KERNEL = (6, 6)
# Every kernel seen so far: installs stay on kernels that a channel no longer lists.
RECORD = ROOT / "kernels.json"
RECORD_KEYS = (
    "repository",
    "kernel_package",
    "kernel_sha256",
    "headers_package",
    "headers_sha256",
)
MATRIX_LIMIT = 256


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download(url: str, destination: Path, checksum: str) -> None:
    if destination.exists() and sha256(destination) == checksum:
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    print(f"downloading {url}", flush=True)
    with (
        urllib.request.urlopen(url, timeout=120) as response,
        partial.open("wb") as sink,
    ):
        shutil.copyfileobj(response, sink)
    if sha256(partial) != checksum:
        partial.unlink()
        raise ValueError(f"checksum mismatch for {url}")
    partial.rename(destination)


def read_database(repo: str, cache: Path) -> dict[str, dict[str, str]]:
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / f"{repo}.db"
    url = f"{MIRROR}/{repo}/os/x86_64/{repo}.db"
    with urllib.request.urlopen(url, timeout=120) as response:
        path.write_bytes(response.read())
    packages: dict[str, dict[str, str]] = {}
    with tarfile.open(path) as database:
        for member in database.getmembers():
            if not member.name.endswith("/desc"):
                continue
            text = database.extractfile(member).read().decode()
            fields = {}
            for block in text.split("\n\n"):
                key, _, value = block.strip().partition("\n")
                fields[key.strip("%")] = value
            packages[fields["NAME"]] = fields
    return packages


def listed_kernels(repo: str, packages: dict) -> list[dict[str, str]]:
    """The record entries of every supported kernel series that `repo` lists."""
    entries = []
    for name, kernel in packages.items():
        match = re.fullmatch(r"linux-neptune-(\d)(\d+)", name)
        headers = packages.get(f"{name}-headers")
        if not match or headers is None:
            continue
        if (int(match[1]), int(match[2])) < OLDEST_KERNEL:
            continue
        if kernel["VERSION"] != headers["VERSION"]:
            print(f"::warning::{repo}: {name} and its headers differ", file=sys.stderr)
            continue
        entries.append(
            {
                "repository": repo,
                "kernel_package": kernel["FILENAME"],
                "kernel_sha256": kernel["SHA256SUM"],
                "headers_package": headers["FILENAME"],
                "headers_sha256": headers["SHA256SUM"],
            }
        )
    return entries


def key_of(entry: dict) -> tuple[str, str]:
    """The same packages are often listed in more than one channel."""
    return entry["kernel_sha256"], entry["headers_sha256"]


def merge_record(listed: list[dict[str, str]]) -> list[dict[str, str]]:
    entries = json.loads(RECORD.read_text()) if RECORD.exists() else []
    known = {key_of(entry) for entry in entries}
    for entry in listed:
        if key_of(entry) not in known:
            known.add(key_of(entry))
            entries.append({name: entry[name] for name in RECORD_KEYS})
    entries.sort(key=lambda entry: (entry["kernel_package"], entry["repository"]))
    RECORD.write_text(json.dumps(entries, indent=2) + "\n")
    return entries


def source_interface(source: Path) -> int:
    return int((source / "pingu-policy/interface").read_text())


def module_version(source: Path) -> str:
    text = (source / "pingu-policy/dkms.conf").read_text()
    return re.search(r'^PACKAGE_VERSION="([^"]+)"', text, re.MULTILINE)[1]


def git(source: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(source), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def module_sources(source: Path) -> str:
    """Identifies what a module is built from; a change rebuilds every kernel."""
    listing = git(source, "ls-files", "-s", "--", "pingu-policy", "module-tool")
    return hashlib.sha256(listing.encode()).hexdigest()


def plan(arguments: argparse.Namespace) -> int:
    source = arguments.source
    listed = []
    for repo in REPOS:
        listed += listed_kernels(repo, read_database(repo, arguments.cache / repo))
    record = merge_record(listed)
    if not (source / "pingu-policy/interface").exists():
        print(
            "::warning::this Pingu Launcher version predates the module downloads",
            file=sys.stderr,
        )
        print(json.dumps({"include": []}))
        return 0
    digest = module_sources(source)
    current = set()
    for path in arguments.published.glob("*.json"):
        published = json.loads(path.read_text())
        if published.get("module_sources") == digest:
            current.add(key_of(published))
    missing = [
        entry for entry in record if arguments.force or key_of(entry) not in current
    ]
    include = [
        entry
        | {
            # The channels can hold different builds under one package name.
            "name": f"{entry['kernel_package'].removesuffix('-x86_64.pkg.tar.zst')} ({entry['repository']})",
            "module_sources": digest,
            "source_commit": git(source, "rev-parse", "HEAD").strip(),
        }
        for entry in missing[:MATRIX_LIMIT]
    ]
    print(json.dumps({"include": include}))
    return 0


def run(command: list[str], log: Path, **options) -> None:
    with log.open("ab") as sink:
        sink.write(("$ " + " ".join(map(str, command)) + "\n").encode())
        sink.flush()
        subprocess.run(
            command, stdout=sink, stderr=subprocess.STDOUT, check=True, **options
        )


def kernel_build_id(vmlinux: Path) -> str:
    """The GNU build ID of a little-endian ELF64 file, read from its note sections."""
    with vmlinux.open("rb") as source:
        header = source.read(64)
        if header[:4] != b"\x7fELF" or header[4] != 2:
            raise ValueError(f"{vmlinux} is not a 64-bit ELF file")
        (shoff,) = struct.unpack_from("<Q", header, 0x28)
        shentsize, shnum = struct.unpack_from("<HH", header, 0x3A)
        for index in range(shnum):
            source.seek(shoff + index * shentsize)
            section = source.read(shentsize)
            (sh_type,) = struct.unpack_from("<I", section, 4)
            offset, size = struct.unpack_from("<QQ", section, 0x18)
            if sh_type != 7:  # SHT_NOTE
                continue
            source.seek(offset)
            notes = source.read(size)
            at = 0
            while at + 12 <= len(notes):
                namesz, descsz, kind = struct.unpack_from("<III", notes, at)
                name_at = at + 12
                desc_at = name_at + (namesz + 3) // 4 * 4
                if kind == 3 and notes[name_at : name_at + namesz] == b"GNU\0":
                    return notes[desc_at : desc_at + descsz].hex()
                at = desc_at + (descsz + 3) // 4 * 4
    raise ValueError(f"{vmlinux} has no build ID")


def build_module(entry: dict, arguments: argparse.Namespace, log: Path) -> None:
    repo = entry["repository"]
    base = log.parent
    for kind in ("kernel", "headers"):
        filename = entry[f"{kind}_package"]
        if not re.fullmatch(r"[A-Za-z0-9._+-]+", filename):
            raise ValueError(f"unexpected package name {filename!r}")
        archive = arguments.cache / repo / filename
        download(
            f"{MIRROR}/{repo}/os/x86_64/{filename}", archive, entry[f"{kind}_sha256"]
        )
        subprocess.run(
            ["tar", "--zstd", "-xf", str(archive), "-C", str(base)], check=True
        )
    (headers,) = base.glob("usr/lib/modules/*/build")
    release = (headers / "include/config/kernel.release").read_text().strip()
    identity = kernel_build_id(headers / "vmlinux")

    policy = base / "pingu-policy"
    # A used checkout has the outputs of a local build, which make would take as current.
    shutil.copytree(
        arguments.source / "pingu-policy",
        policy,
        ignore=shutil.ignore_patterns(
            "*.o", "*.ko", "*.mod", "*.mod.c", ".*.cmd", "profile.generated.*"
        ),
    )
    config = (headers / ".config").read_text().splitlines()
    llvm = ["LLVM=1"] if "CONFIG_CC_IS_CLANG=y" in config else []
    run(
        [
            "make",
            "-C",
            str(headers),
            f"M={policy}",
            f"XCR0_HEADERS={headers}",
            # Keeps the build directories out of __FILE__ strings in the shipped module.
            f"KCFLAGS=-ffile-prefix-map={policy}=/src -ffile-prefix-map={headers}=/kernel",
            *llvm,
            f"-j{arguments.jobs}",
            "modules",
        ],
        log,
    )
    module = policy / "pingu_policy.ko"
    # The distribution's own modules are stripped the same way; BTF stays.
    run(["strip", "--strip-debug", str(module)], log)
    run(
        [
            str(policy / "validation/pingu-module-tool"),
            "validate",
            "--package",
            str(policy),
            "--headers",
            str(headers),
            "--kernel-release",
            release,
        ],
        log,
    )

    arguments.out.mkdir(parents=True, exist_ok=True)
    built = arguments.out / f"{identity}.ko"
    shutil.copy2(module, built)
    metadata = {
        "build_id": identity,
        "release": release,
        "interface": source_interface(arguments.source),
        "module_version": module_version(arguments.source),
        "sha256": sha256(built),
        "module_sources": entry["module_sources"],
        "source_commit": entry["source_commit"],
        **{name: entry[name] for name in RECORD_KEYS},
    }
    (arguments.out / f"{identity}.json").write_text(
        json.dumps(metadata, indent=2) + "\n"
    )
    print(f"{release} [{identity}]: built and tested")


def build(arguments: argparse.Namespace) -> int:
    entry = json.loads(os.environ["KERNEL"])
    base = arguments.work / "kernel"
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True)
    log = base / "build.log"
    try:
        build_module(entry, arguments, log)
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"{entry['kernel_package']}: FAILED ({error!r})", file=sys.stderr)
        if log.exists():
            lines = log.read_text(errors="replace").splitlines()
            # The VM test prints every failed check once, far above the end of the log.
            print(
                "\n".join(
                    line
                    for line in lines
                    if "FAIL" in line or "error:" in line or "Error " in line
                )[:4000],
                file=sys.stderr,
            )
            print("\n".join(lines[-40:]), file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("plan", "build"))
    parser.add_argument(
        "--source", type=Path, required=True, help="a Pingu Launcher checkout"
    )
    parser.add_argument(
        "--work", type=Path, default=ROOT / ".work", help="scratch directory"
    )
    parser.add_argument(
        "--published",
        type=Path,
        default=ROOT / ".work/published",
        help="the metadata files of the release (plan)",
    )
    parser.add_argument("--force", action="store_true", help="plan every kernel")
    parser.add_argument("--out", type=Path, default=ROOT / "out", help="build output")
    parser.add_argument("--jobs", type=int, default=os.cpu_count())
    arguments = parser.parse_args()
    arguments.source = arguments.source.resolve()
    arguments.work = arguments.work.resolve()
    arguments.out = arguments.out.resolve()
    arguments.cache = arguments.work / "packages"
    return plan(arguments) if arguments.command == "plan" else build(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
