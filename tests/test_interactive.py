"""PTY regressions: blood build && python3 -m unittest discover -s tests -v.

No terminal emulator or Python packages required. Covers pipe and PTY command
mode; editor/shell/multiplexer tests are skipped when their programs are absent.
"""

import errno
import fcntl
import os
import pty
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / "bloodcat"
FRAME_END = b"\x1b[?2026l"
RESIZE_CONTROL = re.compile(rb"\x1b\[\?2048(?:\$p|h|l)")
MOUSE_CONTROL = re.compile(rb"\x1b\[\?(9|1000|1002|1003|1005|1006|1015|1016)(h|l)")
KITTY_CONTROL = re.compile(rb"\x1b\[([><=])([0-9;]*)u")
HOST_PROBE = re.compile(rb"\x1b\[\?u|\x1b\[\?4m|\x1b\[\?(9|1000|1002|1003|1004|1005|1006|1015|1016|2004)\$p|\x1bP\$q q\x1b\\|\x1b\]12;\?\x1b\\|\x1bP\+q([0-9a-fA-F;]+)\x1b\\|\x1b\[c")


def tty_configuration(attributes):
    result = list(attributes)
    if sys.platform == "darwin":
        # Darwin may set PENDIN when restoring canonical input while another
        # pipeline process is reading. It is kernel retype-pending state, not
        # a configuration leak; keep every other termios field under test.
        result[3] &= ~termios.PENDIN
    return result


class TerminalConfigurationTests(unittest.TestCase):
    def test_only_darwin_kernel_pendin_is_excluded_from_configuration(self):
        original = [0, 0, 0, termios.ECHO | termios.ICANON, 9600, 9600, [b'\x03']]
        pending = list(original)
        pending[3] |= termios.PENDIN
        expected = original if sys.platform == 'darwin' else pending
        self.assertEqual(tty_configuration(pending), expected)
        echo_changed = list(pending)
        echo_changed[3] ^= termios.ECHO
        self.assertNotEqual(tty_configuration(echo_changed), tty_configuration(original))
        control_changed = list(original)
        control_changed[6] = [b'\x04']
        self.assertNotEqual(tty_configuration(control_changed), tty_configuration(original))


class Pipeline:
    def __init__(self, command, directory, size=(24, 80), terminal_replies=False, host_protocols=True):
        ready_read, ready_write = os.pipe()
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.close(ready_write)
            os.read(ready_read, 1)
            os.close(ready_read)
            os.chdir(directory)
            os.environ.update(TERM="xterm-256color", COLORTERM="truecolor")
            os.environ.pop("LINES", None)
            os.environ.pop("COLUMNS", None)
            os.environ.pop("TMUX", None)
            os.environ.pop("TMUX_PANE", None)
            os.execvp("sh", ["sh", "-c", command])
        os.close(ready_read)
        self.size = size
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", *size, 0, 0))
        self.original = termios.tcgetattr(self.fd)
        self.output = bytearray()
        self.status = None
        self.terminal_replies = terminal_replies
        self.resize_enabled = False
        self.mouse_modes = set()
        self.mouse_at = 0
        self.protocol_at = 0
        self.kitty_at = 0
        self.kitty_stack = []
        self.host_protocols = host_protocols
        self.host_probe_at = 0
        os.write(ready_write, b"x")
        os.close(ready_write)

    def pump(self):
        if select.select([self.fd], [], [], 0.02)[0]:
            try:
                self.output.extend(os.read(self.fd, 65536))
                for match in MOUSE_CONTROL.finditer(self.output, self.mouse_at):
                    mode = int(match[1])
                    if match[2] == b"h":
                        self.mouse_modes.add(mode)
                    else:
                        self.mouse_modes.discard(mode)
                    self.mouse_at = match.end()
                self.mouse_at = max(self.mouse_at, len(self.output) - 16)
                for match in KITTY_CONTROL.finditer(self.output, self.kitty_at):
                    operation, params = match.groups()
                    values = [int(value) if value else 0 for value in params.split(b";")]
                    if operation == b">":
                        self.kitty_stack.append(values[0])
                    elif operation == b"<":
                        count = values[0] or 1
                        del self.kitty_stack[max(0, len(self.kitty_stack) - count):]
                    else:
                        current = self.kitty_stack[-1] if self.kitty_stack else 0
                        mode = values[1] if len(values) > 1 else 1
                        flags = values[0]
                        if mode == 2:
                            flags |= current
                        elif mode == 3:
                            flags = current & ~flags
                        if self.kitty_stack:
                            self.kitty_stack[-1] = flags
                        else:
                            self.kitty_stack.append(flags)
                    self.kitty_at = match.end()
                self.kitty_at = max(self.kitty_at, len(self.output) - 32)
                self.respond_to_host_probes()
                if self.terminal_replies:
                    self.respond_to_resize_controls()
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
        if self.status is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.status = status

    def until(self, condition, message, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump()
            if condition():
                return
            if self.status is not None:
                break
        raise AssertionError(
            f"{message}; status={self.status}, bytes={len(self.output)}, "
            f"frames={self.output.count(FRAME_END)}"
        )

    def raw(self):
        flags = termios.tcgetattr(self.fd)[3]
        return not flags & (termios.ICANON | termios.ECHO)

    def respond_to_host_probes(self):
        for match in HOST_PROBE.finditer(self.output, self.host_probe_at):
            query = match.group()
            reply = None
            if query == b"\x1b[c":
                reply = b"\x1b[?62;22c"
            elif match[1] is not None:
                state = 2 if self.host_protocols else 0
                reply = b"\x1b[?" + match[1] + f";{state}$y".encode()
            elif match[2] is not None:
                reply = b''.join(b'\x1bP' + (b'1+r' if self.host_protocols else b'0+r')
                                 + name.upper() + (b'=01' if self.host_protocols else b'')
                                 + b'\x1b\\' for name in match[2].split(b';'))
            elif self.host_protocols:
                reply = {
                    b"\x1b[?u": b"\x1b[?0u",
                    b"\x1b[?4m": b"\x1b[>4;0m",
                    b"\x1bP$q q\x1b\\": b"\x1bP1$r2 q\x1b\\",
                    b"\x1b]12;?\x1b\\": b"\x1b]12;rgb:11/22/33\x1b\\",
                }.get(query)
            if reply is not None:
                self.type(reply)
            self.host_probe_at = match.end()
        self.host_probe_at = max(self.host_probe_at, len(self.output) - 256)

    def report_size(self):
        rows, cols = self.size
        self.type(f"\x1b[48;{rows};{cols};0;0t".encode())

    def respond_to_resize_controls(self):
        # Model only mode 2048, not arbitrary terminal replies. Keep an
        # incomplete suffix so split writes exercise the relay too.
        for match in RESIZE_CONTROL.finditer(self.output, self.protocol_at):
            control = match.group()
            if control.endswith(b"$p"):
                state = 1 if self.resize_enabled else 2
                self.type(f"\x1b[?2048;{state}$y".encode())
            elif control.endswith(b"h"):
                self.resize_enabled = True
                self.report_size()
            else:
                self.resize_enabled = False
            self.protocol_at = match.end()
        self.protocol_at = max(self.protocol_at, len(self.output) - 16)

    def resize(self, rows, cols):
        self.size = rows, cols
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        if self.resize_enabled:
            self.report_size()

    def type(self, data):
        os.write(self.fd, data)

    def escape(self):
        # Kitty's disambiguation mode encodes Escape as CSI 27 u.
        flags = self.kitty_stack[-1] if self.kitty_stack else 0
        self.type(b"\x1b[27u" if flags & 1 else b"\x1b")

    def mouse(self, button, row, col, release=False):
        # Generate reports only after the real terminal received the app's
        # tracking and SGR requests, rather than hiding a missing relay.
        if not self.mouse_modes.intersection({1000, 1002, 1003}) or 1006 not in self.mouse_modes:
            raise AssertionError(f"SGR mouse reporting is not enabled: {self.mouse_modes}")
        final = "m" if release else "M"
        self.type(f"\x1b[<{button};{col};{row}{final}".encode())

    def finish(self, expected_status=0):
        self.until(lambda: self.status is not None, "pipeline did not exit")
        if os.waitstatus_to_exitcode(self.status) != expected_status:
            raise AssertionError(f"pipeline exited with status {self.status}")
        if tty_configuration(termios.tcgetattr(self.fd)) != tty_configuration(self.original):
            raise AssertionError("terminal modes were not restored")
        if b"\x1b[?1049l" not in self.output:
            raise AssertionError("alternate screen was not restored")
        if self.mouse_modes:
            raise AssertionError(f"mouse modes leaked into the shell: {self.mouse_modes}")
        if self.kitty_stack:
            raise AssertionError(f"Kitty keyboard modes leaked into the shell: {self.kitty_stack}")

    def wait_stopped(self):
        def stopped():
            pid, status = os.waitpid(self.pid, os.WNOHANG | os.WUNTRACED)
            if not pid:
                return False
            if os.WIFSTOPPED(status):
                return True
            self.status = status
            return False

        self.until(stopped, "wrapper did not suspend")
        # waitpid can report the stop before the master-side reader has drained
        # the already-flushed restoration bytes. Observe all ready output first.
        while select.select([self.fd], [], [], 0)[0]:
            self.pump()
        if tty_configuration(termios.tcgetattr(self.fd)) != tty_configuration(self.original):
            raise AssertionError("wrapper suspended without restoring termios")

    def close(self):
        # Closing the master releases writers blocked on a full PTY before
        # waiting for a failed test's pipeline to die (notably on macOS).
        os.close(self.fd)
        if self.status is None:
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            os.waitpid(self.pid, 0)


class PtyTests(unittest.TestCase):
    sees_frames = True

    def wait_for_screen(self, pipe, text):
        # Direct PTY tests check the ANSI diff stream. Outer tmux tests below
        # additionally inspect tmux's rendered pane, since it consumes DEC 2026.
        self.assertIn(FRAME_END, pipe.output)

    def setUp(self):
        if not BINARY.exists():
            self.fail("run blood build first")
        self.directory = tempfile.TemporaryDirectory(prefix="bloodcat-test-")
        self.addCleanup(self.directory.cleanup)
        self.cwd = Path(self.directory.name)

    def pipeline(self, producer, **options):
        pipe = Pipeline(f"{producer} | {shlex.quote(str(BINARY))} --drips 0", self.cwd, **options)
        self.addCleanup(pipe.close)
        return pipe

    def editor(self, program, arguments):
        editor = shutil.which(program)
        if editor is None:
            self.skipTest(f"{program} is not installed")
        # A file updated on TextChangedI proves keys arrived *before* Enter.
        command = [editor, *arguments, "-c",
                   "autocmd TextChangedI * call writefile(getline(1, '$'), 'live.txt')",
                   "-c", "autocmd InsertLeave * call writefile(['normal'], 'normal.txt')",
                   "-c", "autocmd VimEnter * call timer_start(0, {_-> writefile(['ready'], 'ready.txt')})",
                   "saved.txt"]
        pipe = self.pipeline(shlex.join(command))
        # A calm screen can produce only one changed frame; wait for the
        # editor's event loop and its first rendered frame instead of two diffs.
        pipe.until(lambda: pipe.raw() and (not self.sees_frames or FRAME_END in pipe.output)
                   and (self.cwd / "ready.txt").exists(),
                   "editor did not become interactive")
        frames = pipe.output.count(FRAME_END)
        pipe.type(b"iBlood is moving")
        live = self.cwd / "live.txt"
        pipe.until(lambda: live.exists() and live.read_bytes() == b"Blood is moving\n"
                   and (not self.sees_frames or pipe.output.count(FRAME_END) > frames),
                    "typing was not delivered immediately")
        self.wait_for_screen(pipe, "Blood is moving")
        pipe.escape()
        # Wait for the actual mode transition, not liquid-only frames (a calm
        # pool may legitimately render no diff for several ticks).
        pipe.until(lambda: (self.cwd / "normal.txt").exists(), "Escape did not leave insert mode")
        pipe.type(b":wq\r")
        pipe.finish()
        self.assertEqual((self.cwd / "saved.txt").read_bytes(), b"Blood is moving\n")

    def fish_shell(self):
        fish = shutil.which("fish")
        if fish is None:
            self.skipTest("fish is not installed")
        command = ["env", f"XDG_CONFIG_HOME={self.cwd / 'config'}",
                   f"XDG_DATA_HOME={self.cwd / 'data'}", fish,
                   "--no-config", "--interactive", "--init-command",
                   "function fish_prompt; echo ready > fish-ready; printf 'fish> '; end"]
        pipe = self.pipeline(shlex.join(command))
        pipe.until(lambda: (self.cwd / "fish-ready").exists()
                   and (not self.sees_frames or FRAME_END in pipe.output),
                   "fish did not reach its interactive prompt")
        self.wait_for_screen(pipe, "fish>")
        # A real pipeline, Unicode input, and a shell builtin all cross the PTY.
        pipe.type("printf '%s\\n' 'fish-🩸' | string upper > fish-output\r".encode())
        output = self.cwd / "fish-output"
        pipe.until(lambda: output.exists() and output.read_bytes() == "FISH-🩸\n".encode(),
                   "fish did not execute the typed pipeline")
        pipe.resize(31, 97)
        pipe.type(b"for attempt in (seq 100); set dims (stty size); "
                  b"if test \"$dims\" = '31 97'; printf '%s\\n' $dims > fish-size; "
                  b"break; end; sleep 0.02; end\r")
        size = self.cwd / "fish-size"
        pipe.until(lambda: size.exists() and size.read_text().strip() == "31 97",
                   "fish did not see the resized terminal")
        pipe.type(b"exit\r")
        pipe.finish()

    def mouse_editor(self):
        editor = shutil.which("nvim")
        if editor is None:
            self.skipTest("nvim is not installed")
        (self.cwd / "mouse.txt").write_text("".join(f"line {i:03d} abcdefghijklmnop\n" for i in range(1, 201)))
        command = [editor, "--clean", "-c", "set mouse=a mousetime=0", "-c",
                   "call timer_start(25, {_ -> writefile([string(line('.')), string(col('.')), string(line('w0'))], 'mouse-state.txt')}, {'repeat': -1})",
                   "mouse.txt"]
        pipe = self.pipeline(shlex.join(command), terminal_replies=True)
        state_file = self.cwd / "mouse-state.txt"

        def state():
            return state_file.read_text().splitlines() if state_file.exists() else []

        pipe.until(lambda: pipe.raw() and {1002, 1006} <= pipe.mouse_modes and len(state()) == 3,
                   "Neovim did not enable mouse reporting on the real terminal")
        pipe.mouse(0, 5, 8)
        pipe.mouse(0, 5, 8, release=True)
        pipe.until(lambda: state()[:2] == ["5", "8"], "click did not position the Neovim cursor")
        pipe.mouse(0, 5, 8)
        frames = pipe.output.count(FRAME_END)
        pipe.until(lambda: pipe.output.count(FRAME_END) >= frames + 2, "display stopped during mouse press")
        pipe.mouse(32, 7, 12)
        pipe.until(lambda: state()[:2] == ["7", "12"], "drag did not move the Neovim cursor")
        pipe.mouse(0, 7, 12, release=True)
        # Check the selected text, not just the cursor's final position.
        pipe.type(b"y:call writefile(getreg('\"', 1, 1), 'selection.txt')\r")
        selection = self.cwd / "selection.txt"
        pipe.until(lambda: selection.exists() and selection.stat().st_size > 0,
                   "Neovim did not save the mouse selection")
        self.assertEqual(selection.read_text(),
                         "5 abcdefghijklmnop\nline 006 abcdefghijklmnop\nline 007 abc\n")
        pipe.mouse(65, 7, 12)
        pipe.until(lambda: len(state()) == 3 and int(state()[2]) > 1, "mouse wheel did not scroll Neovim")
        pipe.type(b":q!\r")
        pipe.finish()


class InteractiveTests(PtyTests):
    def test_neovim(self):
        self.editor("nvim", ["--clean"])

    def test_neovim_mouse_click_drag_and_scroll(self):
        self.mouse_editor()

    def test_neovim_dimensions_and_live_resizes(self):
        editor = shutil.which("nvim")
        if editor is None:
            self.skipTest("nvim is not installed")
        version = subprocess.check_output([editor, "--version"], text=True).splitlines()[0]
        match = re.search(r"v(\d+)\.(\d+)", version)
        if match and tuple(map(int, match.groups())) < (0, 11):
            self.skipTest("in-band resize requires Neovim 0.11 or newer")
        # Sample the editor's actual options, not just VimResized callbacks:
        # the initial size reply may arrive before startup autocmds run.
        command = [editor, "--clean", "-c",
                   "call timer_start(25, {_ -> writefile([string(&lines), string(&columns)], 'size.txt')}, {'repeat': -1})"]
        pipe = self.pipeline(shlex.join(command), size=(44, 132), terminal_replies=True)
        dimensions = self.cwd / "size.txt"

        def reports(rows, cols):
            return dimensions.exists() and dimensions.read_bytes() == f"{rows}\n{cols}\n".encode()

        pipe.until(lambda: reports(44, 132), "Neovim fell back to 80x24 at startup")
        for rows, cols in [(31, 98), (55, 150), (24, 80)]:
            pipe.resize(rows, cols)
            pipe.until(lambda rows=rows, cols=cols: reports(rows, cols), f"Neovim did not resize to {cols}x{rows}")
        pipe.type(b":q!\r")
        pipe.finish()
        self.assertFalse(pipe.resize_enabled, "resize reports leaked into the shell")

    def test_vim_keeps_ownership_of_its_raw_mode(self):
        self.editor("vim", ["-u", "NONE", "-i", "NONE", "-n"])

    def test_leaving_fullscreen_restores_keyboard_before_eof(self):
        source = """
import os
os.write(1, b'\x1b[?1049hREADY')
os.read(0, 1)
os.write(1, b'\x1b[?1049l')
os.read(0, 100)
"""
        pipe = self.pipeline(shlex.join([sys.executable, "-c", source]))
        pipe.until(lambda: pipe.raw(), "keyboard did not become raw")
        pipe.type(b"x")
        pipe.until(lambda: not pipe.raw(), "keyboard stayed raw after leaving fullscreen")
        self.assertEqual(tty_configuration(termios.tcgetattr(pipe.fd)), tty_configuration(pipe.original))
        self.assertIsNone(pipe.status, "producer should still be waiting for Enter")
        pipe.type(b"done\r")
        pipe.finish()

    def test_plain_text_does_not_take_over_keyboard(self):
        source = "import os; os.write(1, b'plain text'); os.read(0, 100)"
        pipe = self.pipeline(shlex.join([sys.executable, "-c", source]))
        pipe.until(lambda: pipe.output.count(FRAME_END) >= 2, "no plain-text frames")
        self.assertEqual(tty_configuration(termios.tcgetattr(pipe.fd)), tty_configuration(pipe.original))
        pipe.type(b"done\r")
        pipe.finish()

    def test_signal_restores_keyboard_and_screen(self):
        source = """
import os
os.write(1, b'\x1b[?1049h\x1b[?2048h\x1b[?1002h\x1b[?1006hREADY')
while b'done' not in os.read(0, 100):
    pass
"""
        consumer = f"echo $$ > consumer.pid; exec {shlex.quote(str(BINARY))}"
        command = f"{shlex.join([sys.executable, '-c', source])} | sh -c {shlex.quote(consumer)}"
        pipe = Pipeline(command, self.cwd, terminal_replies=True)
        self.addCleanup(pipe.close)
        pipe.until(lambda: pipe.raw() and pipe.output.count(FRAME_END) >= 2,
                   "keyboard did not become raw")
        os.kill(int((self.cwd / "consumer.pid").read_text()), signal.SIGTERM)
        pipe.until(lambda: not pipe.raw() and b"\x1b[?1049l" in pipe.output,
                   "signal did not restore keyboard and screen")
        self.assertEqual(tty_configuration(termios.tcgetattr(pipe.fd)), tty_configuration(pipe.original))
        self.assertFalse(pipe.resize_enabled, "resize reports stayed enabled after signal")
        self.assertFalse(pipe.mouse_modes, "mouse reports stayed enabled after signal")
        pipe.type(b"done\r")
        pipe.until(lambda: pipe.status is not None, "pipeline did not exit after signal")
        self.assertEqual(os.waitstatus_to_exitcode(pipe.status), 128 + signal.SIGTERM)

    def test_producer_can_make_shared_terminal_nonblocking_after_startup(self):
        # Like Neovim/libuv, change flags on stdin (the same open file
        # description as bloodcat's stdout) only after bloodcat is drawing.
        source = """
import os, termios, tty
mode = termios.tcgetattr(0)
tty.setraw(0)
try:
    os.write(1, b'\x1b[?1049hREADY')
    os.read(0, 1)
    os.set_blocking(0, False)
    os.write(1, b'\x1b[2J\x1b[HCHANGED')
    open('nonblocking', 'w').close()
    import select
    while True:
        if select.select([0], [], [], 5)[0] and os.read(0, 1) == b'q':
            break
finally:
    termios.tcsetattr(0, termios.TCSANOW, mode)
"""
        pipe = self.pipeline(shlex.join([sys.executable, "-c", source]))
        pipe.until(lambda: pipe.output.count(FRAME_END) >= 2, "no initial frames")
        frames = pipe.output.count(FRAME_END)
        pipe.type(b"x")
        pipe.until(lambda: (self.cwd / "nonblocking").exists() and pipe.output.count(FRAME_END) >= frames + 8,
                   "shared O_NONBLOCK truncated a frame")
        pipe.type(b"q")
        pipe.finish()


class CommandTests(PtyTests):
    def pipeline(self, producer, flags=(), **options):
        command = shlex.join([str(BINARY), "--drips", "0", *flags, "--"])
        pipe = Pipeline(f"exec {command} {producer}", self.cwd, **options)
        self.addCleanup(pipe.close)
        return pipe

    def python(self, source, **options):
        return self.pipeline(shlex.join([sys.executable, "-c", source]), **options)

    def test_libghostty_backend_identity(self):
        source = r"""
import os, tty
from pathlib import Path
tty.setraw(0)
os.write(1, b'\x1b[>q')
reply = b''
while not reply.endswith(b'\x1b\\'):
    reply += os.read(0, 4096)
Path('backend').write_bytes(reply)
os.write(1, b'Q')
"""
        pipe = self.python(source)
        pipe.finish()
        self.assertEqual((self.cwd / "backend").read_bytes(),
                          b"\x1bP>|bloodcat(libghostty-vt 1.1.0)\x1b\\")

    @unittest.skipUnless(sys.platform == "darwin", "macOS uses direct PTY spawning")
    def test_macos_command_mode_has_one_wrapper_process(self):
        source = r"""
import os, tty
from pathlib import Path
tty.setraw(0)
Path('ready').write_text('yes')
assert os.read(0, 1) == b'q'
"""
        pipe = self.python(source)
        pipe.until(lambda: (self.cwd / "ready").exists(), "child did not start")
        snapshot = subprocess.check_output(["ps", "-axo", "pid=,ppid="], text=True)
        parents = {}
        for line in snapshot.splitlines():
            fields = line.split()
            if len(fields) == 2:
                pid, ppid = map(int, fields)
                parents[pid] = ppid
        descendants = {pipe.pid}
        changed = True
        while changed:
            changed = False
            for pid, ppid in parents.items():
                if pid not in descendants and ppid in descendants:
                    descendants.add(pid)
                    changed = True
        # The direct child is the hosted Python process. A second bloodcat
        # supervisor would make this three processes rather than two.
        self.assertEqual(len(descendants), 2, descendants)
        pipe.type(b"q")
        pipe.finish()

    def test_shutdown_fade_does_not_restart_after_a_rendering_pause(self):
        source = r"""
import os, tty
tty.setraw(0)
os.write(1, b'\x1b[>1uREADY')
os.read(0, 1)
os.write(1, b'done')
"""
        pipe = self.python(source, size=(8, 32))
        pipe.until(lambda: bool(pipe.kitty_stack), "child keyboard mode was not relayed")
        pipe.type(b"x")
        # EOF disables the child's keyboard mode before the final fade.
        pipe.until(lambda: not pipe.kitty_stack, "child did not reach EOF")
        os.kill(pipe.pid, signal.SIGSTOP)
        try:
            stopped_pid, status = os.waitpid(pipe.pid, os.WUNTRACED)
            self.assertEqual(stopped_pid, pipe.pid)
            self.assertTrue(os.WIFSTOPPED(status))
            time.sleep(3)
        finally:
            os.kill(pipe.pid, signal.SIGCONT)
        pipe.until(lambda: pipe.status is not None, "elapsed fade did not finish on resume", timeout=2)
        pipe.finish()

    def test_fish_interactive_pipeline_and_resize(self):
        self.fish_shell()

    def test_legacy_host_does_not_get_advanced_input_promises(self):
        source = r"""
import os, tty
from pathlib import Path
tty.setraw(0)
os.write(1, b'\x1b[>31u\x1b[>4;2m\x1b[?1002;1006h\x1b[?u\x1b[?4m\x1b[?1006$p\x1b[c')
reply = b''
while not reply.endswith(b'c'):
    reply += os.read(0, 4096)
Path('legacy-replies').write_bytes(reply)
os.write(1, b'legacy-ready')
assert os.read(0, 1) == b'q'
"""
        pipe = self.python(source, host_protocols=False)
        replies = self.cwd / "legacy-replies"
        pipe.until(replies.exists, "legacy-host capability query stalled")
        self.assertNotRegex(replies.read_bytes(), rb"\x1b\[\?[0-9]+u")
        self.assertIn(b"\x1b[?1006;0$y", replies.read_bytes())
        self.assertIn(b"\x1b[>4;0m", replies.read_bytes())
        self.assertEqual(pipe.kitty_stack, [])
        self.assertFalse(pipe.mouse_modes)
        pipe.type(b'q')
        pipe.finish()

    def test_review_mouse_selection_copy_and_no_child_input(self):
        source = r"""
import os, tty
from pathlib import Path
tty.setraw(0)
os.write(1, b''.join(f'row {i}\r\n'.encode() for i in range(60)))
Path('history-ready').write_text('ready')
data = b''
while not data.endswith(b'q'):
    data += os.read(0, 4096)
Path('child-input').write_bytes(data)
"""
        pipe = self.python(source, flags=("--mouse", "always"), size=(8, 40))
        pipe.until(lambda: (self.cwd / "history-ready").exists() and FRAME_END in pipe.output,
                   "history producer did not become ready")
        pipe.type(b'\x00[\x1b[H')
        pipe.until(lambda: b'[history ' in pipe.output, "review mode did not render")
        pipe.mouse(0, 1, 1)
        pipe.mouse(32, 1, 4)
        pipe.mouse(0, 1, 4, release=True)
        pipe.type(b'y')
        pipe.until(lambda: b'\x1b]52;c;cm93\x1b\\' in pipe.output,
                   "selected history text did not reach OSC 52")
        pipe.type(b'q')
        pipe.finish()
        self.assertEqual((self.cwd / 'child-input').read_bytes(), b'q')

    def test_wrapper_suspend_restores_terminal_and_resumes_child(self):
        source = r"""
import os, signal, tty
from pathlib import Path
tty.setraw(0)
signal.signal(signal.SIGCONT, lambda *_: Path('continued').write_text('yes'))
Path('suspend-ready').write_text('yes')
os.write(1, b'X\x1b[6 q\x1b]12;#abcdef\x07\x1b[?1002;1006h')
while os.read(0, 1) != b'q':
    pass
"""
        pipe = self.python(source)
        pipe.until(lambda: (self.cwd / 'suspend-ready').exists() and {1002, 1006} <= pipe.mouse_modes,
                   "child did not enable terminal modes")
        entered = pipe.output.count(b'\x1b[?1049h')
        os.kill(pipe.pid, signal.SIGTSTP)
        pipe.wait_stopped()
        self.assertFalse(pipe.mouse_modes)
        self.assertIn(b'\x1b[2 q', pipe.output)
        self.assertIn(b'\x1b]12;rgb:11/22/33\x1b\\', pipe.output)
        os.kill(pipe.pid, signal.SIGCONT)
        pipe.until(lambda: pipe.raw() and pipe.output.count(b'\x1b[?1049h') > entered
                   and (self.cwd / 'continued').exists(), "wrapper did not resume")
        pipe.type(b'q')
        pipe.finish()

    def test_neovim_suspend_and_foreground_resume(self):
        nvim = shutil.which('nvim')
        if nvim is None:
            self.skipTest('nvim is not installed')
        command = [nvim, '--clean', '-c',
                   "autocmd VimEnter * call writefile(['ready'], 'suspend-ready')", '-c',
                   "autocmd InsertLeave * call writefile(['normal'], 'normal')", 'resumed.txt']
        pipe = self.pipeline(shlex.join(command))
        pipe.until(lambda: (self.cwd / 'suspend-ready').exists() and FRAME_END in pipe.output,
                   'Neovim did not start')
        pipe.type(b':suspend\r')
        pipe.wait_stopped()
        entered = pipe.output.count(b'\x1b[?1049h')
        os.kill(pipe.pid, signal.SIGCONT)
        pipe.until(lambda: pipe.raw() and pipe.output.count(b'\x1b[?1049h') > entered,
                   'Neovim wrapper did not return to the foreground')
        pipe.type(b'iResumed')
        pipe.escape()
        pipe.until(lambda: (self.cwd / 'normal').exists(), 'Neovim did not leave insert mode')
        pipe.type(b':wq\r')
        pipe.finish()
        self.assertEqual((self.cwd / 'resumed.txt').read_bytes(), b'Resumed\n')

    def test_osc_metadata_and_clipboard_round_trip(self):
        source = r"""
import os, tty
from pathlib import Path
tty.setraw(0)
messages = [
    b'\x1b]0;hosted shell\x07',
    b'\x1b]2;updated title\x1b\\',
    b'\x1b]7;file://localhost/work\x07',
    b'\x1b]9;4;1;25\x07',
    b'\x1b]22;pointer\x07',
    b'\x1b]777;notify;Build;Done\x07',
    b'\x1b]52;c;aGVsbG8=\x07',
    b'\x1b]52;c;?\x07',
]
for message in messages:
    for byte in message:
        os.write(1, bytes([byte]))
    assert os.read(0, 1) == b'!'
reply = b''
while not reply.endswith(b'\x1b\\'):
    reply += os.read(0, 1)
Path('clipboard-reply').write_bytes(reply)
os.write(1, b'Q')
"""
        pipe = self.python(source, flags=("--fps", "5", "--mouse", "always"))
        expected = [
            b'\x1b[22;0t\x1b]2;hosted shell\x1b\\\x1b]1;hosted shell\x1b\\',
            b'\x1b]2;updated title\x1b\\',
            b'\x1b]7;file://localhost/work\x1b\\',
            b'\x1b]9;4;1;25\x1b\\',
            b'\x1b]22;pointer\x1b\\',
            b'\x1b]777;notify;Build;Done\x1b\\',
            b'\x1b]52;c;aGVsbG8=\x1b\\',
            b'\x1b]52;c;?\x1b\\',
        ]
        for message in expected:
            pipe.until(lambda message=message: message in pipe.output, f"OSC not relayed: {message!r}")
            pipe.type(b'!')
        reply = b'\x1b]52;c;cmVwbHk=\x1b\\'
        pipe.type(reply)
        pipe.finish()
        self.assertEqual((self.cwd / 'clipboard-reply').read_bytes(), reply)
        for message in expected:
            self.assertEqual(pipe.output.count(message), 1)
        self.assertEqual(pipe.output.count(b'\x1b[22;0t'), 1)
        self.assertEqual(pipe.output.count(b'\x1b[23;0t'), 1)
        self.assertIn(b'\x1b]22;\x1b\\', pipe.output)
        self.assertIn(b'\x1b]9;4;0\x1b\\', pipe.output)

    def test_shell_title_is_restored_when_terminated(self):
        pipe = self.pipeline("sh -c 'printf \"\\033]2;real shell title\\007\"; read answer'")
        pipe.until(lambda: b'\x1b]2;real shell title\x1b\\' in pipe.output,
                   "shell title did not reach the outer terminal")
        os.kill(pipe.pid, signal.SIGTERM)
        pipe.until(lambda: pipe.status is not None, "terminated command did not exit")
        self.assertEqual(os.waitstatus_to_exitcode(pipe.status), 128 + signal.SIGTERM)
        self.assertEqual(pipe.output.count(b'\x1b[23;0t'), 1)
        self.assertEqual(tty_configuration(termios.tcgetattr(pipe.fd)), tty_configuration(pipe.original))

    def test_neovim_keyboard(self):
        self.editor("nvim", ["--clean"])

    def test_neovim_mouse_click_drag_and_scroll(self):
        self.mouse_editor()

    def test_vim_keyboard(self):
        self.editor("vim", ["-u", "NONE", "-i", "NONE", "-n"])

    def test_real_tty_dimensions_and_live_resizes(self):
        source = """
import os, signal, tty
from pathlib import Path
tty.setraw(0)
assert all(os.isatty(fd) for fd in (0, 1, 2))
def size(*_):
    s = os.get_terminal_size(0)
    Path('size.txt').write_text(f'{s.lines} {s.columns}')
signal.signal(signal.SIGWINCH, size)
size()
os.write(1, b'\x1b[?1049hREADY')
while os.read(0, 1) != b'q':
    pass
"""
        pipe = self.python(source, size=(40, 120))
        dimensions = self.cwd / "size.txt"

        def reports(rows, cols):
            return dimensions.exists() and dimensions.read_text() == f"{rows} {cols}"

        pipe.until(lambda: reports(40, 120), "child did not start at the actual terminal size")
        for rows, cols in [(25, 90), (50, 140), (24, 80)]:
            pipe.resize(rows, cols)
            pipe.until(lambda rows=rows, cols=cols: reports(rows, cols), "PTY resize or SIGWINCH did not reach child")
        pipe.type(b"q")
        pipe.finish()

    def test_mouse_paste_and_other_input_arrive_byte_for_byte(self):
        source = """
import os, tty
from pathlib import Path
tty.setraw(0)
os.write(1, b'\x1b[?1049h\x1b[?1002h\x1b[?1006h\x1b[?2004hREADY')
data = b''
while not data.endswith(b'END'):
    data += os.read(0, 4096)
Path('received').write_bytes(data)
"""
        pipe = self.python(source)
        pipe.until(lambda: {1002, 1006} <= pipe.mouse_modes, "mouse protocols were not mirrored")
        frames = pipe.output.count(FRAME_END)
        payload = (b"keys\x00\x03\x1b[A" + "héllo".encode() +
                   b"\x1b[<0;10;5M\x1b[<32;20;7M\x1b[<0;20;7m" +
                   b"\x1b[200~pasted\x1b[<0;2;2M\x1b[201~\x1b[999zEND")
        for byte in payload:
            pipe.type(bytes([byte]))
        pipe.finish()
        self.assertEqual((self.cwd / "received").read_bytes(), payload)
        self.assertGreater(pipe.output.count(FRAME_END), frames,
                           "mouse input did not animate the otherwise unchanged screen")

    def test_shell_mouse_capture_and_tui_handoff(self):
        source = r"""
import os, tty
from pathlib import Path
tty.setraw(0)
def read_until(end):
    data = b''
    while not data.endswith(end):
        data += os.read(0, 4096)
    return data
os.write(1, b'Q\x1b[?2004h')
shell = read_until(b'!')
os.write(1, b'\x1b[?1000;1006h')
app = read_until(b'M')
os.write(1, b'\x1b[?1000;1006l')
shell += read_until(b'\x1b')
Path('shell').write_bytes(shell)
Path('app').write_bytes(app)
"""
        pipe = self.python(source, flags=("--mouse", "always"))
        pipe.until(lambda: pipe.mouse_modes == {1002, 1006} and b'Q' in pipe.output, "no shell capture")
        pipe.mouse(0, 5, 8)
        pipe.mouse(32, 7, 12)
        pipe.mouse(0, 7, 12, release=True)
        paste = b'\x1b[200~\x1b[<0;9;9M\x1b[201~'
        pipe.type(paste + b'!')
        pipe.until(lambda: pipe.mouse_modes == {1000, 1006}, "child mouse mode did not take over")
        pipe.mouse(0, 5, 8)
        pipe.until(lambda: pipe.mouse_modes == {1002, 1006}, "shell capture did not resume")
        pipe.mouse(65, 5, 8)
        pipe.escape()
        pipe.finish()
        self.assertEqual((self.cwd / 'shell').read_bytes(), paste + b'!\x1b')
        self.assertEqual((self.cwd / 'app').read_bytes(), b'\x1b[<0;8;5M')

    def test_echo_and_query_round_trips_outpace_slow_animation(self):
        source = r"""
import os, tty
tty.setraw(0)
os.write(1, b'Q')
for _ in range(5):
    key = os.read(0, 1)
    os.write(1, b'\x1b[6n')
    while os.read(0, 1) != b'R':
        pass
    os.write(1, key)
assert os.read(0, 1) == b'!'
"""
        pipe = self.python(source, flags=("--fps", "5"))
        pipe.until(lambda: b'Q' in pipe.output, "no prompt")
        start = time.monotonic()
        for key in (b'X', b'Y', b'V', b'W', b'Z'):
            at = len(pipe.output)
            pipe.type(key)
            pipe.until(lambda key=key, at=at: key in pipe.output[at:], f"missing echo of {key!r}")
        self.assertLess(time.monotonic() - start, 0.5)
        pipe.type(b'!')
        pipe.finish()

    def test_kitty_keyboard_escape_is_encoded_and_mode_is_restored(self):
        source = """
import os, tty
from pathlib import Path
tty.setraw(0)
os.write(1, b'\x1b[?1049h\x1b[>1uREADY')
data = b''
while not data.endswith(b'u'):
    data += os.read(0, 100)
Path('received').write_bytes(data)
os.write(1, b'\x1b[<u')
"""
        pipe = self.python(source)
        pipe.until(lambda: pipe.kitty_stack == [1], "Kitty keyboard mode was not mirrored")
        pipe.escape()
        pipe.finish()
        self.assertEqual((self.cwd / "received").read_bytes(), b"\x1b[27u")

    def test_large_paste_and_busy_output_do_not_deadlock(self):
        size = 1024 * 1024
        source = f"""
import os, tty
from pathlib import Path
tty.setraw(0)
os.write(1, b'\x1b[?1049hREADY')
Path('ready').touch()
block = b'x' * 4096
for _ in range(256):
    os.write(1, block)
data = b''
while len(data) < {size}:
    data += os.read(0, 65536)
Path('received').write_bytes(data)
"""
        pipe = self.python(source)
        pipe.until(lambda: (self.cwd / "ready").exists(), "child did not start")
        payload = b"p" * size
        sent = 0
        deadline = time.monotonic() + 30
        os.set_blocking(pipe.fd, False)
        while sent < len(payload) and time.monotonic() < deadline:
            pipe.pump()
            while sent < len(payload):
                try:
                    sent += os.write(pipe.fd, payload[sent:sent + 16384])
                except BlockingIOError:
                    break
        self.assertEqual(sent, len(payload), "large paste stalled")
        pipe.finish()
        self.assertEqual((self.cwd / "received").read_bytes(), payload)

    def test_terminal_queries_are_answered_inside_the_pty(self):
        source = """
import os, tty
from pathlib import Path
tty.setraw(0)
os.write(1, b'\x1b[?1049h\x1b[3;5H\x1b[6n\x1b[18t')
data = b''
while b'\x1b[3;5R' not in data or b'\x1b[8;37;109t' not in data:
    data += os.read(0, 4096)
Path('replies').write_bytes(data)
"""
        pipe = self.python(source, size=(37, 109))
        pipe.finish()
        replies = (self.cwd / "replies").read_bytes()
        self.assertIn(b"\x1b[3;5R", replies)
        self.assertNotIn(b"\x1b[3;5R", pipe.output)

    def test_ctrl_c_reaches_the_child_not_the_wrapper(self):
        source = """
import os, signal
def interrupt(*_):
    raise SystemExit(42)
signal.signal(signal.SIGINT, interrupt)
os.write(1, b'\x1b[?1049hREADY')
while True:
    os.read(0, 100)
"""
        pipe = self.python(source)
        pipe.until(lambda: pipe.raw() and FRAME_END in pipe.output, "child did not become ready")
        pipe.type(b"\x03")
        pipe.finish(expected_status=42)

    def test_child_exit_codes_and_literal_arguments(self):
        source = "import sys; from pathlib import Path; Path('args').write_text(repr(sys.argv[1:])); print('done'); sys.exit(23)"
        pipe = self.pipeline(shlex.join([sys.executable, "-c", source, "two words", "--help", "", "$(not-a-shell)"]))
        pipe.finish(expected_status=23)
        self.assertEqual((self.cwd / "args").read_text(), repr(["two words", "--help", "", "$(not-a-shell)"]))

    def test_missing_command_does_not_change_terminal(self):
        pipe = self.pipeline("bloodcat-no-such-command-0987123")
        pipe.until(lambda: pipe.status is not None, "missing command did not fail")
        self.assertEqual(os.waitstatus_to_exitcode(pipe.status), 127)
        self.assertEqual(tty_configuration(termios.tcgetattr(pipe.fd)), tty_configuration(pipe.original))
        self.assertNotIn(b"\x1b[?1049h", pipe.output)

    def test_signal_restores_terminal_and_terminates_child(self):
        source = """
import os, tty
from pathlib import Path
tty.setraw(0)
Path('child.pid').write_text(str(os.getpid()))
os.write(1, b'\x1b[?1049h\x1b[?1002h\x1b[?1006hREADY')
while True:
    os.read(0, 100)
"""
        pipe = self.python(source)
        pipe.until(lambda: {1002, 1006} <= pipe.mouse_modes, "child did not become interactive")
        child_pid = int((self.cwd / "child.pid").read_text())
        os.kill(pipe.pid, signal.SIGTERM)
        pipe.finish(expected_status=128 + signal.SIGTERM)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)


class NestedTmuxTests(PtyTests):
    """Real outer tmux -> bloodcat -> independent inner tmux -> application."""

    sees_frames = False

    def wait_for_screen(self, pipe, text):
        def visible():
            result = subprocess.run([self.tmux, "-L", self.outer_name, "capture-pane", "-p"],
                                    capture_output=True, timeout=3, check=False)
            # Transparent source spaces are rendered as liquid half-block cells.
            return text in result.stdout.decode(errors="replace").replace("▀", " ")

        pipe.until(visible, f"outer tmux did not display {text!r}")

    def pipeline(self, producer, **options):
        tmux = shutil.which("tmux")
        if tmux is None:
            self.skipTest("tmux is not installed")
        token = uuid.uuid4().hex
        outer_name, inner_name = f"lb-outer-{token}", f"lb-inner-{token}"
        self.tmux, self.outer_name = tmux, outer_name
        config = self.cwd / "tmux.conf"
        config.write_text("set -g status off\nset -g default-shell /bin/sh\n"
                          "set -g default-terminal tmux-256color\n")

        def stop_server(name):
            subprocess.run([tmux, "-L", name, "kill-server"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5, check=False)

        # Explicit servers/configs: never attach to or kill a user's tmux server.
        inner = shlex.join(["env", "-u", "TMUX", "-u", "TMUX_PANE", tmux,
                            "-L", inner_name, "-f", str(config), "new-session",
                            "-s", "inner", producer])
        middle = shlex.join([str(BINARY), "--drips", "0", "--"]) + " " + inner
        outer = shlex.join([tmux, "-L", outer_name, "-f", str(config),
                            "new-session", "-s", "outer", middle])
        pipe = Pipeline("exec " + outer, self.cwd, **options)
        self.addCleanup(pipe.close)
        self.addCleanup(stop_server, inner_name)
        self.addCleanup(stop_server, outer_name)
        return pipe

    def test_neovim_keyboard_through_two_tmux_servers(self):
        self.editor("nvim", ["--clean"])

    def test_fish_pipeline_and_resize_through_two_tmux_servers(self):
        self.fish_shell()


if __name__ == "__main__":
    unittest.main()
