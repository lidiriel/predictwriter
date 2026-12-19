"""Tests for predictive.popup_layout."""

from predictive import popup_layout as layout
from predictive.popup_layout import GAP, Rect, find_window, place

AREA = Rect(20, 40, 800, 500)  # text area: x 20..820, y 40..540


def test_under_cursor():
    caret = Rect(300, 100, 0, 19)
    assert place("cursor", 150, 120, caret, AREA) == Rect(300, 119 + GAP, 150, 120)


def test_above_cursor_near_bottom():
    caret = Rect(300, 480, 0, 19)
    r = place("cursor", 150, 120, caret, AREA)
    assert r.y == 480 - GAP - 120


def test_stays_below_if_no_room_above_either():
    caret = Rect(300, 60, 0, 19)
    r = place("cursor", 150, 600, caret, AREA)
    assert r.y == 79 + GAP


def test_kept_inside_horizontally():
    caret = Rect(790, 100, 0, 19)
    assert place("cursor", 150, 120, caret, AREA).x == 820 - 150
    caret = Rect(5, 100, 0, 19)
    assert place("cursor", 150, 120, caret, AREA).x == 20


def test_bars():
    caret = Rect(300, 100, 0, 19)
    assert place("bottom", 400, 22, caret, AREA) == Rect(24, 540 - 22 - 4, 400, 22)
    assert place("top", 400, 22, caret, AREA) == Rect(24, 44, 400, 22)


class FakeWindow:
    """Duck-typed stand-in for an XWindow with XVclContainer."""

    def __init__(self, x, y, w, h, children=(), container=True):
        self._rect = Rect(x, y, w, h)
        self._children = list(children)
        self._container = container

    def getPosSize(self):
        class R:
            pass

        r = R()
        r.X, r.Y, r.Width, r.Height = self._rect
        return r

    def getWindows(self):
        if not self._container:
            raise AttributeError("getWindows")
        return self._children


def test_find_window_nested():
    edit = FakeWindow(10, 5, 800, 500, container=False)
    view = FakeWindow(0, 20, 830, 520, [FakeWindow(0, 0, 830, 5), edit])
    root = FakeWindow(0, 0, 1000, 700, [FakeWindow(0, 0, 1000, 20), view])
    found = find_window(root, Rect(11, 25, 799, 501))  # within tolerance
    assert found is not None and found[0] is edit and found[1] == (10, 25)


def test_find_window_missing():
    root = FakeWindow(0, 0, 1000, 700, container=False)
    assert find_window(root, Rect(0, 0, 10, 10)) is None
    root = FakeWindow(0, 0, 1000, 700, [FakeWindow(0, 0, 50, 50)])
    assert find_window(root, Rect(0, 26, 900, 600)) is None


def test_scroll_top():
    from predictive.popup_layout import scroll_top

    assert scroll_top(0, 3, 6, 30) == 0  # visible: no scroll
    assert scroll_top(0, 6, 6, 30) == 1  # one past the bottom: scroll by one
    assert scroll_top(10, 4, 6, 30) == 4  # above the top: scroll up
    assert scroll_top(0, 29, 6, 30) == 24  # wrap to the end
    assert scroll_top(24, 0, 6, 30) == 0  # wrap to the start
    assert scroll_top(0, 2, 6, 4) == 0  # fewer words than rows


def test_page_move():
    from predictive.popup_layout import page_move

    assert page_move(0, 1, 6, 30) == 6
    assert page_move(27, 1, 6, 30) == 29  # stops at the end
    assert page_move(3, -1, 6, 30) == 0  # stops at the start


def test_page_top():
    from predictive.popup_layout import page_top

    assert page_top(0, 1, 6, 30) == 6  # next page
    assert page_top(1, 1, 6, 30) == 7
    assert page_top(20, 1, 6, 30) == 24  # last page is full
    assert page_top(4, -1, 6, 30) == 0
    assert page_top(0, 1, 6, 4) == 0  # everything fits


# Caret from Writer's view data (LibreOffice 26.8): values measured in
# LibreOffice 26.8.3, zoom 140 %, text area 2488 x 1256 at (0, 26).
VIEW = "9796;1418;140;0;51;26646;13497;0;0"
EDIT = layout.Rect(0, 26, 2488, 1256)


def test_parse_view_data():
    v = layout.parse_view_data(VIEW)
    assert v == layout.ViewData(9796, 1418, 140, 0, 51, 26646, 13497)
    assert layout.parse_view_data("") is None
    assert layout.parse_view_data("1;2;3") is None
    assert layout.parse_view_data("a;b;c;d;e;f;g") is None
    assert layout.parse_view_data("0;0;100;0;0;0;0;0") is None  # empty area


def test_pick_edit_window():
    v = layout.parse_view_data(VIEW)
    windows = [
        layout.Rect(0, 0, 2500, 1282),  # whole window (rulers, scrollbars)
        layout.Rect(0, 26, 26, 1256),  # vertical ruler
        EDIT,
        layout.Rect(0, 0, 2488, 26),  # horizontal ruler
        layout.Rect(10, 10, 20, 10),
    ]
    assert layout.pick_edit_window(windows, v) == EDIT
    assert layout.pick_edit_window(windows[:2], v) is None


def test_caret_from_view_matches_the_real_caret():
    # Real caret (AT-SPI, relative to the text area): x 915, y 128, 26 high.
    caret, area = layout.caret_from_view(layout.parse_view_data(VIEW), EDIT, 12)
    assert area == EDIT
    assert abs(caret.x - (0 + 915)) <= 1
    assert abs(caret.y - (26 + 128)) <= 1
    assert abs(caret.height - 26) <= 1
    # Scrolled down, zoom 100 %: the visible area moves, the formula holds.
    view = layout.parse_view_data("13667;53378;100;0;45051;37305;63876;0;0")
    caret, _ = layout.caret_from_view(view, EDIT, 12)
    assert (caret.x, caret.y) == (911, 26 + 555)
    assert abs(caret.height - 19) <= 1


def test_accessibility_api_by_version():
    assert layout.parse_version("26.8") == (26, 8)
    assert layout.parse_version("26.8.3.1") == (26, 8)
    assert layout.parse_version("7") == (7, 0)
    assert layout.parse_version("") == (0, 0)
    assert layout.parse_version("dev") == (0, 0)
    assert not layout.uses_accessible_property((25, 2))
    assert not layout.uses_accessible_property((25, 8))
    assert layout.uses_accessible_property((26, 2))
    assert layout.uses_accessible_property((26, 8))
    assert layout.uses_accessible_property((27, 0))
