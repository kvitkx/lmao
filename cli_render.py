"""Pure-stdlib ANSI live matrix renderer for `cli.py --progress live`."""

import math
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field

_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07")

_ENTER = "\x1b[?1049h\x1b[?25l"
RESTORE = "\x1b]9;4;0;0\x07\x1b[?2026l\x1b[0m\x1b[?25h\x1b[?1049l"

STALLED_SEC = 30.0
MIN_LIVE_COLS = 60
MIN_LIVE_ROWS = 10

_STATE_ORDER = (
    "graded",
    "answer_ready",
    "grading",
    "answering",
    "gen_error",
    "judge_error",
    "stopped",
    "planned",
)

_GROUP_PRIORITY = (
    "gen_error",
    "judge_error",
    "answering",
    "grading",
    "stopped",
    "planned",
    "answer_ready",
    "graded",
)
_GROUP_RANK = {state: idx for idx, state in enumerate(_GROUP_PRIORITY)}

_UNICODE_GLYPHS = {
    "planned": "·",
    "answering": "◐",
    "answer_ready": "□",
    "grading": "▣",
    "graded": "■",
    "gen_error": "✗",
    "judge_error": "!",
    "stopped": "−",
}

_ASCII_GLYPHS = {
    "planned": ".",
    "answering": ">",
    "answer_ready": "o",
    "grading": "*",
    "graded": "#",
    "gen_error": "x",
    "judge_error": "!",
    "stopped": "-",
}

_LEGEND_LABELS = {
    "graded": "graded",
    "answer_ready": "ready",
    "grading": "grading",
    "answering": "answering",
    "gen_error": "gen error",
    "judge_error": "judge error",
    "stopped": "stopped",
    "planned": "planned",
}


def clean(text: str) -> str:
    """Replaces control bytes (including ESC) so provider text stays safe."""
    return _CTRL.sub(" ", text)


def char_width(ch: str) -> int:
    """Returns terminal cell width for a single Unicode character."""
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    """Returns visible cell width, ignoring ANSI escape sequences."""
    plain = _ANSI_RE.sub("", text)
    return sum(char_width(ch) for ch in plain)


def truncate(text: str, width: int) -> str:
    """Sanitizes and truncates `text` to fit within `width` terminal cells."""
    if width <= 0:
        return ""
    safe = clean(text)
    out: list[str] = []
    used = 0
    for ch in safe:
        w = char_width(ch)
        if used + w > width:
            if width >= 1 and used < width:
                out.append("…")
            elif out:
                out.pop()
                out.append("…")
            break
        out.append(ch)
        used += w
    return "".join(out)


def use_ascii() -> bool:
    """Determines whether to fall back to ASCII glyphs."""
    if os.environ.get("LMAO_ASCII") == "1":
        return True
    encoding = (getattr(sys.stderr, "encoding", "") or "").lower()
    if "utf" not in encoding:
        return True
    lang = (os.environ.get("LANG") or "").lower()
    return lang.startswith(("ja", "zh", "ko"))


def use_color() -> bool:
    """Returns True when ANSI SGR styling is allowed."""
    return not os.environ.get("NO_COLOR")


def enable_windows_vt() -> bool:
    """Enables VT processing on Windows stderr; returns True on other OSes."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-12)  # STD_ERROR_HANDLE
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


def term_size() -> tuple[int, int]:
    """Queries stderr terminal dimensions; defaults to (80, 24)."""
    try:
        size = os.get_terminal_size(sys.stderr.fileno())
        return size.columns, size.lines
    except OSError:
        return 80, 24


def can_live() -> bool:
    """Returns True when stderr can host the alternate-screen live view."""
    if not sys.stderr.isatty():
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    if not enable_windows_vt():
        return False
    cols, rows = term_size()
    return cols >= MIN_LIVE_COLS and rows >= MIN_LIVE_ROWS


def display_name(label: str, model: str, *, blind: bool = False) -> str:
    """Returns the model display label for rankings."""
    return label if blind else model


def _group_state(states: list[str]) -> str:
    best = "graded"
    best_rank = _GROUP_RANK[best]
    for state in states:
        rank = _GROUP_RANK.get(state, _GROUP_RANK["planned"])
        if rank < best_rank:
            best = state
            best_rank = rank
    return best


def _fmt_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    mm, ss = divmod(total, 60)
    return f"{mm:02d}:{ss:02d}"


def _bar(done: int, total: int, width: int = 8, *, ascii_mode: bool = False) -> str:
    if width <= 0:
        return ""
    frac = 0.0 if total <= 0 else min(1.0, max(0.0, done / total))
    filled = int(frac * width)
    if ascii_mode:
        return "#" * filled + "-" * (width - filled)
    return "━" * filled + "─" * (width - filled)


def _style(text: str, code: str, *, color: bool) -> str:
    if not color or not code:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _glyph_for(state: str, *, ascii_mode: bool, color: bool) -> str:
    table = _ASCII_GLYPHS if ascii_mode else _UNICODE_GLYPHS
    glyph = table.get(state, table["planned"])
    if not color:
        return glyph
    if state in ("planned", "stopped"):
        return _style(glyph, "2", color=True)
    if state in ("answering", "grading"):
        return _style(glyph, "1;36", color=True)
    if state in ("gen_error", "judge_error"):
        return _style(glyph, "1;33", color=True)
    return glyph


@dataclass
class _ActiveTask:
    model: str
    question: str
    state: str
    started_at: float
    last_token_at: float
    tokens: int = 0


@dataclass
class LiveState:
    """Mutable view model fed strictly from v1 events."""

    run_id: str = ""
    project: str = ""
    status: str = "running"
    models: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    totals: dict[str, int] = field(default_factory=dict)
    cells: dict[tuple[str, str], str] = field(default_factory=dict)
    active: dict[tuple[str, str], _ActiveTask] = field(default_factory=dict)
    model_elapsed: dict[str, float] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    cancelling: bool = False
    started_at: float = field(default_factory=time.monotonic)

    def apply(self, event: dict, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        etype = event.get("type")
        if event.get("run_id"):
            self.run_id = str(event["run_id"])
        if etype == "run_started":
            self.project = clean(str(event.get("project") or self.run_id))
            self.models = [clean(str(m)) for m in event.get("models") or []]
            self.questions = [clean(str(q)) for q in event.get("questions") or []]
            self.totals = dict(event.get("totals") or {})
            for q in self.questions:
                self.cells.setdefault(("reference", q), "planned")
            for m in self.models:
                for q in self.questions:
                    self.cells.setdefault((m, q), "planned")
        elif etype == "cell":
            model = clean(str(event.get("model") or ""))
            question = clean(str(event.get("question") or ""))
            state = str(event.get("state") or "planned")
            if model and question:
                self.cells[(model, question)] = state
                key = (model, question)
                if state in ("answering", "grading"):
                    self.active[key] = _ActiveTask(
                        model=model,
                        question=question,
                        state=state,
                        started_at=ts,
                        last_token_at=ts,
                    )
                else:
                    task = self.active.pop(key, None)
                    if task is not None:
                        self.model_elapsed[model] = self.model_elapsed.get(
                            model, 0.0
                        ) + max(0.0, ts - task.started_at)
        elif etype == "task_progress":
            model = clean(str(event.get("model") or ""))
            question = clean(str(event.get("question") or ""))
            task = self.active.get((model, question))
            if task is not None:
                task.tokens = int(event.get("tokens", task.tokens))
                task.last_token_at = ts
        elif etype == "warning":
            self.warnings.append(clean(str(event.get("message") or "")))
        elif etype == "cancel_requested":
            self.cancelling = True
        elif etype == "run_completed":
            self.status = "completed"
            self.active.clear()
        elif etype == "run_stopped":
            self.status = "stopped"
            self.active.clear()
        elif etype == "run_failed":
            self.status = "failed"
            self.active.clear()

    def phase_counts(self) -> tuple[int, int, int]:
        ref = 0
        ans = 0
        grd = 0
        for (model, _q), state in self.cells.items():
            if model == "reference":
                if state in ("answer_ready", "gen_error"):
                    ref += 1
            else:
                if state in (
                    "answer_ready",
                    "gen_error",
                    "grading",
                    "graded",
                    "judge_error",
                ):
                    ans += 1
                if state in ("graded", "judge_error"):
                    grd += 1
        return ref, ans, grd

    def progress_pct(self) -> int:
        ref, ans, grd = self.phase_counts()
        total = (
            self.totals.get("reference", 0)
            + self.totals.get("answers", 0)
            + self.totals.get("grading", 0)
        )
        if total <= 0:
            return 0
        return min(100, int((ref + ans + grd) * 100 / total))


def _question_header(questions: list[str], cells_area: int) -> tuple[str, int, int]:
    """Returns `(header_text, mode, group_size)` where mode is 3, 1, or 0."""
    n = len(questions)
    if n == 0:
        return "", 1, 1
    if n * 3 <= cells_area:
        parts = [f"q{i + 1:<2}" for i in range(n)]
        return "".join(parts), 3, 1
    if n <= cells_area:
        ruler = "".join(
            "1"
            if i == 0
            else (
                str((i + 1) // 10 % 10)
                if (i + 1) % 10 == 0
                else ("5" if (i + 1) % 5 == 0 else "·")
            )
            for i in range(n)
        )
        return ruler, 1, 1
    group_size = max(1, math.ceil(n / max(1, cells_area)))
    return f"questions · {group_size}/cell", 0, group_size


def render(
    state: LiveState,
    cols: int,
    rows: int,
    now: float | None = None,
    *,
    ascii_mode: bool = False,
    color: bool = False,
) -> list[str]:
    """Pure renderer returning at most `rows` lines, each <= `cols - 1` cells."""
    ts = time.monotonic() if now is None else now
    max_w = max(20, cols - 1)
    lines: list[str] = []

    elapsed = _fmt_elapsed(ts - state.started_at)
    status_icon = "#" if ascii_mode else "■"
    proj = clean(state.project)
    rid = clean(state.run_id)
    if proj and proj != rid:
        title = f" lmao · {proj} · {rid}"
    else:
        title = f" lmao · {rid or proj or 'run'}"
    right = f"{status_icon} {state.status} · {elapsed}"
    gap = max(1, max_w - display_width(title) - display_width(right))
    lines.append(truncate(title + " " * gap + right, max_w))

    ref_d, ans_d, grd_d = state.phase_counts()
    ref_t = state.totals.get("reference", len(state.questions))
    ans_t = state.totals.get("answers", len(state.questions) * len(state.models))
    grd_t = state.totals.get("grading", ans_t)
    phase_line = (
        f" 01 ref {ref_d}/{ref_t} {_bar(ref_d, ref_t, 6, ascii_mode=ascii_mode)}"
        f"  02 answers {ans_d}/{ans_t} {_bar(ans_d, ans_t, 8, ascii_mode=ascii_mode)}"
        f"  03 grading {grd_d}/{grd_t} {_bar(grd_d, grd_t, 8, ascii_mode=ascii_mode)}"
    )
    lines.append(truncate(phase_line, max_w))
    if rows <= 3:
        return lines[:rows]

    lines.append("")

    # Table geometry
    name_w = min(28, max(12, max_w // 3))
    time_w = 8
    cells_area = max(8, max_w - name_w - time_w - 4)
    q_head, mode, group_size = _question_header(state.questions, cells_area)
    lines.append(
        truncate(
            f" {'model':<{name_w}} {q_head:<{cells_area}} {'time':>{time_w}}",
            max_w,
        )
    )

    row_names = ["reference", *state.models] if state.questions else []
    active_models = {m for (m, _q) in state.active}
    present_states: set[str] = set()

    # Reserve bottom space for footer (+ optional legend/now)
    footer_text = (
        " stopping... (Ctrl+C again to abort)"
        if state.cancelling
        else " ^C stop · resumable"
    )
    reserved_bottom = 2  # blank + footer
    avail_rows = max(1, rows - len(lines) - reserved_bottom)

    visible_names = row_names
    hidden_count = 0
    if len(row_names) > avail_rows:
        prioritized = [n for n in row_names if n in active_models]
        rest = [n for n in row_names if n not in active_models]
        keep = max(1, avail_rows - 1)
        picked = (prioritized + rest)[:keep]
        hidden_count = len(row_names) - len(picked)
        visible_names = picked

    for model in visible_names:
        marker = (">" if ascii_mode else "▸") if model in active_models else " "
        label = truncate(model, name_w)
        q_states = [state.cells.get((model, q), "planned") for q in state.questions]
        if mode == 3:
            cell_tokens = []
            for st in q_states:
                present_states.add(st)
                cell_tokens.append(
                    f" {_glyph_for(st, ascii_mode=ascii_mode, color=color)} "
                )
            matrix_str = "".join(cell_tokens)
        elif mode == 1:
            cell_tokens = []
            for st in q_states:
                present_states.add(st)
                cell_tokens.append(_glyph_for(st, ascii_mode=ascii_mode, color=color))
            matrix_str = "".join(cell_tokens)
        else:
            cell_tokens = []
            for i in range(0, len(q_states), group_size):
                st = _group_state(q_states[i : i + group_size])
                present_states.add(st)
                cell_tokens.append(_glyph_for(st, ascii_mode=ascii_mode, color=color))
            matrix_str = "".join(cell_tokens)

        pad_len = max(0, cells_area - display_width(matrix_str))
        el = state.model_elapsed.get(model)
        time_str = _fmt_elapsed(el) if el is not None else "–"
        lines.append(
            f"{marker}{label}{' ' * max(0, name_w - display_width(label))} "
            f"{matrix_str}{' ' * pad_len} {time_str:>{time_w}}"
        )

    if hidden_count > 0:
        lines.append(truncate(f" … +{hidden_count} more", max_w))

    # Optional `now` active tasks section
    remaining = rows - len(lines) - 2
    if state.active and remaining >= 2:
        lines.append("")
        lines.append(truncate(" now", max_w))
        remaining -= 2
        for task in list(state.active.values())[: max(0, remaining)]:
            age = ts - task.started_at
            idle = ts - task.last_token_at
            note = f"stalled {int(idle)} s" if idle >= STALLED_SEC else f"{age:.1f} s"
            left = f"   {task.state:<11} {task.model} · {task.question}"
            gap = max(1, max_w - display_width(left) - len(note))
            lines.append(truncate(left + " " * gap + note, max_w))

    # Optional legend (only present states)
    if present_states and len(lines) + 2 <= rows:
        legend_line = " "
        legend_w = 1
        for st in _STATE_ORDER:
            if st in present_states:
                g = _glyph_for(st, ascii_mode=ascii_mode, color=color)
                part = f"{g} {_LEGEND_LABELS[st]}"
                part_w = display_width(part)
                sep = "  " if legend_w > 1 else ""
                sep_w = len(sep)
                if legend_w + sep_w + part_w > max_w:
                    break
                legend_line += sep + part
                legend_w += sep_w + part_w
        lines.append("")
        lines.append(legend_line)

    if len(lines) < rows:
        lines.append(truncate(footer_text, max_w))

    return lines[:rows]


class LiveScreen:
    """Alternate-screen synchronized renderer writing only to stderr."""

    def __init__(self) -> None:
        self._active = False
        self._ascii = use_ascii()
        self._color = use_color()

    @property
    def ascii_mode(self) -> bool:
        return self._ascii

    @property
    def color(self) -> bool:
        return self._color

    def __enter__(self) -> "LiveScreen":
        sys.stderr.write(_ENTER)
        sys.stderr.flush()
        self._active = True
        return self

    def draw(self, lines: list[str], *, state: LiveState | None = None) -> None:
        if not self._active:
            return
        prefix = ""
        if state is not None:
            pct = state.progress_pct()
            prefix = (
                f"\x1b]0;lmao {pct}% · {state.status}\x07"
                f"\x1b]9;4;{'2' if state.status == 'failed' else '1'};{pct}\x07"
            )
        body = "\x1b[K\r\n".join(lines)
        sys.stderr.write(f"{prefix}\x1b[?2026h\x1b[H{body}\x1b[K\x1b[J\x1b[?2026l")
        sys.stderr.flush()

    def __exit__(self, *exc) -> None:
        if self._active:
            sys.stderr.write(RESTORE)
            sys.stderr.flush()
            self._active = False


def format_final_summary(state: LiveState, artifacts: dict[str, str]) -> str:
    """Formats a static scrollback summary after leaving the live screen."""
    elapsed = _fmt_elapsed(time.monotonic() - state.started_at)
    errs = sum(1 for st in state.cells.values() if st in ("gen_error", "judge_error"))
    lines = [
        f" {state.status} · {elapsed} · {len(state.models)} models "
        f"· {len(state.questions)} questions · {errs} errors"
    ]
    if artifacts:
        joined = ", ".join(artifacts.values())
        lines.append(f" artifacts: {joined}")
    for w in state.warnings:
        lines.append(f" warning: {w}")
    return "\n".join(lines) + "\n"
