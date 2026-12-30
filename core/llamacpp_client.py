"""llama.cpp server client module (router mode).

The server keeps the models of a directory and loads them on request
(`--models-dir`, `--no-models-autoload`, `--models-max 1`). Chat goes through its
OpenAI-compatible API, so everything but the router is inherited from
`OpenAIClient`. The base URL is the root of the server, not `/v1`.

What differs from a plain OpenAI-compatible API:

- A model is loaded explicitly before its call, and the wait is booked as the
  `load_time_sec` of that call, so `time_sec` (total minus load) stays
  comparable with a local Ollama.
- `context_length` is a launch argument of the server, never a request parameter.
- The prompt cache is off for every request: a cached prompt would make the
  later answers look faster than the first.
- A prompt that does not fit the window is reported as `overflow`.
"""

import threading
import time
from collections.abc import Callable

import requests
import structlog

from .openai_client import (
    MODELS_TIMEOUT_SEC,
    OpenAIClient,
    RejectedRequest,
    rejection,
    whole_number,
)
from .provider import DEFAULT_TIMEOUT_S, cancelled_result
from .transport import refuse_redirect

_log = structlog.stdlib.get_logger(__name__)

LOAD_POLL_SEC = 0.5
UNLOAD_WAIT_SEC = 30
OVERFLOW_ERROR_TYPE = "exceed_context_size_error"

STATE_LOADED = "loaded"
STATE_LOADING = "loading"
STATE_UNLOADED = "unloaded"
STATE_FAILED = "failed"


class LlamaCppProvider(OpenAIClient):
    """Client for a llama.cpp server in router mode.

    Attributes:
        base_url (str): The root of the server, without a trailing slash.
        api_key (str): Sent as a Bearer token unless empty (`--api-key`).
    """

    runtime_name = "llama.cpp"

    @property
    def chat_url(self) -> str:
        return f"{self.base_url}/v1/chat/completions"

    @property
    def models_url(self) -> str:
        return f"{self.base_url}/models"

    def build_request(self, *args, **kwargs) -> tuple[str, dict]:
        """Builds the request of `OpenAIClient` with the prompt cache turned off."""
        url, payload = super().build_request(*args, **kwargs)
        payload["cache_prompt"] = False
        return url, payload

    def _failure(self, error: Exception) -> dict:
        result = super()._failure(error)
        body = error.body if isinstance(error, RejectedRequest) else {}
        if body.get("type") == OVERFLOW_ERROR_TYPE:
            result["overflow"] = {
                "prompt_tokens": whole_number(body.get("n_prompt_tokens")),
                "context": whole_number(body.get("n_ctx")),
            }
        return result

    # --- the router ---------------------------------------------------------

    def _get(self, path: str) -> dict:
        response = requests.get(
            f"{self.base_url}{path}",
            headers=self._headers(),
            timeout=MODELS_TIMEOUT_SEC,
            allow_redirects=False,
        )
        refuse_redirect(response)
        if not response.ok:
            raise rejection(response)
        data = response.json()
        return data if isinstance(data, dict) else {}

    def _command(self, path: str, model: str) -> None:
        response = requests.post(
            f"{self.base_url}{path}",
            json={"model": model},
            headers=self._headers(),
            timeout=MODELS_TIMEOUT_SEC,
            allow_redirects=False,
        )
        refuse_redirect(response)
        if not response.ok:
            raise rejection(response)
        body = response.json()
        if not (isinstance(body, dict) and body.get("success") is True):
            raise RuntimeError("The server did not accept the request.")

    def _state_of(self, model: str) -> str | None:
        """`status.value` of a model in the router list, or None if it is not
        listed. Only this field is read: the arguments of the instance are not."""
        for entry in self._get("/models").get("data") or []:
            if isinstance(entry, dict) and entry.get("id") == model:
                status = entry.get("status")
                value = status.get("value") if isinstance(status, dict) else None
                return value if isinstance(value, str) else None
        return None

    def _await_state(
        self,
        model: str,
        want: str,
        timeout: float,
        cancel: threading.Event | None = None,
    ) -> bool:
        """Polls the router until the model is in the wanted state.

        Returns:
            bool: True when it is; False when `cancel` was set first.

        Raises:
            RuntimeError: If the server reports that the load failed.
            TimeoutError: If the state is not reached within `timeout` seconds.
        """
        deadline = time.monotonic() + timeout
        while True:
            if cancel is not None and cancel.is_set():
                return False
            state = self._state_of(model)
            if state == want:
                return True
            if state == STATE_FAILED:
                if want == STATE_LOADED:
                    raise RuntimeError("The server failed to load the model.")
                return True
            if time.monotonic() > deadline:
                raise TimeoutError(f"The model is not {want} after {timeout} s.")
            time.sleep(LOAD_POLL_SEC)

    def _ensure_loaded(
        self, model: str, timeout: float, cancel: threading.Event | None
    ) -> float | None:
        """Loads the model unless it is loaded or loading.

        Returns:
            float | None: Seconds spent waiting for the load (0 when nothing was
                loaded), or None when `cancel` was set first.
        """
        state = self._state_of(model)
        if state == STATE_LOADED:
            return 0.0
        started = time.monotonic()
        if state != STATE_LOADING:
            self._command("/models/load", model)
        if not self._await_state(model, STATE_LOADED, timeout, cancel):
            return None
        return time.monotonic() - started

    def _after_load(
        self,
        model: str,
        timeout: int,
        cancel: threading.Event | None,
        call: Callable[[int], dict],
    ) -> dict:
        """Loads the model, runs `call` with the time that is left and books the
        wait on its result as load time."""
        try:
            waited = self._ensure_loaded(model, timeout, cancel)
        except Exception as e:
            return self._failure(e)
        if waited is None:
            return cancelled_result()
        result = call(max(1, timeout - int(waited)))
        if result["success"] and waited > 0:
            metrics = result["metrics"]
            metrics["load_time_sec"] = round(waited, 2)
            metrics["total_time_sec"] = round(metrics["total_time_sec"] + waited, 2)
        return result

    # --- the provider interface ---------------------------------------------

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
        """Generates a text response, loading the model first if it is not loaded.

        `timeout` covers the load and the answer together.

        Returns:
            dict: See `Provider.generate`. A prompt that does not fit the context
                window of the server adds `overflow` (prompt_tokens, context).
        """
        parent = super()
        return self._after_load(
            model,
            timeout,
            None,
            lambda remaining: parent.generate(
                model,
                prompt,
                system_prompt,
                format,
                think,
                options,
                keep_alive,
                remaining,
            ),
        )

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
        """Like `generate`, reporting the text while it is written. A stop during
        the load cancels the call too."""
        parent = super()
        return self._after_load(
            model,
            timeout,
            cancel,
            lambda remaining: parent.generate_stream(
                model,
                prompt,
                system_prompt,
                format,
                think,
                options,
                keep_alive,
                remaining,
                on_token=on_token,
                cancel=cancel,
            ),
        )

    def unload(self, model: str) -> bool:
        """Frees the memory of a model and waits until the router says so.

        Returns:
            bool: True if the model is not loaded any more.
        """
        try:
            if self._state_of(model) in (None, STATE_UNLOADED, STATE_FAILED):
                return True
            self._command("/models/unload", model)
            return self._await_state(model, STATE_UNLOADED, UNLOAD_WAIT_SEC)
        except Exception as e:
            _log.warning("unload_failed", model=model, error=self._redact(str(e)))
            return False

    def get_model_sizes(self) -> dict:
        """The size of every loaded model, in bytes, by id.

        The router reports a size only while a model is loaded.
        """
        try:
            entries = self._get("/models").get("data") or []
        except Exception as e:
            _log.warning("fetch_model_sizes_failed", error_type=type(e).__name__)
            return {}
        sizes = {}
        for entry in entries:
            meta = entry.get("meta") if isinstance(entry, dict) else None
            size = whole_number(meta.get("size")) if isinstance(meta, dict) else None
            if size:
                sizes[entry.get("id")] = size
        return sizes

    def get_model_info(self, model: str) -> dict:
        """The quantization, the size and the context window of a loaded model.

        The router reports a `meta` only while a model is loaded. `n_ctx` is the
        window the server runs it with, not the training context.
        """
        try:
            entries = self._get("/models").get("data") or []
        except Exception as e:
            _log.warning(
                "read_model_info_failed", model=model, error_type=type(e).__name__
            )
            return {}
        meta = next(
            (
                entry.get("meta")
                for entry in entries
                if isinstance(entry, dict) and entry.get("id") == model
            ),
            None,
        )
        if not isinstance(meta, dict):
            return {}
        quantization = meta.get("ftype")
        return {
            "quantization": quantization if isinstance(quantization, str) else None,
            "size_bytes": whole_number(meta.get("size")),
            "n_ctx": whole_number(meta.get("n_ctx")),
        }

    def _props(self) -> dict:
        try:
            return self._get("/props")
        except Exception as e:
            _log.warning("read_server_properties_failed", error_type=type(e).__name__)
            return {}

    def get_version(self) -> str | None:
        """The build of the server, for example `b12977-1579b0254`."""
        build = self._props().get("build_info")
        return build if isinstance(build, str) else None

    def warnings(self) -> list[str]:
        """What is wrong with how the router was started: a run needs one model
        in memory at a time, loaded by this provider and by nothing else."""
        props = self._props()
        found = []
        if props.get("models_autoload") is True:
            found.append(
                "the server loads models by itself: start it with --no-models-autoload"
            )
        instances = whole_number(props.get("max_instances"))
        if instances is not None and instances > 1:
            found.append(
                f"the server keeps {instances} models in memory: "
                "start it with --models-max 1"
            )
        return found
