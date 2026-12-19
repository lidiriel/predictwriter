"""Suggestion list window and cursor location (UNO).

The list is a *child* window, not a top-level window: it never takes the
keyboard focus, the window manager does not move it, and it works the same on
X11 and Wayland. It is clipped to the document area, where it belongs anyway.

Its parent is Writer's text area (edit window) when we can find it, not the
document's component window: as a *sibling* of the text area, the list was
partly overdrawn when Writer repainted the cursor line (selection highlight,
blinking cursor), whereas a parent does not paint over its children. The API
does not name the edit window, so we look among the component window's
sub-windows (``XVclContainer``) for the one whose bounds match the text area
reported by the accessibility API.

Under the cursor, the suggestions are written in the document's font (at the
current zoom) and start exactly below the first letter of the typed word, so
the typed letters and the suggestions line up column by column. Numbers
(Alt+1...Alt+9) are hidden or shown in a grey gutter left of the words. The
top/bottom bars keep the interface font and numbers.

The cursor's pixel position is not available from the text API (the
controller exposes no visible-area/scroll information), so we use the
accessibility API, which screen readers rely on: the accessible paragraph
holding the caret gives character bounds in pixels.
"""

import logging
from typing import Any, Callable, List, NamedTuple, Optional, Tuple

import uno
import unohelper
from com.sun.star.awt import XMouseListener

from predictive.logsetup import LOGGER_NAME
from predictive.popup_layout import (
    POSITION_BOTTOM,
    Rect,
    caret_from_view,
    find_window,
    is_vertical,
    parse_view_data,
    uses_accessible_property,
    pick_edit_window,
    place,
    scroll_top,
)

log = logging.getLogger(LOGGER_NAME + ".popup")

POS_SIZE = 15  # com.sun.star.awt.PosSize.POSSIZE
MOUSE_LEFT = 1  # com.sun.star.awt.MouseButton.LEFT
MAX_ITEMS = 9  # Alt+1 ... Alt+9

COLOR_BACKGROUND = 0xFFFFFF
COLOR_TEXT = 0x202020
COLOR_SELECTED_BACKGROUND = 0x3584E4
COLOR_SELECTED_TEXT = 0xFFFFFF
COLOR_STATUS = 0x808080
PAD_X = 6
PAD_Y = 2
GUTTER_PAD = 4  # pixels each side of the numbers in the left gutter
# Pixels between a FixedText's left edge and the start of its text. Measured
# on screenshots (LibreOffice 25.2, gtk3, 100% and 140% zoom): the list text
# started 2-3 px right of the typed word with 0 (3 px on "l", 2 px on "p").
TEXT_INSET = 2
NUMBERS_HIDE = "hide"
NUMBERS_LEFT = "left"
MAX_NODES = 2000  # safety limit when searching the accessibility tree


def _role(name: str) -> int:
    return uno.getConstantByName("com.sun.star.accessibility.AccessibleRole." + name)


class CaretLocator:
    """Finds the text cursor in pixels, relative to the component window.

    Through the window's accessibility tree (exact character positions),
    reached as LibreOffice ``version`` expects it (see
    popup_layout.uses_accessible_property); if that fails, from Writer's view
    data (popup_layout.caret_from_view).
    """

    def __init__(
        self,
        component_window: Any,
        controller: Any = None,
        version: Tuple[int, int] = (0, 0),
    ) -> None:
        self._window = component_window
        self._controller = controller
        self._accessible_property = uses_accessible_property(version)
        self._accessibility = True  # False once the window has refused it
        self._paragraph: Any = None  # cache: accessible paragraph with the caret
        self._doc_view: Any = None
        self._document_role = _role("DOCUMENT_TEXT")
        # False when the cursor cannot be located at all: the list then
        # falls back to a bar at the bottom of the window.
        self.available = True

    def locate(self, word_length: int = 0) -> Optional[Tuple[Rect, Rect, int]]:
        """Return ``(caret, text_area, word_x)`` or None if not found.

        ``caret`` is the cursor line (x of the cursor, top, line height);
        ``text_area`` the visible document area; ``word_x`` the x of the first
        letter of the ``word_length`` characters left of the cursor (the word
        being typed), or the cursor's x when ``word_length`` is 0; None when
        it is not known (view data: the caller measures the typed letters).
        """
        root = self._accessible_root()
        if root is None:
            located = self._locate_from_view()
            if located is None and self.available:
                log.warning(
                    "the cursor cannot be located (no accessibility, no view "
                    "data): the list is shown as a bar"
                )
            self.available = located is not None
            return located
        origin = root.getLocationOnScreen()
        doc_view = self._document_view(root)
        if doc_view is None:
            return None
        loc = doc_view.getLocationOnScreen()
        size = doc_view.getSize()
        area = Rect(loc.X - origin.X, loc.Y - origin.Y, size.Width, size.Height)
        paragraph = self._caret_paragraph(doc_view)
        if paragraph is None:
            return None
        caret_index = paragraph.getCaretPosition()
        para_loc = paragraph.getLocationOnScreen()
        if paragraph.getCharacterCount() == 0:
            bounds = paragraph.getBounds()
            x, y, height = 0, 0, bounds.Height
        elif caret_index > 0:
            # Right edge of the character before the caret: it existed before
            # our inline letters were inserted, so its bounds are laid out.
            b = paragraph.getCharacterBounds(caret_index - 1)
            x, y, height = b.X + b.Width, b.Y, b.Height
        else:
            b = paragraph.getCharacterBounds(0)
            x, y, height = b.X, b.Y, b.Height
        caret = Rect(
            para_loc.X - origin.X + x, para_loc.Y - origin.Y + y, 0, max(height, 1)
        )
        word_x = caret.x
        start = caret_index - word_length
        if word_length > 0 and 0 <= start < paragraph.getCharacterCount():
            word_x = para_loc.X - origin.X + paragraph.getCharacterBounds(start).X
        return caret, area, word_x

    def _accessible_root(self) -> Any:
        """Accessible context of the document window, or None."""
        if not self._accessibility:
            return None
        try:
            if self._accessible_property:  # LibreOffice 26.2 and later
                accessible = self._window.getProperty("XAccessible")
                return accessible.getAccessibleContext()
            return self._window.getAccessibleContext()
        except Exception:
            log.warning(
                "no accessibility tree for the document window (%s): the "
                "cursor is located from Writer's view data",
                (
                    "getProperty('XAccessible')"
                    if self._accessible_property
                    else "getAccessibleContext()"
                ),
                exc_info=True,
            )
            self._accessibility = False
            return None

    def _locate_from_view(self) -> Optional[Tuple[Rect, Rect, Optional[int]]]:
        if self._controller is None:
            return None
        try:
            view = parse_view_data(self._controller.getViewData())
            if view is None:
                return None
            edit = pick_edit_window(self._child_windows(), view)
            if edit is None:
                return None
            height = float(self._controller.getViewCursor().CharHeight)
        except Exception:
            log.debug("cursor from the view data failed", exc_info=True)
            return None
        caret, area = caret_from_view(view, edit, height)
        return caret, area, None

    def _child_windows(self) -> List[Rect]:
        """Every sub-window of the component window, in its coordinates."""
        found: List[Rect] = []
        stack = [(self._window, 0, 0)]
        while stack and len(found) < 500:
            window, ox, oy = stack.pop()
            try:
                children = window.getWindows()
            except Exception:
                continue
            for child in children:
                try:
                    r = child.getPosSize()
                except Exception:
                    continue
                found.append(Rect(ox + r.X, oy + r.Y, r.Width, r.Height))
                stack.append((child, ox + r.X, oy + r.Y))
        return found

    def window_area(self) -> Rect:
        """The whole document window, relative to itself (fallback area)."""
        size = self._window.getPosSize()
        return Rect(0, 0, size.Width, size.Height)

    def _document_view(self, root: Any) -> Any:
        if self._doc_view is not None:
            return self._doc_view
        for node in _descendants(root):
            if node.getAccessibleRole() == self._document_role:
                self._doc_view = node
                return node
        return None

    def _caret_paragraph(self, doc_view: Any) -> Any:
        cached = self._paragraph
        if cached is not None:
            try:
                if cached.getCaretPosition() >= 0:
                    return cached
            except Exception:
                pass  # disposed (scrolled out, deleted...)
        self._paragraph = None
        for node in _descendants(doc_view):
            if hasattr(node, "getCaretPosition"):
                try:
                    if node.getCaretPosition() >= 0:
                        self._paragraph = node
                        return node
                except Exception:
                    continue
        return None


def _descendants(root: Any):
    """Breadth-first walk over accessible contexts (children before grandchildren)."""
    queue = [root]
    seen = 0
    while queue and seen < MAX_NODES:
        node = queue.pop(0)
        try:
            count = node.getAccessibleChildCount()
        except Exception:
            continue
        for i in range(min(count, MAX_NODES)):
            try:
                child = node.getAccessibleChild(i).getAccessibleContext()
            except Exception:
                continue
            seen += 1
            yield child
            queue.append(child)


class ListFont(NamedTuple):
    """Font of the suggestions under the cursor (the document's, zoomed)."""

    name: str
    height: float  # points, already multiplied by the zoom
    weight: float  # com.sun.star.awt.FontWeight (100 normal, 150 bold)
    italic: bool


class _ClickListener(unohelper.Base, XMouseListener):
    def __init__(self, index: int, on_pick: Callable[[int], None]) -> None:
        self._index = index
        self._on_pick = on_pick

    def mousePressed(self, event: Any) -> None:
        if event.Buttons == MOUSE_LEFT:
            self._on_pick(self._index)

    def mouseReleased(self, event: Any) -> None:
        pass

    def mouseEntered(self, event: Any) -> None:
        pass

    def mouseExited(self, event: Any) -> None:
        pass

    def disposing(self, source: Any) -> None:
        pass


class SuggestionPopup:
    """Numbered, scrollable list of suggestions drawn over the document area.

    ``rows`` words are visible at a time, numbered 1...rows (Alt+number picks
    them); moving the highlight past either end scrolls through all the words.
    """

    def __init__(
        self,
        ctx: Any,
        component_window: Any,
        on_pick: Callable[[int], None],
        controller: Any = None,
        version: Tuple[int, int] = (0, 0),
    ) -> None:
        self._ctx = ctx
        self._parent = component_window
        self._on_pick = on_pick  # called with an index into the full list
        self._box: Any = None
        self._labels: List[Any] = []  # one word label per row
        self._numbers: List[Any] = []  # one number label per row (left gutter)
        self._status: Any = None  # "7-12 / 30" line, shown when scrollable
        self._visible = False
        self.locator = CaretLocator(component_window, controller, version)
        # Position of the list's parent window in the component window.
        self._origin: Tuple[int, int] = (0, 0)
        # Current content (set by show()).
        self._words: List[str] = []
        self._rows = 1
        self._top = 0
        self._selected = 0
        self._position = ""
        self._caret = Rect(0, 0, 0, 0)
        self._area = Rect(0, 0, 0, 0)
        self._word_x = 0
        self._column_width = 0
        self._numbers_mode = NUMBERS_HIDE
        self._font: Optional[ListFont] = None

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def top(self) -> int:
        """Index (in the full list) of the first visible row."""
        return self._top

    @property
    def visible_count(self) -> int:
        """Number of rows currently shown."""
        return max(0, min(self._rows, len(self._words) - self._top))

    def _create(self, area: Rect) -> None:
        found = find_window(self._parent, area)
        if found is not None:
            self._parent, self._origin = found
            log.info("suggestion list attached to the text area window")
        else:
            log.info(
                "text area window not found; suggestion list attached to the "
                "document window (it may be partly overdrawn near the cursor)"
            )
        smgr = self._ctx.getServiceManager()
        toolkit = smgr.createInstanceWithContext("com.sun.star.awt.Toolkit", self._ctx)
        model = smgr.createInstanceWithContext(
            "com.sun.star.awt.UnoControlContainerModel", self._ctx
        )
        model.BackgroundColor = COLOR_BACKGROUND
        model.Border = 1
        box = smgr.createInstanceWithContext(
            "com.sun.star.awt.UnoControlContainer", self._ctx
        )
        box.setModel(model)
        box.setVisible(False)
        box.createPeer(toolkit, self._parent)
        middle = uno.Enum("com.sun.star.style.VerticalAlignment", "MIDDLE")

        def new_label(name: str) -> Any:
            label_model = smgr.createInstanceWithContext(
                "com.sun.star.awt.UnoControlFixedTextModel", self._ctx
            )
            label_model.VerticalAlign = middle
            label_model.NoLabel = True  # no "~" mnemonics
            label = smgr.createInstanceWithContext(
                "com.sun.star.awt.UnoControlFixedText", self._ctx
            )
            label.setModel(label_model)
            box.addControl(name, label)
            label.setVisible(False)
            return label

        for i in range(MAX_ITEMS):
            number = new_label("number%d" % i)
            number.getModel().TextColor = COLOR_STATUS
            number.getModel().Align = 0
            number.addMouseListener(_ClickListener(i, self._clicked))
            self._numbers.append(number)
            label = new_label("item%d" % i)
            label.addMouseListener(_ClickListener(i, self._clicked))
            self._labels.append(label)
        self._status = new_label("status")
        self._status.getModel().TextColor = COLOR_STATUS
        # Left-aligned: right-aligned text had its last glyph clipped.
        self._status.getModel().Align = 0
        self._box = box

    def _clicked(self, row: int) -> None:
        self._on_pick(self._top + row)

    def show(
        self,
        words: List[str],
        selected: int,
        position: str,
        rows: int,
        typed: str = "",
        font: Optional[ListFont] = None,
        numbers: str = NUMBERS_HIDE,
    ) -> bool:
        """Show ``words`` with ``selected`` highlighted, ``rows`` at a time.

        Args:
            typed: The word fragment left of the cursor; under the cursor the
                suggestions start below its first letter.
            font: Document font for the list under the cursor (None: interface
                font).
            numbers: ``"hide"`` or ``"left"`` (gutter left of the words).

        Returns False if the cursor could not be located (list not shown).
        """
        located = self.locator.locate(len(typed))
        if located is None and not self.locator.available:
            # No accessibility: a bar at the bottom of the document window.
            area = self.locator.window_area()
            caret = Rect(area.x, area.y + area.height, 0, 1)
            located = caret, area, area.x
            position = POSITION_BOTTOM
        if located is None:
            self.hide()
            return False
        caret, area, word_x = located
        if self._box is None:
            self._create(area)
        # Coordinates relative to the list's parent window.
        ox, oy = self._origin
        self._caret = Rect(caret.x - ox, caret.y - oy, caret.width, caret.height)
        self._area = Rect(area.x - ox, area.y - oy, area.width, area.height)
        # word_x None (view data): the typed letters end at the cursor.
        self._word_x = None if word_x is None else word_x - ox
        self._numbers_mode = (
            numbers if numbers in (NUMBERS_HIDE, NUMBERS_LEFT) else NUMBERS_HIDE
        )
        self._font = font if is_vertical(position) else None
        self._apply_font()
        if self._word_x is None:
            typed_width = self._measure_word(typed) - TEXT_INSET - PAD_X if typed else 0
            self._word_x = self._caret.x - typed_width
        self._words = list(words)
        self._rows = max(1, min(rows, MAX_ITEMS))
        self._position = position
        self._top = 0
        self._selected = 0
        # Fixed column width for the whole list (so it does not jump while
        # scrolling): measured on the longest word.
        longest = max(self._words, key=len) if self._words else ""
        if is_vertical(position):
            self._column_width = max(
                self._measure_word(longest),
                self._measure(self._status_text()) if self._scrollable() else 0,
            )
        else:
            self._column_width = self._measure("%d  %s" % (self._rows, longest))
        self.select(selected)
        if not self._visible:
            self._box.setVisible(True)
            self._visible = True
        return True

    def select(self, index: int, top: Optional[int] = None) -> None:
        """Highlight word ``index`` of the full list, scrolling if needed.

        Args:
            top: First visible index to use (page turn); adjusted if needed
                so that ``index`` is visible.
        """
        if not self._words or self._box is None:
            return
        self._selected = max(0, min(index, len(self._words) - 1))
        start = self._top if top is None else top
        self._top = scroll_top(start, self._selected, self._rows, len(self._words))
        self._layout()

    def _scrollable(self) -> bool:
        return len(self._words) > self._rows

    def _status_text(self) -> str:
        last = self._top + self.visible_count
        return "%d\u2013%d / %d" % (self._top + 1, last, len(self._words))

    def _measure(self, text: str) -> int:
        """Preferred pixel width of ``text`` in the interface font (with padding)."""
        probe = self._status
        probe.getModel().Label = text
        return probe.getPreferredSize().Width + 2 * PAD_X

    def _measure_word(self, word: str) -> int:
        """Pixel width of ``word`` in the list's word font (right padding only)."""
        probe = self._labels[0]
        model = probe.getModel()
        saved = model.Label
        model.Label = word
        width = probe.getPreferredSize().Width + TEXT_INSET + PAD_X
        model.Label = saved
        return width

    def _apply_font(self) -> None:
        """Document font on the word labels (or back to the interface font)."""
        font = self._font
        descriptor = uno.createUnoStruct("com.sun.star.awt.FontDescriptor")
        if font is not None:
            descriptor.Name = font.name
            descriptor.Height = font.height
            descriptor.Weight = font.weight
            descriptor.Slant = uno.Enum(
                "com.sun.star.awt.FontSlant", "ITALIC" if font.italic else "NONE"
            )
        for label in self._labels:
            label.getModel().FontDescriptor = descriptor

    def _gutter_width(self) -> int:
        """Width of the number column left of the words (0 when hidden)."""
        if self._numbers_mode != NUMBERS_LEFT:
            return 0
        probe = self._numbers[0]
        probe.getModel().Label = str(self._rows)
        return probe.getPreferredSize().Width + 2 * GUTTER_PAD

    def _layout(self) -> None:
        if is_vertical(self._position):
            self._layout_column()
        else:
            self._layout_bar()

    def _layout_column(self) -> None:
        """Under the cursor: words aligned below the typed word, optional gutter."""
        count = self.visible_count
        if count == 0:
            return
        gutter = self._gutter_width()
        row_h = 0
        for row in range(MAX_ITEMS):
            label, number = self._labels[row], self._numbers[row]
            shown = row < count
            label.setVisible(shown)
            number.setVisible(shown and gutter > 0)
            if not shown:
                continue
            index = self._top + row
            model = label.getModel()
            model.Label = self._words[index]
            selected = index == self._selected
            background = COLOR_SELECTED_BACKGROUND if selected else COLOR_BACKGROUND
            model.BackgroundColor = background
            model.TextColor = COLOR_SELECTED_TEXT if selected else COLOR_TEXT
            if gutter:
                number.getModel().Label = str(row + 1)
                number.getModel().BackgroundColor = background
                number.getModel().TextColor = (
                    COLOR_SELECTED_TEXT if selected else COLOR_STATUS
                )
            row_h = max(row_h, label.getPreferredSize().Height + 2 * PAD_Y)
        status = self._status_text() if self._scrollable() else ""
        self._status.getModel().Label = status
        self._status.setVisible(bool(status))
        col_w = self._column_width
        for row in range(count):
            y = 1 + row * row_h
            if gutter:
                self._numbers[row].setPosSize(
                    1 + GUTTER_PAD, y, gutter - GUTTER_PAD, row_h, POS_SIZE
                )
            self._labels[row].setPosSize(1 + gutter, y, col_w, row_h, POS_SIZE)
        lines = count + (1 if status else 0)
        if status:
            status_h = self._status.getPreferredSize().Height + 2 * PAD_Y
            self._status.setPosSize(
                1 + gutter, 1 + count * row_h, col_w, status_h, POS_SIZE
            )
            height = row_h * count + status_h + 2
        else:
            height = row_h * lines + 2
        width = gutter + col_w + 2
        # The word text starts at word_x: box border (1 px) + gutter + inset.
        anchor_x = self._word_x - 1 - gutter - TEXT_INSET
        anchor = Rect(anchor_x, self._caret.y, 0, self._caret.height)
        rect = place(self._position, width, height, anchor, self._area)
        self._box.setPosSize(rect.x, rect.y, rect.width, rect.height, POS_SIZE)

    def _layout_bar(self) -> None:
        """Top/bottom bar: numbered words side by side, interface font."""
        count = self.visible_count
        for number in self._numbers:
            number.setVisible(False)
        sizes = []
        for row, label in enumerate(self._labels):
            if row < count:
                model = label.getModel()
                model.Label = "%d  %s" % (row + 1, self._words[self._top + row])
                selected = self._top + row == self._selected
                model.BackgroundColor = (
                    COLOR_SELECTED_BACKGROUND if selected else COLOR_BACKGROUND
                )
                model.TextColor = COLOR_SELECTED_TEXT if selected else COLOR_TEXT
                pref = label.getPreferredSize()
                sizes.append((pref.Width + 2 * PAD_X, pref.Height + 2 * PAD_Y))
            label.setVisible(row < count)
        if not sizes:
            return
        status = self._status_text() if self._scrollable() else ""
        self._status.getModel().Label = status
        self._status.setVisible(bool(status))
        row_h = max(h for _, h in sizes)
        x = 1
        for (w, _), label in zip(sizes, self._labels):
            label.setPosSize(x, 1, w, row_h, POS_SIZE)
            x += w
        if status:
            # Generous width: the measured width was a few pixels short.
            status_w = self._status.getPreferredSize().Width + 4 * PAD_X
            self._status.setPosSize(x, 1, status_w, row_h, POS_SIZE)
            x += status_w
        width, height = x + 1, row_h + 2
        rect = place(self._position, width, height, self._caret, self._area)
        self._box.setPosSize(rect.x, rect.y, rect.width, rect.height, POS_SIZE)

    def hide(self) -> None:
        if self._box is not None and self._visible:
            self._box.setVisible(False)
        self._visible = False

    def dispose(self) -> None:
        if self._box is not None:
            try:
                self._box.dispose()
            except Exception:
                log.debug("popup dispose failed (window already gone?)")
        self._box = None
        self._labels = []
        self._numbers = []
        self._visible = False
