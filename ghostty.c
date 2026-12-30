/* The only owner of libghostty objects. No Ghostty layouts cross the Blood ABI. */
#include <ghostty/vt.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>

#define EVENT_LIMIT (4u * 1024u * 1024u)
#define OSC_LIMIT (1024u * 1024u)
#define DEFAULT_COLOR UINT32_MAX

typedef struct {
    uint32_t cp, fg, bg;
    uint16_t attrs;
    uint8_t width, cluster;
    uint32_t underline, link;
} LbCell;

typedef struct {
    GhosttyTerminal terminal;
    GhosttyRenderState render;
    GhosttyRenderStateRowIterator rows;
    GhosttyRenderStateRowCells cells;
    GhosttyOscParser osc_parser;
    LbCell *frame;
    uint32_t row_count, col_count;
    uint8_t *events, *osc;
    size_t events_len, events_cap, osc_len, osc_cap;
    bool capturing_osc, osc_overflow, dirty, failed;
    char *links[4096];
    size_t link_count, link_bytes;
    uint64_t profile;
} LbTerminal;

static LbTerminal *term(uint64_t handle) { return (LbTerminal *)(uintptr_t)handle; }
static void check(LbTerminal *t, GhosttyResult r) {
    if (r != GHOSTTY_SUCCESS) t->failed = true;
}

static bool append(uint8_t **buf, size_t *len, size_t *cap,
                   const void *data, size_t n, size_t limit) {
    if (n > limit - *len) return false;
    if (*len + n > *cap) {
        size_t next = *cap ? *cap : 256;
        while (next < *len + n) next *= 2;
        if (next > limit) next = limit;
        void *p = realloc(*buf, next);
        if (!p) return false;
        *buf = p;
        *cap = next;
    }
    if (n) memcpy(*buf + *len, data, n);
    *len += n;
    return true;
}

/* Little-endian, length-prefixed effects. Consumers never borrow C storage. */
static void event(LbTerminal *t, uint32_t kind, const void *data, size_t n) {
    if (n > EVENT_LIMIT - 8 || t->events_len > EVENT_LIMIT - 8 - n) {
        t->failed = true;
        return;
    }
    uint8_t header[8];
    for (unsigned i = 0; i < 4; i++) {
        header[i] = (uint8_t)(kind >> (8 * i));
        header[i + 4] = (uint8_t)((uint32_t)n >> (8 * i));
    }
    if (!append(&t->events, &t->events_len, &t->events_cap, header, 8, EVENT_LIMIT) ||
        !append(&t->events, &t->events_len, &t->events_cap, data, n, EVENT_LIMIT))
        t->failed = true;
}

static uint64_t mode_mask(unsigned number) {
    const uint16_t modes[] = {9, 1000, 1002, 1003, 1005, 1006, 1015, 1016, 1, 66, 1004, 2004, 2026, 2048};
    for (unsigned i = 0; i < sizeof(modes) / sizeof(*modes); i++) if (number == modes[i]) return UINT64_C(1) << i;
    if (number == 9001 || number == 2031 || number == 2033 || number == 5522) return UINT64_MAX;
    return 0;
}

static bool supported_cap(const LbTerminal *t, const uint8_t *hex, size_t n) {
    char name[64];
    if (n % 2 || n / 2 >= sizeof(name)) return false;
    for (size_t i = 0; i < n; i += 2) {
        unsigned value = 0;
        for (size_t j = i; j < i + 2; j++) {
            uint8_t c = hex[j];
            unsigned digit = c >= '0' && c <= '9' ? c - '0' : c >= 'A' && c <= 'F' ? c - 'A' + 10 : c >= 'a' && c <= 'f' ? c - 'a' + 10 : 255;
            if (digit > 15) return false;
            value = value * 16 + digit;
        }
        name[i / 2] = value;
    }
    name[n / 2] = 0;
    if ((!strcmp(name, "Smulx") || !strcmp(name, "Su")) && !(t->profile & (UINT64_C(1) << 40))) return false;
    if (!strcmp(name, "Setulc") && !(t->profile & (UINT64_C(1) << 41))) return false;
    if ((!strcmp(name, "Ss") || !strcmp(name, "Se")) && !(t->profile & (UINT64_C(1) << 42))) return false;
    if (!strcmp(name, "Ms") && !(t->profile & (UINT64_C(1) << 44))) return false;
    const char *allowed[] = {"TN", "Co", "RGB", "Tc", "Ms", "Ss", "Se", "Su", "Smulx", "Setulc", "Sync", "AX", "am", "bce", "colors", "setaf", "setab", "setrgbf", "setrgbb"};
    for (size_t i = 0; i < sizeof(allowed) / sizeof(*allowed); i++) if (!strcmp(name, allowed[i])) return true;
    return false;
}

static void write_pty(GhosttyTerminal terminal, void *userdata,
                      const uint8_t *data, size_t n) {
    (void)terminal;
    LbTerminal *t = userdata;
    if (t->profile != UINT64_MAX) {
        if (!(t->profile & (UINT64_C(1) << 17)) && n >= 6 && !memcmp(data, "\x1b[>4;", 5) && data[n - 1] == 'm') {
            static const char legacy[] = "\x1b[>4;0m";
            event(t, 1, legacy, sizeof(legacy) - 1);
            return;
        }
        if (!(t->profile & (UINT64_C(1) << 42)) && n >= 9 && !memcmp(data, "\x1bP1$r", 5) && !memcmp(data + n - 4, " q\x1b\\", 4)) {
            static const char unsupported[] = "\x1bP0$r\x1b\\";
            event(t, 1, unsupported, sizeof(unsupported) - 1);
            return;
        }
        if (n >= 5 && !memcmp(data, "\x1b[?", 3) && data[n - 1] == 'u' && !(t->profile & (UINT64_C(1) << 24))) return;
        if (n < 64 && n >= 9 && !memcmp(data, "\x1b[?", 3) && data[n - 1] == 'y') {
            char query[64];
            memcpy(query, data, n); query[n] = 0;
            unsigned number, state;
            if (sscanf(query, "\x1b[?%u;%u$y", &number, &state) == 2) {
                uint64_t bit = mode_mask(number);
                if (bit && (bit == UINT64_MAX || !(t->profile & bit))) {
                    int count = snprintf(query, sizeof(query), "\x1b[?%u;0$y", number);
                    event(t, 1, query, (size_t)count);
                    return;
                }
            }
        }
        /* XTGETTCAP is a frontend contract, not the library's entire terminfo. */
        if (n >= 8 && !memcmp(data, "\x1bP1+r", 5)) {
            size_t at = 0;
            while (at < n) {
                if (n - at < 7 || memcmp(data + at, "\x1bP1+r", 5)) break;
                size_t end = at + 5;
                while (end + 1 < n && !(data[end] == 27 && data[end + 1] == '\\')) end++;
                if (end + 1 >= n) break;
                size_t name_end = at + 5;
                while (name_end < end && data[name_end] != '=') name_end++;
                if (supported_cap(t, data + at + 5, name_end - at - 5)) event(t, 1, data + at, end + 2 - at);
                else {
                    uint8_t reply[144];
                    size_t name_len = name_end - at - 5;
                    if (name_len <= 128) {
                        memcpy(reply, "\x1bP0+r", 5);
                        memcpy(reply + 5, data + at + 5, name_len);
                        memcpy(reply + 5 + name_len, "\x1b\\", 2);
                        event(t, 1, reply, name_len + 7);
                    }
                }
                at = end + 2;
            }
            return;
        }
        if (!(t->profile & (UINT64_C(1) << 17)) && n >= 10 && !memcmp(data, "\x1bP1$r>4;", 8)) {
            static const char disabled[] = "\x1bP1$r>4;0m\x1b\\";
            event(t, 1, disabled, sizeof(disabled) - 1);
            return;
        }
    }
    event(t, 1, data, n);
}

static void bell(GhosttyTerminal terminal, void *userdata) {
    (void)terminal;
    event(userdata, 2, NULL, 0);
}

static GhosttyString xtversion(GhosttyTerminal terminal, void *userdata) {
    (void)terminal;
    (void)userdata;
    static const char name[] = "bloodcat(libghostty-vt " GHOSTTY_VT_VERSION ")";
    return (GhosttyString){.ptr = (const uint8_t *)name, .len = sizeof(name) - 1};
}

static bool size_report(GhosttyTerminal terminal, void *userdata, GhosttySizeReportSize *size) {
    (void)terminal;
    const LbTerminal *t = userdata;
    size->rows = t->row_count;
    size->columns = t->col_count;
    return true;
}

static uint32_t rgb(GhosttyColorRgb c) {
    return ((uint32_t)c.r << 16) | ((uint32_t)c.g << 8) | c.b;
}

static bool mode(LbTerminal *t, uint16_t number, bool ansi) {
    GhosttyTerminalModeConfig m = {.mode = ghostty_mode_new(number, ansi)};
    check(t, ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_MODE, &m));
    return m.value;
}

void bloodcat_vt_free(uint64_t handle) {
    LbTerminal *t = term(handle);
    if (!t) return;
    ghostty_osc_free(t->osc_parser);
    ghostty_render_state_row_cells_free(t->cells);
    ghostty_render_state_row_iterator_free(t->rows);
    ghostty_render_state_free(t->render);
    ghostty_terminal_free(t->terminal);
    free(t->frame);
    free(t->events);
    free(t->osc);
    for (size_t i = 0; i < t->link_count; i++) free(t->links[i]);
    free(t);
}

uint64_t bloodcat_vt_new(uint32_t rows, uint32_t cols) {
    if (!rows || !cols || rows > 1024 || cols > 1024) return 0;
    LbTerminal *t = calloc(1, sizeof(*t));
    if (!t) return 0;
    t->row_count = rows;
    t->col_count = cols;
    t->dirty = true;
    t->profile = UINT64_MAX;
    if (ghostty_terminal_new(NULL, &t->terminal, cols, rows) != GHOSTTY_SUCCESS ||
        ghostty_render_state_new(NULL, &t->render) != GHOSTTY_SUCCESS ||
        ghostty_render_state_row_iterator_new(NULL, &t->rows) != GHOSTTY_SUCCESS ||
        ghostty_render_state_row_cells_new(NULL, &t->cells) != GHOSTTY_SUCCESS ||
        ghostty_osc_new(NULL, &t->osc_parser) != GHOSTTY_SUCCESS) goto fail;
    t->frame = calloc((size_t)rows * cols, sizeof(*t->frame));
    if (!t->frame) goto fail;
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_USERDATA, t));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_WRITE_PTY, (const void *)write_pty));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_BELL, (const void *)bell));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_XTVERSION, (const void *)xtversion));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_SIZE, (const void *)size_report));
    GhosttyString name = {.ptr = (const uint8_t *)"xterm-256color", .len = 14};
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_TERMINFO_NAME, &name));
    GhosttyTerminalModeConfig graphemes = {.mode = GHOSTTY_MODE_GRAPHEME_CLUSTER, .value = true};
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_MODE_DEFAULT, &graphemes));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_MODE, &graphemes));
    size_t zero = 0;
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_SCROLLBACK_MAX_BYTES, &zero));
    /* No graphics are rendered yet; don't accept images or external file reads. */
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_KITTY_IMAGE_STORAGE_LIMIT, &zero));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_KITTY_IMAGE_MEDIUM_FILE, NULL));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_KITTY_IMAGE_MEDIUM_TEMP_FILE, NULL));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_KITTY_IMAGE_MEDIUM_SHARED_MEM, NULL));
    /* Match bloodcat's existing base palette; OSC overrides are resolved below. */
    static const uint32_t base[16] = {
        0x000000, 0xcd0000, 0x00cd00, 0xcdcd00, 0x0000ee, 0xcd00cd, 0x00cdcd, 0xe5e5e5,
        0x7f7f7f, 0xff0000, 0x00ff00, 0xffff00, 0x5c5cff, 0xff00ff, 0x00ffff, 0xffffff,
    };
    GhosttyColorRgb palette[256];
    for (unsigned i = 0; i < 256; i++) {
        uint32_t c;
        if (i < 16) c = base[i];
        else if (i >= 232) {
            unsigned gray = 8 + (i - 232) * 10;
            c = gray * 0x010101;
        } else {
            unsigned v = i - 16, r = v / 36, g = v / 6 % 6, b = v % 6;
            c = ((r ? 55 + r * 40 : 0) << 16) |
                ((g ? 55 + g * 40 : 0) << 8) | (b ? 55 + b * 40 : 0);
        }
        palette[i] = (GhosttyColorRgb){.r = c >> 16, .g = c >> 8, .b = c};
    }
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_COLOR_PALETTE, palette));
    if (t->failed) goto fail;
    return (uint64_t)(uintptr_t)t;
fail:
    bloodcat_vt_free((uint64_t)(uintptr_t)t);
    return 0;
}

void bloodcat_vt_write(uint64_t handle, const uint8_t *bytes, size_t n) {
    LbTerminal *t = term(handle);
    const uint32_t boundaries = GHOSTTY_TERMINAL_BOUNDARY_OSC_START | GHOSTTY_TERMINAL_BOUNDARY_OSC_END;
    size_t at = 0;
    while (at < n && !t->failed) {
        GhosttyTerminalWriteStop stop = GHOSTTY_INIT_SIZED(GhosttyTerminalWriteStop);
        GhosttyResult r = ghostty_terminal_vt_write_until(t->terminal, bytes + at, n - at, boundaries, &stop);
        if ((r != GHOSTTY_SUCCESS && r != GHOSTTY_NO_VALUE) || !stop.consumed) {
            t->failed = true;
            break;
        }
        if (t->capturing_osc) {
            size_t content = stop.consumed - ((stop.reached & GHOSTTY_TERMINAL_BOUNDARY_OSC_END) ? 1 : 0);
            if (!t->osc_overflow && !append(&t->osc, &t->osc_len, &t->osc_cap, bytes + at, content, OSC_LIMIT))
                t->osc_overflow = true;
        }
        at += stop.consumed;
        if (stop.reached & GHOSTTY_TERMINAL_BOUNDARY_OSC_END) {
            if (t->capturing_osc && !t->osc_overflow &&
                (stop.end == GHOSTTY_TERMINAL_STRING_END_ST_ESC || stop.end == GHOSTTY_TERMINAL_STRING_END_BEL)) {
                ghostty_osc_reset(t->osc_parser);
                for (size_t i = 0; i < t->osc_len; i++) ghostty_osc_next(t->osc_parser, t->osc[i]);
                GhosttyOscCommand command = ghostty_osc_end(t->osc_parser, stop.byte);
                /* Only parsed OSCs enter the host-effect allowlist in Blood. */
                if (ghostty_osc_command_type(command) != GHOSTTY_OSC_COMMAND_INVALID)
                    event(t, 3, t->osc, t->osc_len);
            }
            t->capturing_osc = false;
        }
        if (stop.reached & GHOSTTY_TERMINAL_BOUNDARY_OSC_START) {
            t->capturing_osc = true;
            t->osc_overflow = false;
            t->osc_len = 0;
        }
    }
    t->dirty = true;
}

int32_t bloodcat_vt_failed(uint64_t handle) { return term(handle)->failed; }
void bloodcat_vt_profile(uint64_t handle, uint64_t mask) { term(handle)->profile = mask; }

void bloodcat_vt_inherit_cursor(uint64_t handle, uint32_t shape, uint32_t color) {
    LbTerminal *t = term(handle);
    if (shape >= 1 && shape <= 6) {
        GhosttyCursorStyle style = shape <= 2 ? GHOSTTY_CURSOR_STYLE_BLOCK :
                                   shape <= 4 ? GHOSTTY_CURSOR_STYLE_UNDERLINE : GHOSTTY_CURSOR_STYLE_BAR;
        bool blink = (shape & 1) != 0;
        check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_DEFAULT_CURSOR_STYLE, &style));
        check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_DEFAULT_CURSOR_BLINK, &blink));
    }
    if (color != DEFAULT_COLOR) {
        GhosttyColorRgb rgb_color = {.r = color >> 16, .g = color >> 8, .b = color};
        check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_COLOR_CURSOR, &rgb_color));
    }
    t->dirty = true;
}

uint64_t bloodcat_vt_modes(uint64_t handle) {
    LbTerminal *t = term(handle);
    uint64_t bits = 0;
    const uint16_t dec[] = {9, 1000, 1002, 1003, 1005, 1006, 1015, 1016, 1, 66, 1004, 2004, 2026, 2048};
    for (unsigned i = 0; i < sizeof(dec) / sizeof(*dec); i++) if (mode(t, dec[i], false)) bits |= UINT64_C(1) << i;
    if (mode(t, 20, true)) bits |= UINT64_C(1) << 14;
    if (mode(t, 25, false)) bits |= UINT64_C(1) << 15;
    if (mode(t, 7, false)) bits |= UINT64_C(1) << 16;
    bool mok = false;
    check(t, ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_MODIFY_OTHER_KEYS_STATE_2, &mok));
    if (mok) bits |= UINT64_C(1) << 17;
    uint8_t kitty = 0;
    check(t, ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_KITTY_KEYBOARD_FLAGS, &kitty));
    bits |= (uint64_t)kitty << 24;
    GhosttyTerminalScreen screen;
    check(t, ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_ACTIVE_SCREEN, &screen));
    if (screen == GHOSTTY_TERMINAL_SCREEN_ALTERNATE) bits |= UINT64_C(1) << 32;
    return bits & t->profile;
}

static void snapshot(LbTerminal *t);

uint64_t bloodcat_vt_cursor(uint64_t handle) {
    LbTerminal *t = term(handle);
    uint16_t x = 0, y = 0;
    bool visible = false;
    check(t, ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_CURSOR_X, &x));
    check(t, ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_CURSOR_Y, &y));
    check(t, ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_CURSOR_VISIBLE, &visible));
    snapshot(t);
    GhosttyRenderStateCursor cursor = GHOSTTY_INIT_SIZED(GhosttyRenderStateCursor);
    check(t, ghostty_render_state_get(t->render, GHOSTTY_RENDER_STATE_DATA_CURSOR, &cursor));
    unsigned shape = cursor.visual_style == GHOSTTY_CURSOR_STYLE_BAR ? 5 :
                     cursor.visual_style == GHOSTTY_CURSOR_STYLE_UNDERLINE ? 3 : 1;
    if (!cursor.blinking) shape++;
    return x | ((uint64_t)y << 16) | ((uint64_t)visible << 32) | ((uint64_t)shape << 33);
}

uint32_t bloodcat_vt_cursor_color(uint64_t handle) {
    LbTerminal *t = term(handle);
    GhosttyColorRgb color;
    GhosttyResult r = ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_COLOR_CURSOR, &color);
    if (r == GHOSTTY_NO_VALUE) return DEFAULT_COLOR;
    check(t, r);
    return rgb(color);
}

static uint32_t hyperlink(LbTerminal *t, uint32_t row, uint32_t col) {
    GhosttyGridRef ref = {0};
    GhosttyPoint point = {.tag = GHOSTTY_POINT_TAG_VIEWPORT, .value.coordinate = {.x = col, .y = row}};
    check(t, ghostty_terminal_grid_ref(t->terminal, point, &ref));
    char uri[8193];
    size_t n = 0;
    GhosttyResult r = ghostty_grid_ref_hyperlink_uri(&ref, (uint8_t *)uri, sizeof(uri) - 1, &n);
    if (r == GHOSTTY_OUT_OF_SPACE || !n) return 0;
    check(t, r);
    if (t->failed) return 0;
    for (size_t i = 0; i < n; i++) if ((uint8_t)uri[i] < 32 || (uint8_t)uri[i] == 127) return 0;
    uri[n] = 0;
    for (size_t i = 0; i < t->link_count; i++) if (!strcmp(uri, t->links[i])) return (uint32_t)i + 1;
    if (t->link_count == 4096 || n + 1 > OSC_LIMIT - t->link_bytes) return 0;
    char *copy = malloc(n + 1);
    if (!copy) { t->failed = true; return 0; }
    memcpy(copy, uri, n + 1);
    t->links[t->link_count++] = copy;
    t->link_bytes += n + 1;
    return (uint32_t)t->link_count;
}

size_t bloodcat_vt_link(uint64_t handle, uint32_t id, uint8_t *out, size_t cap) {
    LbTerminal *t = term(handle);
    if (!id || id > t->link_count) return 0;
    size_t n = strlen(t->links[id - 1]);
    if (cap >= n && n) memcpy(out, t->links[id - 1], n);
    return n;
}

static void snapshot(LbTerminal *t) {
    if (!t->dirty || t->failed) return;
    check(t, ghostty_render_state_update(t->render, t->terminal));
    check(t, ghostty_render_state_get(t->render, GHOSTTY_RENDER_STATE_DATA_ROW_ITERATOR, &t->rows));
    GhosttyRenderStateColors colors = GHOSTTY_INIT_SIZED(GhosttyRenderStateColors);
    check(t, ghostty_render_state_get(t->render, GHOSTTY_RENDER_STATE_DATA_COLORS, &colors));
    size_t i = 0;
    while (ghostty_render_state_row_iterator_next(t->rows)) {
        check(t, ghostty_render_state_row_get(t->rows, GHOSTTY_RENDER_STATE_ROW_DATA_CELLS, &t->cells));
        while (ghostty_render_state_row_cells_next(t->cells)) {
            if (i >= (size_t)t->row_count * t->col_count) { t->failed = true; return; }
            LbCell cell = {.fg = DEFAULT_COLOR, .bg = DEFAULT_COLOR, .width = 1, .underline = DEFAULT_COLOR};
            GhosttyCell raw;
            GhosttyCellWide wide;
            GhosttyStyle style;
            uint32_t count;
            check(t, ghostty_render_state_row_cells_get(t->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_RAW, &raw));
            check(t, ghostty_cell_get(raw, GHOSTTY_CELL_DATA_CODEPOINT, &cell.cp));
            check(t, ghostty_cell_get(raw, GHOSTTY_CELL_DATA_WIDE, &wide));
            check(t, ghostty_render_state_row_cells_get(t->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_GRAPHEMES_LEN, &count));
            check(t, ghostty_render_state_row_cells_get(t->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_STYLE, &style));
            cell.width = wide == GHOSTTY_CELL_WIDE_SPACER_TAIL ? 0 : (wide == GHOSTTY_CELL_WIDE_WIDE ? 2 : 1);
            cell.cluster = count > 1;
            GhosttyColorRgb c;
            GhosttyResult r = ghostty_render_state_row_cells_get(t->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_FG_COLOR, &c);
            if (r == GHOSTTY_SUCCESS) cell.fg = rgb(c); else if (r != GHOSTTY_NO_VALUE) check(t, r);
            r = ghostty_render_state_row_cells_get(t->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_BG_COLOR, &c);
            if (r == GHOSTTY_SUCCESS) cell.bg = rgb(c); else if (r != GHOSTTY_NO_VALUE) check(t, r);
            if (style.flags & GHOSTTY_STYLE_FLAG_BOLD) cell.attrs |= 1;
            if (style.flags & GHOSTTY_STYLE_FLAG_FAINT) cell.attrs |= 2;
            if (style.flags & GHOSTTY_STYLE_FLAG_ITALIC) cell.attrs |= 4;
            unsigned underline = GHOSTTY_STYLE_UNDERLINE(style);
            if (underline) cell.attrs |= 8 | ((underline == 1 ? 0 : underline) << 8);
            if (style.underline_color.tag == GHOSTTY_STYLE_COLOR_RGB) cell.underline = rgb(style.underline_color.value.rgb);
            else if (style.underline_color.tag == GHOSTTY_STYLE_COLOR_PALETTE) cell.underline = rgb(colors.palette[style.underline_color.value.palette]);
            bool linked = false;
            check(t, ghostty_cell_get(raw, GHOSTTY_CELL_DATA_HAS_HYPERLINK, &linked));
            if (linked) cell.link = hyperlink(t, i / t->col_count, i % t->col_count);
            if (style.flags & GHOSTTY_STYLE_FLAG_BLINK) cell.attrs |= 16;
            if (style.flags & GHOSTTY_STYLE_FLAG_INVERSE) cell.attrs |= 32;
            if (style.flags & GHOSTTY_STYLE_FLAG_STRIKETHROUGH) cell.attrs |= 64;
            bool selected = false;
            check(t, ghostty_render_state_row_cells_get(t->cells, GHOSTTY_RENDER_STATE_ROW_CELLS_DATA_SELECTED, &selected));
            if (selected) cell.attrs ^= 32;
            /* Never reveal concealed characters just because our renderer is lossy. */
            if (style.flags & GHOSTTY_STYLE_FLAG_INVISIBLE) { cell.cp = 32; cell.cluster = 0; }
            t->frame[i++] = cell;
        }
    }
    if (i != (size_t)t->row_count * t->col_count) t->failed = true;
    t->dirty = false;
}

void bloodcat_vt_cells(uint64_t handle, LbCell *out, size_t n) {
    LbTerminal *t = term(handle);
    snapshot(t);
    if (n != (size_t)t->row_count * t->col_count || t->failed) { t->failed = true; return; }
    memcpy(out, t->frame, n * sizeof(*out));
}

LbCell bloodcat_vt_cell(uint64_t handle, uint32_t row, uint32_t col) {
    LbTerminal *t = term(handle);
    snapshot(t);
    if (row >= t->row_count || col >= t->col_count || t->failed)
        return (LbCell){.fg = DEFAULT_COLOR, .bg = DEFAULT_COLOR, .width = 1};
    return t->frame[(size_t)row * t->col_count + col];
}

size_t bloodcat_vt_grapheme(uint64_t handle, uint32_t row, uint32_t col, uint32_t *out, size_t cap) {
    LbTerminal *t = term(handle);
    GhosttyGridRef ref = {0};
    GhosttyPoint point = {.tag = GHOSTTY_POINT_TAG_VIEWPORT, .value.coordinate = {.x = col, .y = row}};
    check(t, ghostty_terminal_grid_ref(t->terminal, point, &ref));
    size_t count = 0;
    GhosttyResult r = ghostty_grid_ref_graphemes(&ref, out, cap, &count);
    if (r != GHOSTTY_SUCCESS && r != GHOSTTY_OUT_OF_SPACE) check(t, r);
    return count;
}

size_t bloodcat_vt_events_len(uint64_t handle) { return term(handle)->events_len; }
void bloodcat_vt_events(uint64_t handle, uint8_t *out, size_t n) {
    LbTerminal *t = term(handle);
    if (n != t->events_len) { t->failed = true; return; }
    if (n) memcpy(out, t->events, n);
    t->events_len = 0;
}

void bloodcat_vt_resize(uint64_t handle, uint32_t rows, uint32_t cols) {
    LbTerminal *t = term(handle);
    if (!rows || !cols || rows > 1024 || cols > 1024) { t->failed = true; return; }
    LbCell *p = realloc(t->frame, (size_t)rows * cols * sizeof(*p));
    if (!p) { t->failed = true; return; }
    t->frame = p;
    t->row_count = rows;
    t->col_count = cols;
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_SELECTION, NULL));
    check(t, ghostty_terminal_resize(t->terminal, cols, rows, 0, 0));
    t->dirty = true;
}

void bloodcat_vt_history(uint64_t handle, uint64_t bytes, uint64_t lines) {
    LbTerminal *t = term(handle);
    size_t max_bytes = bytes, max_lines = lines;
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_SCROLLBACK_MAX_BYTES, &max_bytes));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_SCROLLBACK_MAX_LINES, &max_lines));
}

uint64_t bloodcat_vt_scroll_offset(uint64_t handle) {
    LbTerminal *t = term(handle);
    GhosttyTerminalScrollbar bar = {0};
    check(t, ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_SCROLLBAR, &bar));
    return bar.total > bar.offset + bar.len ? bar.total - bar.offset - bar.len : 0;
}

void bloodcat_vt_scroll(uint64_t handle, uint32_t kind, int64_t delta) {
    LbTerminal *t = term(handle);
    GhosttyTerminalScrollViewport scroll = {0};
    switch (kind) {
        case 0: scroll.tag = GHOSTTY_TERMINAL_SCROLL_VIEWPORT_DELTA; scroll.value.delta = delta; break;
        case 1: scroll.tag = GHOSTTY_TERMINAL_SCROLL_VIEWPORT_TOP; break;
        case 2: scroll.tag = GHOSTTY_TERMINAL_SCROLL_VIEWPORT_BOTTOM; break;
        case 3: scroll.tag = GHOSTTY_TERMINAL_SCROLL_VIEWPORT_DELTA_PROMPT; scroll.value.delta_prompt = delta; break;
        default: t->failed = true; return;
    }
    check(t, ghostty_terminal_scroll_viewport(t->terminal, scroll));
    t->dirty = true;
}

void bloodcat_vt_select(uint64_t handle, uint32_t row1, uint32_t col1, uint32_t row2, uint32_t col2) {
    LbTerminal *t = term(handle);
    if (row1 >= t->row_count || row2 >= t->row_count || col1 >= t->col_count || col2 >= t->col_count) return;
    GhosttySelection selection = {0};
    GhosttyPoint a = {.tag = GHOSTTY_POINT_TAG_VIEWPORT, .value.coordinate = {.x = col1, .y = row1}};
    GhosttyPoint b = {.tag = GHOSTTY_POINT_TAG_VIEWPORT, .value.coordinate = {.x = col2, .y = row2}};
    check(t, ghostty_terminal_grid_ref(t->terminal, a, &selection.start));
    check(t, ghostty_terminal_grid_ref(t->terminal, b, &selection.end));
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_SELECTION, &selection));
    t->dirty = true;
}

void bloodcat_vt_clear_selection(uint64_t handle) {
    LbTerminal *t = term(handle);
    check(t, ghostty_terminal_set(t->terminal, GHOSTTY_TERMINAL_OPT_SELECTION, NULL));
    t->dirty = true;
}

size_t bloodcat_vt_copy(uint64_t handle, uint8_t *out, size_t cap) {
    LbTerminal *t = term(handle);
    GhosttySelection selection = {0};
    GhosttyResult r = ghostty_terminal_get(t->terminal, GHOSTTY_TERMINAL_DATA_SELECTION, &selection);
    if (r == GHOSTTY_NO_VALUE) return 0;
    check(t, r);
    GhosttyFormatter formatter = NULL;
    check(t, ghostty_formatter_terminal_new(NULL, &formatter, t->terminal));
    if (t->failed) return 0;
    bool yes = true;
    check(t, ghostty_formatter_set(formatter, GHOSTTY_FORMATTER_OPT_SELECTION, &selection));
    check(t, ghostty_formatter_set(formatter, GHOSTTY_FORMATTER_OPT_UNWRAP, &yes));
    uint8_t *text = NULL;
    size_t n = 0;
    check(t, ghostty_formatter_format_alloc(formatter, NULL, &text, &n));
    size_t allocated = n;
    if (n > OSC_LIMIT) n = 0;
    if (n && cap >= n) memcpy(out, text, n);
    ghostty_free(NULL, text, allocated);
    ghostty_formatter_free(formatter);
    return n;
}
