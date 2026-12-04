"""Single registry of all run parameters, execution limits and scoring thresholds.

Pure module: no I/O and no model calls. Every default value lives here so
`core.project`, `core.judge`, `core.scoring`, `core.provider` and the execution
pipeline never drift.
"""

from dataclasses import dataclass

SCOPE_CANDIDATE = "candidate"
SCOPE_JUDGE = "judge"
SCOPE_EXECUTION = "execution"
SCOPE_SCORING = "scoring"

DEFAULT_REFERENCE_ATTEMPTS = 2
DEFAULT_GRADE_ATTEMPTS = 3


@dataclass(frozen=True)
class Setting:
    """One configurable setting of a run or its scoring."""

    key: str
    scope: str
    type: str
    default: int | float | bool | None
    bounds: tuple[int | float | None, int | float | None] | None
    label: str
    description: str


@dataclass(frozen=True)
class ResolvedExecution:
    """Resolved execution limits for one run."""

    workers: int
    timeout_s: int
    reference_attempts: int
    grade_attempts: int


SETTINGS: tuple[Setting, ...] = (
    # --- candidate parameters -----------------------------------------------
    Setting(
        key="max_output_tokens",
        scope=SCOPE_CANDIDATE,
        type="int",
        default=1_000,
        bounds=(1, None),
        label="Max output tokens",
        description="Maximum tokens a candidate may generate per answer.",
    ),
    Setting(
        key="context_length",
        scope=SCOPE_CANDIDATE,
        type="int",
        default=None,
        bounds=(1, None),
        label="Context length",
        description="Context window size in tokens (model default when unset).",
    ),
    Setting(
        key="temperature",
        scope=SCOPE_CANDIDATE,
        type="float",
        default=None,
        bounds=(0, None),
        label="Temperature",
        description="Sampling temperature (model default when unset).",
    ),
    Setting(
        key="top_p",
        scope=SCOPE_CANDIDATE,
        type="float",
        default=None,
        bounds=(0, 1),
        label="Top-p",
        description="Nucleus sampling probability cutoff from 0 to 1.",
    ),
    Setting(
        key="top_k",
        scope=SCOPE_CANDIDATE,
        type="int",
        default=None,
        bounds=(0, None),
        label="Top-k",
        description="Maximum candidate tokens considered per step.",
    ),
    Setting(
        key="seed",
        scope=SCOPE_CANDIDATE,
        type="int",
        default=None,
        bounds=None,
        label="Seed",
        description="Random seed for reproducible sampling.",
    ),
    Setting(
        key="think",
        scope=SCOPE_CANDIDATE,
        type="bool",
        default=False,
        bounds=None,
        label="Thinking",
        description="Enable reasoning/thinking output before the final answer.",
    ),
    # --- judge parameters ---------------------------------------------------
    Setting(
        key="temperature",
        scope=SCOPE_JUDGE,
        type="float",
        default=0,
        bounds=(0, None),
        label="Judge temperature",
        description="Sampling temperature for judge calls.",
    ),
    Setting(
        key="seed",
        scope=SCOPE_JUDGE,
        type="int",
        default=42,
        bounds=None,
        label="Judge seed",
        description="Base random seed for judge calls (incremented on retries).",
    ),
    Setting(
        key="context_length",
        scope=SCOPE_JUDGE,
        type="int",
        default=8_192,
        bounds=(1, None),
        label="Judge context length",
        description="Context window size in tokens for judge calls.",
    ),
    Setting(
        key="max_output_tokens",
        scope=SCOPE_JUDGE,
        type="int",
        default=1_000,
        bounds=(1, None),
        label="Judge max output tokens",
        description="Maximum tokens the judge may generate per call.",
    ),
    Setting(
        key="top_p",
        scope=SCOPE_JUDGE,
        type="float",
        default=None,
        bounds=(0, 1),
        label="Judge top-p",
        description="Nucleus sampling cutoff for judge calls.",
    ),
    Setting(
        key="top_k",
        scope=SCOPE_JUDGE,
        type="int",
        default=None,
        bounds=(0, None),
        label="Judge top-k",
        description="Maximum tokens considered per step for judge calls.",
    ),
    Setting(
        key="think",
        scope=SCOPE_JUDGE,
        type="bool",
        default=False,
        bounds=None,
        label="Judge thinking",
        description="Enable reasoning/thinking output for judge calls.",
    ),
    # --- execution ----------------------------------------------------------
    Setting(
        key="workers",
        scope=SCOPE_EXECUTION,
        type="int",
        default=4,
        bounds=(1, None),
        label="Cloud workers",
        description="Parallel judge calls in cloud mode (local mode is sequential).",
    ),
    Setting(
        key="timeout_s",
        scope=SCOPE_EXECUTION,
        type="int",
        default=600,
        bounds=(1, None),
        label="Call timeout (s)",
        description="Seconds to wait for a single model call before timing out.",
    ),
    Setting(
        key="retries",
        scope=SCOPE_EXECUTION,
        type="int",
        default=None,
        bounds=(0, None),
        label="Judge retries",
        description=(
            "Extra attempts after the first for judge calls "
            "(unset: 1 for references, 2 for grading)."
        ),
    ),
    # --- scoring ------------------------------------------------------------
    Setting(
        key="pass_min_score",
        scope=SCOPE_SCORING,
        type="int",
        default=70,
        bounds=(0, 100),
        label="Pass minimum score",
        description="Minimum score (0-100) counted as a pass.",
    ),
    Setting(
        key="critical_below",
        scope=SCOPE_SCORING,
        type="int",
        default=40,
        bounds=(0, 100),
        label="Critical fail below",
        description="Scores below this threshold count as critical failures.",
    ),
    Setting(
        key="pass_rate",
        scope=SCOPE_SCORING,
        type="float",
        default=0.7,
        bounds=(0, 1),
        label="Pass rate threshold",
        description="Minimum pass rate required for speed-based recommendation.",
    ),
    Setting(
        key="min_questions",
        scope=SCOPE_SCORING,
        type="int",
        default=5,
        bounds=(1, None),
        label="Minimum questions",
        description="Minimum graded questions required for high-confidence recommendation.",
    ),
)

_BY_SCOPE_KEY: dict[tuple[str, str], Setting] = {
    (setting.scope, setting.key): setting for setting in SETTINGS
}


def get_setting(scope: str, key: str) -> Setting:
    """Returns the `Setting` metadata for `(scope, key)`."""
    return _BY_SCOPE_KEY[(scope, key)]


def default_of(scope: str, key: str):
    """Returns the registered default value for `(scope, key)`."""
    return _BY_SCOPE_KEY[(scope, key)].default


def scope_defaults(scope: str) -> dict:
    """Returns `{key: default}` for every setting in `scope` with a non-None default."""
    return {
        setting.key: setting.default
        for setting in SETTINGS
        if setting.scope == scope and setting.default is not None
    }


def param_specs() -> dict[str, Setting]:
    """Returns `{key: Setting}` for all neutral generation parameters."""
    specs: dict[str, Setting] = {}
    for setting in SETTINGS:
        if setting.scope in (SCOPE_CANDIDATE, SCOPE_JUDGE) and setting.key not in specs:
            specs[setting.key] = setting
    return specs


def resolve_execution(execution=None) -> ResolvedExecution:
    """Resolves `Execution` fields against registry defaults."""
    workers = getattr(execution, "workers", None)
    timeout_s = getattr(execution, "timeout_s", None)
    retries = getattr(execution, "retries", None)
    clamped_retries = max(0, retries) if retries is not None else None
    return ResolvedExecution(
        workers=max(
            1,
            workers if workers is not None else default_of(SCOPE_EXECUTION, "workers"),
        ),
        timeout_s=max(
            1,
            timeout_s
            if timeout_s is not None
            else default_of(SCOPE_EXECUTION, "timeout_s"),
        ),
        reference_attempts=(
            1 + clamped_retries
            if clamped_retries is not None
            else DEFAULT_REFERENCE_ATTEMPTS
        ),
        grade_attempts=(
            1 + clamped_retries
            if clamped_retries is not None
            else DEFAULT_GRADE_ATTEMPTS
        ),
    )


# Settings of the server, not of a run: they live on the settings screen.
SERVER_LEVEL = frozenset({(SCOPE_EXECUTION, "workers"), (SCOPE_EXECUTION, "timeout_s")})


def describe() -> list[dict]:
    """The registry as plain data for the UI.

    Returns:
        list[dict]: Every setting with scope, key, type, default, bounds (a
            list, or None), label, description and level ("server" for the
            values of the settings screen, "run" for the parameters of a run).
    """
    return [
        {
            "scope": setting.scope,
            "key": setting.key,
            "type": setting.type,
            "default": setting.default,
            "bounds": list(setting.bounds) if setting.bounds else None,
            "label": setting.label,
            "description": setting.description,
            "level": "server"
            if (setting.scope, setting.key) in SERVER_LEVEL
            else "run",
        }
        for setting in SETTINGS
    ]
