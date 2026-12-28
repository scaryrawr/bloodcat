# Terminal backend

lolblood uses **libghostty-vt 1.1.0**, statically linked through `ghostty.c`.
`ghostty.blood` provides the local `vt` namespace; it is not Blood's `pkg/vt`.
There is no second terminal emulator in the production dependency graph.

## Building

Install Blood 0.0.25, a C compiler, Python 3.12+, curl, and Zig 0.17.x, then run:

```sh
python3 scripts/build_ghostty.py
blood check
blood lint
blood test
blood build
python3 -m unittest discover -s tests -v
```

The build script verifies fixed SHA-256 digests for the official source and
dependency tarballs, builds offline against the extracted dependencies, and
installs only headers and the static archive into ignored `vendor/ghostty/`.
The source, dependency, and compilation caches live in ignored `.cache/ghostty/`.
CI installs checksum-pinned Zig 0.17.1 and runs the same script. Release archives
include generated third-party notices; no shared Ghostty library is needed.

## Responsibilities

```text
application <-> PTY <-> libghostty-vt
                            |
                   cells and effects
                            |
                  liquid + ANSI renderer
                            |
                     outer terminal
```

- Ghostty owns parsing, screen buffers, Unicode/graphemes, palette updates,
  mode state, reflow, and terminal-query replies.
- The C adapter owns all Ghostty handles. Blood's linear `Terminal` and `Engine`
  require explicit disposal, including early-return and failure paths.
- A frame crosses the FFI in one cell-array copy. Palette-indexed colors are
  resolved through Ghostty's active palette. Unset colors retain lolblood's
  default-color sentinel. Concealed characters become spaces. Underline style/color
  and hyperlink identity are retained in samples and diff targets. Links close
  before cursor movement, on unlinked cells, and at each frame boundary.
- Reply and bell callbacks enqueue effects. OSC start/end boundaries come from
  `ghostty_terminal_vt_write_until`, including across split reads. A bounded
  payload is validated with Ghostty's OSC parser and decoded into the existing
  host-effect allowlist. Cancelled, oversized, malformed, and unrecognized
  operations are not blindly forwarded.
- Queued native effects are bounded to 4 MiB; captured OSC payloads to 1 MiB.
  Adapter/API errors fail checks rather than silently returning corrupt frames.
- Queries identify the wrapper as `lolblood(libghostty-vt 1.1.0)` and its
  terminfo name as `xterm-256color`, not as the Ghostty GUI. The existing
  PTY/input-mode relays and host cleanup remain lolblood's responsibility.
- Image storage and external image-file/shared-memory access are disabled:
  the current liquid renderer does not draw graphics-protocol images.

## Capability contract

Command startup collects Kitty keyboard, modifyOtherKeys, and DECRQM mouse/focus/
paste replies in a bounded 150 ms window, plus cursor and XTGETTCAP visual-feature
queries. Curly/extended underlines and underline colors require positive host
capability replies; otherwise underlines fall back to single, uncolored lines.
Unsupported or unanswered input features
are neither relayed nor advertised. Device/cursor position and size replies still
describe the virtual terminal, not the outer renderer's cursor. XTGETTCAP exposes
an explicit frontend allowlist rather than Ghostty's whole terminfo table. Win32
input, visibility reports, and unimplemented color-scheme subscriptions are reported
unknown. Delayed startup replies are discarded as replies, never replayed as shell
commands; pasted lookalikes remain data. Keys typed during discovery are preserved.
The child receives TERM=xterm-256color, TERM_PROGRAM=lolblood, and truecolor support;
outer-terminal-specific and tmux identity hints are removed from its environment.

Cursor shape/blink and color are published from virtual state. Host cursor
preferences are queried before hosting and restored on exit, interruption, or
suspension. An unsupported/malformed cursor query falls back to resetting the
terminal's configured default, not to interpreting the response as keystrokes.
Reported host preferences also initialize the virtual terminal's cursor defaults,
so child resets restore the host's shape, blink, and color rather than library
defaults. A logically blank cell underneath the visible host cursor is painted as
a real space, not a liquid half-block: a block cursor would otherwise invert that
synthetic glyph and appear half-height. Cursor movement restores the old liquid
cell immediately, outside the liquid drift budget. The painting pen is reset
before cursor publication so its color cannot come from the last liquid pixel.

## Scrollback, selection, and job control

Command mode retains history within 8 MiB and approximately 10,000 physical rows
(Ghostty rounds retention to pages). Ctrl-Space followed by `[` enters a stable
review view; a doubled prefix forwards one literal Ctrl-Space. Page Up/Down, Home/
End, arrows, and mouse wheel scroll. `v` plus arrows/hjkl, or mouse dragging, selects
text; `y` sends the selection through OSC 52 and returns live. `q`/Escape exits.
Trailing selected whitespace is trimmed using Ghostty's clipboard formatter.
Review controls are consumed locally, while PTY output continues draining under
the normal queue limits. The liquid stops animating during review. Resizing resets
selection. Alternate-screen programs have a selectable viewport but no primary
history mixed into their screen.

OSC 133 is consumed locally by Ghostty at the correct virtual positions. `[`/`]`
in review navigates prompts; prompt sequences are not forwarded at the unrelated
host painting cursor.

A stopped direct child and an external SIGTSTP both cause a controlled suspension:
close the host display, restore input modes/cursor/title/termios, stop the child
and its foreground group, then stop the wrapper. On `fg`, reacquire raw input,
resize the child, resume it, and repaint. `bg` keeps the wrapper stopped rather
than stealing the shell's terminal. Shell-managed jobs inside fish remain fish's
responsibility. Stop notifications are observed without stealing child exit status
from pkg/pty. Uncatchable SIGSTOP/SIGKILL cannot provide pre-stop cleanup.

On macOS, command mode spawns the actual command directly, leaving one lolblood
wrapper process. On other targets, a small session-leader supervisor runs the
actual command in a separate foreground process group, with a pipe gate preventing
reads before foreground ownership is assigned. This keeps the command group
non-orphaned, so Linux honors an older Neovim's SIGTSTP. The supervisor reaps the
command, preserves its exit-code/signal convention, and relays stop notifications
to the wrapper. Executable validation happens before any terminal takeover;
argument bytes are not interpreted by a shell.

After the final pending output is processed, shutdown allows 1.5 seconds of
settling and a 0.75-second fade, measured with the monotonic clock. Dropped frames
or a rendering pause do not turn those durations into a long frame-counted wait.

## Remaining limitations

The renderer still requires a truecolor host. A host may ignore visual extensions
such as OSC 8 or curly underlines; lolblood does not turn them into GUI rendering.
Images, font/glyph protocols, and platform-specific window manipulation remain
unsupported. Hyperlink storage is bounded to 4,096 distinct URIs / 1 MiB per session
and individual URIs to 8 KiB. Native host scrollback is not used: history belongs
to lolblood's review view. Selection-copy payloads are capped at 1 MiB.

## Integration coverage

`tests/test_interactive.py` runs actual programs on real pseudo-terminals:

- Neovim: live insert-mode edits before Enter, Escape, save/quit, mouse selection
  and scrolling, and resize handling; Vim regressions remain covered too.
- fish: a no-config interactive shell, Unicode input, a real pipeline, an external
  command, and live PTY resizing. Configuration/data stay in a temporary directory.
- Nested tmux: **outer tmux -> lolblood -> independent inner tmux -> Neovim/fish**.
  Both servers use unique socket names and a temporary configuration. Tests inspect
  the outer tmux's rendered pane as well as application-side files; they do not
  expect lolblood's synchronized-update markers to survive tmux's renderer.
- Terminal identity, clipboard round trips, mode restoration, child exit/signals,
  large-paste/backpressure handling, and bounded shutdown after a rendering pause.
- Legacy hosts that cannot supply advanced keyboard/mouse encodings, cursor and
  hyperlink/underline fidelity, local review/selection/copy, wrapper SIGTSTP and
  direct Neovim suspension followed by foreground resume.
- The native adapter runs repeated create/feed/snapshot/resize/free cycles under
  AddressSanitizer and UndefinedBehaviorSanitizer when Clang is installed.

Install `nvim`, `vim`, `fish`, and `tmux` to run all application tests locally.
Tests skip missing applications. Check CI runs on native macOS arm64, Linux arm64,
and Linux amd64, installing all applications on Linux and nvim/fish/tmux on macOS
(where Vim is already present).
The macOS jobs use the current `macos-26` arm64 image: repeated `macos-15` jobs
failed to acquire a hosted runner because of GitHub capacity constraints. The
executable's deployment target remains macOS 15.
