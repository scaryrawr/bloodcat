# bloodcat

![BloodCat 3D Metal lockup](docs/brand/bloodcat-logo-3d.png)

lolcat for motion: pipe any terminal tool through `bloodcat` and the terminal
fills with a pool of blood that ripples wherever the output moves.

```sh
sl -a | bloodcat
cmatrix | bloodcat
vim | bloodcat
nvim | bloodcat
bloodcat -- nvim
bloodcat -- htop
cat some-huge-file | bloodcat
```

![sl -a | bloodcat](docs/sl.gif)

![cmatrix | bloodcat](docs/cmatrix.gif)

![vim | bloodcat](docs/vim.gif)

![dragging the window smaller and back](docs/resize.gif)

## What you see

The program draws what it always draws; behind it lies a thick, dark red
liquid that every glyph disturbs. Glyphs that arrive or leave push the
surface, so a train throws a bow wave and drags a wake, falling matrix
columns hang as curtains of swell, and scrolling text rolls the pool. The
blood is heavy: waves crawl, ring for a second or two and die away, and a
faint rain and the odd drip keep a still pool from going dead. The light comes
from the top left, so crests catch a wet glint and the edges go dark.

Text stays readable: default-colored text becomes bone white, dark colors are
lifted so they do not sink into the blood, and every glyph sits on a slightly
darker patch of pool. Colors, attributes, wide glyphs and emoji carry through.

## Usage

```
COMMAND | bloodcat [options]
bloodcat [options] -- COMMAND [args...]

  --fps N      frames per second, 5-120 (default 30)
  --theme MODEL
               blood (default), a color name, or '#RGB'/'#RRGGBB'
  --mouse MODE command mode: auto (default), always, or off
  --speed N    bulk text scrolls at about N lines per second (default 90) and
               speeds up while a backlog lasts
  --thickness N
               liquid thickness multiplier (0.25-4, default 1)
  --splashiness N
               glyph/resize splash strength multiplier (0-4, default 1)
  --drips N    ambient rain/drip rate multiplier (0-4, default 1; 0 is off)
  --no-pace    do not slow bulk text down
  --flat       one color per cell instead of two half-block pixels
  -h, --help
  -V, --version
```

- **Launch a TUI directly** with `bloodcat -- nvim`, `bloodcat -- htop`, or
  `bloodcat -- your-command args...`. The app gets a real pseudo-terminal on
  stdin, stdout, and stderr, with the current dimensions and live resizing.
  Its working directory and environment are inherited; arguments after `--`
  belong to the app and are passed literally, without a shell. Put bloodcat's
  options first, for example `bloodcat --drips 0 -- nvim --clean file.txt`.
  Command mode requires a terminal on stdin and stdout.
- **Run an interactive shell** with `bloodcat --mouse always -- fish`.
  In command mode, typed text, cursor changes and terminal replies can update
  between animation frames. `--fps` controls the liquid. The display still
  uses the alternate screen with bounded, local scrollback (see below).
- **Hosted terminal metadata** reaches your terminal in command mode: window
  and icon titles (OSC 0/1/2), working directory (OSC 7 and iTerm2 CurrentDir),
  clipboard operations (OSC 52 and
  iTerm2 Copy), notifications (OSC 9/777), progress (OSC 9;4), pointer shape
  (OSC 22), and bells. Clipboard access and notifications remain subject to
  your terminal's permissions; replies pass back to the app. Titles are saved
  and restored using the terminal's title stack on exit or interruption;
  pointer shape and progress are reset. Working-directory metadata is left at
  the last directory reported by the child. These are parsed events, not
  unrestricted escape passthrough: screen and palette changes remain in the
  emulator, and unsupported OSC extensions are not forwarded.
- **Review and copy shell output:** press **Ctrl+Space, then `[`** in command
  mode. Use Page Up/Down, arrows, Home/End, or the mouse wheel to browse history.
  Press `v` and move with arrows or `hjkl` to select, or click and drag. Press
  `y` to copy through OSC 52 and return live; `q` or Escape returns without copying.
  Clipboard access still depends on the outer terminal's permissions. A doubled
  Ctrl+Space sends one literal Ctrl+Space to the app. History retains approximately
  10,000 rows within an 8 MiB budget (rounded to Ghostty pages). While reviewing,
  child output continues draining, but review keys and mouse reports stay local.
  OSC 133 prompt marks stay in virtual history; `[` and `]` in review mode navigate
  between prompts instead of placing incorrect marks at the host renderer's cursor.
- **Suspend and resume:** `Ctrl+Z` in a hosted shell retains normal shell job
  control. When a directly hosted app suspends, or bloodcat receives SIGTSTP,
  bloodcat restores the screen, input protocols, cursor styling, and termios before
  stopping itself. Use `fg` to resume. A background `bg` does not take over the tty.
  SIGKILL and externally forced SIGSTOP cannot run cleanup handlers.
- **Terminal fidelity:** cursor shape/blink/color, styled and colored underlines,
  underlined spaces, and OSC 8 links survive rendering. Startup probes gate advanced
  keyboard and mouse protocols on actual host support; unsupported hosts keep
  legacy input. Child terminal-identification environment variables describe
  bloodcat, not the outer terminal.
- **Click and drag through the liquid** in command mode. A press makes a
  splash and dragging leaves a wake, even when the app is idle. `--mouse auto`
  follows the app's mouse settings. `--mouse always` also captures clicks and
  drags when the app hasn't requested mouse input. In that case bloodcat
  consumes mouse reports (including wheel events) locally. For text selection
  use your terminal's override, often Shift-drag. A standalone Escape may
  wait up to 25 ms while bloodcat checks for a split mouse report.
  When a TUI enables mouse tracking, its requested protocols take over and
  its mouse input passes through unchanged. `--mouse off` disables pointer
  effects while preserving the app's mouse input. Effects use
  SGR mouse reports (including pixel coordinates when available), supported
  by Neovim and most modern mouse-aware TUIs, and honor `--splashiness`.
  Other mouse encodings are still passed through, without pointer effects.
  `Ctrl+C` goes to the child app, and bloodcat returns the child's exit code.
- **Full-screen programs** (`sl`, `cmatrix`, anything that uses the alternate
  screen) are shown live and never slowed down. When the program ends (the train
  leaves, you press `q` in cmatrix) the surface settles, the pool drains and
  your terminal comes back as it was.
- **Interactive programs** work too: your keys still go to the program, and
  every keystroke ripples the pool. vim warns `Output is not to a terminal`,
  waits a second and carries on. Neovim works with the same pipe syntax:
  bloodcat supplies raw keyboard mode when a full-screen program leaves the
  terminal line-buffered, and restores it when the program leaves or exits.
  Programs that already manage raw mode (like vim) keep ownership of it.
  For Neovim's dimensions and live resizing, bloodcat relays in-band resize
  negotiation (`?2048`) to your terminal; the terminal's size reports go
  directly to Neovim's keyboard input.
  Mouse tracking and report encodings are relayed too, so clicks, dragging,
  and scrolling reach the program directly. Reporting is disabled when the
  program leaves the alternate screen, exits, or bloodcat is interrupted.
  This pipe syntax remains available, but input goes directly to the producer,
  so pointer-driven splashes require command mode.
- **Plain text** (`cat`, `git log`, build output) is paced so it scrolls where
  you can watch it: a backlog is spread over about eight seconds, never slower
  than `--speed`, and a screenful or less appears at once. After the show the
  text is written to your terminal as the program wrote it (the last 8 MiB of
  it at most), so it ends up in the scrollback as usual.
- **Resizing** the window sloshes the pool: each edge that moves shoves the
  liquid beside it, a wave rolls across and bounces back, and the program's
  screen is redrawn at the new size.
- **Tune the pool** with `--thickness`, `--splashiness`, and `--drips`. All default
  to `1`. Higher thickness increases viscosity and damping; higher splashiness
  strengthens glyph and resize impulses. `--drips` controls how often faint rain
  and visible drips arrive: `0` disables them, and higher values make them more
  frequent. Use `--splashiness 0 --drips 0` for a still pool; existing waves still
  settle naturally.
- **Choose a background** with `--theme`. `blood` (also `default`) keeps the
  original animated dark red pool. Named and hex colors keep the same liquid
  effects in a **single hue**, without busy rainbow bands or caustic patterns.
  Glyphs sit on a fixed shade near the resting pool color, so passing ripples
  never change their contrast or flip the foreground between black and white.
  Named colors are `red`, `orange`, `yellow`, `green`, `cyan` (or `aqua`), `blue`,
  `purple`, `magenta`, `pink`, `white`, and `black`. Custom colors accept `#RGB`,
  `#RRGGBB`, or `0xRRGGBB`; quote `#` codes so the shell does not treat them as
  comments. Default ink uses black or white for contrast, and source colors
  are retained where readable. Explicit app backgrounds and reverse-video
  attributes still work. LSD and ocean styles are not offered.

  ```sh
  sl -a | bloodcat
  bloodcat --theme cyan -- fish
  cmatrix | bloodcat --theme purple
  cat README.md | bloodcat --theme '#40c9ff'
  ```

  Actual terminal captures (blood, blue, purple, white, black,
  and a custom hex color):

  ![Animated blood and single-hue liquid backgrounds](docs/themes.png)
- **Ctrl+C** (or Ctrl+\\) in pipe mode gives the terminal back immediately and
  drops the rest of the stream. In command mode these keys go to the app;
  terminating bloodcat externally restores the terminal and closes the child.
- When stdout is not a terminal the stream is copied through untouched, so
  `cmd | bloodcat > file` and `cmd | bloodcat | less` behave like `cat`.
- It needs a truecolor terminal: it draws with 24-bit color and the half-block
  character `▀`. Terminals that support synchronized updates (`?2026`) show
  each frame atomically; the others ignore the markers.

## How it works

1. **The emulator is the source of truth.** The piped bytes are parsed by a
   statically linked **libghostty-vt 1.1.0**, so cursor addressing, colors, the alternate
   screen and synchronized-update frames (`?2026`, which `sl` emits) all work.
   A frame the program is still drawing is waited for, never shown half-done.
2. **Motion is a change in occupancy.** Every tick the screen is sampled and
   each cell that gained or lost a glyph pushes the pool with a soft Gaussian
   bump. The busier the screen, the weaker each cell's push, so matrix rain
   churns the pool without drowning it.
3. **The pool is a damped wave equation** on a height field at half-block
   resolution (two square pixels per terminal row, so ripples are round on
   screen). Viscosity keeps the swells thick and rounded, and the walls
   reflect. On a resize the surface both sizes share carries over, and each
   wall that moved pushes a crest and its trough into the pool, so a wave
   leaves the wall but the level never shifts.
4. **The surface is lit and tinted.** Slope and height give a tone (light from
   the top left, a wet glint on crests, a vignette toward the corners) that
   is quantized to a 64-step blood palette: black, clotted maroon, the resting
   pool, arterial red, a pinkish sheen at the very top. A pixel keeps its step
   until the tone is clearly past the boundary, so edges do not flicker.
   Named and hex themes use a finer 256-step single-hue ramp with shaded troughs and crests;
   text backgrounds remain stable while the open water ripples.
5. **Drawing is a budgeted diff.** Open water is `▀` with one pool pixel as
   the foreground (top half) and one as the background (bottom half). Glyph
   changes are always written; liquid drift is ranked by how far a cell is
   from what the terminal shows, and only the worst quarter of the screen is
   redrawn per frame, so a calm pool costs nothing and a storm stays bounded.
   If several cells tie at the budget boundary, updates are spread across that
   group rather than skipping it and leaving stale color patches.

## Install

Build the release and install it as `~/.local/bin/bloodcat`:

```sh
./install.sh
```

Use `PREFIX` or `--prefix` to install somewhere else. The binary is written to
`<prefix>/bin/bloodcat`; the command-line option takes precedence over the
environment variable.

```sh
PREFIX="$HOME/.local" ./install.sh
./install.sh --prefix /opt/bloodcat
```

Make sure the resulting `bin` directory is on your `PATH`.
Source installation requires Blood, a C compiler, Python 3.12+, `curl`, and
**Zig 0.17.x**. The installer builds the pinned terminal library automatically.
The resulting binary does not require Zig or a separate Ghostty installation;
third-party license notices are installed under `<prefix>/share/licenses/bloodcat`.

## Build, run and test

The project is pinned to Blood **0.0.26**, matching the dependencies and CI
compiler. Install that toolchain with `blood toolchain install 0.0.26` if needed.
To move the pin to the latest Blood release, run `python3 scripts/update_blood.py`.
The native terminal backend is pinned separately to **libghostty-vt 1.1.0**.
Its source and dependency archives are SHA-256 checked before building.
See [the terminal backend guide](docs/terminal-backend.md) for the adapter,
protocol boundaries, and real Neovim/fish/nested-tmux test coverage.

```sh
python3 scripts/build_ghostty.py     # requires Zig 0.17.x; cached after first build
blood build                        # -> ./bloodcat
sl -a | ./bloodcat
./bloodcat -- nvim --clean
cmatrix | blood run -- --fps 20    # or straight from source
blood test
python3 -m unittest discover -s tests -v  # install nvim, vim, fish and tmux
```

To catch a mismatched Blood compiler and dependency release before committing,
configure the pre-commit hook once per clone (Git 2.54 or later):

```sh
git config --local hook.blood-pin.event pre-commit
git config --local hook.blood-pin.command 'python3 scripts/check_blood_pin.py'
```

The hook checks staged files, so stage both `package.lock` and
`.github/blood-compiler.env` when upgrading Blood. Update all three compiler
archive checksums from the Blood release. CI runs the same check even if the
hook is not installed.

## Releases

Update the version in `package.blood` and `main.blood`, commit the changes,
and push a matching tag such as `v0.1.0`. The release workflow checks those
versions, builds and tests on native macOS arm64, Linux arm64 and Linux amd64
runners, and publishes a GitHub release with automatically generated notes.
Versions with a `-` suffix are marked as prereleases. Pull requests also run the
builds without publishing; after the workflow is on the default branch it can
be run manually from a branch as well.

Each release contains `bloodcat-v<VERSION>-<platform>.tar.gz` for
`macos-arm64`, `linux-arm64` and `linux-amd64`, plus `SHA256SUMS.txt`. Each
archive contains `bloodcat`, `LICENSE`, and `THIRD_PARTY_NOTICES` at its root. These
stable names and checksums can be used by a future Homebrew formula. Linux
binaries use the generic CPU baseline and are dynamically linked against the
Ubuntu 24.04 runner's glibc (2.39); they are not intended for older glibc or
musl systems. macOS binaries target macOS 15 or newer. Building macOS on its
native runner avoids relying on an Apple SDK and linker on Linux.

## Limitations

- Truecolor only: there is no 256- or 16-color fallback.
- A busy full-screen program on a very large terminal makes bloodcat write a
  lot: cmatrix on a 255x52 terminal is about 2 MB/s at the default 30 fps and
  roughly half that at `--fps 15`.
- Without `-- COMMAND`, input must come through a pipe; a terminal on stdin is
  refused. Command mode currently supports POSIX terminals (macOS and Linux).
- In pipe mode, Neovim and the host terminal must both support in-band resize reports for
  automatic dimensions through a pipe. Older combinations may fall back to
  80×24: stdout is a pipe, so Neovim cannot query its terminal size with ioctl.

## Regenerating the GIFs

```sh
blood build && uv run docs/make-gifs.py    # or: ... docs/make-gifs.py vim
```

Runs each demo (`sl -a`, `cmatrix`, `vim` with scripted typing, and a window
drag over `vim`) through `./bloodcat` on an 80x24 pseudo terminal, redraws the
recording with Pillow and encodes it with ffmpeg and gifsicle. It needs `sl`,
`cmatrix`, `vim`, ffmpeg, gifsicle and fontconfig on the machine (it prefers
Source Code Pro and takes whatever fontconfig falls back to).

Regenerate the color-model comparison from the compiled binary with
`uv run docs/make-themes.py` (Pillow, pyte, and fontconfig; no demo apps needed).

## License

bloodcat is MIT, see [LICENSE](LICENSE). Statically linked dependencies retain
their own licenses; builds generate `vendor/ghostty/THIRD_PARTY_NOTICES`, which
is included in releases and source installations.
