"""One logging pipeline for structlog, stdlib and Gunicorn records.

Every record ends in one stderr handler of the root logger, so redaction and
the output format (`LMAO_LOG_FORMAT`: "text" or "json") are decided once.
"""

import logging
import os
import re
import sys
from collections.abc import Mapping

import structlog

FORMAT_ENV = "LMAO_LOG_FORMAT"
MASK = "***"
OMITTED = "[omitted]"

_GUNICORN_LOGGERS = ("gunicorn.error", "gunicorn.access")
# These report every font table they subset at INFO.
_NOISY_LOGGERS = ("fontTools", "fpdf")
_ACCESS_FIELDS = ("method", "path", "status", "duration_ms")

# Anchored at the end, so that `output_tokens` and the like stay readable.
_SECRET_KEY = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|authorization|token|secret(?:[_-]\w+)?|password)$|^lmao_secret_",
    re.IGNORECASE,
)
_BODY_KEYS = frozenset(
    {
        "answer",
        "body",
        "messages",
        "payload",
        "prompt",
        "question",
        "reference",
        "response",
        "response_text",
        "system_prompt",
    }
)
_SECRET_PATTERNS = (
    # name=value and "name": "value", with an optional auth scheme.
    (
        re.compile(
            r"((?:api[_-]?key|authorization|token|secret(?:_\w+)?|password)"
            r"""["']?\s*[=:]\s*["']?)(?:(?:bearer|basic)\s+)?[^\s"'&,;}]+""",
            re.IGNORECASE,
        ),
        rf"\1{MASK}",
    ),
    (re.compile(r"\bbearer\s+[\w.~+/=-]+", re.IGNORECASE), f"Bearer {MASK}"),
    (re.compile(r"\bsk-[\w-]{8,}"), MASK),
    # Credentials in a URL.
    (re.compile(r"://[^/\s@]+@"), f"://{MASK}@"),
)


def _mask(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _scrub(key: str, value: object) -> object:
    if _SECRET_KEY.search(key):
        return MASK
    if key.lower() in _BODY_KEYS:
        return OMITTED
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _mask(value)
    if isinstance(value, Mapping):
        return {str(k): _scrub(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub("", item) for item in value]
    # A renderer would call repr() after this processor, unmasked.
    return _mask(repr(value))


def redact(logger: object, method_name: str, event_dict: dict) -> dict:
    """structlog processor: masks secrets and drops prompt and answer bodies."""
    return {key: _scrub(key, value) for key, value in event_dict.items()}


class AccessFilter(logging.Filter):
    """Drops noisy healthy requests and names the fields of the others.

    Gunicorn passes its access atoms as the arguments of the record. The query
    string, referrer and user agent are left out on purpose.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        atoms = record.args
        if not isinstance(atoms, Mapping):
            return True
        path = atoms.get("U")
        status = str(atoms.get("s"))
        if path == "/health" and status.startswith("2"):
            return False
        if (
            isinstance(path, str)
            and path.startswith("/static/")
            and status[:1] in ("2", "3")
        ):
            return False
        record.msg, record.args = "request", None
        record.method = atoms.get("m")
        record.path = atoms.get("U")
        record.status = int(status) if status.isdigit() else status
        record.duration_ms = atoms.get("M")
        return True


class _StderrHandler(logging.StreamHandler):
    """Follows `sys.stderr` when it is replaced, instead of keeping the first."""

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, value) -> None:
        pass


# Module-level, so that configuring twice does not add a second filter.
_ACCESS_FILTER = AccessFilter()


def configure_logging() -> None:
    """Sends structlog, stdlib and Gunicorn records to one stderr handler.

    Safe to call again: it replaces its own handler and leaves others alone.

    Raises:
        ValueError: If `LMAO_LOG_FORMAT` is neither "text" nor "json".
    """
    log_format = os.environ.get(FORMAT_ENV, "").strip().lower() or "text"
    if log_format not in ("text", "json"):
        raise ValueError(f"{FORMAT_ENV} must be 'text' or 'json'.")

    shared = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="timestamp"),
    ]
    renderer = (
        structlog.processors.JSONRenderer()
        if log_format == "json"
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[*shared, structlog.stdlib.ExtraAdder(_ACCESS_FIELDS)],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.StackInfoRenderer(),
            # Before redact: a traceback is text that can hold a secret.
            structlog.processors.format_exc_info,
            redact,
            renderer,
        ],
    )
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )

    handler = _StderrHandler()
    handler.setFormatter(formatter)
    handler.set_name("lmao")
    root = logging.getLogger()
    for old in [h for h in root.handlers if h.get_name() == "lmao"]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    for name in _GUNICORN_LOGGERS:
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    logging.getLogger("gunicorn.access").addFilter(_ACCESS_FILTER)
