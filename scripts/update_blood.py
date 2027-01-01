#!/usr/bin/env python3
"""Match the pinned Blood release to the installed toolchain.

With no argument runs `blood update` to move the toolchain to the latest
release (or installs the VERSION given as an argument), then bumps the
toolchain pin in package.blood, refreshes package.lock with
`blood pkg update`, rewrites .github/blood-compiler.env with the release
checksums, and verifies the result with the pin check, `blood check` and
`blood test`.
"""

import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
CHECKSUMS_URL = "https://github.com/anomalyco/blood/releases/download/v{version}/SHA256SUMS.txt"
BLOOD_REPO = "https://github.com/anomalyco/blood.git"
ENV_FILE = ROOT / ".github" / "blood-compiler.env"
CHECKSUM_KEYS = {
    "blood-{version}-linux-x86_64.tar.gz": "BLOOD_SHA256_LINUX_X86_64",
    "blood-{version}-linux-arm64.tar.gz": "BLOOD_SHA256_LINUX_ARM64",
    "blood-{version}-macos-arm64.tar.gz": "BLOOD_SHA256_MACOS_ARM64",
}
TOUCHED = ("package.blood", "package.lock", ".github/blood-compiler.env")


def run(command, capture=False):
    result = subprocess.run(command, cwd=ROOT, capture_output=capture, text=True, check=False)
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise ValueError(f"`{' '.join(command)}` failed{suffix}")
    return result.stdout if capture else ""


def version_tuple(version):
    return tuple(int(part) for part in version.split("."))


def installed_version():
    output = run(["blood", "--version"], capture=True)
    match = re.match(r"blood (" + VERSION + r")\b", output)
    if not match:
        raise ValueError(f"cannot parse `blood --version` output: {output.strip()!r}")
    return match.group(1)


def pinned_version():
    match = re.search(r"^BLOOD_VERSION=(" + VERSION + r")$", ENV_FILE.read_text(), re.MULTILINE)
    if not match:
        raise ValueError(f"cannot find BLOOD_VERSION in {ENV_FILE}")
    return match.group(1)


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "update_blood.py"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode()
    except urllib.error.HTTPError as error:
        raise ValueError(f"{url} returned HTTP {error.code}") from error


def pin_toolchain(version):
    path = ROOT / "package.blood"
    text = path.read_text()
    if re.search(r"(?m)^\s*toolchain:", text):
        text = re.sub(r'(?m)^(\s*toolchain:\s*)"[^"]*"', rf'\1"{version}"', text)
    else:
        head, sep, tail = text.rpartition("\n}")
        if not sep:
            raise ValueError("package.blood has no closing brace to add a toolchain pin to")
        text = head + f'\n    toolchain: "{version}"' + sep + tail
    path.write_text(text)


def locked_versions():
    versions = set()
    for block in re.findall(r"\bLockedDep\s*\{([^{}]*)\}", (ROOT / "package.lock").read_text(), re.DOTALL):
        url = re.search(r'\burl\s*:\s*"([^"]+)"', block)
        ref = re.search(r'\bref\s*:\s*"([^"]+)"', block)
        if url and url.group(1) == BLOOD_REPO and ref:
            match = re.fullmatch(r"refs/tags/v(" + VERSION + r")", ref.group(1))
            if match:
                versions.add(match.group(1))
    return versions


def release_sums(version):
    found = {}
    for line in fetch(CHECKSUMS_URL.format(version=version)).splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        for pattern, key in CHECKSUM_KEYS.items():
            if parts[1] == pattern.format(version=version):
                found[key] = parts[0]
    missing = sorted(set(CHECKSUM_KEYS.values()) - found.keys())
    if missing:
        raise ValueError(f"the {version} SHA256SUMS.txt is missing {', '.join(missing)}")
    return found


def write_env(version, sums):
    lines = [f"BLOOD_VERSION={version}"]
    lines += [f"{key}={sums[key]}" for key in CHECKSUM_KEYS.values()]
    ENV_FILE.write_text("\n".join(lines) + "\n")


def main():
    if len(sys.argv) > 2:
        print("usage: update_blood.py [VERSION]", file=sys.stderr)
        return 2
    if shutil.which("blood") is None:
        print("Blood update: `blood` is not on PATH", file=sys.stderr)
        return 1
    try:
        explicit = len(sys.argv) == 2
        if not explicit:
            # `blood update` resolves the latest release and is a no-op when current.
            run(["blood", "update"])
        installed = installed_version()
        target = sys.argv[1] if explicit else installed
        if not re.fullmatch(VERSION, target):
            raise ValueError(f"not a Blood version: {target!r}")
        current = pinned_version()
        if version_tuple(target) < version_tuple(current):
            raise ValueError(f"refusing to downgrade from {current} to {target}")
        if target == current:
            print(f"Blood is already pinned to {target}; nothing to do")
            return 0
        print(f"Updating Blood {current} -> {target}")
        # Fail before touching any file when the release or toolchain is missing.
        if explicit and installed != target:
            run(["blood", "toolchain", "install", target])
        sums = release_sums(target)
        pin_toolchain(target)
        run(["blood", "pkg", "update"])
        versions = locked_versions()
        if versions != {target}:
            raise ValueError(
                f"package.lock uses Blood {', '.join(sorted(versions)) or 'nothing'} after the update, "
                f"expected {target}; the v{target} tag may not exist yet"
            )
        write_env(target, sums)
        run(["git", "add", *TOUCHED])
        run(["python3", "scripts/check_blood_pin.py"])
        run(["blood", "check"])
        run(["blood", "test"])
    except (ValueError, OSError) as error:
        print(f"Blood update: {error}", file=sys.stderr)
        return 1
    print(f"Updated to Blood {target}; commit {', '.join(TOUCHED)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())