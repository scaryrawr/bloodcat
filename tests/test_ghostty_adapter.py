"""Exercise the C FFI adapter under AddressSanitizer and UndefinedBehaviorSanitizer."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class NativeAdapterTests(unittest.TestCase):
    def test_native_adapter_under_sanitizers(self):
        clang = shutil.which("clang")
        if clang is None:
            self.skipTest("clang is not installed")
        with tempfile.TemporaryDirectory(prefix="lolblood-native-") as temporary:
            binary = Path(temporary) / "adapter-test"
            subprocess.run(
                [clang, "-std=c11", "-Wall", "-Wextra", "-Werror", "-g",
                 "-fsanitize=address,undefined", "-fno-omit-frame-pointer",
                 "-I", str(ROOT / "vendor/ghostty/include"),
                 str(ROOT / "tests/ghostty_adapter.c"),
                 str(ROOT / "vendor/ghostty/lib/libghostty-vt.a"), "-o", str(binary)],
                check=True, capture_output=True, timeout=60,
            )
            # LeakSanitizer is not supported on macOS; retain ASan/UBSan there.
            environment = {**os.environ, "ASAN_OPTIONS":
                           "detect_leaks=0" if sys.platform == "darwin" else "detect_leaks=1"}
            result = subprocess.run([binary], check=True, capture_output=True,
                                    text=True, timeout=30, env=environment)
            self.assertIn("64 create/feed/snapshot/resize/free cycles passed", result.stdout)
            self.assertEqual(result.stderr, "")
            print(result.stdout.strip())


if __name__ == "__main__":
    unittest.main()
