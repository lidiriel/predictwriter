"""Where to put the suggestion list (plain Python, no ``uno``).

All coordinates are pixels relative to the document's component window.
"""

from typing import Any, NamedTuple, Optional, Tuple

POSITION_CURSOR = "cursor"  # vertical list under (or above) the cursor
POSITION_BOTTOM = "bottom"  # horizontal bar at the bottom of the text area
POSITION_TOP = "top"  # horizontal bar at the top of the text area
POSITION_NONE = "none"  # no list (inline completion only)
POSITIONS = (POSITION_CURSOR, POSITION_BOTTOM, POSITION_TOP, POSITION_NONE)

# Pixels between the cursor line and the list. (A larger gap is not needed
# since the list is a child of the text area: Writer no longer paints the
# cursor or the selection highlight over it.)
GAP = 3
BAR_MARGIN = 4  # pixels between a bar and the text area's edge


class Rect(NamedTuple):
    x: int
    y: int
    width: int
    height: int


def scroll_top(top: int, selected: int, rows: int, total: int) -> int:
    """First visible index so that ``selected`` is visible, scrolling minimally.

    Args:
        top: Current first visible index.
        selected: Highlighted index.
        rows: Number of visible rows.
        total: Number of words.
    """
    rows = max(1, rows)
    if selected < top:
        top = selected
    elif selected >= top + rows:
        top = selected - rows + 1
    return max(0, min(top, max(0, total - rows)))


def page_move(index: int, pages: int, rows: int, total: int) -> int:
    """Index after moving ``pages`` pages of ``rows``; stops at both ends."""
    return max(0, min(total - 1, index + pages * max(1, rows)))


def page_top(top: int, pages: int, rows: int, total: int) -> int:
    """First visible index after turning ``pages`` pages (a full page turn)."""
    rows = max(1, rows)
    return max(0, min(top + pages * rows, max(0, total - rows)))


def is_vertical(position: str) -> bool:
    """True if the list is laid out as a column (one word per row)."""
    return position == POSITION_CURSOR


def place(position: str, width: int, height: int, caret: Rect, area: Rect) -> Rect:
    """Return the list rectangle.

    Args:
        position: One of ``POSITIONS`` (``none`` is treated as ``cursor``).
        width, height: Size of the list.
        caret: Cursor line: x of the cursor, top and height of the line.
        area: Visible text area; the list is kept inside it when possible.
    """
    if position == POSITION_BOTTOM:
        y = area.y + area.height - height - BAR_MARGIN
        return Rect(area.x + BAR_MARGIN, max(area.y, y), width, height)
    if position == POSITION_TOP:
        return Rect(area.x + BAR_MARGIN, area.y + BAR_MARGIN, width, height)
    # Under the cursor line; above it if there is no room below.
    y = caret.y + caret.height + GAP
    if y + height > area.y + area.height and caret.y - GAP - height >= area.y:
        y = caret.y - GAP - height
    x = min(caret.x, area.x + area.width - width)
    return Rect(max(area.x, x), y, width, height)


def find_window(
    root: Any, target: Rect, tolerance: int = 2
) -> Optional[Tuple[Any, Tuple[int, int]]]:
    """Find the sub-window of ``root`` covering ``target`` (root coordinates).

    Returns ``(window, (x, y))`` with the window's offset in ``root``, or None
    (e.g. if the windows do not support ``XVclContainer.getWindows``).
    """
    stack = [(root, 0, 0)]
    seen = 0
    while stack and seen < 500:
        window, ox, oy = stack.pop()
        try:
            children = window.getWindows()
        except Exception:
            continue  # not a container
        for child in children:
            seen += 1
            try:
                r = child.getPosSize()
            except Exception:
                continue
            x, y = ox + r.X, oy + r.Y
            if (
                abs(x - target.x) <= tolerance
                and abs(y - target.y) <= tolerance
                and abs(r.Width - target.width) <= tolerance
                and abs(r.Height - target.height) <= tolerance
            ):
                return child, (x, y)
            stack.append((child, x, y))
    return None


# Accessibility API of a window ------------------------------------------------
# LibreOffice 26.2 changed how an extension reaches a window's accessibility
# tree (release notes: "The AccessibleContext UNO API is gradually being
# deprecated", tdf#168409; see also tdf#170929): window.getAccessibleContext()
# is gone, window.getProperty("XAccessible") replaces it.
ACCESSIBLE_PROPERTY_SINCE = (26, 2)


def parse_version(text: str) -> Tuple[int, int]:
    """``"26.8"`` or ``"26.8.3.1"`` -> ``(26, 8)``; ``(0, 0)`` if unknown."""
    parts = str(text or "").strip().split(".")
    try:
        return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return 0, 0


def uses_accessible_property(version: Tuple[int, int]) -> bool:
    """True if this LibreOffice gives a window's accessibility as a property."""
    return version >= ACCESSIBLE_PROPERTY_SINCE


# Caret from Writer's view data (fallback) -------------------------------------
# Used when the accessibility tree cannot be reached (it is being deprecated,
# see above). Writer's controller returns its view data, "cursorX;cursorY;zoom;?;left;top;right;bottom;...":
# the cursor's top-left corner and the visible document area, in twips
# (1/1440 inch), in document coordinates. The text area (edit window) shows
# exactly that visible area, so pixels = (twips - visible corner) * scale,
# with scale = edit window width / visible width (it includes the zoom and
# the screen resolution). Measured with LibreOffice 26.8.3 against the real
# caret: within one pixel.
LINE_HEIGHT_FACTOR = 1.17  # caret height / font size (measured: 1.16-1.19)


class ViewData(NamedTuple):
    cursor_x: int
    cursor_y: int
    zoom: int
    left: int
    top: int
    right: int
    bottom: int


def parse_view_data(text: str) -> Optional[ViewData]:
    """Writer's ``controller.getViewData()`` string, or None if unknown."""
    try:
        values = [int(v) for v in str(text).split(";")[:7]]
    except ValueError:
        return None
    if len(values) < 7:
        return None
    data = ViewData(*values)
    if data.right <= data.left or data.bottom <= data.top:
        return None
    return data


def pick_edit_window(
    windows: Any, view: ViewData, tolerance: float = 0.01
) -> Optional[Rect]:
    """The text area among ``windows`` (Rects in the component window).

    It is the largest window with the visible area's proportions.
    """
    ratio = (view.right - view.left) / (view.bottom - view.top)
    best: Optional[Rect] = None
    for rect in windows:
        if rect.width < 50 or rect.height < 50:
            continue
        if abs((rect.width / rect.height) / ratio - 1) > tolerance:
            continue
        if best is None or rect.width > best.width:
            best = rect
    return best


def caret_from_view(
    view: ViewData, edit: Rect, char_height_pt: float
) -> Tuple[Rect, Rect]:
    """``(caret, area)``: cursor line and text area, in component-window pixels."""
    scale = edit.width / float(view.right - view.left)
    x = edit.x + (view.cursor_x - view.left) * scale
    y = edit.y + (view.cursor_y - view.top) * scale
    height = char_height_pt * 20 * LINE_HEIGHT_FACTOR * scale  # pt -> twips -> px
    return Rect(int(round(x)), int(round(y)), 0, max(1, int(round(height)))), edit
