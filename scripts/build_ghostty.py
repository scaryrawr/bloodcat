#!/usr/bin/env python3
"""Build the pinned libghostty-vt static library (requires Zig 0.17.x)."""

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.1.0"
ARCHIVES = {
    f"libghostty-vt-{VERSION}.tar.gz": "e6bc7f1299b57c74c61fbf8d8a05cc102974d0a848731dae568bb7a362eee570",
    f"libghostty-vt-{VERSION}-deps.tar.gz": "a4165a3ad16193a0740eb77d1b1379d43cfd90f42d42a89bf74ce21794eb5ac8",
}


def main():
    zig = shutil.which("zig")
    if zig is None:
        raise SystemExit("Install Zig 0.17.x before building libghostty-vt")
    version = subprocess.check_output([zig, "version"], text=True).strip()
    if not version.startswith("0.17."):
        raise SystemExit(f"libghostty-vt {VERSION} requires Zig 0.17.x, found {version}")
    cache = ROOT / ".cache" / "ghostty"
    cache.mkdir(parents=True, exist_ok=True)
    for name, digest in ARCHIVES.items():
        archive = cache / name
        if not archive.exists():
            print(f"Downloading {name}", flush=True)
            temporary = archive.with_suffix(".download")
            subprocess.run(
                ["curl", "--fail", "--location", "--retry", "3", "--output", str(temporary),
                 f"https://release.files.ghostty.org/libghostty-vt/{VERSION}/{name}"],
                check=True,
            )
            temporary.replace(archive)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
            raise SystemExit(f"Checksum mismatch: {archive}")
        directory = cache / name.removesuffix(".tar.gz")
        if not directory.exists():
            with tarfile.open(archive) as source:
                source.extractall(cache, filter="data")
    source = cache / f"libghostty-vt-{VERSION}"
    dependencies = cache / f"libghostty-vt-{VERSION}-deps"
    prefix = cache / "install"
    # The source is extracted inside bloodcat's Git worktree. Explicit versions
    # keep Ghostty from interpreting bloodcat's release tag as its own tag.
    subprocess.run(
        [zig, "build", "--prefix", str(prefix), "--system", str(dependencies),
         f"-Dversion-string={VERSION}", f"-Dlib-version-string={VERSION}",
         "-Doptimize=ReleaseFast", "-Dcpu=baseline", "-j4"],
        cwd=source, check=True,
        env={**os.environ, "ZIG_GLOBAL_CACHE_DIR": str(cache / "build-cache")},
    )
    # Ship/link only the static library; installed bloodcat needs no dylib/so.
    vendor = ROOT / "vendor" / "ghostty"
    (vendor / "lib").mkdir(parents=True, exist_ok=True)
    shutil.copy2(prefix / "lib" / "libghostty-vt.a", vendor / "lib")
    shutil.copytree(prefix / "include", vendor / "include", dirs_exist_ok=True)
    shutil.copy2(source / "LICENSE", vendor / "LICENSE")
    manifest = json.loads((source / "deps" / "libghostty-vt-third-party.json").read_text())
    notices = [f"libghostty-vt {VERSION}\n", (source / "LICENSE").read_text()]
    for package in manifest["third_party"]:
        if package["use"] != "linked":
            continue
        directory = (source / package["path"] if package["kind"] == "vendored"
                     else dependencies / package["hash"])
        licenses = sorted(p for p in directory.rglob("*") if p.is_file()
                          and p.name.lower().startswith(("license", "copying", "notice")))
        if not licenses:
            raise SystemExit(f"No license files found for {package['name']}")
        notices.append(f"\n## {package['name']} ({package['license']})\n{package['url']}\n")
        for license_file in licenses:
            notices.extend([f"\n### {license_file.relative_to(directory)}\n",
                            license_file.read_text()])
    (vendor / "THIRD_PARTY_NOTICES").write_text("\n".join(notices))
    print(f"Built libghostty-vt {VERSION}: {vendor / 'lib' / 'libghostty-vt.a'}")


if __name__ == "__main__":
    main()
