"""The providers of this server and their keys.

Two JSON files in the data directory, both readable by the owner only:

- providers.json: where the servers are (id, kind, URL, name, prices) and what
  the user confirmed. No key.
- secrets.json: the API keys, by provider id.

A key comes from the environment variable LMAO_SECRET_<ID> when it is set, else
from LMAO_SECRETS_DIR, else from secrets.json. Nothing returns a key:
`Registry.client` hands it to the
client that sends it.

Two providers can come from the environment: `local` (OLLAMA_BASE_URL) and
`llamacpp` (LLAMACPP_BASE_URL). Their URL is the environment's until the user
saves another one; that, a name and a lane are kept in providers.json and can
be dropped to return to the environment. Such a provider cannot be removed
here. Without the variable there is no provider: nothing is assumed.

`Registry.client` is the only place that builds a client. It refuses what the
user has not confirmed, so no request of any kind goes out:

- a destination on the network (`url`), bound to the exact URL;
- the cloud models of an Ollama provider (`cloud`), bound to the URL of that
  Ollama: its prompts leave this machine although its URL does not say so.
"""

import os
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from . import fields
from .errors import ValidationError
from .jsonfile import read_json, write_private_json
from .kinds import EXCLUSIVE, PARALLEL, PROVIDER_KINDS, is_cloud_model
from .llamacpp_client import LlamaCppProvider
from .locality import NETWORK, SOURCE_ENV, SOURCE_USER, locate
from .ollama_client import OllamaClient
from .openai_client import OpenAIClient
from .project import SECRET_PREFIX
from .provider import Provider, ProviderResolver
from .secrets import read_mounted

PROVIDERS_FILE = "providers.json"
SECRETS_FILE = "secrets.json"
ID_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
MAX_LABEL_LENGTH = 80

SECRET_ENV = "env"
SECRET_DIR = "secrets_dir"
SECRET_FILE = "file"

CONFIRM_URL = "url"
CONFIRM_CLOUD = "cloud"
# Where the prompts of a cloud model go when a local Ollama forwards them.
CLOUD_URL = "https://ollama.com"

# The providers the environment can supply: id -> (kind, variable).
SEEDS = {
    "local": ("ollama", "OLLAMA_BASE_URL"),
    "llamacpp": ("llama_cpp", "LLAMACPP_BASE_URL"),
}

# Why a change is refused. The texts of the URL, key and price fields are the
# ones of the old connection.
ERROR_TEXTS = {
    **fields.ERROR_TEXTS,
    "id_invalid": (
        "Field 'id' must be 1 to 32 characters: lowercase letters, digits and "
        "'_', starting with a letter."
    ),
    "id_taken": "A provider with this id already exists.",
    "kind_unknown": f"Field 'kind' must be one of: {', '.join(PROVIDER_KINDS)}.",
    "kind_taken": "This kind of provider can be connected only once.",
    "label_invalid": (
        f"Field 'label' must be a name of up to {MAX_LABEL_LENGTH} characters."
    ),
    "not_found": "Provider not found.",
    "locked": "This provider comes from the environment: it cannot be removed here.",
    "locked_field": (
        "This provider comes from the environment: its prices cannot be set."
    ),
    "lane_invalid": "Field 'lane' must be 'exclusive' or 'parallel'.",
    "key_from_env": (
        "The key of this provider comes from its environment variable: it "
        "cannot be set here."
    ),
    "key_from_secrets_dir": (
        "The key of this provider comes from LMAO_SECRETS_DIR: it cannot be set here."
    ),
    "confirm_unknown": "Field 'what' must be 'url' or 'cloud'.",
    "cloud_unsupported": (
        "Only an Ollama provider sends the prompts of its cloud models to ollama.com."
    ),
}


class InvalidProvider(ValueError):
    """Raised when a provider or a key cannot be saved or used.

    Attributes:
        code (str): A key of `ERROR_TEXTS`.
    """

    def __init__(self, code: str):
        super().__init__(ERROR_TEXTS[code])
        self.code = code


@dataclass(frozen=True)
class ResolvePolicy:
    """Controls whether non-local and cloud providers may be resolved.

    Attributes:
        allow_cloud (bool): Permit network URLs and cloud models without
            prior interactive confirmation in the registry.
        allow_private_urls (bool): Permit private/LAN URLs when resolving
            without interactive confirmation.
    """

    allow_cloud: bool = False
    allow_private_urls: bool = False


class ConfirmationRequired(Exception):
    """Raised instead of building a client for something nobody confirmed.

    Attributes:
        provider_id (str): The provider.
        url (str): Where the calls would go.
        what (str): `url` (the address of the provider) or `cloud` (its cloud
            models, which go to ollama.com).
    """

    def __init__(self, provider_id: str, url: str, what: str = CONFIRM_URL):
        if what == CONFIRM_CLOUD:
            message = (
                f"Confirm that provider '{provider_id}' may send the prompts of "
                f"its cloud models to {url}."
            )
        else:
            message = f"Confirm where provider '{provider_id}' sends its calls."
        super().__init__(message)
        self.provider_id = provider_id
        self.url = url
        self.what = what


def secret_env(provider_id: str) -> str:
    """The environment variable that holds the key of a provider."""
    return f"{SECRET_PREFIX}{provider_id.upper()}"


@dataclass(frozen=True)
class ProviderRecord:
    """A provider as the registry knows it. There is no key in it.

    Attributes:
        id (str): Immutable.
        kind (str): A key of `PROVIDER_KINDS`.
        base_url (str): The normalized URL.
        label (str): The name shown in the UI; the id by default.
        source (str): `user` or `env` (supplied by the environment, locked).
        confirmed_url (str | None): The URL the user confirmed. A different URL
            is not confirmed.
        price_in (float | None): Price of a million input tokens, for the budget.
        price_out (float | None): Price of a million output tokens.
        cloud_url (str | None): The URL of the Ollama for which the user
            confirmed that its cloud models send their prompts to ollama.com.
        lane (str | None): The lane the user chose; None lets the kind and the
            address decide (see `core.kinds.placement`).
        url_saved (bool): For a provider of the environment: the user saved a
            URL of their own, which is judged as typed, not as the environment's.
    """

    id: str
    kind: str
    base_url: str
    label: str
    source: str = SOURCE_USER
    confirmed_url: str | None = None
    price_in: float | None = None
    price_out: float | None = None
    cloud_url: str | None = None
    lane: str | None = None
    url_saved: bool = False

    @property
    def locked(self) -> bool:
        return self.source == SOURCE_ENV

    @property
    def url_source(self) -> str:
        """How `locate` judges the URL: only the environment's own is trusted."""
        if self.source == SOURCE_ENV and not self.url_saved:
            return SOURCE_ENV
        return SOURCE_USER

    @property
    def cloud_confirmed(self) -> bool:
        return self.cloud_url is not None and self.cloud_url == self.base_url


def _url(value: object) -> str:
    try:
        return locate(value, SOURCE_USER).url
    except fields.InvalidField as e:
        raise InvalidProvider(e.code) from None


def _label(value: object, provider_id: str) -> str:
    if value is None:
        return provider_id
    if not isinstance(value, str) or not 0 < len(value.strip()) <= MAX_LABEL_LENGTH:
        raise InvalidProvider("label_invalid")
    return value.strip()


def _lane(value: object) -> str | None:
    if value is None:
        return None
    if value not in (EXCLUSIVE, PARALLEL):
        raise InvalidProvider("lane_invalid")
    return value


def _prices(price_in: object, price_out: object) -> tuple[float | None, float | None]:
    try:
        low = fields.clean_price(price_in)
        high = fields.clean_price(price_out)
    except fields.InvalidField as e:
        raise InvalidProvider(e.code) from None
    if (low is None) != (high is None):
        raise InvalidProvider("price_pair")
    return low, high


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse(raw: dict) -> ProviderRecord | None:
    """A stored record, or None if it is damaged: it counts as not saved."""
    provider_id, kind = raw.get("id"), raw.get("kind")
    if not (
        isinstance(provider_id, str)
        and ID_RE.fullmatch(provider_id)
        and isinstance(kind, str)
        and kind in PROVIDER_KINDS
    ):
        return None
    confirmed = _text_or_none(raw.get("confirmed_url"))
    cloud = _text_or_none(raw.get("cloud_url"))
    lane = raw.get("lane")
    if lane not in (EXCLUSIVE, PARALLEL):
        lane = None
    if raw.get("source") == SOURCE_ENV:
        # Only what the user added to a provider of the environment.
        url, label = "", provider_id
        if raw.get("base_url") is not None:
            try:
                url = locate(raw["base_url"], SOURCE_USER).url
            except fields.InvalidField:
                url = ""
        try:
            label = _label(raw.get("label"), provider_id)
        except InvalidProvider:
            pass
        return ProviderRecord(
            provider_id,
            kind,
            url,
            label,
            SOURCE_ENV,
            confirmed,
            cloud_url=cloud,
            lane=lane,
            url_saved=bool(url),
        )
    try:
        url = locate(raw.get("base_url"), SOURCE_USER).url
        label = _label(raw.get("label"), provider_id)
    except (fields.InvalidField, InvalidProvider):
        return None
    try:
        prices = _prices(raw.get("price_in"), raw.get("price_out"))
    except InvalidProvider:
        prices = (None, None)
    return ProviderRecord(
        provider_id,
        kind,
        url,
        label,
        SOURCE_USER,
        confirmed,
        *prices,
        cloud_url=cloud,
        lane=lane,
    )


def _dump(record: ProviderRecord) -> dict:
    if record.locked:
        data = {
            "id": record.id,
            "kind": record.kind,
            "source": SOURCE_ENV,
            "confirmed_url": record.confirmed_url,
            "cloud_url": record.cloud_url,
            "lane": record.lane,
        }
        if record.url_saved:
            data["base_url"] = record.base_url
        if record.label != record.id:
            data["label"] = record.label
        return data
    return {
        "id": record.id,
        "kind": record.kind,
        "source": SOURCE_USER,
        "label": record.label,
        "base_url": record.base_url,
        "confirmed_url": record.confirmed_url,
        "price_in": record.price_in,
        "price_out": record.price_out,
        "cloud_url": record.cloud_url,
        "lane": record.lane,
    }


def _kept(record: ProviderRecord) -> bool:
    """A provider of the environment is stored only for what the user added."""
    return (
        not record.locked
        or record.confirmed_url is not None
        or record.cloud_url is not None
        or record.lane is not None
        or record.url_saved
        or record.label != record.id
    )


def _find(records: list[ProviderRecord], provider_id: str) -> ProviderRecord:
    for record in records:
        if record.id == provider_id:
            return record
    raise InvalidProvider("not_found")


class ProviderStore:
    """Reads and writes providers.json and adds the providers of the environment.

    Every change reads the file, changes it and writes it back under the lock.

    Attributes:
        path (str): providers.json.
    """

    def __init__(self, path: str, lock: threading.RLock, env: Mapping[str, str]):
        self.path = path
        self._lock = lock
        self._env = env

    def _stored(self) -> list[ProviderRecord]:
        data = read_json(self.path) or {}
        items = data.get("providers")
        if not isinstance(items, list):
            return []
        records: list[ProviderRecord] = []
        for item in items:
            record = _parse(item) if isinstance(item, dict) else None
            if record is not None and all(r.id != record.id for r in records):
                records.append(record)
        return records

    def _seeds(self) -> tuple[dict[str, ProviderRecord], dict[str, str]]:
        records: dict[str, ProviderRecord] = {}
        problems: dict[str, str] = {}
        for provider_id, (kind, variable) in SEEDS.items():
            value = self._env.get(variable)
            if value is None or not value.strip():
                continue
            try:
                url = locate(value, SOURCE_ENV).url
            except fields.InvalidField as e:
                problems[provider_id] = str(e).replace("'base_url'", f"'{variable}'")
                continue
            records[provider_id] = ProviderRecord(
                provider_id, kind, url, provider_id, SOURCE_ENV
            )
        return records, problems

    def records(self) -> list[ProviderRecord]:
        """The providers: the ones of the environment first, then the user's."""
        with self._lock:
            stored = self._stored()
            seeded, _ = self._seeds()
            overlays = {r.id: r for r in stored if r.locked}
            supplied = []
            for pid, record in seeded.items():
                saved = overlays.get(pid)
                if saved is not None:
                    record = replace(
                        record,
                        label=saved.label,
                        base_url=saved.base_url or record.base_url,
                        confirmed_url=saved.confirmed_url,
                        cloud_url=saved.cloud_url,
                        lane=saved.lane,
                        url_saved=saved.url_saved,
                    )
                supplied.append(record)
            # A user's provider with the id of one from the environment is hidden.
            users = [r for r in stored if not r.locked and r.id not in seeded]
            return [*supplied, *users]

    def env_problems(self) -> dict[str, str]:
        """Provider id -> why its environment variable was ignored."""
        return self._seeds()[1]

    def get(self, provider_id: str) -> ProviderRecord:
        """Raises: InvalidProvider: not_found."""
        return _find(self.records(), provider_id)

    def _write(self, records: list[ProviderRecord]) -> None:
        items = [_dump(r) for r in records if _kept(r)]
        write_private_json(self.path, {"providers": items})

    def add(
        self,
        provider_id: object,
        kind: object,
        base_url: object,
        label: object = None,
        price_in: object = None,
        price_out: object = None,
        lane: object = None,
    ) -> ProviderRecord:
        """Saves a new provider of the user.

        Raises:
            InvalidProvider: If a field is not acceptable, the id is taken or
                the kind can be connected only once.
        """
        if not isinstance(provider_id, str) or not ID_RE.fullmatch(provider_id):
            raise InvalidProvider("id_invalid")
        if not isinstance(kind, str) or kind not in PROVIDER_KINDS:
            raise InvalidProvider("kind_unknown")
        url = _url(base_url)
        name = _label(label, provider_id)
        low, high = _prices(price_in, price_out)
        chosen = _lane(lane)
        with self._lock:
            current = self.records()
            if any(r.id == provider_id for r in current):
                raise InvalidProvider("id_taken")
            if PROVIDER_KINDS[kind].single and any(r.kind == kind for r in current):
                raise InvalidProvider("kind_taken")
            record = ProviderRecord(
                provider_id, kind, url, name, SOURCE_USER, None, low, high, lane=chosen
            )
            self._write([*current, record])
        return record

    def update(self, provider_id: str, changes: Mapping[str, object]) -> ProviderRecord:
        """Changes base_url, label, lane, price_in or price_out of a provider.

        A new URL is confirmed by nothing: a confirmation is of one URL, not of
        the provider. A provider of the environment keeps what is saved apart
        from the environment: a None for base_url, label or lane drops it, and
        it has no prices.

        Raises:
            InvalidProvider: If the provider is unknown or a value is not
                acceptable.
            ValueError: For any other field (a mistake of the caller).
        """
        unknown = set(changes) - {"base_url", "label", "lane", "price_in", "price_out"}
        if unknown:
            raise ValueError(f"unknown provider field '{sorted(unknown)[0]}'.")
        with self._lock:
            current = self.records()
            record = _find(current, provider_id)
            new = record
            if "base_url" in changes:
                saved = False
                if record.locked:
                    env_url = self._seeds()[0][provider_id].base_url
                    value = changes["base_url"]
                    url = env_url if value is None else _url(value)
                    saved = url != env_url
                else:
                    url = _url(changes["base_url"])
                if url != record.base_url:
                    new = replace(new, base_url=url, confirmed_url=None, cloud_url=None)
                new = replace(new, url_saved=saved)
            if "label" in changes:
                new = replace(new, label=_label(changes["label"], provider_id))
            if "lane" in changes:
                new = replace(new, lane=_lane(changes["lane"]))
            if "price_in" in changes or "price_out" in changes:
                if record.locked:
                    raise InvalidProvider("locked_field")
                low, high = _prices(
                    changes.get("price_in", record.price_in),
                    changes.get("price_out", record.price_out),
                )
                new = replace(new, price_in=low, price_out=high)
            self._write([new if r.id == provider_id else r for r in current])
        return new

    def remove(self, provider_id: str) -> None:
        """Raises: InvalidProvider: not_found, or locked for the environment's."""
        with self._lock:
            current = self.records()
            if _find(current, provider_id).locked:
                raise InvalidProvider("locked")
            self._write([r for r in current if r.id != provider_id])

    def confirm(self, provider_id: str, what: str = CONFIRM_URL) -> ProviderRecord:
        """Confirms what the user was asked about, for the current URL.

        `url` confirms the address; only a `network` URL needs it, so for any
        other the record stays as it is. `cloud` confirms that the cloud models
        of an Ollama provider send their prompts to ollama.com.

        Raises:
            InvalidProvider: not_found, confirm_unknown, or cloud_unsupported for
                a kind that has no cloud models behind it.
        """
        if what not in (CONFIRM_URL, CONFIRM_CLOUD):
            raise InvalidProvider("confirm_unknown")
        with self._lock:
            current = self.records()
            record = _find(current, provider_id)
            if what == CONFIRM_CLOUD:
                if not PROVIDER_KINDS[record.kind].names_cloud:
                    raise InvalidProvider("cloud_unsupported")
                new = replace(record, cloud_url=record.base_url)
            else:
                location = locate(record.base_url, record.url_source)
                if location.exposure != NETWORK:
                    return record
                new = replace(record, confirmed_url=location.url)
            self._write([new if r.id == provider_id else r for r in current])
        return new


class SecretStore:
    """Reads keys from env, LMAO_SECRETS_DIR, and secrets.json; writes secrets.json.

    Attributes:
        path (str): secrets.json.
    """

    def __init__(self, path: str, lock: threading.RLock, env: Mapping[str, str]):
        self.path = path
        self._lock = lock
        self._env = env

    def _file_keys(self) -> dict[str, str]:
        keys = (read_json(self.path) or {}).get("keys")
        if not isinstance(keys, dict):
            return {}
        return {
            provider_id: key
            for provider_id, key in keys.items()
            if isinstance(provider_id, str) and isinstance(key, str) and key
        }

    def _env_key(self, provider_id: str) -> str | None:
        try:
            return fields.clean_key(self._env.get(secret_env(provider_id))) or None
        except fields.InvalidField:
            return None

    def _dir_key(self, provider_id: str) -> str | None:
        return read_mounted(secret_env(provider_id), env=self._env)

    def _resolve(self, provider_id: str) -> tuple[str | None, str | None]:
        env_key = self._env_key(provider_id)
        if env_key:
            return env_key, SECRET_ENV
        dir_key = self._dir_key(provider_id)
        if dir_key:
            return dir_key, SECRET_DIR
        file_key = self._file_keys().get(provider_id)
        if file_key:
            return file_key, SECRET_FILE
        return None, None

    def key(self, provider_id: str) -> str | None:
        """The key of a provider. Only the client that sends it should ask."""
        return self._resolve(provider_id)[0]

    def source(self, provider_id: str) -> str | None:
        """`env`, `secrets_dir`, `file` or None: where the key comes from."""
        return self._resolve(provider_id)[1]

    def check(self, provider_id: str, value: object) -> str:
        """Validates a key that is about to be saved.

        Returns:
            str: The key, or "" if none was given.

        Raises:
            InvalidProvider: If the key is not acceptable, or env or
                LMAO_SECRETS_DIR already supplies one.
            SecretError: If LMAO_SECRETS_DIR is configured but broken.
        """
        try:
            key = fields.clean_key(value)
        except fields.InvalidField as e:
            raise InvalidProvider(e.code) from None
        if key:
            if self._env_key(provider_id):
                raise InvalidProvider("key_from_env")
            if self._dir_key(provider_id):
                raise InvalidProvider("key_from_secrets_dir")
        return key

    def set(self, provider_id: str, value: object) -> None:
        """Saves a key; an empty one keeps the saved key."""
        key = self.check(provider_id, value)
        if not key:
            return
        with self._lock:
            keys = self._file_keys()
            keys[provider_id] = key
            write_private_json(self.path, {"keys": keys})

    def delete(self, provider_id: str) -> None:
        """Forgets the saved key. A key of the environment is not ours to forget."""
        with self._lock:
            keys = self._file_keys()
            if keys.pop(provider_id, None) is not None:
                write_private_json(self.path, {"keys": keys})


def _ollama(url: str, key: str, cloud_ok: bool) -> Provider:
    return OllamaClient(url, allow_cloud=cloud_ok)


def _openai_compat(url: str, key: str, cloud_ok: bool) -> Provider:
    return OpenAIClient(url, key)


def _llama_cpp(url: str, key: str, cloud_ok: bool) -> Provider:
    return LlamaCppProvider(url, key)


# kind -> builds the client of a provider from (url, key, cloud models allowed).
_CLIENTS: dict[str, Callable[[str, str, bool], Provider]] = {
    "ollama": _ollama,
    "llama_cpp": _llama_cpp,
    "openai_compat": _openai_compat,
}


class Registry:
    """The providers and the keys of one server.

    Attributes:
        providers (ProviderStore): providers.json.
        secrets (SecretStore): secrets.json.
    """

    def __init__(self, directory: str, env: Mapping[str, str] | None = None):
        """Args:
        directory (str): The data directory. It is created on the first save.
        env (Mapping, optional): The environment. Defaults to `os.environ`.
        """
        env = os.environ if env is None else env
        lock = threading.RLock()
        self._lock = lock
        self.providers = ProviderStore(
            os.path.join(directory, PROVIDERS_FILE), lock, env
        )
        self.secrets = SecretStore(os.path.join(directory, SECRETS_FILE), lock, env)

    def records(self) -> list[ProviderRecord]:
        return self.providers.records()

    def get(self, provider_id: str) -> ProviderRecord:
        return self.providers.get(provider_id)

    def env_problems(self) -> dict[str, str]:
        return self.providers.env_problems()

    def _uses_key(self, provider_id: str) -> bool:
        """An Ollama client sends no key, so a broken LMAO_SECRETS_DIR must not
        affect it."""
        return not any(
            r.id == provider_id and r.kind == "ollama" for r in self.records()
        )

    def key_source(self, provider_id: str) -> str | None:
        if not self._uses_key(provider_id):
            return None
        return self.secrets.source(provider_id)

    def key_hint(self, provider_id: str) -> str:
        """The last four characters of a key, to recognise it; empty for a short
        key or none."""
        if not self._uses_key(provider_id):
            return ""
        key = self.secrets.key(provider_id)
        return key[-4:] if key and len(key) >= 8 else ""

    def add(
        self,
        provider_id: object,
        kind: object,
        base_url: object,
        label: object = None,
        key: object = None,
        price_in: object = None,
        price_out: object = None,
        lane: object = None,
    ) -> ProviderRecord:
        """Saves a provider and its key. Nothing is saved if anything is refused."""
        with self._lock:
            clean = self.secrets.check(str(provider_id), key)
            record = self.providers.add(
                provider_id, kind, base_url, label, price_in, price_out, lane
            )
            if clean:
                try:
                    self.secrets.set(record.id, clean)
                except OSError:
                    self.providers.remove(record.id)
                    raise
        return record

    def update(
        self, provider_id: str, changes: Mapping[str, object], key: object = None
    ) -> ProviderRecord:
        """Changes a provider. A saved key never follows a new URL: it is
        forgotten, and a key given now is saved for the new one."""
        with self._lock:
            old = self.providers.get(provider_id)
            clean = self.secrets.check(provider_id, key)
            record = self.providers.update(provider_id, changes)
            if record.base_url != old.base_url:
                self.secrets.delete(provider_id)
            if clean:
                self.secrets.set(provider_id, clean)
        return record

    def remove(self, provider_id: str) -> None:
        with self._lock:
            self.providers.remove(provider_id)
            self.secrets.delete(provider_id)

    def confirm(self, provider_id: str, what: str = CONFIRM_URL) -> ProviderRecord:
        return self.providers.confirm(provider_id, what)

    def client(
        self,
        provider_id: str,
        models: Iterable[str] = (),
        *,
        policy: ResolvePolicy | None = None,
    ) -> Provider:
        """Builds the client of a provider, with its key.

        The guard: a `network` URL that the user has not confirmed gets no
        client, and neither does an Ollama provider for cloud models whose
        route to ollama.com is not confirmed. Nothing is sent, not even a list
        of models. The client itself also refuses a cloud model it was not
        allowed to send.

        Args:
            provider_id (str): The provider.
            models (Iterable[str], optional): The models the client is about to
                be used for.

        Raises:
            InvalidProvider: not_found.
            ConfirmationRequired: Something needs the user's confirmation.
        """
        record = self.providers.get(provider_id)
        try:
            location = locate(record.base_url, record.url_source)
        except fields.InvalidField as e:
            raise InvalidProvider(e.code) from None
        uses_cloud_model = PROVIDER_KINDS[record.kind].names_cloud and any(
            is_cloud_model(model) for model in models
        )
        cloud_ok = record.cloud_confirmed
        if policy is None:
            if location.exposure == NETWORK and record.confirmed_url != location.url:
                raise ConfirmationRequired(record.id, location.url)
            if uses_cloud_model and not cloud_ok:
                raise ConfirmationRequired(record.id, CLOUD_URL, CONFIRM_CLOUD)
        else:
            if location.exposure == NETWORK and not (
                policy.allow_cloud or record.confirmed_url == location.url
            ):
                raise ValidationError(
                    f"Provider '{record.id}' uses a network URL and requires "
                    "--allow-cloud."
                )
            if uses_cloud_model and not (policy.allow_cloud or cloud_ok):
                raise ValidationError(
                    f"Cloud provider '{record.id}' requires --allow-cloud."
                )
            if uses_cloud_model and policy.allow_cloud:
                cloud_ok = True
        key = ""
        if self._uses_key(record.id):
            key = self.secrets.key(record.id) or ""
        return _CLIENTS[record.kind](location.url, key, cloud_ok)


def _inline_client(provider, models: Iterable[str], policy: ResolvePolicy) -> Provider:
    """Builds a client directly from an inline project provider (CLI mode)."""
    try:
        location = locate(provider.base_url, "user")
    except fields.InvalidField as e:
        raise InvalidProvider(e.code) from None
    uses_cloud_model = PROVIDER_KINDS[provider.kind].names_cloud and any(
        is_cloud_model(model) for model in models
    )
    if location.exposure == NETWORK and not policy.allow_cloud:
        raise ValidationError(
            f"Provider '{provider.id}' uses a network URL and requires --allow-cloud."
        )
    if uses_cloud_model and not policy.allow_cloud:
        raise ValidationError(f"Cloud provider '{provider.id}' requires --allow-cloud.")
    cloud_ok = uses_cloud_model and policy.allow_cloud
    key = ""
    if provider.auth_env:
        key = fields.clean_key(os.environ.get(provider.auth_env, ""))
    return _CLIENTS[provider.kind](location.url, key, cloud_ok)


def resolve_clients(
    registry: Registry,
    project,
    *,
    policy: ResolvePolicy | None = None,
) -> ProviderResolver:
    """Builds clients for every provider referenced by a project.

    Args:
        registry (Registry): Provider and secret registry.
        project (Project): Evaluation project definition.
        policy (ResolvePolicy, optional): When provided, enforces policy flags
            (raising `ValidationError`); when None, preserves interactive
            `ConfirmationRequired` behavior for the Web API.

    Raises:
        ConfirmationRequired: When `policy` is None and a route is unconfirmed.
        ValidationError: When policy denies a route or a local model is missing.
    """
    models: dict[str, list[str]] = {provider.id: [] for provider in project.providers}
    models[project.judge.provider].append(project.judge.model)
    for candidate in project.candidates:
        models[candidate.provider].append(candidate.model)

    clients = {}
    missing: list[str] = []
    known_ids = {r.id for r in registry.records()} if policy is not None else set()
    for provider in project.providers:
        used = list(dict.fromkeys(models[provider.id]))
        if policy is not None and provider.id not in known_ids and provider.base_url:
            client = _inline_client(provider, used, policy)
        else:
            client = registry.client(provider.id, models=used, policy=policy)
        clients[provider.id] = client
        if PROVIDER_KINDS[provider.kind].verify_models:
            installed = set(client.get_models())
            missing += [model for model in used if model not in installed]
    if missing:
        raise ValidationError(f"Models are not installed: {', '.join(missing)}.")
    return ProviderResolver(clients)
