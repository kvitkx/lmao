"""OpenAI-compatible API client module.

Implements the provider interface for servers that speak the OpenAI chat
completions API: OpenAI, OpenRouter, vLLM, LM Studio, llama.cpp and others. A
remote API has nothing to load or unload and reports no sizes, so only the
listing and the generation methods are implemented. The wall time of a call
includes the network and the queue, so it says nothing about the model: the
decode speed is known only when the server reports it (`timings` of llama.cpp).
"""

import json
import threading
import time
from collections.abc import Callable

import requests
import structlog

from .provider import DEFAULT_TIMEOUT_S, Provider, cancelled_result
from .transport import refuse_redirect

_log = structlog.stdlib.get_logger(__name__)

MODELS_TIMEOUT_SEC = 10
# A parameter the server rejects is fixed and the request is sent again, at
# most this many times: max_tokens, response_format and stream_options each
# need one fix at most.
MAX_ADJUSTMENTS = 3
ERROR_TEXT_LIMIT = 300
INCOMPLETE_STREAM = "The stream ended before the model finished."

# Ollama option -> chat completions parameter. Other options (num_ctx, ...) have
# no counterpart and are dropped.
_OPTION_PARAMS = {
    "temperature": "temperature",
    "seed": "seed",
    "num_predict": "max_tokens",
}


class IncompleteStream(RuntimeError):
    """A stream that ended with neither [DONE] nor a finish reason."""


def _error_message(response) -> str:
    """The message of an error reply: the API's own text, or the raw body."""
    try:
        message = response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = response.text
    return str(message)[:ERROR_TEXT_LIMIT]


class RejectedRequest(requests.HTTPError):
    """An error status from the server.

    Attributes:
        body (dict): The `error` object of the reply; empty when it has none.
    """

    def __init__(self, message: str, response, body: dict):
        super().__init__(message, response=response)
        self.body = body


def rejection(response) -> RejectedRequest:
    """The error for a reply with an error status. Closes the reply."""
    message = _error_message(response)
    try:
        body = response.json()["error"]
    except (ValueError, KeyError, TypeError):
        body = None
    status = response.status_code
    response.close()
    return RejectedRequest(
        f"{status}: {message}", response, body if isinstance(body, dict) else {}
    )


def whole_number(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _object(data: dict, key: str) -> dict:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _decode_rate(timings: dict) -> float | None:
    """Tokens per second of the decode phase alone, from the `timings` of a
    llama.cpp reply. A reply of one token reports 0.0: that is no measurement."""
    count = whole_number(timings.get("predicted_n"))
    rate = timings.get("predicted_per_second")
    if (
        count is None
        or count < 2
        or isinstance(rate, bool)
        or not isinstance(rate, (int, float))
        or rate <= 0
    ):
        return None
    return round(rate, 2)


def _result(text: str, finish, usage: dict, timings: dict, elapsed: float) -> dict:
    """Turns a finished reply, whole or streamed, into the result of generate().

    What the server did not report is None, never an estimate.
    """
    return {
        "success": True,
        "response_text": text,
        "done_reason": finish or "stop",
        "prompt_eval_count": whole_number(usage.get("prompt_tokens")),
        "metrics": {
            "total_time_sec": round(elapsed, 2),
            "load_time_sec": 0,
            # The API does not split prompt and generation time, and the whole
            # call includes the network: there is no eval time to report.
            "eval_time_sec": None,
            "tokens_generated": whole_number(usage.get("completion_tokens")),
            "tokens_per_second": _decode_rate(timings),
        },
    }


class _EventReader:
    """Gathers server-sent events from lines: `data:` lines are joined and a
    blank line ends the event. Comments and the other fields are ignored."""

    def __init__(self) -> None:
        self._data: list[str] = []

    def feed(self, raw: bytes | str) -> str | None:
        """Takes one line; returns the data of the event that this line ends."""
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        if line:
            field, _, value = line.partition(":")
            if field == "data":
                self._data.append(value.removeprefix(" "))
            return None
        if not self._data:
            return None
        event = "\n".join(self._data)
        self._data = []
        return event


class OpenAIClient(Provider):
    """Client for an OpenAI-compatible chat completions API.

    Attributes:
        base_url (str): API root without a trailing slash, for example
            https://api.openai.com/v1.
        api_key (str): Sent as a Bearer token unless empty (a local server may
            need none). Never printed or logged.
        json_schema (bool): False once the server rejected a JSON schema, so
            later calls ask for a plain JSON object right away.
    """

    def __init__(self, base_url: str, api_key: str):
        """Initializes the client.

        Args:
            base_url (str): API root, for example https://api.openai.com/v1.
            api_key (str): The API key.
        """
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.json_schema = True
        self.last_error = ""

    def __repr__(self) -> str:
        return f"OpenAIClient(base_url={self.base_url!r}, api_key='***')"

    @property
    def chat_url(self) -> str:
        return f"{self.base_url}/chat/completions"

    @property
    def models_url(self) -> str:
        return f"{self.base_url}/models"

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def _redact(self, text: str) -> str:
        """Hides the API key in text that is shown to the user or stored."""
        return text.replace(self.api_key, "***") if self.api_key else text

    def _failure(self, error: Exception) -> dict:
        """The result of a call that failed. A subclass can add what it knows."""
        return {"success": False, "error": self._redact(str(error))}

    def get_models(self) -> list:
        """Retrieves the ids of the models the API serves.

        Returns:
            list: A list of model id strings. Empty on any error.
        """
        self.last_error = ""
        try:
            response = requests.get(
                self.models_url,
                headers=self._headers(),
                timeout=MODELS_TIMEOUT_SEC,
                allow_redirects=False,
            )
            refuse_redirect(response)
            response.raise_for_status()
            return [model["id"] for model in response.json().get("data", [])]
        except Exception as e:
            # Only the type: the text of an exception is not ours to trust.
            status = getattr(getattr(e, "response", None), "status_code", None)
            self.last_error = f"HTTP {status}" if status else type(e).__name__
            _log.warning("fetch_models_failed", error_type=type(e).__name__)
            return []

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
        """Generates a text response with a chat completion.

        `temperature`, `seed` and `num_predict` (sent as `max_tokens`) are
        passed on. `think`, `keep_alive` and the other options have no
        counterpart and are ignored. A JSON schema becomes a strict
        `json_schema` response format; if the server rejects it, the client
        falls back to a plain JSON object. The speed is known only when the
        server reports it; the token counts only when it sends `usage`.

        Returns:
            dict: See `Provider.generate`.
        """
        _, payload = self.build_request(
            model, prompt, system_prompt, format, think, options, keep_alive
        )

        try:
            started = time.monotonic()
            data = self._post_chat(payload, timeout)
            elapsed = time.monotonic() - started
            choice = (data.get("choices") or [{}])[0]
            text = (choice.get("message") or {}).get("content") or ""
            return _result(
                text,
                choice.get("finish_reason"),
                _object(data, "usage"),
                _object(data, "timings"),
                elapsed,
            )
        except Exception as e:
            return self._failure(e)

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
        """Generates a text response and reports it piece by piece.

        The reply is read as server-sent events. A rejected parameter is fixed
        and sent again only before the first byte of the stream. The stream is
        complete with `[DONE]` or a finish reason; with neither it is a failure.
        Only `content` is text: `reasoning_content` is never read. `cancel` is
        checked before every line; when it is set the connection is closed.

        Args:
            on_token (Callable, optional): Called with each piece of text.
            cancel (threading.Event, optional): Stops the call when set.
            timeout (int, optional): Seconds for the whole answer.

        Returns:
            dict: The result of `generate`, or `cancelled_result()`.
        """
        _, payload = self.build_request(
            model, prompt, system_prompt, format, think, options, keep_alive, True
        )
        started = time.monotonic()
        deadline = started + timeout
        parts: list[str] = []
        finish = None
        usage: dict = {}
        timings: dict = {}
        done = False

        try:
            with self._send(payload, timeout, stream=True) as response:
                events = _EventReader()
                # chunk_size=None: hand over data as it arrives, not in blocks.
                for line in response.iter_lines(chunk_size=None):
                    if cancel is not None and cancel.is_set():
                        return cancelled_result()
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"No complete answer within {timeout} s.")
                    data = events.feed(line)
                    if data is None:
                        continue
                    if data == "[DONE]":
                        done = True
                        break
                    chunk = json.loads(data)
                    error = chunk.get("error")
                    if error:
                        message = (
                            error.get("message") if isinstance(error, dict) else error
                        )
                        raise RuntimeError(str(message)[:ERROR_TEXT_LIMIT])
                    for choice in chunk.get("choices") or []:
                        text = (choice.get("delta") or {}).get("content")
                        if text:
                            parts.append(text)
                            if on_token is not None:
                                on_token(text)
                        finish = choice.get("finish_reason") or finish
                    usage = _object(chunk, "usage") or usage
                    timings = _object(chunk, "timings") or timings
            if not done and finish is None:
                raise IncompleteStream(INCOMPLETE_STREAM)
            return _result(
                "".join(parts), finish, usage, timings, time.monotonic() - started
            )
        except Exception as e:
            return self._failure(e)

    def build_request(
        self,
        model: str,
        prompt: str,
        system_prompt: str = "",
        format: str | dict | None = None,
        think: bool | None = None,
        options: dict | None = None,
        keep_alive: int | str = 0,
        stream: bool = False,
    ) -> tuple[str, dict]:
        """Builds the request `generate` sends: the URL and the JSON body.

        `think` and `keep_alive` have no counterpart here and are ignored.
        """
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {"model": model, "messages": messages}
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}

        response_format = self._response_format(format)
        if response_format:
            payload["response_format"] = response_format

        for option, param in _OPTION_PARAMS.items():
            if option in (options or {}):
                payload[param] = options[option]
        return self.chat_url, payload

    def _response_format(self, format: str | dict | None) -> dict | None:
        if format is None:
            return None
        if isinstance(format, dict) and self.json_schema:
            return {
                "type": "json_schema",
                "json_schema": {"name": "response", "strict": True, "schema": format},
            }
        return {"type": "json_object"}

    def _post_chat(self, payload: dict, timeout: int) -> dict:
        """Posts the request, fixing parameters the server rejects."""
        response = self._send(payload, timeout, stream=False)
        try:
            return response.json()
        finally:
            response.close()

    def _send(self, payload: dict, timeout: int, stream: bool) -> requests.Response:
        """Posts the request, fixing parameters the server rejects.

        A rejection comes before the first byte of a stream, so a stream is
        never sent again once it has started.

        Returns:
            requests.Response: A successful reply; an open one for a stream, which
                the caller closes.

        Raises:
            requests.HTTPError: For an error status that cannot be fixed.
        """
        for attempt in range(MAX_ADJUSTMENTS + 1):
            response = requests.post(
                self.chat_url,
                headers=self._headers(),
                json=payload,
                timeout=timeout,
                stream=stream,
                allow_redirects=False,
            )
            refuse_redirect(response)
            if response.status_code == 400 and attempt < MAX_ADJUSTMENTS:
                fixed = self._adjust(payload, _error_message(response))
                if fixed is not None:
                    response.close()
                    payload = fixed
                    continue
            break

        if not response.ok:
            raise rejection(response)
        return response

    def _adjust(self, payload: dict, message: str) -> dict | None:
        """Fixes a request the server rejected, or returns None if it cannot.

        Known differences between servers: newer OpenAI models want
        `max_completion_tokens` instead of `max_tokens`, not every model or
        server accepts a JSON schema, and some do not know `stream_options`.
        """
        text = message.lower()

        if "max_completion_tokens" in text and "max_tokens" in payload:
            fixed = {k: v for k, v in payload.items() if k != "max_tokens"}
            fixed["max_completion_tokens"] = payload["max_tokens"]
            return fixed

        if "stream_options" in text and "stream_options" in payload:
            return {k: v for k, v in payload.items() if k != "stream_options"}

        is_schema = payload.get("response_format", {}).get("type") == "json_schema"
        if is_schema and ("response_format" in text or "json_schema" in text):
            self.json_schema = False
            return {**payload, "response_format": {"type": "json_object"}}

        return None
