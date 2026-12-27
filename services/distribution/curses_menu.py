"""Interactive curses-based TUI menu engine with arrow-key navigation and fallbacks (#501).

Implements Issue #501:
- curses radiolist and checklist selection primitives.
- Arrow keys (↑/↓), vim keys (k/j), ENTER/SPACE selection, ESC/q cancel, ←/b go-back.
- 60ms ESC disambiguation to prevent premature ESC on slow SSH/tmux networks.
- Stdin buffer flush (termios.tcflush) after curses exit to prevent input bleed.
- In-menu live '/' fuzzy search with ESC query clearing.
- Bracketed-paste sanitization stripping terminal markers.
- Non-TTY, dumb terminal, and KINAIYA_NO_TUI deterministic numbered fallbacks.
- BaseException-derived MenuCancelled and MenuGoBack to avoid being swallowed.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from core.platform.console import (
    enable_vt100,
    flush_console_input,
    is_tui_supported,
    read_key_nonblocking,
)
from services.distribution.installation import InstallError

PASTE_START = "\x1b[200~"
PASTE_END = "\x1b[201~"
_PASTE_MARKER_RE = re.compile(r"\x1b\[20[01]~")
_GO_BACK_SENTINEL = "_kinaiya_go_back_"
_MAX_CONSECUTIVE_EOF = 32
_BACK_TOKENS = frozenset({":back", "<", "b", "back", "previous", "prev"})


class MenuCancelled(BaseException):
    """Raised when the user cancels menu selection via ESC, 'q', or Ctrl-C.

    Inherits from BaseException so broad 'except Exception:' blocks in callers
    cannot accidentally swallow cancellation.
    """


class MenuGoBack(BaseException):
    """Raised when the user requests step rewind via Left Arrow, 'h', or 'b'.

    Inherits from BaseException so broad 'except Exception:' blocks cannot swallow it.
    """


@dataclass(frozen=True)
class MenuItem:
    """A selectable option in a TUI radiolist or checklist."""

    label: str
    value: Any = None
    description: str | None = None
    disabled: bool = False
    recommended: bool = False

    @property
    def effective_value(self) -> Any:
        return self.label if self.value is None else self.value


def sanitize_pasted_input(text: str) -> str:
    """Strip bracketed paste terminal markers and bounding control sequences."""
    if not text:
        return ""
    cleaned = _PASTE_MARKER_RE.sub("", text)
    return cleaned.strip("\r\n")


def flush_stdin() -> None:
    """Drain any pending unread keystrokes from the terminal input buffer."""
    flush_console_input()


def fuzzy_score(query: str, text: str) -> float | None:
    """Case-insensitive subsequence matching with word-boundary and prefix bonuses.

    Returns a positive float score if query matches text in order, or None if no match.
    Higher scores indicate better matches.
    """
    if not query:
        return 1.0
    q = query.lower()
    t = text.lower()
    if q == t:
        return 100.0
    if t.startswith(q):
        return 50.0 + (len(q) / len(t)) * 10.0
    if q in t:
        return 30.0 + (len(q) / len(t)) * 5.0

    # Subsequence matching
    score = 0.0
    q_idx = 0
    prev_t_idx = -2
    for t_idx, ch in enumerate(t):
        if q_idx < len(q) and ch == q[q_idx]:
            # Bonus for consecutive matches
            if t_idx == prev_t_idx + 1:
                score += 5.0
            else:
                score += 1.0
            # Bonus for start of word
            if t_idx == 0 or not t[t_idx - 1].isalnum():
                score += 3.0
            prev_t_idx = t_idx
            q_idx += 1
            if q_idx == len(q):
                break

    if q_idx == len(q):
        # Penalty for trailing distance
        score -= (len(t) - len(q)) * 0.1
        return max(score, 0.1)
    return None


def is_curses_available(tty: Any = None, env: dict[str, str] | None = None) -> bool:
    """Check if the environment and stream support interactive TUI."""
    return is_tui_supported(tty, env)


@contextmanager
def _ensure_stdin_tty(active_tty: Any):
    """Ensure C file descriptor 0 (STDIN_FILENO) is bound to a real TTY before curses.wrapper.

    curses.initscr() reads keyboard input from C file descriptor 0 (STDIN_FILENO), not from
    Python's tty stream object. When invoked via `curl ... | sh`, fd 0 may be a closed pipe
    (EOF) while `active_tty` is an open `/dev/tty` handle on fd >= 3 (#543).
    """
    try:
        stdin_is_tty = os.isatty(0)
    except OSError:
        stdin_is_tty = False
    if stdin_is_tty:
        yield
        return

    tty_fd: int | None = None
    opened_dev_tty_fd: int | None = None
    saved_stdin_fd: int | None = None
    try:
        if hasattr(active_tty, "fileno"):
            try:
                cand_fd = active_tty.fileno()
                if isinstance(cand_fd, int) and cand_fd >= 0 and os.isatty(cand_fd):
                    tty_fd = cand_fd
            except (OSError, ValueError):
                tty_fd = None
        if tty_fd is None and hasattr(active_tty, "fileno"):
            try:
                opened_dev_tty_fd = os.open("/dev/tty", os.O_RDONLY)
                if os.isatty(opened_dev_tty_fd):
                    tty_fd = opened_dev_tty_fd
            except OSError:
                tty_fd = None
        if tty_fd is not None and tty_fd != 0:
            try:
                saved_stdin_fd = os.dup(0)
            except OSError:
                saved_stdin_fd = None
            try:
                os.dup2(tty_fd, 0)
            except OSError:
                pass
        yield
    finally:
        if saved_stdin_fd is not None:
            try:
                os.dup2(saved_stdin_fd, 0)
            except OSError:
                pass
            try:
                os.close(saved_stdin_fd)
            except OSError:
                pass
        if opened_dev_tty_fd is not None:
            try:
                os.close(opened_dev_tty_fd)
            except OSError:
                pass


def _to_menu_items(options: Sequence[str | MenuItem]) -> list[MenuItem]:
    items: list[MenuItem] = []
    for opt in options:
        if isinstance(opt, MenuItem):
            items.append(opt)
        else:
            items.append(MenuItem(label=str(opt)))
    return items


def _curses_radiolist_screen(
    stdscr: Any,
    title: str,
    items: list[MenuItem],
    *,
    default_index: int = 0,
    subtitle: str | None = None,
    allow_back: bool = False,
) -> int:
    """Internal curses loop for single-choice radiolist."""
    import curses

    try:
        curses.curs_set(0)
    except Exception:
        pass
    try:
        stdscr.keypad(True)
    except Exception:
        pass

    has_colors = False
    try:
        has_colors = curses.has_colors()
        if has_colors:
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_CYAN, -1)  # Accent / highlight
            curses.init_pair(2, curses.COLOR_WHITE, -1)  # Normal text
            curses.init_pair(3, curses.COLOR_GREEN, -1)  # Recommended / success
            curses.init_pair(4, curses.COLOR_YELLOW, -1)  # Warning / Search
            curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)  # Selected line
    except Exception:
        has_colors = False

    display_items = list(items)
    if allow_back and not any(it.value == _GO_BACK_SENTINEL for it in display_items):
        display_items.append(
            MenuItem(
                label="← Previous step",
                value=_GO_BACK_SENTINEL,
                description="Return to previous setup step",
            )
        )

    current_idx = max(0, min(default_index, len(display_items) - 1))
    search_query = ""
    search_active = False
    consecutive_eof = 0

    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        # Filter items if search query is present
        if search_query:
            scored: list[tuple[float, int, MenuItem]] = []
            for orig_idx, item in enumerate(display_items):
                sc = fuzzy_score(search_query, item.label)
                if sc is not None:
                    scored.append((sc, orig_idx, item))
            scored.sort(key=lambda x: x[0], reverse=True)
            visible_items = [(orig_idx, item) for _, orig_idx, item in scored]
        else:
            visible_items = list(enumerate(display_items))

        # Clamp current_idx within visible items
        if not visible_items:
            current_vis_idx = 0
        else:
            # Find position of current_idx in visible
            current_vis_idx = 0
            for v_i, (orig_idx, _) in enumerate(visible_items):
                if orig_idx == current_idx:
                    current_vis_idx = v_i
                    break

        # Render Header
        row = 1
        if row < max_y:
            title_text = f" {title} "[: max_x - 2]
            stdscr.addstr(
                row, 2, title_text, curses.A_BOLD | (curses.color_pair(1) if has_colors else 0)
            )
            row += 1

        if subtitle and row < max_y:
            sub_text = f" {subtitle}"[: max_x - 4]
            stdscr.addstr(row, 2, sub_text, curses.A_DIM)
            row += 1

        row += 1  # Spacing

        # Render Search Bar if active or search query present
        if search_active or search_query:
            if row < max_y:
                search_display = f" Search: {search_query}_"[: max_x - 4]
                stdscr.addstr(
                    row,
                    2,
                    search_display,
                    curses.A_BOLD | (curses.color_pair(4) if has_colors else 0),
                )
                row += 2

        # Render Options
        start_row = row
        max_options_display = max(1, max_y - start_row - 3)
        scroll_offset = max(0, current_vis_idx - max_options_display + 1)

        for v_i in range(
            scroll_offset, min(len(visible_items), scroll_offset + max_options_display)
        ):
            orig_idx, item = visible_items[v_i]
            is_selected = v_i == current_vis_idx
            is_disabled = item.disabled

            pointer = "›" if is_selected else " "
            radio = "(•)" if is_selected else "( )"
            rec_tag = " (recommended)" if item.recommended else ""
            desc = f" — {item.description}" if item.description else ""

            line = f" {pointer} {radio} {item.label}{rec_tag}{desc}"
            line = line[: max_x - 3]

            attr = 0
            if is_selected:
                attr = curses.A_BOLD | (curses.color_pair(5) if has_colors else curses.A_REVERSE)
            elif is_disabled:
                attr = curses.A_DIM
            elif item.recommended:
                attr = curses.color_pair(3) if has_colors else curses.A_BOLD
            else:
                attr = curses.color_pair(2) if has_colors else 0

            if row < max_y - 2:
                stdscr.addstr(row, 2, line, attr)
                row += 1

        if not visible_items and row < max_y - 2:
            stdscr.addstr(row, 4, "No matching options found", curses.A_DIM)
            row += 1

        # Render Footer / Help
        footer_row = max_y - 2
        if footer_row > row:
            back_hint = "  ←/b back" if allow_back else ""
            search_hint = "  / search" if not search_active else "  ESC clear search"
            help_text = f" ↑↓/jk navigate  ENTER/SPACE select{back_hint}{search_hint}  q/ESC cancel"
            help_text = help_text[: max_x - 2]
            stdscr.addstr(footer_row, 2, help_text, curses.A_DIM)

        stdscr.refresh()

        # Handle Input
        try:
            ch = stdscr.getch()
        except KeyboardInterrupt:
            raise MenuCancelled("Menu selection cancelled by user") from None

        if ch == -1:
            consecutive_eof += 1
            if consecutive_eof >= _MAX_CONSECUTIVE_EOF:
                raise MenuCancelled("Terminal input closed (EOF)")
            continue
        consecutive_eof = 0

        # Handle Search Mode typing
        if search_active:
            if ch in (10, 13):  # Enter: exit search mode, keep selection
                search_active = False
                continue
            if ch == 27:  # ESC: clear search and exit search mode
                search_query = ""
                search_active = False
                continue
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                search_query = search_query[:-1]
                continue
            if 32 <= ch <= 126:
                search_query += chr(ch)
                continue

        # Standard Navigation Mode
        # Arrow Up / k
        if ch in (curses.KEY_UP, ord("k"), ord("K")):
            if visible_items:
                current_vis_idx = max(0, current_vis_idx - 1)
                current_idx = visible_items[current_vis_idx][0]
        # Arrow Down / j
        elif ch in (curses.KEY_DOWN, ord("j"), ord("J")):
            if visible_items:
                current_vis_idx = min(len(visible_items) - 1, current_vis_idx + 1)
                current_idx = visible_items[current_vis_idx][0]
        # Enter or Space
        elif ch in (10, 13, ord(" "), curses.KEY_RIGHT, ord("l"), ord("L")):
            if visible_items:
                selected_item = visible_items[current_vis_idx][1]
                if not selected_item.disabled:
                    if selected_item.value == _GO_BACK_SENTINEL:
                        raise MenuGoBack("User requested step rewind")
                    return visible_items[current_vis_idx][0]
        # Left arrow / back
        elif allow_back and ch in (curses.KEY_LEFT, ord("h"), ord("H"), ord("b"), ord("B")):
            raise MenuGoBack("User requested step rewind")
        # Search activation
        elif ch == ord("/"):
            search_active = True
        # Quit / Cancel
        elif ch in (ord("q"), ord("Q")):
            raise MenuCancelled("Menu selection cancelled by user")
        # ESC disambiguation
        elif ch == 27:
            # Set 60ms timeout to detect following escape sequence vs bare ESC
            stdscr.timeout(60)
            try:
                next_ch = stdscr.getch()
            finally:
                stdscr.timeout(-1)

            if next_ch == -1:
                # Bare ESC: cancel menu
                if allow_back:
                    raise MenuGoBack("User requested step rewind via ESC")
                raise MenuCancelled("Menu selection cancelled by user via ESC")
            elif next_ch == ord("["):
                # ANSI sequence
                stdscr.timeout(30)
                try:
                    seq = stdscr.getch()
                finally:
                    stdscr.timeout(-1)
                if seq == ord("A"):  # Up
                    if visible_items:
                        current_vis_idx = max(0, current_vis_idx - 1)
                        current_idx = visible_items[current_vis_idx][0]
                elif seq == ord("B"):  # Down
                    if visible_items:
                        current_vis_idx = min(len(visible_items) - 1, current_vis_idx + 1)
                        current_idx = visible_items[current_vis_idx][0]
                elif seq == ord("D") and allow_back:  # Left
                    raise MenuGoBack("User requested step rewind")


def _curses_checklist_screen(
    stdscr: Any,
    title: str,
    items: list[MenuItem],
    *,
    default_indices: Sequence[int] | None = None,
    subtitle: str | None = None,
    allow_back: bool = False,
) -> list[int]:
    """Internal curses loop for multi-choice checklist."""
    import curses

    try:
        curses.curs_set(0)
    except Exception:
        pass
    try:
        stdscr.keypad(True)
    except Exception:
        pass

    has_colors = False
    try:
        has_colors = curses.has_colors()
        if has_colors:
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_CYAN, -1)
            curses.init_pair(2, curses.COLOR_WHITE, -1)
            curses.init_pair(3, curses.COLOR_GREEN, -1)
            curses.init_pair(4, curses.COLOR_YELLOW, -1)
            curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)
    except Exception:
        has_colors = False

    selected_set: set[int] = set(default_indices or [])
    current_idx = 0
    search_query = ""
    search_active = False
    consecutive_eof = 0

    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        if search_query:
            scored: list[tuple[float, int, MenuItem]] = []
            for orig_idx, item in enumerate(items):
                sc = fuzzy_score(search_query, item.label)
                if sc is not None:
                    scored.append((sc, orig_idx, item))
            scored.sort(key=lambda x: x[0], reverse=True)
            visible_items = [(orig_idx, item) for _, orig_idx, item in scored]
        else:
            visible_items = list(enumerate(items))

        if not visible_items:
            current_vis_idx = 0
        else:
            current_vis_idx = 0
            for v_i, (orig_idx, _) in enumerate(visible_items):
                if orig_idx == current_idx:
                    current_vis_idx = v_i
                    break

        row = 1
        if row < max_y:
            title_text = f" {title} "[: max_x - 2]
            stdscr.addstr(
                row, 2, title_text, curses.A_BOLD | (curses.color_pair(1) if has_colors else 0)
            )
            row += 1

        if subtitle and row < max_y:
            sub_text = f" {subtitle}"[: max_x - 4]
            stdscr.addstr(row, 2, sub_text, curses.A_DIM)
            row += 1

        row += 1

        if search_active or search_query:
            if row < max_y:
                search_display = f" Search: {search_query}_"[: max_x - 4]
                stdscr.addstr(
                    row,
                    2,
                    search_display,
                    curses.A_BOLD | (curses.color_pair(4) if has_colors else 0),
                )
                row += 2

        start_row = row
        max_options_display = max(1, max_y - start_row - 3)
        scroll_offset = max(0, current_vis_idx - max_options_display + 1)

        for v_i in range(
            scroll_offset, min(len(visible_items), scroll_offset + max_options_display)
        ):
            orig_idx, item = visible_items[v_i]
            is_cursor = v_i == current_vis_idx
            is_checked = orig_idx in selected_set
            is_disabled = item.disabled

            pointer = "›" if is_cursor else " "
            checkbox = "[✓]" if is_checked else "[ ]"
            rec_tag = " (recommended)" if item.recommended else ""
            desc = f" — {item.description}" if item.description else ""

            line = f" {pointer} {checkbox} {item.label}{rec_tag}{desc}"
            line = line[: max_x - 3]

            attr = 0
            if is_cursor:
                attr = curses.A_BOLD | (curses.color_pair(5) if has_colors else curses.A_REVERSE)
            elif is_disabled:
                attr = curses.A_DIM
            elif is_checked or item.recommended:
                attr = curses.color_pair(3) if has_colors else curses.A_BOLD
            else:
                attr = curses.color_pair(2) if has_colors else 0

            if row < max_y - 2:
                stdscr.addstr(row, 2, line, attr)
                row += 1

        if not visible_items and row < max_y - 2:
            stdscr.addstr(row, 4, "No matching options found", curses.A_DIM)
            row += 1

        footer_row = max_y - 2
        if footer_row > row:
            back_hint = "  ←/b back" if allow_back else ""
            search_hint = "  / search" if not search_active else "  ESC clear search"
            help_text = f" ↑↓/jk navigate  SPACE toggle  ENTER confirm{back_hint}{search_hint}  q/ESC cancel"
            help_text = help_text[: max_x - 2]
            stdscr.addstr(footer_row, 2, help_text, curses.A_DIM)

        stdscr.refresh()

        try:
            ch = stdscr.getch()
        except KeyboardInterrupt:
            raise MenuCancelled("Menu selection cancelled by user") from None

        if ch == -1:
            consecutive_eof += 1
            if consecutive_eof >= _MAX_CONSECUTIVE_EOF:
                raise MenuCancelled("Terminal input closed (EOF)")
            continue
        consecutive_eof = 0

        if search_active:
            if ch in (10, 13):
                search_active = False
                continue
            if ch == 27:
                search_query = ""
                search_active = False
                continue
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                search_query = search_query[:-1]
                continue
            if 32 <= ch <= 126:
                search_query += chr(ch)
                continue

        if ch in (curses.KEY_UP, ord("k"), ord("K")):
            if visible_items:
                current_vis_idx = max(0, current_vis_idx - 1)
                current_idx = visible_items[current_vis_idx][0]
        elif ch in (curses.KEY_DOWN, ord("j"), ord("J")):
            if visible_items:
                current_vis_idx = min(len(visible_items) - 1, current_vis_idx + 1)
                current_idx = visible_items[current_vis_idx][0]
        elif ch == ord(" "):  # Space toggles
            if visible_items:
                orig_idx, item = visible_items[current_vis_idx]
                if not item.disabled:
                    if orig_idx in selected_set:
                        selected_set.remove(orig_idx)
                    else:
                        selected_set.add(orig_idx)
        elif ch in (10, 13):  # Enter confirms
            return sorted(selected_set)
        elif allow_back and ch in (curses.KEY_LEFT, ord("h"), ord("H"), ord("b"), ord("B")):
            raise MenuGoBack("User requested step rewind")
        elif ch == ord("/"):
            search_active = True
        elif ch in (ord("q"), ord("Q")):
            raise MenuCancelled("Menu selection cancelled by user")
        elif ch == 27:
            stdscr.timeout(60)
            try:
                next_ch = stdscr.getch()
            finally:
                stdscr.timeout(-1)

            if next_ch == -1:
                if allow_back:
                    raise MenuGoBack("User requested step rewind via ESC")
                raise MenuCancelled("Menu selection cancelled by user via ESC")
            elif next_ch == ord("["):
                stdscr.timeout(30)
                try:
                    seq = stdscr.getch()
                finally:
                    stdscr.timeout(-1)
                if seq == ord("A"):
                    if visible_items:
                        current_vis_idx = max(0, current_vis_idx - 1)
                        current_idx = visible_items[current_vis_idx][0]
                elif seq == ord("B"):
                    if visible_items:
                        current_vis_idx = min(len(visible_items) - 1, current_vis_idx + 1)
                        current_idx = visible_items[current_vis_idx][0]
                elif seq == ord("D") and allow_back:
                    raise MenuGoBack("User requested step rewind")


def _line_radiolist_fallback(
    tty: Any,
    title: str,
    items: list[MenuItem],
    *,
    default_index: int = 0,
    subtitle: str | None = None,
    allow_back: bool = False,
) -> int:
    """Deterministic numbered line prompt fallback for non-TTY / dumb terminals."""
    out = [f"\n=== {title} ==="]
    if subtitle:
        out.append(f"  {subtitle}")

    default_choice = default_index + 1 if 0 <= default_index < len(items) else 1
    for i, item in enumerate(items, 1):
        rec_tag = " (recommended)" if item.recommended else ""
        desc = f" — {item.description}" if item.description else ""
        out.append(f"  [{i}] {item.label}{rec_tag}{desc}")

    back_hint = " or :back" if allow_back else ""
    prompt = f"\nSelect option [1-{len(items)}] (default {default_choice}){back_hint}: "

    tty.write("\n".join(out) + "\n" + prompt)
    tty.flush()

    try:
        raw = tty.readline()
    except (KeyboardInterrupt, EOFError):
        tty.write("\n")
        tty.flush()
        raise MenuCancelled("Menu selection cancelled") from None

    if not raw:
        raise MenuCancelled("Terminal input closed")

    choice = raw.strip()
    if allow_back and choice.lower() in _BACK_TOKENS:
        raise MenuGoBack("User requested step rewind")
    if choice.lower() in (":cancel", "q", "quit", ":q"):
        raise MenuCancelled("Menu selection aborted")

    if not choice:
        return default_choice - 1

    if choice.isdigit():
        idx = int(choice)
        if 1 <= idx <= len(items):
            return idx - 1

    # Exact or prefix match on label
    for i, item in enumerate(items):
        if item.label.lower() == choice.lower():
            return i

    raise InstallError(f"Invalid option selection {choice!r}")


def _line_checklist_fallback(
    tty: Any,
    title: str,
    items: list[MenuItem],
    *,
    default_indices: Sequence[int] | None = None,
    subtitle: str | None = None,
    allow_back: bool = False,
) -> list[int]:
    """Deterministic line prompt fallback for checklist."""
    out = [f"\n=== {title} ==="]
    if subtitle:
        out.append(f"  {subtitle}")

    default_set = set(default_indices or [])
    for i, item in enumerate(items, 1):
        checked = "[X]" if (i - 1) in default_set else "[ ]"
        rec_tag = " (recommended)" if item.recommended else ""
        desc = f" — {item.description}" if item.description else ""
        out.append(f"  {checked} [{i}] {item.label}{rec_tag}{desc}")

    back_hint = " or :back" if allow_back else ""
    prompt = f"\nSelect options (comma-separated, e.g. 1,2, or ENTER for defaults){back_hint}: "

    tty.write("\n".join(out) + "\n" + prompt)
    tty.flush()

    try:
        raw = tty.readline()
    except (KeyboardInterrupt, EOFError):
        tty.write("\n")
        tty.flush()
        raise MenuCancelled("Menu selection cancelled") from None

    if not raw:
        raise MenuCancelled("Terminal input closed")

    choice = raw.strip()
    if allow_back and choice.lower() in _BACK_TOKENS:
        raise MenuGoBack("User requested step rewind")
    if choice.lower() in (":cancel", "q", "quit", ":q"):
        raise MenuCancelled("Menu selection aborted")

    if not choice:
        return sorted(default_set)

    selected: set[int] = set()
    for part in choice.split(","):
        p = part.strip()
        if p.isdigit():
            idx = int(p)
            if 1 <= idx <= len(items):
                selected.add(idx - 1)
        else:
            for i, item in enumerate(items):
                if item.label.lower() == p.lower():
                    selected.add(i)

    return sorted(selected)


def _win32_radiolist_screen(
    title: str,
    items: list[MenuItem],
    *,
    default_index: int = 0,
    subtitle: str | None = None,
    allow_back: bool = False,
) -> int:
    """Pure-stdlib VT100 + msvcrt interactive radiolist for Windows consoles."""
    import shutil

    enable_vt100()
    display_items = list(items)
    if allow_back and not any(it.value == _GO_BACK_SENTINEL for it in display_items):
        display_items.append(
            MenuItem(
                label="<- Previous step",
                value=_GO_BACK_SENTINEL,
                description="Return to previous setup step",
            )
        )
    current_idx = max(0, min(default_index, len(display_items) - 1))
    search_query = ""
    search_active = False
    sys.stdout.write("\x1b[?25l")
    try:
        while True:
            cols, rows = shutil.get_terminal_size((80, 24))
            if search_query:
                scored: list[tuple[float, int, MenuItem]] = []
                for orig_idx, item in enumerate(display_items):
                    sc = fuzzy_score(search_query, item.label)
                    if sc is not None:
                        scored.append((sc, orig_idx, item))
                scored.sort(key=lambda x: x[0], reverse=True)
                visible_items = [(orig_idx, item) for _, orig_idx, item in scored]
            else:
                visible_items = list(enumerate(display_items))

            current_vis_idx = 0
            for v_i, (orig_idx, _) in enumerate(visible_items):
                if orig_idx == current_idx:
                    current_vis_idx = v_i
                    break

            buf = ["\x1b[2J\x1b[H", f"\n  \x1b[1;36m{title[: cols - 4]}\x1b[0m\n"]
            if subtitle:
                buf.append(f"  \x1b[2m{subtitle[: cols - 4]}\x1b[0m\n")
            buf.append("\n")
            if search_active or search_query:
                buf.append(f"  \x1b[1;33mSearch: {search_query}_\x1b[0m\n\n")

            max_opts = max(1, rows - 8)
            scroll = max(0, current_vis_idx - max_opts + 1)
            for v_i in range(scroll, min(len(visible_items), scroll + max_opts)):
                _, item = visible_items[v_i]
                is_sel = v_i == current_vis_idx
                pointer = ">" if is_sel else " "
                radio = "(*)" if is_sel else "( )"
                rec = " (recommended)" if item.recommended else ""
                desc = f" -- {item.description}" if item.description else ""
                line = f" {pointer} {radio} {item.label}{rec}{desc}"[: cols - 3]
                if is_sel:
                    buf.append(f"  \x1b[7;1m{line}\x1b[0m\n")
                elif item.disabled:
                    buf.append(f"  \x1b[2m{line}\x1b[0m\n")
                else:
                    buf.append(f"  {line}\n")
            if not visible_items:
                buf.append("    \x1b[2mNo matching options found\x1b[0m\n")
            back_hint = "  <-/b back" if allow_back else ""
            search_hint = "  / search" if not search_active else "  ESC clear search"
            buf.append(
                f"\n  \x1b[2mUp/Down/jk navigate  ENTER/SPACE select{back_hint}{search_hint}  q/ESC cancel\x1b[0m\n"
            )
            sys.stdout.write("".join(buf))
            sys.stdout.flush()

            try:
                key = read_key_nonblocking(60_000)
            except KeyboardInterrupt:
                raise MenuCancelled("Menu selection cancelled by user") from None
            if key is None:
                continue
            if search_active:
                if key in ("\r", "\n"):
                    search_active = False
                elif key == "\x1b":
                    search_query = ""
                    search_active = False
                elif key in ("\x08", "\x7f"):
                    search_query = search_query[:-1]
                elif len(key) == 1 and 32 <= ord(key) <= 126:
                    search_query += key
                continue

            if key in ("UP", "k", "K"):
                if visible_items:
                    current_vis_idx = max(0, current_vis_idx - 1)
                    current_idx = visible_items[current_vis_idx][0]
            elif key in ("DOWN", "j", "J"):
                if visible_items:
                    current_vis_idx = min(len(visible_items) - 1, current_vis_idx + 1)
                    current_idx = visible_items[current_vis_idx][0]
            elif key in ("\r", "\n", " ", "RIGHT", "l", "L"):
                if visible_items:
                    selected_item = visible_items[current_vis_idx][1]
                    if not selected_item.disabled:
                        if selected_item.value == _GO_BACK_SENTINEL:
                            raise MenuGoBack("User requested step rewind")
                        return visible_items[current_vis_idx][0]
            elif allow_back and key in ("LEFT", "h", "H", "b", "B"):
                raise MenuGoBack("User requested step rewind")
            elif key == "/":
                search_active = True
            elif key in ("q", "Q"):
                raise MenuCancelled("Menu selection cancelled by user")
            elif key == "\x1b":
                nxt = read_key_nonblocking(60)
                if nxt is None:
                    if allow_back:
                        raise MenuGoBack("User requested step rewind via ESC")
                    raise MenuCancelled("Menu selection cancelled by user via ESC")
                elif nxt == "[":
                    seq = read_key_nonblocking(30)
                    if seq == "A" and visible_items:
                        current_vis_idx = max(0, current_vis_idx - 1)
                        current_idx = visible_items[current_vis_idx][0]
                    elif seq == "B" and visible_items:
                        current_vis_idx = min(len(visible_items) - 1, current_vis_idx + 1)
                        current_idx = visible_items[current_vis_idx][0]
                    elif seq == "D" and allow_back:
                        raise MenuGoBack("User requested step rewind")
    finally:
        sys.stdout.write("\x1b[?25h\x1b[0m\n")
        sys.stdout.flush()


def _win32_checklist_screen(
    title: str,
    items: list[MenuItem],
    *,
    default_indices: Sequence[int] | None = None,
    subtitle: str | None = None,
    allow_back: bool = False,
) -> list[int]:
    """Pure-stdlib VT100 + msvcrt interactive checklist for Windows consoles."""
    import shutil

    enable_vt100()
    selected_set: set[int] = set(default_indices or [])
    current_idx = 0
    search_query = ""
    search_active = False
    sys.stdout.write("\x1b[?25l")
    try:
        while True:
            cols, rows = shutil.get_terminal_size((80, 24))
            if search_query:
                scored: list[tuple[float, int, MenuItem]] = []
                for orig_idx, item in enumerate(items):
                    sc = fuzzy_score(search_query, item.label)
                    if sc is not None:
                        scored.append((sc, orig_idx, item))
                scored.sort(key=lambda x: x[0], reverse=True)
                visible_items = [(orig_idx, item) for _, orig_idx, item in scored]
            else:
                visible_items = list(enumerate(items))

            current_vis_idx = 0
            for v_i, (orig_idx, _) in enumerate(visible_items):
                if orig_idx == current_idx:
                    current_vis_idx = v_i
                    break

            buf = ["\x1b[2J\x1b[H", f"\n  \x1b[1;36m{title[: cols - 4]}\x1b[0m\n"]
            if subtitle:
                buf.append(f"  \x1b[2m{subtitle[: cols - 4]}\x1b[0m\n")
            buf.append("\n")
            if search_active or search_query:
                buf.append(f"  \x1b[1;33mSearch: {search_query}_\x1b[0m\n\n")

            max_opts = max(1, rows - 8)
            scroll = max(0, current_vis_idx - max_opts + 1)
            for v_i in range(scroll, min(len(visible_items), scroll + max_opts)):
                orig_idx, item = visible_items[v_i]
                is_cursor = v_i == current_vis_idx
                is_checked = orig_idx in selected_set
                pointer = ">" if is_cursor else " "
                box = "[x]" if is_checked else "[ ]"
                rec = " (recommended)" if item.recommended else ""
                desc = f" -- {item.description}" if item.description else ""
                line = f" {pointer} {box} {item.label}{rec}{desc}"[: cols - 3]
                if is_cursor:
                    buf.append(f"  \x1b[7;1m{line}\x1b[0m\n")
                elif item.disabled:
                    buf.append(f"  \x1b[2m{line}\x1b[0m\n")
                else:
                    buf.append(f"  {line}\n")
            if not visible_items:
                buf.append("    \x1b[2mNo matching options found\x1b[0m\n")
            back_hint = "  <-/b back" if allow_back else ""
            search_hint = "  / search" if not search_active else "  ESC clear search"
            buf.append(
                f"\n  \x1b[2mUp/Down/jk navigate  SPACE toggle  ENTER confirm{back_hint}{search_hint}  q/ESC cancel\x1b[0m\n"
            )
            sys.stdout.write("".join(buf))
            sys.stdout.flush()

            try:
                key = read_key_nonblocking(60_000)
            except KeyboardInterrupt:
                raise MenuCancelled("Menu selection cancelled by user") from None
            if key is None:
                continue
            if search_active:
                if key in ("\r", "\n"):
                    search_active = False
                elif key == "\x1b":
                    search_query = ""
                    search_active = False
                elif key in ("\x08", "\x7f"):
                    search_query = search_query[:-1]
                elif len(key) == 1 and 32 <= ord(key) <= 126:
                    search_query += key
                continue

            if key in ("UP", "k", "K"):
                if visible_items:
                    current_vis_idx = max(0, current_vis_idx - 1)
                    current_idx = visible_items[current_vis_idx][0]
            elif key in ("DOWN", "j", "J"):
                if visible_items:
                    current_vis_idx = min(len(visible_items) - 1, current_vis_idx + 1)
                    current_idx = visible_items[current_vis_idx][0]
            elif key == " ":
                if visible_items:
                    orig_idx, item = visible_items[current_vis_idx]
                    if not item.disabled:
                        if orig_idx in selected_set:
                            selected_set.remove(orig_idx)
                        else:
                            selected_set.add(orig_idx)
            elif key in ("\r", "\n"):
                return sorted(selected_set)
            elif allow_back and key in ("LEFT", "h", "H", "b", "B"):
                raise MenuGoBack("User requested step rewind")
            elif key == "/":
                search_active = True
            elif key in ("q", "Q"):
                raise MenuCancelled("Menu selection cancelled by user")
            elif key == "\x1b":
                nxt = read_key_nonblocking(60)
                if nxt is None:
                    if allow_back:
                        raise MenuGoBack("User requested step rewind via ESC")
                    raise MenuCancelled("Menu selection cancelled by user via ESC")
                elif nxt == "[":
                    seq = read_key_nonblocking(30)
                    if seq == "A" and visible_items:
                        current_vis_idx = max(0, current_vis_idx - 1)
                        current_idx = visible_items[current_vis_idx][0]
                    elif seq == "B" and visible_items:
                        current_vis_idx = min(len(visible_items) - 1, current_vis_idx + 1)
                        current_idx = visible_items[current_vis_idx][0]
                    elif seq == "D" and allow_back:
                        raise MenuGoBack("User requested step rewind")
    finally:
        sys.stdout.write("\x1b[?25h\x1b[0m\n")
        sys.stdout.flush()


def curses_radiolist(
    title: str,
    options: Sequence[str | MenuItem],
    *,
    default_index: int = 0,
    subtitle: str | None = None,
    allow_back: bool = False,
    tty: Any = None,
) -> int:
    """Interactively select a single option using arrow keys with fallbacks.

    Returns the integer index of the selected item in options.
    Raises MenuCancelled if the user cancels, or MenuGoBack if the user requests rewind.
    """
    items = _to_menu_items(options)
    if not items:
        raise InstallError("No options available to select")

    active_tty = sys.stdin if tty is None else tty
    if not is_curses_available(active_tty):
        return _line_radiolist_fallback(
            active_tty,
            title,
            items,
            default_index=default_index,
            subtitle=subtitle,
            allow_back=allow_back,
        )

    if sys.platform == "win32":
        try:
            return _win32_radiolist_screen(
                title,
                items,
                default_index=default_index,
                subtitle=subtitle,
                allow_back=allow_back,
            )
        finally:
            flush_stdin()

    import curses

    try:
        with _ensure_stdin_tty(active_tty):
            return curses.wrapper(
                _curses_radiolist_screen,
                title,
                items,
                default_index=default_index,
                subtitle=subtitle,
                allow_back=allow_back,
            )
    finally:
        flush_stdin()


def curses_checklist(
    title: str,
    options: Sequence[str | MenuItem],
    *,
    default_indices: Sequence[int] | None = None,
    subtitle: str | None = None,
    allow_back: bool = False,
    tty: Any = None,
) -> list[int]:
    """Interactively select zero or more options with checkboxes.

    Returns the list of integer indices of checked items.
    Raises MenuCancelled if the user cancels, or MenuGoBack if the user requests rewind.
    """
    items = _to_menu_items(options)
    if not items:
        raise InstallError("No options available to select")

    active_tty = sys.stdin if tty is None else tty
    if not is_curses_available(active_tty):
        return _line_checklist_fallback(
            active_tty,
            title,
            items,
            default_indices=default_indices,
            subtitle=subtitle,
            allow_back=allow_back,
        )

    if sys.platform == "win32":
        try:
            return _win32_checklist_screen(
                title,
                items,
                default_indices=default_indices,
                subtitle=subtitle,
                allow_back=allow_back,
            )
        finally:
            flush_stdin()

    import curses

    try:
        with _ensure_stdin_tty(active_tty):
            return curses.wrapper(
                _curses_checklist_screen,
                title,
                items,
                default_indices=default_indices,
                subtitle=subtitle,
                allow_back=allow_back,
            )
    finally:
        flush_stdin()
