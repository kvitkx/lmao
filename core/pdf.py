"""PDF report renderer for a saved run.

Renders the monochrome engineering report layout (`01 summary` through `06 run`,
plus optional setup and question/answer details) directly as vector PDF using
`fpdf2`. Pure module with respect to HTTP and storage: takes the already
filtered `records` produced by `core.records`.
"""

import functools
import math
import statistics
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fontTools.ttLib import TTFont
from fpdf import FPDF

from .checkpoint import RUN_COMPLETED
from .records import Selection, grade_notes, group_records, merge_slots
from .scoring import BYTES_PER_GB, memory_parts

Theme = Literal["dark", "light"]

_FONTS_DIR = Path(__file__).parent / "assets" / "fonts"
_FONT_REGULAR = "LiberationSans-Regular.ttf"
_FONT_BOLD = "LiberationSans-Bold.ttf"
_FONT_MONO = "LiberationMono-Regular.ttf"

_CATEGORY_ORDER = (
    ("perfect", "perfect solution"),
    ("acceptable", "generally acceptable"),
    ("instruction_violation", "violation of instructions"),
    ("broken_logic", "broken logic"),
    ("garbage", "garbage"),
    ("truncated", "truncated"),
)

_PAGE_W = 210.0
_MARGIN = 11.0
_CONTENT_W = _PAGE_W - 2 * _MARGIN
_MISSING = "–"
_NB_ALIAS = "{__NB__}"

# A code box starts 2 mm right of the margin. Its text is 2.5 mm inside it.
_CODE_X = _MARGIN + 2.0
_CODE_W = _CONTENT_W - 2.0
_CODE_PAD = 2.5
_CODE_LINE_H = 3.4


@dataclass(frozen=True)
class PdfPalette:
    """Colour tokens for the PDF report."""

    bg: tuple[int, int, int]
    surface: tuple[int, int, int]
    line: tuple[int, int, int]
    line_strong: tuple[int, int, int]
    fg: tuple[int, int, int]
    muted: tuple[int, int, int]
    warn: tuple[int, int, int]
    cat_steps: tuple[tuple[int, int, int], ...]


DARK = PdfPalette(
    bg=(0, 0, 0),
    surface=(15, 14, 18),
    line=(42, 41, 46),
    line_strong=(120, 120, 126),
    fg=(246, 248, 247),
    muted=(178, 178, 178),
    warn=(240, 168, 0),
    cat_steps=(
        (246, 248, 247),  # perfect
        (182, 182, 186),  # acceptable
        (124, 124, 130),  # instruction_violation
        (78, 78, 84),  # broken_logic
        (46, 46, 52),  # garbage
        (246, 248, 247),  # truncated (outlined)
    ),
)

LIGHT = PdfPalette(
    bg=(255, 255, 255),
    surface=(243, 244, 246),
    line=(210, 212, 216),
    line_strong=(120, 124, 130),
    fg=(16, 17, 20),
    muted=(92, 96, 102),
    warn=(180, 110, 0),
    cat_steps=(
        (22, 23, 26),  # perfect
        (82, 85, 92),  # acceptable
        (134, 138, 146),  # instruction_violation
        (178, 182, 188),  # broken_logic
        (214, 217, 222),  # garbage
        (22, 23, 26),  # truncated (outlined)
    ),
)

PALETTES: dict[Theme, PdfPalette] = {"dark": DARK, "light": LIGHT}


def _one_line(value: Any) -> str:
    return " ".join(str("" if value is None else value).split())


def _fmt(value: Any, digits: int | None = None, suffix: str = "") -> str:
    if value is None:
        return _MISSING
    if isinstance(value, float) and digits is not None:
        text = f"{value:.{digits}f}"
    elif isinstance(value, (int, float)):
        text = str(value)
    else:
        text = _one_line(value)
    return f"{text}{suffix}" if text else _MISSING


def _fmt_ts(value: Any, *, time_only: bool = False) -> str:
    if not value:
        return ""
    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw.replace("T", " ")
    return dt.strftime("%H:%M") if time_only else dt.strftime("%Y-%m-%d %H:%M")


def _took_text(started: Any, finished: Any) -> str:
    if not started or not finished:
        return ""
    try:
        s = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        f = datetime.fromisoformat(str(finished).replace("Z", "+00:00"))
    except ValueError:
        return ""
    secs = max(0, int((f - s).total_seconds()))
    if secs < 60:
        return f"{secs} s"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins} min" if rem < 15 else f"{mins} min {rem} s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs} h {mins} min"


def _short_model(name: str, limit: int = 24) -> str:
    return name if len(name) <= limit else name[: limit - 1] + "…"


def _pareto_indices(points: list[tuple[float, float]]) -> list[int]:
    """Indices of non-dominated points (higher x and higher y are better), sorted by x."""
    order = sorted(
        range(len(points)), key=lambda i: (points[i][0], points[i][1]), reverse=True
    )
    front: list[int] = []
    best_y = -math.inf
    for idx in order:
        y = points[idx][1]
        if y >= best_y:
            front.append(idx)
            best_y = y
    front.reverse()
    return front


def _compute_percentiles(values: list[float]) -> tuple[float, float, float, float]:
    """Returns (p25, median, p75, mean) for a non-empty list of numbers."""
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        v = ordered[0]
        return v, v, v, v
    quartiles = statistics.quantiles(ordered, n=4, method="inclusive")
    return quartiles[0], quartiles[1], quartiles[2], statistics.fmean(ordered)


def _memory_text(stats: dict) -> str:
    gpu, cpu = memory_parts(stats)
    if gpu is None:
        return _MISSING
    if cpu and cpu > 0.01:
        return f"{gpu:.1f}+{cpu:.1f}"
    return f"{gpu:.1f}"


def _font_path(filename: str) -> Path:
    path = _FONTS_DIR / filename
    if not path.is_file():
        raise FileNotFoundError(
            f"Missing bundled PDF font: {path}. Check core/assets/fonts/."
        )
    return path


def _safe_text(text: str) -> str:
    """Normalizes CRLF and strips NUL bytes that confuse PDF streams."""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")


class _ReportPDF(FPDF):
    def __init__(self, title: str, palette: PdfPalette) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self.report_title = _one_line(title)
        self.palette = palette
        self.set_margins(_MARGIN, 14.0, _MARGIN)
        self.set_auto_page_break(auto=True, margin=13.0)
        self.alias_nb_pages(_NB_ALIAS)
        self.add_font("Sans", "", str(_font_path(_FONT_REGULAR)))
        self.add_font("Sans", "B", str(_font_path(_FONT_BOLD)))
        self.add_font("Mono", "", str(_font_path(_FONT_MONO)))
        self.set_title(self.report_title)
        self.set_creator("lmao")

    def _fill(self, rgb: tuple[int, int, int]) -> None:
        self.set_fill_color(*rgb)

    def _draw(self, rgb: tuple[int, int, int]) -> None:
        self.set_draw_color(*rgb)

    def _ink(self, rgb: tuple[int, int, int]) -> None:
        self.set_text_color(*rgb)

    def header(self) -> None:
        p = self.palette
        self._fill(p.bg)
        self.rect(0, 0, self.w, self.h, style="F")
        if self.page_no() > 1:
            self.set_font("Sans", "", 7.5)
            self._ink(p.muted)
            self.set_xy(_MARGIN, 5.5)
            self.cell(_CONTENT_W * 0.75, 4.0, self.report_title, align="L")
            self.cell(
                _CONTENT_W * 0.25,
                4.0,
                "lmao report",
                align="R",
            )
            self._draw(p.line)
            self.set_line_width(0.2)
            self.line(_MARGIN, 10.2, _PAGE_W - _MARGIN, 10.2)
            self.set_xy(_MARGIN, 14.0)

    def footer(self) -> None:
        p = self.palette
        self._draw(p.line)
        self.set_line_width(0.2)
        self.line(_MARGIN, self.h - 9.5, _PAGE_W - _MARGIN, self.h - 9.5)
        self.set_font("Sans", "", 7.5)
        self._ink(p.muted)
        self.set_xy(_MARGIN, self.h - 8.2)
        self.cell(_CONTENT_W * 0.7, 4.0, "local model assessment operator", align="L")
        self.cell(
            _CONTENT_W * 0.3,
            4.0,
            f"page {self.page_no()} / {_NB_ALIAS}",
            align="R",
        )

    def ensure_space(self, height: float) -> None:
        if self.get_y() + height > self.h - 14.0:
            self.add_page()

    def dashed(
        self, x1: float, y1: float, x2: float, y2: float, dash: float = 1.2
    ) -> None:
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        if length <= 0:
            return
        steps = max(1, int(length / (dash * 2)))
        for i in range(steps + 1):
            t0 = (i * 2 * dash) / length
            t1 = min(1.0, ((i * 2 + 1) * dash) / length)
            if t0 >= 1.0:
                break
            self.line(x1 + dx * t0, y1 + dy * t0, x1 + dx * t1, y1 + dy * t1)

    def section_head(self, label: str, hint: str = "") -> None:
        self.ensure_space(12.0)
        p = self.palette
        y = self.get_y()
        self.set_font("Sans", "", 8.0)
        self._ink(p.muted)
        self.set_xy(_MARGIN, y)
        self.cell(_CONTENT_W * 0.5, 4.5, label, align="L")
        if hint:
            self.cell(_CONTENT_W * 0.5, 4.5, hint, align="R")
        self._draw(p.line)
        self.set_line_width(0.25)
        self.line(_MARGIN, y + 5.2, _PAGE_W - _MARGIN, y + 5.2)
        self.set_y(y + 7.5)

    def badge(
        self,
        x: float,
        y: float,
        text: str,
        size: float = 4.6,
        filled: bool = False,
        emphasis: bool = False,
    ) -> None:
        p = self.palette
        self.set_line_width(0.45 if emphasis else 0.25)
        if filled:
            self._fill(p.fg)
            self._draw(p.fg)
            self.rect(x, y, size, size, style="DF")
            self._ink(p.bg)
        else:
            self._fill(p.bg)
            self._draw(p.fg if emphasis else p.muted)
            self.rect(x, y, size, size, style="DF")
            self._ink(p.fg)
        self.set_font("Mono", "", 6.2)
        self.set_xy(x, y)
        self.cell(size, size, text, align="C")


def _judge_text(summary_record: dict) -> str:
    return (summary_record.get("text") or "").strip()


def _section_titles(selection: Selection, groups: dict[str, list[dict]]) -> list[str]:
    """Human-readable names of the sections that will be rendered into the PDF."""
    sections: list[str] = []
    models = groups["summary"][0].get("models") or [] if groups["summary"] else []
    if selection.summary and groups["summary"]:
        sections.append("01 summary")
        if models:
            sections.append("02 models")
        if any(
            m.get("mean") is not None and m.get("median_cps") is not None
            for m in models
        ):
            sections.append("03 speed vs quality")
    elif groups["summary"] and _judge_text(groups["summary"][0]):
        sections.append("01 summary (judge text)")
    slots = merge_slots(groups)
    has_models = bool(models)
    has_slots = bool(slots)
    if has_models or has_slots:
        sections.append("04 details")
    if selection.grades and any(s.get("score") is not None for s in slots.values()):
        sections.append("05 hardest questions")
    if groups["run"]:
        sections.append("06 run")
    if any(
        groups[k]
        for k in ("judge", "candidate", "params", "scoring", "execution", "criteria")
    ):
        sections.append("setup")
    if groups["question"] and (selection.answers or selection.references):
        sections.append("questions & answers")
    return sections


def pdf_manifest(
    records: list[dict], selection: Selection, title: str, theme: Theme = "light"
) -> str:
    """Text preview shown in `04 preview` instead of binary PDF bytes."""
    groups = group_records(records)
    sections = _section_titles(selection, groups)
    lines = [
        f"PDF report: {_one_line(title)}",
        f"theme: {theme} · page size: A4 (vector graphics + Unicode TTF)",
        "",
        "sections:",
    ]
    if sections:
        lines.extend(f"  - {name}" for name in sections)
    else:
        lines.append("  - (empty selection: title header only)")
    summary = groups["summary"][0] if groups["summary"] else {}
    if summary.get("partial") and "recommendation" in summary:
        lines.append("")
        lines.append("note: summary stats computed over the selected subset only.")
    return "\n".join(lines)


def _rank_models(models: list[dict]) -> list[dict]:
    """Returns models ordered by mean score desc (unscored last), with 1-based rank."""
    ordered = sorted(
        models,
        key=lambda m: (
            m.get("mean") is None,
            -(m["mean"] if m.get("mean") is not None else -1.0),
            -(m["median"] if m.get("median") is not None else -1.0),
            m.get("model", ""),
        ),
    )
    return [{**m, "_rank": f"{i:02d}"} for i, m in enumerate(ordered, start=1)]


def _draw_summary(
    pdf: _ReportPDF,
    summary_record: dict,
    ranked: list[dict],
) -> None:
    p = pdf.palette
    judge_text = _judge_text(summary_record)
    # Without stats there is no verdict to show, only the text of the judge.
    if "recommendation" not in summary_record:
        if judge_text:
            pdf.section_head("01 summary")
            _draw_judge_text(pdf, judge_text)
        return
    pdf.section_head(
        "01 summary",
        "subset only" if summary_record.get("partial") else "",
    )
    top_y = pdf.get_y()
    rec = summary_record.get("recommendation") or {}
    rec_model = rec.get("model")
    rec_stats = next((m for m in ranked if m.get("model") == rec_model), None)

    # Left column: recommendation
    left_w = _CONTENT_W * 0.48
    pdf.set_font("Sans", "", 7.5)
    pdf._ink(p.muted)
    pdf.set_xy(_MARGIN, top_y + 1.0)
    pdf.cell(left_w, 4.0, "recommended" if rec_model else "no recommendation")

    pdf.set_font("Sans", "B", 15.0)
    pdf._ink(p.fg)
    pdf.set_xy(_MARGIN, top_y + 6.0)
    pdf.cell(left_w, 8.0, _short_model(rec_model or _MISSING, 30))

    rule = rec.get("rule") or ""
    rule_text = {
        "fastest_above_threshold": "fastest model above the pass-rate threshold",
        "highest_median": "highest median score (threshold not reached)",
        "none_graded": "no graded answers yet",
    }.get(rule, _one_line(rule))
    pdf.set_font("Sans", "", 7.5)
    pdf._ink(p.muted)
    pdf.set_xy(_MARGIN, top_y + 15.0)
    pdf.multi_cell(left_w, 3.6, rule_text)

    # Right column: 2x2 KPI grid
    grid_x = _MARGIN + left_w + 4.0
    grid_w = _CONTENT_W - left_w - 4.0
    cell_w = grid_w / 2.0
    cell_h = 13.5
    pdf._draw(p.line)
    pdf.set_line_width(0.2)
    pdf.line(grid_x, top_y, grid_x, top_y + cell_h * 2)
    pdf.line(grid_x + cell_w, top_y, grid_x + cell_w, top_y + cell_h * 2)
    pdf.line(grid_x, top_y + cell_h, grid_x + grid_w, top_y + cell_h)

    n_models = len(ranked)
    pass_rate = rec_stats.get("pass_rate") if rec_stats else None
    pass_min = (summary_record.get("thresholds") or {}).get("pass_min_score")
    pass_note = (
        (f"pass ≥ {pass_min}" if pass_min is not None else "pass ≥ threshold")
        if rec_stats
        else ""
    )
    kpis = [
        (
            "mean score",
            _fmt(rec_stats.get("mean") if rec_stats else None, 1),
            "/ 100",
            f"of {n_models} model{'s' if n_models != 1 else ''}" if n_models else "",
        ),
        (
            "pass rate",
            _MISSING if pass_rate is None else f"{round(pass_rate * 100)}",
            "%",
            pass_note,
        ),
        (
            "speed",
            _fmt(rec_stats.get("median_cps") if rec_stats else None, 0),
            "c/s",
            "median chars/s" if rec_stats else "",
        ),
        (
            "median time",
            _fmt(rec_stats.get("median_time_sec") if rec_stats else None, 1),
            "s",
            "per answer" if rec_stats else "",
        ),
    ]
    for idx, (label, val, unit, note) in enumerate(kpis):
        col = idx % 2
        row = idx // 2
        cx = grid_x + col * cell_w + 3.0
        cy = top_y + row * cell_h + 1.0
        pdf.set_font("Sans", "", 6.8)
        pdf._ink(p.muted)
        pdf.set_xy(cx, cy)
        pdf.cell(cell_w - 4.0, 3.0, label)

        pdf.set_font("Sans", "B", 13.0)
        pdf._ink(p.fg)
        pdf.set_xy(cx, cy + 3.2)
        val_w = pdf.get_string_width(val)
        pdf.cell(val_w + 1.0, 5.5, val)
        pdf.set_font("Sans", "", 7.2)
        pdf._ink(p.muted)
        pdf.set_xy(cx + val_w + 1.5, cy + 4.2)
        pdf.cell(cell_w - val_w - 6.0, 4.0, unit)

        if note:
            pdf.set_font("Sans", "", 6.4)
            pdf.set_xy(cx, cy + 9.0)
            pdf.cell(cell_w - 4.0, 2.8, note)

    pdf.set_y(top_y + cell_h * 2 + 4.0)

    if judge_text:
        _draw_judge_text(pdf, judge_text)


def _draw_judge_text(pdf: _ReportPDF, judge_text: str) -> None:
    p = pdf.palette
    pdf.ensure_space(14.0)
    pdf.set_font("Sans", "", 7.2)
    pdf._ink(p.muted)
    pdf.cell(_CONTENT_W, 4.0, "judge summary", new_x="LMARGIN", new_y="NEXT")
    y0 = pdf.get_y()
    pdf._draw(p.line)
    pdf.set_line_width(0.35)
    pdf.set_x(_MARGIN + 3.0)
    pdf.set_font("Sans", "", 8.0)
    pdf._ink(p.fg)
    pdf.multi_cell(_CONTENT_W - 4.0, 3.9, _safe_text(judge_text))
    pdf.line(_MARGIN + 1.0, y0, _MARGIN + 1.0, pdf.get_y())
    pdf.ln(3.5)


def _draw_models_table(
    pdf: _ReportPDF,
    ranked: list[dict],
    rec_model: str | None,
) -> None:
    if not ranked:
        return
    p = pdf.palette
    row_h = 8.2
    pdf.ensure_space(18.0 + len(ranked) * row_h)
    pdf.section_head("02 models", "rank stays with the model")

    # (header, width, key, digits, suffix, lower_is_better)
    cols: list[tuple[str, float, str, int | None, str, bool]] = [
        ("mean", 14.0, "mean", 1, "", False),
        ("median", 14.0, "median", 0, "", False),
        ("pass", 13.0, "pass_rate", 0, "%", False),
        ("c/s", 14.0, "median_cps", 1, "", False),
        ("t/s", 13.0, "median_tps", 1, "", False),
        ("time, s", 13.0, "median_time_sec", 2, "", True),
        ("length", 13.0, "avg_chars", 0, "", False),
        ("score/GB", 15.0, "score_per_gb", 1, "", False),
        ("tok/pass", 15.0, "tokens_per_pass", 0, "", True),
        ("size GB", 13.0, "size_bytes", 1, "", True),
        ("memory", 16.0, "memory_bytes", 1, "", True),
    ]
    model_w = _CONTENT_W - sum(c[1] for c in cols)

    def val_of(stats: dict, key: str) -> float | None:
        raw = stats.get(key)
        if raw is None:
            return None
        if key in ("size_bytes", "memory_bytes"):
            return raw / BYTES_PER_GB
        if key == "pass_rate":
            return raw * 100.0
        return float(raw)

    max_vals: dict[str, float] = {}
    for _, _, key, _, _, _ in cols:
        values = [v for m in ranked if (v := val_of(m, key)) is not None]
        max_vals[key] = max(values) if values else 1.0

    # Header row
    hy = pdf.get_y()
    pdf.set_font("Sans", "", 6.8)
    pdf._ink(p.muted)
    pdf.set_xy(_MARGIN, hy)
    pdf.cell(model_w, 4.5, "model")
    x = _MARGIN + model_w
    for head, w, _, _, _, _ in cols:
        pdf.set_xy(x, hy)
        pdf.cell(w, 4.5, head)
        x += w
    pdf._draw(p.line)
    pdf.set_line_width(0.25)
    pdf.line(_MARGIN, hy + 5.0, _PAGE_W - _MARGIN, hy + 5.0)
    pdf.set_y(hy + 6.0)

    for m in ranked:
        pdf.ensure_space(row_h)
        ry = pdf.get_y()
        is_rec = m.get("model") == rec_model
        pdf.badge(_MARGIN, ry + 1.1, m["_rank"], size=4.6, filled=is_rec)
        pdf.set_font("Sans", "", 7.2)
        pdf._ink(p.fg)
        pdf.set_xy(_MARGIN + 6.0, ry + 1.1)
        pdf.cell(model_w - 7.0, 4.6, _short_model(m.get("model", ""), 20))

        x = _MARGIN + model_w
        for _, w, key, digits, suffix, _ in cols:
            v = val_of(m, key)
            label = (
                _memory_text(m) if key == "memory_bytes" else _fmt(v, digits, suffix)
            )
            pdf.set_font("Mono", "", 6.6)
            pdf._ink(p.fg)
            pdf.set_xy(x, ry + 0.8)
            pdf.cell(w - 1.5, 4.0, label)

            bar_w = w - 2.5
            bar_y = ry + 5.5
            pdf._fill(p.line)
            pdf.rect(x, bar_y, bar_w, 0.7, style="F")
            if v is not None and max_vals[key] > 0:
                ratio = max(0.0, min(1.0, v / max_vals[key]))
                pdf._fill(p.fg if is_rec else p.muted)
                pdf.rect(x, bar_y, bar_w * ratio, 0.7, style="F")
            x += w

        pdf._draw(p.line)
        pdf.set_line_width(0.15)
        pdf.line(_MARGIN, ry + row_h - 0.5, _PAGE_W - _MARGIN, ry + row_h - 0.5)
        pdf.set_y(ry + row_h)

    pdf.set_font("Sans", "", 6.2)
    pdf._ink(p.muted)
    pdf.set_y(pdf.get_y() + 1.0)
    pdf.cell(
        _CONTENT_W,
        3.2,
        "c/s = chars/s · t/s = tokens/s · time = median s/answer · "
        "memory = VRAM + RAM offload (GB) · – = not measured",
    )
    pdf.ln(5.0)


def _draw_speed_vs_quality(
    pdf: _ReportPDF,
    ranked: list[dict],
    rec_model: str | None,
) -> None:
    plotted = [
        m
        for m in ranked
        if m.get("mean") is not None and m.get("median_cps") is not None
    ]
    if not plotted:
        return
    p = pdf.palette
    plot_h = 46.0
    pdf.ensure_space(plot_h + 22.0)
    pdf.section_head("03 speed vs quality", "mean score against median chars/s")

    pad_l, pad_r, pad_t, pad_b = 10.0, 4.0, 4.0, 7.0
    x0 = _MARGIN + pad_l
    y0 = pdf.get_y() + pad_t
    pw = _CONTENT_W - pad_l - pad_r
    ph = plot_h

    cps_vals = [float(m["median_cps"]) for m in plotted]
    max_x = max(cps_vals) * 1.15 if max(cps_vals) > 0 else 100.0
    # Round up to a neat axis maximum.
    step = 50.0 if max_x <= 300 else 100.0
    max_x = math.ceil(max_x / step) * step

    def sx(cps: float) -> float:
        return x0 + (cps / max_x) * pw

    def sy(score: float) -> float:
        return y0 + ph - (max(0.0, min(100.0, score)) / 100.0) * ph

    med_x = statistics.median(cps_vals)
    med_y = statistics.median(float(m["mean"]) for m in plotted)

    # Shaded quadrant: faster and better than both medians
    pdf._fill(p.surface)
    pdf.rect(sx(med_x), y0, x0 + pw - sx(med_x), sy(med_y) - y0, style="F")

    # Axes
    pdf._draw(p.line)
    pdf.set_line_width(0.25)
    pdf.line(x0, y0, x0, y0 + ph)
    pdf.line(x0, y0 + ph, x0 + pw, y0 + ph)

    # Ticks
    pdf.set_font("Mono", "", 6.2)
    pdf._ink(p.muted)
    for y_tick in (0, 25, 50, 75, 100):
        yy = sy(y_tick)
        pdf.set_xy(_MARGIN, yy - 1.5)
        pdf.cell(pad_l - 1.5, 3.0, str(y_tick), align="R")
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        xv = max_x * frac
        xx = sx(xv)
        pdf.set_xy(xx - 6.0, y0 + ph + 1.2)
        pdf.cell(12.0, 3.0, f"{round(xv)}", align="C")

    # Dashed medians
    pdf._draw(p.line_strong)
    pdf.set_line_width(0.2)
    pdf.dashed(sx(med_x), y0, sx(med_x), y0 + ph)
    pdf.dashed(x0, sy(med_y), x0 + pw, sy(med_y))
    pdf.set_font("Sans", "", 6.0)
    pdf._ink(p.muted)
    pdf.set_xy(sx(med_x) + 1.0, y0 + 1.0)
    pdf.cell(30.0, 3.0, f"median {med_x:.1f} c/s")
    pdf.set_xy(x0 + pw - 24.0, sy(med_y) - 3.6)
    pdf.cell(23.0, 3.0, f"median {med_y:.1f}", align="R")

    # Pareto frontier
    front = _pareto_indices(
        [(float(m["median_cps"]), float(m["mean"])) for m in plotted]
    )
    if len(front) >= 2:
        pdf._draw(p.fg)
        pdf.set_line_width(0.25)
        for a, b in zip(front, front[1:]):
            pdf.dashed(
                sx(float(plotted[a]["median_cps"])),
                sy(float(plotted[a]["mean"])),
                sx(float(plotted[b]["median_cps"])),
                sy(float(plotted[b]["mean"])),
                dash=0.9,
            )

    fastest_model = max(plotted, key=lambda m: float(m["median_cps"]))["model"]
    for m in plotted:
        cx = sx(float(m["median_cps"]))
        cy = sy(float(m["mean"]))
        is_rec = m.get("model") == rec_model
        is_fast = m.get("model") == fastest_model
        pdf.badge(
            cx - 2.3, cy - 2.3, m["_rank"], size=4.6, filled=is_rec, emphasis=is_fast
        )
        label = "recommended" if is_rec else ("fastest" if is_fast else "")
        if label:
            pdf.set_font("Sans", "", 6.0)
            pdf._ink(p.fg)
            lx = min(cx - 8.0, x0 + pw - 16.0)
            pdf.set_xy(max(x0, lx), cy - 5.6)
            pdf.cell(16.0, 3.0, label, align="C")

    # Legend
    ly = y0 + ph + pad_b - 1.0
    pdf.set_font("Sans", "", 6.3)
    pdf._ink(p.muted)
    pdf._fill(p.fg)
    pdf.rect(_MARGIN, ly + 0.6, 2.0, 2.0, style="F")
    pdf.set_xy(_MARGIN + 3.0, ly)
    pdf.cell(22.0, 3.2, "recommended")
    pdf._draw(p.fg)
    pdf.set_line_width(0.35)
    pdf.rect(_MARGIN + 26.0, ly + 0.6, 2.0, 2.0, style="D")
    pdf.set_xy(_MARGIN + 29.0, ly)
    pdf.cell(24.0, 3.2, "fastest / best")
    pdf._fill(p.surface)
    pdf._draw(p.line_strong)
    pdf.set_line_width(0.2)
    pdf.rect(_MARGIN + 54.0, ly + 0.6, 2.0, 2.0, style="DF")
    pdf.set_xy(_MARGIN + 57.0, ly)
    pdf.cell(42.0, 3.2, "faster & better than median")
    pdf._draw(p.fg)
    pdf.dashed(_MARGIN + 101.0, ly + 1.6, _MARGIN + 106.0, ly + 1.6, dash=0.9)
    pdf.set_xy(_MARGIN + 107.5, ly)
    pdf.cell(20.0, 3.2, "pareto line")
    pdf.set_y(ly + 7.0)


def _draw_hbar_panel(
    pdf: _ReportPDF,
    x: float,
    y: float,
    w: float,
    title: str,
    subtitle: str,
    rows: list[tuple[str, float | None, float | None, str]],
    lower_is_better: bool = False,
) -> float:
    """Draws one horizontal bar panel. Each row is (rank, primary, secondary, label)."""
    p = pdf.palette
    pdf.set_font("Sans", "B", 7.2)
    pdf._ink(p.fg)
    pdf.set_xy(x, y)
    pdf.cell(w * 0.45, 3.6, title)
    pdf.set_font("Sans", "", 6.1)
    pdf._ink(p.muted)
    pdf.cell(w * 0.55, 3.6, subtitle, align="R")

    ry = y + 5.0
    totals = [(r[1] or 0.0) + (r[2] or 0.0) for r in rows if r[1] is not None]
    max_v = max(totals) if totals else 1.0
    med_v = statistics.median(totals) if totals else None
    best_v = (min(totals) if lower_is_better else max(totals)) if totals else None

    bar_x = x + 6.0
    bar_w = w - 26.0
    for rank, primary, secondary, label in rows:
        pdf.badge(x, ry, rank, size=4.0)
        total = None if primary is None else primary + (secondary or 0.0)
        is_best = (
            total is not None
            and best_v is not None
            and len(totals) > 1
            and math.isclose(total, best_v)
        )
        if primary is not None and max_v > 0:
            pw = (primary / max_v) * bar_w
            pdf._fill(p.fg if is_best else p.muted)
            pdf.rect(bar_x, ry + 0.6, pw, 2.8, style="F")
            if secondary and secondary > 0:
                sw = (secondary / max_v) * bar_w
                pdf._draw(p.fg)
                pdf.set_line_width(0.25)
                pdf.rect(bar_x + pw, ry + 0.6, sw, 2.8, style="D")
        if med_v is not None and max_v > 0:
            mx = bar_x + (med_v / max_v) * bar_w
            pdf._draw(p.line_strong)
            pdf.set_line_width(0.18)
            pdf.dashed(mx, ry, mx, ry + 4.0, dash=0.6)
        pdf.set_font("Mono", "", 6.0)
        pdf._ink(p.fg if is_best else p.muted)
        pdf.set_xy(bar_x + bar_w + 1.5, ry + 0.3)
        suffix = " · best" if is_best else ""
        pdf.cell(18.5, 3.4, f"{label}{suffix}")
        ry += 5.0
    return ry - y + 2.0


def _draw_details(
    pdf: _ReportPDF,
    ranked: list[dict],
    slots: dict[tuple[str, str], dict],
    thresholds: dict,
) -> None:
    if not ranked and not slots:
        return
    p = pdf.palette
    if ranked:
        panel_h = 8.0 + len(ranked) * 5.0
        pdf.ensure_space(12.0 + panel_h * 2 + 8.0)
    else:
        pdf.ensure_space(44.0)
    pdf.section_head("04 details", "same markers and numbers as above")

    col_gap = 6.0
    col_w = (_CONTENT_W - col_gap) / 2.0

    if ranked:
        y1 = pdf.get_y()
        h1 = _draw_hbar_panel(
            pdf,
            _MARGIN,
            y1,
            col_w,
            "score / GB",
            "higher is better",
            [
                (
                    m["_rank"],
                    m.get("score_per_gb"),
                    None,
                    _fmt(m.get("score_per_gb"), 1),
                )
                for m in ranked
            ],
        )
        h2 = _draw_hbar_panel(
            pdf,
            _MARGIN + col_w + col_gap,
            y1,
            col_w,
            "tokens / correct",
            "lower is better",
            [
                (
                    m["_rank"],
                    m.get("tokens_per_pass"),
                    None,
                    _fmt(m.get("tokens_per_pass"), 0),
                )
                for m in ranked
            ],
            lower_is_better=True,
        )
        y2 = y1 + max(h1, h2) + 3.0
        h3 = _draw_hbar_panel(
            pdf,
            _MARGIN,
            y2,
            col_w,
            "disk size",
            "GB on disk · lower is better",
            [
                (
                    m["_rank"],
                    (m["size_bytes"] / BYTES_PER_GB) if m.get("size_bytes") else None,
                    None,
                    _fmt(
                        (m["size_bytes"] / BYTES_PER_GB)
                        if m.get("size_bytes")
                        else None,
                        1,
                    ),
                )
                for m in ranked
            ],
            lower_is_better=True,
        )
        mem_rows = []
        for m in ranked:
            gpu, cpu = memory_parts(m)
            lbl = _MISSING if gpu is None else f"{gpu + (cpu or 0.0):.1f} GB"
            mem_rows.append((m["_rank"], gpu, cpu, lbl))
        h4 = _draw_hbar_panel(
            pdf,
            _MARGIN + col_w + col_gap,
            y2,
            col_w,
            "memory",
            "filled GPU · outlined RAM",
            mem_rows,
            lower_is_better=True,
        )
        pdf.set_y(y2 + max(h3, h4) + 3.5)

    # Row 2: tokens vs characters & score distribution (from slots)
    by_model_scores: dict[str, list[float]] = defaultdict(list)
    by_model_cats: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for slot in slots.values():
        model = slot.get("model", "")
        if slot.get("score") is not None:
            by_model_scores[model].append(float(slot["score"]))
        if slot.get("truncated"):
            by_model_cats[model]["truncated"] += 1
        elif slot.get("category"):
            by_model_cats[model][slot["category"]] += 1

    has_tps_cps = any(
        m.get("median_tps") is not None and m.get("median_cps") is not None
        for m in ranked
    )
    if has_tps_cps or by_model_scores:
        box_h = 34.0
        pdf.ensure_space(box_h + 10.0)
        ry = pdf.get_y()

        # Left: tokens vs characters
        pdf.set_font("Sans", "B", 7.2)
        pdf._ink(p.fg)
        pdf.set_xy(_MARGIN, ry)
        pdf.cell(col_w, 3.6, "tokens vs characters")
        ax, ay, aw, ah = _MARGIN + 8.0, ry + 6.0, col_w - 10.0, box_h - 10.0
        pdf._draw(p.line)
        pdf.set_line_width(0.2)
        pdf.line(ax, ay, ax, ay + ah)
        pdf.line(ax, ay + ah, ax + aw, ay + ah)
        pts = [
            (m, float(m["median_tps"]), float(m["median_cps"]))
            for m in ranked
            if m.get("median_tps") is not None and m.get("median_cps") is not None
        ]
        if pts:
            mx = max(pt[1] for pt in pts) * 1.15 or 1.0
            my = max(pt[2] for pt in pts) * 1.15 or 1.0
            ratios = [pt[2] / pt[1] for pt in pts if pt[1] > 0]
            if ratios:
                pdf._draw(p.line_strong)
                for r in (min(ratios), max(ratios)):
                    ex = min(mx, my / r) if r > 0 else mx
                    ey = ex * r
                    pdf.dashed(
                        ax,
                        ay + ah,
                        ax + (ex / mx) * aw,
                        ay + ah - (ey / my) * ah,
                        dash=0.8,
                    )
            pdf.set_font("Mono", "", 5.6)
            pdf._ink(p.muted)
            pdf.set_xy(_MARGIN, ay - 1.4)
            pdf.cell(7.0, 2.8, f"{round(my)}", align="R")
            pdf.set_xy(_MARGIN, ay + ah - 1.4)
            pdf.cell(7.0, 2.8, "0", align="R")
            pdf.set_xy(ax, ay + ah + 1.0)
            pdf.cell(16.0, 2.8, "0 t/s", align="L")
            pdf.set_xy(ax + aw - 18.0, ay + ah + 1.0)
            pdf.cell(18.0, 2.8, f"{round(mx)} t/s", align="R")
            pdf.set_font("Sans", "", 5.8)
            pdf.set_xy(ax + aw - 22.0, ry + 0.1)
            pdf.cell(22.0, 3.2, "c/s vs t/s", align="R")
            for m, tps, cps in pts:
                px = ax + (tps / mx) * aw
                py = ay + ah - (cps / my) * ah
                pdf.badge(px - 2.0, py - 2.0, m["_rank"], size=4.0)
        else:
            pdf.set_font("Sans", "", 6.2)
            pdf._ink(p.muted)
            pdf.set_xy(ax + 4.0, ay + ah / 2 - 1.5)
            pdf.cell(aw - 8.0, 3.0, "no timing pairs")

        # Right: score distribution (p25-p75, median tick, mean square)
        rx = _MARGIN + col_w + col_gap
        pdf.set_font("Sans", "B", 7.2)
        pdf._ink(p.fg)
        pdf.set_xy(rx, ry)
        pdf.cell(col_w * 0.5, 3.6, "score distribution")
        pdf.set_font("Sans", "", 6.0)
        pdf._ink(p.muted)
        pdf.cell(col_w * 0.5, 3.6, "p25–p75 · median · mean", align="R")

        dx, dy, dw, dh = rx + 8.0, ry + 6.0, col_w - 10.0, box_h - 10.0
        pdf._draw(p.line)
        pdf.set_line_width(0.2)
        pdf.line(dx, dy, dx, dy + dh)
        pdf.line(dx, dy + dh, dx + dw, dy + dh)
        pdf.set_font("Mono", "", 5.8)
        pdf._ink(p.muted)
        for t in (0, 50, 100):
            ty = dy + dh - (t / 100.0) * dh
            pdf.set_xy(rx, ty - 1.4)
            pdf.cell(7.0, 2.8, str(t), align="R")

        if ranked and by_model_scores:
            slot_w = dw / max(1, len(ranked))
            for idx, m in enumerate(ranked):
                cx = dx + (idx + 0.5) * slot_w
                vals = by_model_scores.get(m.get("model", ""), [])
                pdf.badge(cx - 2.0, dy + dh + 1.0, m["_rank"], size=4.0)
                if not vals:
                    continue
                p25, med, p75, mean = _compute_percentiles(vals)

                def sy_d(val: float) -> float:
                    return dy + dh - (max(0.0, min(100.0, val)) / 100.0) * dh

                pdf._draw(p.fg)
                pdf.set_line_width(0.35)
                pdf.line(cx, sy_d(p25), cx, sy_d(p75))
                pdf.line(cx - 1.8, sy_d(med), cx + 1.8, sy_d(med))
                pdf._fill(p.bg)
                pdf.rect(cx - 1.1, sy_d(mean) - 1.1, 2.2, 2.2, style="DF")
        else:
            pdf.set_font("Sans", "", 6.2)
            pdf._ink(p.muted)
            pdf.set_xy(dx + 4.0, dy + dh / 2 - 1.5)
            pdf.cell(dw - 8.0, 3.0, "no grades selected")

        pdf.set_y(ry + box_h + 4.0)

    # Row 3: answers by category
    if ranked and by_model_cats:
        cat_h = 12.0 + len(ranked) * 5.2
        pdf.ensure_space(cat_h)
        pass_pct = round(float(thresholds.get("pass_rate", 0.8)) * 100)
        pdf.set_font("Sans", "B", 7.2)
        pdf._ink(p.fg)
        pdf.cell(_CONTENT_W * 0.5, 3.6, "answers by category")
        pdf.set_font("Sans", "", 6.1)
        pdf._ink(p.muted)
        pdf.cell(
            _CONTENT_W * 0.5,
            3.6,
            f"dashed = {pass_pct}% pass threshold",
            align="R",
            new_x="LMARGIN",
            new_y="NEXT",
        )
        cy = pdf.get_y() + 1.5
        bar_x = _MARGIN + 6.5
        bar_w = _CONTENT_W - 22.0
        for m in ranked:
            cats = by_model_cats.get(m.get("model", ""), {})
            total = sum(cats.values())
            pdf.badge(_MARGIN, cy, m["_rank"], size=4.0)
            cx = bar_x
            if total > 0:
                for step_idx, (cat_key, _) in enumerate(_CATEGORY_ORDER):
                    count = cats.get(cat_key, 0)
                    if not count:
                        continue
                    seg_w = (count / total) * bar_w
                    colour = p.cat_steps[step_idx]
                    if cat_key == "truncated":
                        pdf._fill(p.bg)
                        pdf._draw(colour)
                        pdf.set_line_width(0.25)
                        pdf.rect(cx, cy + 0.5, seg_w, 3.0, style="DF")
                    else:
                        pdf._fill(colour)
                        pdf.rect(cx, cy + 0.5, seg_w, 3.0, style="F")
                    cx += seg_w
            tx = bar_x + bar_w * float(thresholds.get("pass_rate", 0.8))
            pdf._draw(p.line_strong)
            pdf.set_line_width(0.2)
            pdf.dashed(tx, cy - 0.3, tx, cy + 4.3, dash=0.6)
            pr = m.get("pass_rate")
            pdf.set_font("Mono", "", 6.0)
            pdf._ink(p.muted)
            pdf.set_xy(bar_x + bar_w + 1.5, cy + 0.3)
            pdf.cell(14.0, 3.4, _MISSING if pr is None else f"{round(pr * 100)}% pass")
            cy += 5.2

        # Compact legend
        lx = _MARGIN
        pdf.set_font("Sans", "", 5.9)
        pdf._ink(p.muted)
        for step_idx, (cat_key, cat_label) in enumerate(_CATEGORY_ORDER):
            colour = p.cat_steps[step_idx]
            if cat_key == "truncated":
                pdf._fill(p.bg)
                pdf._draw(colour)
                pdf.set_line_width(0.2)
                pdf.rect(lx, cy + 0.8, 2.0, 2.0, style="DF")
            else:
                pdf._fill(colour)
                pdf.rect(lx, cy + 0.8, 2.0, 2.0, style="F")
            pdf.set_xy(lx + 2.8, cy + 0.2)
            tw = pdf.get_string_width(cat_label) + 4.5
            pdf.cell(tw, 3.2, cat_label)
            lx += tw + 2.0
        pdf.set_y(cy + 6.5)


def _draw_hardest_questions(
    pdf: _ReportPDF,
    groups: dict[str, list[dict]],
    slots: dict[tuple[str, str], dict],
    ranked: list[dict],
    pass_min: float,
) -> None:
    if not slots:
        return
    q_meta = {q["id"]: q for q in groups["question"]}
    rank_of = {m["model"]: m["_rank"] for m in ranked}
    by_q: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for (qid, _), slot in slots.items():
        if slot.get("score") is not None:
            by_q[qid].append((slot.get("model", ""), float(slot["score"])))
    if not by_q:
        return

    rows = []
    for qid, pairs in by_q.items():
        scores = [sc for _, sc in pairs]
        mean = statistics.fmean(scores)
        best_model, _ = max(pairs, key=lambda pair: pair[1])
        passed = sum(1 for sc in scores if sc >= pass_min)
        tag = _one_line(q_meta.get(qid, {}).get("tag"))
        rows.append(
            (mean, qid, tag, min(scores), max(scores), passed, len(scores), best_model)
        )
    rows.sort(key=lambda r: (r[0], r[1]))
    top = rows[:5]

    p = pdf.palette
    pdf.ensure_space(16.0 + len(top) * 6.0)
    pdf.section_head("05 hardest questions", "lowest mean score across models")

    for mean, qid, tag, lo, hi, passed, total, best_model in top:
        ry = pdf.get_y()
        label = f"{qid} · {tag}" if tag else qid
        pdf.set_font("Sans", "", 7.0)
        pdf._ink(p.fg)
        pdf.set_xy(_MARGIN, ry + 0.5)
        pdf.cell(58.0, 4.2, _short_model(label, 36))

        pdf.set_font("Mono", "", 6.8)
        pdf.set_xy(_MARGIN + 59.0, ry + 0.5)
        pdf.cell(10.0, 4.2, f"{round(mean)}")

        tx, tw = _MARGIN + 71.0, 64.0
        pdf._draw(p.line_strong)
        pdf.set_line_width(0.25)
        x_lo = tx + (max(0.0, min(100.0, lo)) / 100.0) * tw
        x_hi = tx + (max(0.0, min(100.0, hi)) / 100.0) * tw
        x_me = tx + (max(0.0, min(100.0, mean)) / 100.0) * tw
        pdf.line(x_lo, ry + 2.6, x_hi, ry + 2.6)
        pdf.line(x_lo, ry + 1.6, x_lo, ry + 3.6)
        pdf.line(x_hi, ry + 1.6, x_hi, ry + 3.6)
        pdf._draw(p.fg)
        pdf.set_line_width(0.45)
        pdf.line(x_me, ry + 1.0, x_me, ry + 4.2)

        pdf.set_font("Mono", "", 6.4)
        pdf._ink(p.muted)
        pdf.set_xy(tx + tw + 3.0, ry + 0.5)
        pdf.cell(11.0, 4.2, f"{passed}/{total}")

        bx = tx + tw + 15.0
        pdf.badge(bx, ry + 0.6, rank_of.get(best_model, "--"), size=4.0)
        pdf.set_font("Sans", "", 6.6)
        pdf._ink(p.fg)
        pdf.set_xy(bx + 5.0, ry + 0.5)
        pdf.cell(_PAGE_W - _MARGIN - (bx + 5.0), 4.2, _short_model(best_model, 18))

        pdf._draw(p.line)
        pdf.set_line_width(0.15)
        pdf.line(_MARGIN, ry + 5.5, _PAGE_W - _MARGIN, ry + 5.5)
        pdf.set_y(ry + 6.0)
    pdf.ln(3.0)


def _draw_run_meta(pdf: _ReportPDF, groups: dict[str, list[dict]]) -> None:
    if not groups["run"]:
        return
    p = pdf.palette
    run = groups["run"][0]
    pdf.ensure_space(18.0)
    pdf.section_head("06 run", "how this run was made")
    parts = []
    if run.get("status") and run["status"] != RUN_COMPLETED:
        parts.append(f"status {run['status']}")
    started = run.get("started_at")
    finished = run.get("finished_at")
    if started:
        parts.append(f"started {_fmt_ts(started)}")
    if finished:
        parts.append(f"finished {_fmt_ts(finished, time_only=bool(started))}")
    took = _took_text(started, finished)
    if took:
        parts.append(f"took {took}")
    for prov in run.get("providers") or ():
        rt = prov.get("runtime") or {}
        rt_name = rt.get("name") or prov.get("kind") or ""
        rt_ver = rt.get("version") or ""
        backend = " ".join(x for x in (rt_name, rt_ver) if x)
        if backend:
            parts.append(f"backend {backend}")
    if run.get("lmao_version"):
        ver = str(run["lmao_version"])
        parts.append(f"lmao {ver if ver.startswith('v') else 'v' + ver}")
    mode = run.get("mode")
    for j in groups["judge"]:
        where = mode or j["provider"]
        parts.append(f"judge {j['model']} ({where})")
    if groups["candidate"]:
        parts.append(f"{len(groups['candidate'])} candidates")
    if groups["question"]:
        parts.append(f"{len(groups['question'])} questions")

    pdf.set_font("Sans", "", 7.1)
    pdf._ink(p.muted)
    pdf.set_x(_MARGIN)
    pdf.multi_cell(_CONTENT_W, 3.7, " · ".join(parts), new_x="LMARGIN", new_y="NEXT")

    param_segments = []
    cand_params = next(
        (c["params"] for c in groups["candidate"] if c.get("params")), None
    )
    if cand_params:
        param_segments.append(
            "candidates: " + " · ".join(f"{k} {v}" for k, v in cand_params.items())
        )
    judge_params = next((j["params"] for j in groups["judge"] if j.get("params")), None)
    if judge_params:
        param_segments.append(
            "judge: " + " · ".join(f"{k} {v}" for k, v in judge_params.items())
        )
    if param_segments:
        pdf.set_x(_MARGIN)
        pdf.multi_cell(
            _CONTENT_W, 3.6, " | ".join(param_segments), new_x="LMARGIN", new_y="NEXT"
        )
    pdf.ln(3.0)


def _draw_setup(pdf: _ReportPDF, groups: dict[str, list[dict]]) -> None:
    kinds = {pr["id"]: pr["kind"] for pr in groups["provider"]}
    lines: list[str] = []
    for kind in ("judge", "candidate"):
        for record in groups[kind]:
            prov = record["provider"]
            label = record.get("label") or record["model"]
            entry = f"{kind}: {label} ({prov}, {kinds.get(prov, '?')})"
            if record.get("params"):
                pairs = " · ".join(f"{k} {v}" for k, v in record["params"].items())
                entry += f" — {pairs}"
            lines.append(entry)
    for kind in ("params", "scoring", "execution"):
        for record in groups[kind]:
            pairs = " · ".join(f"{k} {v}" for k, v in record.items() if k != "type")
            lines.append(f"{kind}: {pairs}")
    criteria = [c.get("text", "") for c in groups["criteria"] if c.get("text")]
    if not lines and not criteria:
        return

    p = pdf.palette
    pdf.section_head("setup", "selected recipe")
    pdf.set_font("Sans", "", 7.4)
    pdf._ink(p.fg)
    for line in lines:
        pdf.ensure_space(5.0)
        pdf.set_x(_MARGIN)
        pdf.multi_cell(_CONTENT_W, 3.7, _safe_text(line), new_x="LMARGIN", new_y="NEXT")
    for text in criteria:
        pdf.ln(1.5)
        pdf.set_font("Sans", "", 7.0)
        pdf._ink(p.muted)
        pdf.set_x(_MARGIN)
        pdf.cell(_CONTENT_W, 3.6, "criteria:", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Sans", "", 7.4)
        pdf._ink(p.fg)
        pdf.set_x(_MARGIN)
        pdf.multi_cell(_CONTENT_W, 3.7, _safe_text(text), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3.5)


@functools.cache
def _mono_chars() -> frozenset[str]:
    """Characters that the mono font draws with the width of a space.

    A missing glyph has the same width, so the width alone proves nothing.
    """
    with TTFont(_font_path(_FONT_MONO)) as font:
        cmap, metrics = font.getBestCmap(), font["hmtx"]
        width = metrics[cmap[ord(" ")]][0]
        return frozenset(
            chr(code)
            for code, glyph in cmap.items()
            if chr(code).isprintable() and metrics[glyph][0] == width
        )


def _wrap_mono(line: str, columns: int) -> Iterator[str]:
    """Breaks a line as `multi_cell` does: at the last space that fits, or
    inside a longer word."""
    start = 0
    while len(line) - start > columns:
        cut = line.rfind(" ", start, start + columns + 1)
        if cut >= start:
            yield line[start:cut]
            start = cut + 1
        else:
            yield line[start : start + columns]
            start += columns
    if start < len(line) or not line:
        yield line[start:]


def _draw_code_box(pdf: _ReportPDF, text: str) -> None:
    """Draws monospace text on a surface, one source line after the other.

    `multi_cell` measures a line again for each character, which is slow. A
    line of known characters is wrapped by count and drawn with `cell`.
    """
    p = pdf.palette
    pdf.set_font("Mono", "", 6.8)
    pdf._ink(p.fg)
    pdf._fill(p.surface)
    known = _mono_chars()
    columns = int((_CODE_W - 2 * _CODE_PAD) / pdf.get_string_width(" "))
    for line in _safe_text(text).expandtabs(4).split("\n"):
        if not known.issuperset(line):
            pdf.ensure_space(4.2)
            pdf.set_x(_CODE_X)
            pdf.multi_cell(
                _CODE_W,
                _CODE_LINE_H,
                line,
                fill=True,
                align="L",
                padding=(0.0, _CODE_PAD),
                new_x="LMARGIN",
                new_y="NEXT",
            )
            continue
        for part in _wrap_mono(line, columns):
            # A page break here keeps the header clear of the wider cell margin.
            pdf.ensure_space(4.2)
            pdf.set_x(_CODE_X)
            margin, pdf.c_margin = pdf.c_margin, _CODE_PAD
            pdf.cell(
                _CODE_W,
                _CODE_LINE_H,
                part,
                fill=True,
                new_x="LMARGIN",
                new_y="NEXT",
            )
            pdf.c_margin = margin


def _draw_questions(
    pdf: _ReportPDF,
    groups: dict[str, list[dict]],
    slots: dict[tuple[str, str], dict],
    selection: Selection,
) -> None:
    if not groups["question"]:
        return
    if not (selection.answers or selection.references):
        return
    answers_by_q: dict[str, list[dict]] = defaultdict(list)
    for (qid, _), slot in slots.items():
        answers_by_q[qid].append(slot)

    p = pdf.palette
    pdf.section_head("questions & answers", f"{len(groups['question'])} questions")

    for question in groups["question"]:
        pdf.ensure_space(16.0)
        qid = question["id"]
        tag = _one_line(question.get("tag"))
        heading = f"{qid} · {tag}" if tag else qid
        pdf.set_font("Sans", "B", 8.2)
        pdf._ink(p.fg)
        pdf.cell(_CONTENT_W, 4.5, heading, new_x="LMARGIN", new_y="NEXT")

        pdf.set_font("Sans", "", 7.6)
        pdf._ink(p.fg)
        pdf.set_x(_MARGIN)
        pdf.multi_cell(
            _CONTENT_W,
            3.8,
            _safe_text(question.get("question", "")),
            new_x="LMARGIN",
            new_y="NEXT",
        )

        if selection.references and question.get("reference"):
            pdf.set_font("Sans", "", 6.8)
            pdf._ink(p.muted)
            pdf.set_x(_MARGIN)
            pdf.cell(_CONTENT_W, 3.4, "reference:", new_x="LMARGIN", new_y="NEXT")
            _draw_code_box(pdf, question["reference"])

        for slot in answers_by_q.get(qid, []):
            pdf.ensure_space(10.0)
            pdf.ln(1.2)
            meta = [slot.get("model", "")]
            if "score" in slot:
                meta.append(f"score {_fmt(slot.get('score'))}")
            if "category" in slot and slot.get("category"):
                meta.append(str(slot["category"]))
            if slot.get("status"):
                meta.append(str(slot["status"]))
            if slot.get("truncated"):
                meta.append("truncated")
            if slot.get("disagreement"):
                meta.append("disagreement")
            if selection.timings and slot.get("tps") is not None:
                meta.append(f"{slot['tps']} t/s")
            pdf.set_font("Sans", "B", 7.2)
            pdf._ink(p.warn if slot.get("error") else p.fg)
            pdf.cell(_CONTENT_W, 3.8, " · ".join(meta), new_x="LMARGIN", new_y="NEXT")

            if slot.get("error"):
                pdf.set_font("Sans", "", 7.0)
                pdf._ink(p.warn)
                pdf.set_x(_MARGIN)
                pdf.multi_cell(
                    _CONTENT_W,
                    3.5,
                    _safe_text(f"error: {slot['error']}"),
                    new_x="LMARGIN",
                    new_y="NEXT",
                )
            for note in grade_notes(slot):
                pdf.set_font("Sans", "", 7.0)
                pdf._ink(p.muted)
                pdf.set_x(_MARGIN)
                pdf.multi_cell(
                    _CONTENT_W,
                    3.5,
                    _safe_text(note),
                    new_x="LMARGIN",
                    new_y="NEXT",
                )
            if slot.get("answer"):
                _draw_code_box(pdf, slot["answer"])

        pdf._draw(p.line)
        pdf.set_line_width(0.2)
        y = pdf.get_y() + 1.8
        pdf.line(_MARGIN, y, _PAGE_W - _MARGIN, y)
        pdf.set_y(y + 3.0)


def render_pdf(
    records: list[dict],
    selection: Selection,
    title: str,
    *,
    theme: Theme = "light",
) -> bytes:
    """Renders the filtered export records as a printable vector PDF."""
    if theme not in PALETTES:
        raise ValueError(f"Unknown PDF theme '{theme}'. Use 'light' or 'dark'.")
    palette = PALETTES[theme]
    groups = group_records(records)
    slots = merge_slots(groups)

    pdf = _ReportPDF(title, palette)
    pdf.add_page()

    # Title block
    pdf.set_font("Sans", "B", 16.0)
    pdf._ink(palette.fg)
    pdf.cell(_CONTENT_W, 8.0, _one_line(title), new_x="LMARGIN", new_y="NEXT")
    meta_parts = [f"judge: {j['model']}" for j in groups["judge"]]
    for run in groups["run"]:
        if run.get("finished_at"):
            meta_parts.append(_fmt_ts(run["finished_at"]))
    if meta_parts:
        pdf.set_font("Sans", "", 7.5)
        pdf._ink(palette.muted)
        pdf.cell(_CONTENT_W, 4.0, " · ".join(meta_parts), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3.0)

    summary_record = groups["summary"][0] if groups["summary"] else None
    ranked = (
        _rank_models(summary_record.get("models", []))
        if summary_record and "models" in summary_record
        else []
    )
    thresholds = (summary_record or {}).get("thresholds") or {}
    rec_model = ((summary_record or {}).get("recommendation") or {}).get("model")

    if summary_record:
        _draw_summary(pdf, summary_record, ranked)
    if ranked:
        _draw_models_table(pdf, ranked, rec_model)
        _draw_speed_vs_quality(pdf, ranked, rec_model)
    if ranked or slots:
        _draw_details(pdf, ranked, slots, thresholds)
    if selection.grades and slots:
        _draw_hardest_questions(
            pdf,
            groups,
            slots,
            ranked,
            float(thresholds.get("pass_min_score", 70)),
        )
    _draw_run_meta(pdf, groups)
    _draw_setup(pdf, groups)
    _draw_questions(pdf, groups, slots, selection)

    return bytes(pdf.output())
