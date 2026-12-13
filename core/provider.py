"""Provider interface for the models lmao talks to.

A provider lists models and generates text: a local Ollama, Ollama cloud or an
OpenAI-compatible API. The evaluation pipeline depends only on this interface.
What exists only for local runtimes (unloading, size on disk, memory) has a
safe default, so a remote provider implements just the two abstract methods.
"""

import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import contextmanager

from .settings import SCOPE_EXECUTION, default_of

DEFAULT_TIMEOUT_S = default_of(SCOPE_EXECUTION, "timeout_s")
# Models stay loaded between the calls of one phase and are unloaded explicitly.
KEEP_ALIVE = "10m"


def cancelled_result() -> dict:
    """The result of a call that was cut off because the run was stopped."""
    return {"success": False, "cancelled": True, "error": "Cancelled."}


# Neutral parameter name (see `core.project`) -> the option name that
# `Provider.generate` takes. Providers translate those they know.
_OPTION_NAMES = {
    "max_output_tokens": "num_predict",
    "context_length": "num_ctx",
}


def generate_options(params: dict) -> dict:
    """The `options` of `Provider.generate` for neutral parameters."""
    return {
        _OPTION_NAMES.get(name, name): value
        for name, value in params.items()
        if name != "think"
    }


def split_params(params: dict) -> tuple[bool | None, dict]:
    """Splits neutral params into `(think, options)` for `Provider.generate`."""
    return params.get("think"), generate_options(params)


class Provider(ABC):
    """Base class of every model provider."""

    # True if the provider silently cuts a prompt that does not fit the context
    # window (a local Ollama does). A remote API rejects such a prompt instead.
    truncates_prompts = False
    # Name of the engine behind the provider ("ollama"), or None.
    runtime_name: str | None = None

    @abstractmethod
    def get_models(self) -> list:
        """Lists the models the provider can serve.

        Returns:
            list: Model name strings. Empty if the provider is unreachable.
        """

    @abstractmethod
    def generate(
        self,
        model: str,
        prompt: str,
        system_prompt: str = "",
        format: str | dict | None = None,
        think: bool | None = None,
        options: dict | None = None,
        keep_alive: int | str = 0,
        timeout: int = DEFAULT_TIMEOUT_S,
    ) -> dict:
        """Generates a text response from a specific model.

        A failed call is reported in the result, never raised.

        Args:
            model (str): The name of the model to use.
            prompt (str): The user input prompt.
            system_prompt (str, optional): Instructions for the model's behavior.
            format (str | dict, optional): "json" or a JSON schema for structured
                output. Defaults to free text.
            think (bool, optional): Enables or disables the model's thinking mode.
                None leaves the model default.
            options (dict, optional): Model options, for example temperature,
                seed, num_ctx, num_predict.
            keep_alive (int | str, optional): How long a local model stays loaded
                after the call. Providers without loading ignore it.
            timeout (int, optional): Seconds to wait for the full response.

        Returns:
            dict: On success: success (True), response_text, done_reason ("length"
                when the token limit was hit), prompt_eval_count and metrics
                (total_time_sec, load_time_sec, eval_time_sec, tokens_generated,
                tokens_per_second). On failure: success (False) and error (str).
                A value the provider cannot measure is None, never an estimate:
                prompt_eval_count, eval_time_sec, tokens_generated and
                tokens_per_second.
        """

    def generate_stream(
        self,
        model: str,
        prompt: str,
        system_prompt: str = "",
        format: str | dict | None = None,
        think: bool | None = None,
        options: dict | None = None,
        keep_alive: int | str = 0,
        timeout: int = DEFAULT_TIMEOUT_S,
        on_token: Callable[[str], None] | None = None,
        cancel: threading.Event | None = None,
    ) -> dict:
        """Like `generate`, but reports the text while it is written.

        The default makes one ordinary call and hands the whole text to
        `on_token` at the end; a provider that can stream overrides it.

        Args:
            on_token (Callable, optional): Called with each piece of text.
            cancel (threading.Event, optional): When set, the call stops.

        Returns:
            dict: The result of `generate`; a call that was cut off by `cancel`
                is `cancelled_result()`.
        """
        if cancel is not None and cancel.is_set():
            return cancelled_result()
        result = self.generate(
            model,
            prompt,
            system_prompt=system_prompt,
            format=format,
            think=think,
            options=options,
            keep_alive=keep_alive,
            timeout=timeout,
        )
        if on_token is not None and result["success"] and result["response_text"]:
            on_token(result["response_text"])
        return result

    def unload(self, model: str) -> bool:
        """Frees the memory of a model. The default has nothing to free.

        Args:
            model (str): The name of the model to unload.

        Returns:
            bool: True if the model is not loaded any more.
        """
        return True

    def get_model_sizes(self) -> dict:
        """Returns the size on disk of every model, in bytes, by name.

        The default knows no sizes.
        """
        return {}

    def get_loaded(self, model: str) -> dict | None:
        """Reads the memory a loaded model takes.

        Returns:
            dict | None: size and size_vram in bytes, or None when the provider
                cannot tell (the default).
        """
        return None

    def get_model_info(self, model: str) -> dict:
        """Reads what the server tells about a loaded model.

        Returns:
            dict: Any of quantization (str), size_bytes and n_ctx (the context
                window the server runs the model with). The default knows none.
        """
        return {}

    def get_version(self) -> str | None:
        """Returns the version of the runtime behind the provider.

        The default knows none.
        """
        return None

    def warnings(self) -> list[str]:
        """Says what is wrong with the way the server was set up, for a run.

        The default has nothing to say.
        """
        return []


class ProviderResolver:
    """Maps a provider id from a project to its `Provider` instance."""

    def __init__(self, clients: dict[str, Provider]):
        self._clients = dict(clients)

    def get(self, provider_id: str) -> Provider:
        """Returns the provider for `provider_id`, or raises `KeyError`."""
        try:
            return self._clients[provider_id]
        except KeyError:
            raise KeyError(f"Unknown provider id: {provider_id!r}") from None

    @property
    def ids(self) -> tuple[str, ...]:
        """The provider ids this resolver knows."""
        return tuple(self._clients)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, ProviderResolver) and self._clients == other._clients


class UnloadFailed(RuntimeError):
    """Raised when a model that must make room for the next one stays in memory."""


@contextmanager
def loaded(provider: Provider, model: str):
    """Frees the model from its own provider when the block ends.

    After a normal end the unload is verified and tried once more: a model that
    stays in memory would skew the next one, so that ends the run (`UnloadFailed`).
    After an error the unload is a single try and the error stays the one that
    counts.
    """
    try:
        yield
    except BaseException:
        provider.unload(model)
        raise
    if not (provider.unload(model) or provider.unload(model)):
        raise UnloadFailed(f"Could not free the memory of '{model}'.")
