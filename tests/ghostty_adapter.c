/* White-box checks of the native adapter's ownership, bounds and ABI. */
#include <assert.h>
#include <stdio.h>
#include "../ghostty.c"

_Static_assert(sizeof(LbCell) == 24, "Blood cell ABI size");
_Static_assert(offsetof(LbCell, attrs) == 12, "Blood cell ABI attributes");
_Static_assert(offsetof(LbCell, width) == 14, "Blood cell ABI width");
_Static_assert(offsetof(LbCell, underline) == 16, "Blood cell ABI underline color");
_Static_assert(offsetof(LbCell, link) == 20, "Blood cell ABI hyperlink");

static void feed(uint64_t t, const char *text) {
    bloodcat_vt_write(t, (const uint8_t *)text, strlen(text));
    assert(!bloodcat_vt_failed(t));
}

int main(void) {
    for (unsigned iteration = 0; iteration < 64; iteration++) {
        uint64_t t = bloodcat_vt_new(2, 16);
        assert(t);
        bloodcat_vt_inherit_cursor(t, 6, 0xf2cdcd);
        assert((bloodcat_vt_cursor(t) >> 33 & 7) == 6);
        assert(bloodcat_vt_cursor_color(t) == 0xf2cdcd);
        /* Palette resolution, wide cells, and a split OSC terminator. */
        feed(t, "\x1b[31mX\x1b]4;1;#123456\x07\x1b[0m\xe3\x82\xa2");
        LbCell cells[32];
        bloodcat_vt_cells(t, cells, 32);
        assert(!bloodcat_vt_failed(t));
        assert(cells[0].cp == 'X' && cells[0].fg == 0x123456);
        assert(cells[1].width == 2 && cells[2].width == 0);
        feed(t, "\x1b]2;title\x1b");
        feed(t, "\\\x1b[6n");
        size_t n = bloodcat_vt_events_len(t);
        assert(n > 0);
        uint8_t *events = malloc(n);
        assert(events);
        bloodcat_vt_events(t, events, n);
        free(events);
        assert(bloodcat_vt_events_len(t) == 0);
        /* A longer grapheme is sized without borrowing native storage. */
        feed(t, "\x1b[2;1He\xcc\x81");
        assert(bloodcat_vt_grapheme(t, 1, 0, NULL, 0) == 2);
        uint32_t points[2];
        assert(bloodcat_vt_grapheme(t, 1, 0, points, 2) == 2);
        assert(points[0] == 'e' && points[1] == 0x301);
        /* Preserve parser state over resize and invalidate the cached frame. */
        feed(t, "\x1b[?1002;1006h\x1b[>3u");
        assert((bloodcat_vt_modes(t) & 0x24) == 0x24);
        assert((bloodcat_vt_modes(t) >> 24 & 31) == 3);
        bloodcat_vt_resize(t, 3, 19);
        LbCell resized[57];
        bloodcat_vt_cells(t, resized, 57);
        assert(!bloodcat_vt_failed(t));
        /* Retained history, viewport refs, tracked selection and formatter ownership. */
        bloodcat_vt_history(t, 1024 * 1024, 1000);
        feed(t, "\x1b[2J\x1b[H");
        for (unsigned line = 0; line < 50; line++) feed(t, "history\r\n");
        bloodcat_vt_scroll(t, 1, 0);
        assert(bloodcat_vt_scroll_offset(t) > 0);
        bloodcat_vt_select(t, 0, 0, 0, 6);
        assert(bloodcat_vt_copy(t, NULL, 0) == 7);
        uint8_t selected[8] = {0};
        assert(bloodcat_vt_copy(t, selected, sizeof(selected)) == 7);
        assert(!memcmp(selected, "history", 7));
        bloodcat_vt_cells(t, resized, 57);
        assert(resized[0].attrs & 32);
        bloodcat_vt_clear_selection(t);
        bloodcat_vt_scroll(t, 2, 0);
        feed(t, "\x1b[H\x1b]8;;https://example.com/\x1b\\URL\x1b]8;;\x1b\\");
        bloodcat_vt_cells(t, resized, 57);
        assert(resized[0].link);
        uint8_t uri[64] = {0};
        size_t uri_len = bloodcat_vt_link(t, resized[0].link, uri, sizeof(uri));
        assert(uri_len == strlen("https://example.com/"));
        assert(!memcmp(uri, "https://example.com/", uri_len));
        /* Unsupported keyboard encodings cannot leak through the projection. */
        bloodcat_vt_profile(t, UINT64_MAX & ~(UINT64_C(31) << 24) & ~(UINT64_C(1) << 17));
        assert((bloodcat_vt_modes(t) >> 24 & 31) == 0);
        size_t before_query = bloodcat_vt_events_len(t);
        feed(t, "\x1b[?u");
        assert(bloodcat_vt_events_len(t) == before_query);
        assert(!bloodcat_vt_failed(t));
        bloodcat_vt_free(t);
    }
    puts("native adapter: 64 create/feed/snapshot/resize/free cycles passed");
    return 0;
}
