"""Models of the CERN AI Gateway, https://aigw.cern.ch: an OpenAI-compatible API in front of the models that CERN
serves, which agents run on with your API key. From outside CERN's network the gateway answers only through
eduVPN, see `f9_ai.cern.vpn`.
"""

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openai

from f9_ai.agents.model import Reply, dropped, stream_reply
from f9_ai.log import logger

GATEWAY = "https://aigw.cern.ch/v1"
KEY_ENV = "CERN_API_KEY"  # the API key, instead of the key file
KEYS_PAGE = "https://aigw.cern.ch/ui/?page=api-keys"
UNREACHABLE = (
    "The CERN AI Gateway does not answer. Outside CERN it needs the eduVPN tunnel: see `f9-ai cern vpn status`. "
    "A session lasts 12 hours, then sign in again with `f9-ai cern vpn login`."
)
# Seconds before each new attempt at a request that a dropped connection, an answer broken off, a busy gateway or a
# rate limit failed: a few minutes in all, through which CERN's server of a model that drops some requests comes back.
RETRY_SECONDS = (5, 15, 30, 60, 90)
ANSWER_SECONDS = 15.0  # how long the look at whether the gateway itself answers waits


class GatewayError(RuntimeError):
    """The gateway cannot be used: no key, no tunnel, or no answer."""


class ModelFailing(GatewayError):
    """The gateway answers, but one of its models fails every request: CERN's server of the model."""


@dataclass
class CernConfig:
    """How agents reach the CERN AI Gateway, from the `cern` section of the config."""

    url: str = GATEWAY  # the gateway's OpenAI-compatible API
    private_dir: str = "~/.config/f9-ai-private"  # yours alone: the API key, the eduVPN login and the tunnel
    key_file: str = "cern-api.key"  # the API key, in private_dir unless absolute; $CERN_API_KEY overrides it
    # tunnel: the eduVPN tunnel of `f9-ai cern vpn up`; empty: none, on CERN's network or a VPN of the system;
    # anything else: the URL of a proxy that reaches the gateway.
    proxy: str = "tunnel"
    wireproxy: str = "wireproxy"  # the userspace WireGuard client of the tunnel: a path, or a command on PATH
    request_timeout: float = 600.0  # seconds a request may take

    def __post_init__(self) -> None:
        self.url = str(self.url).rstrip("/")
        self.private_dir = str(self.private_dir)
        self.key_file = str(self.key_file)
        self.proxy = str(self.proxy or "")
        self.wireproxy = str(self.wireproxy)
        self.request_timeout = float(self.request_timeout)
        if not self.url.startswith(("https://", "http://127.0.0.1:", "http://localhost:")):
            raise ValueError(f"cern.url must be an https URL, or one of a proxy on 127.0.0.1, got {self.url!r}.")
        if self.request_timeout <= 0:
            raise ValueError("cern.request_timeout must be positive.")

    def private(self) -> Path:
        """Return the folder that holds what is yours alone: the key, the eduVPN login and the tunnel."""
        return Path(self.private_dir).expanduser()

    def key_path(self, key_file: str = "") -> Path:
        """Return the path of the key in `key_file`, or of the section's key: in the private folder unless absolute."""
        path = Path(key_file or self.key_file).expanduser()
        return path if path.is_absolute() else self.private() / path


@dataclass
class CernModel:
    """A model of the CERN AI Gateway, from the `models` section of the config."""

    name: str
    family: str  # the line it belongs to, which the lists of models show
    id: str  # the gateway's name of the model, such as glm-5.3-flash-int4
    context: int  # tokens of one request, its prompt and its output together
    max_tokens: int = 8192  # output tokens of one request at most
    # The efforts it takes, as the gateway names them, lowest first; "none" turns its thinking off. Empty: no levels.
    efforts: list[str] = field(default_factory=list)
    effort: str | None = None  # its default effort
    # Fields added to every request, and sent to its chat template, with {effort} filled in: such as
    # {reasoning_effort: "{effort}"}, and {enable_thinking: true} for a template with a switch for thinking.
    request: dict[str, Any] = field(default_factory=dict)
    template_kwargs: dict[str, Any] = field(default_factory=dict)
    key_file: str = ""  # a key of its own, such as a team's, instead of the cern section's
    backend: str = "cern"

    def __post_init__(self) -> None:
        if not isinstance(self.efforts, list):
            raise ValueError(f"models.{self.name}.efforts must be a list of efforts.")
        if not isinstance(self.request, dict) or not isinstance(self.template_kwargs, dict):
            raise ValueError(f"models.{self.name}.request and template_kwargs must be mappings.")
        self.name = str(self.name)
        self.family = str(self.family)
        self.id = str(self.id)
        self.context = int(self.context)
        self.max_tokens = int(self.max_tokens)
        self.efforts = [str(effort) for effort in self.efforts]
        self.effort = None if self.effort is None else str(self.effort)
        self.key_file = str(self.key_file)
        if not self.family or not self.id:
            raise ValueError(f"models.{self.name}.family and id must be set.")
        if self.context <= 0 or not 0 < self.max_tokens < self.context:
            raise ValueError(f"models.{self.name}: context and max_tokens must be positive, max_tokens below context.")
        if self.effort is not None and self.effort not in self.efforts:
            efforts = ", ".join(self.efforts) or "none"
            raise ValueError(f"models.{self.name}.effort '{self.effort}' is not one of its efforts: {efforts}.")
        if "none" in self.efforts[1:]:
            raise ValueError(f"models.{self.name}.efforts go lowest first: none, which turns thinking off, first.")

    def extra_body(self, effort: str | None, think: bool = True) -> dict[str, Any]:
        """Return the fields a request adds at `effort`: `request`, and `template_kwargs` for the chat template,
        with `{effort}` filled in, leaving out those that need one when none is set. Without `think` the model
        thinks as little as it can: at its lowest effort, none when it takes it, and with the template's switch off.
        """
        if not think and self.efforts:
            effort = self.efforts[0]
        body = _filled(self.request, effort)
        kwargs = _filled(self.template_kwargs, effort)
        if not think and kwargs:
            kwargs["enable_thinking"] = False
        if kwargs:
            body["chat_template_kwargs"] = kwargs
        return body


def _filled(mapping: dict[str, Any], effort: str | None) -> dict[str, Any]:
    """Return `mapping` with `{effort}` filled in, leaving out the values that need an effort when none is set."""
    filled = {}
    for key, value in mapping.items():
        if isinstance(value, str) and "{effort}" in value:
            if effort is None:
                continue
            value = value.replace("{effort}", effort)
        filled[str(key)] = value
    return filled


def key_source(settings: CernConfig, model: CernModel | None = None) -> str:
    """Return where the API key for `model` comes from: its own key file, else $CERN_API_KEY when set, else the key
    file of the section.
    """
    own = model.key_file if model is not None else ""
    if not own and os.environ.get(KEY_ENV, "").strip():
        return f"${KEY_ENV}"
    return str(settings.key_path(own))


def api_key(settings: CernConfig, model: CernModel | None = None) -> str:
    """Return the API key for `model`, from where `key_source` says."""
    source = key_source(settings, model)
    if source == f"${KEY_ENV}":
        return os.environ[KEY_ENV].strip()
    try:
        key = Path(source).read_text().strip()
    except OSError:
        key = ""
    if not key:
        store = f"`f9-ai cern key`, or set ${KEY_ENV}"
        if model is not None and model.key_file:
            store = f"`f9-ai cern key --model {model.name}`"
        raise GatewayError(f"No CERN API key in {source}: make one at {KEYS_PAGE} and store it with {store}.")
    return key


def proxy_url(settings: CernConfig) -> str | None:
    """Return the proxy the gateway is reached through: the eduVPN tunnel's, another, or None for none."""
    if settings.proxy == "tunnel":
        from f9_ai.cern import vpn  # the tunnel needs eduVPN, which a machine at CERN does not

        return vpn.proxy_url(settings)
    return settings.proxy or None


def ready(settings: CernConfig, model: CernModel | None = None) -> str | None:
    """Return why `model` cannot be used now, without asking the gateway: no key, or no tunnel; None when it can."""
    try:
        api_key(settings, model)
        proxy_url(settings)
    except GatewayError as e:
        return str(e)
    return None


def client(settings: CernConfig, model: CernModel | None = None) -> openai.OpenAI:
    """Return an OpenAI client of the gateway, with the key for `model`, through the proxy of the section."""
    key = api_key(settings, model)
    proxy = proxy_url(settings)
    return openai.OpenAI(
        base_url=settings.url,
        api_key=key,
        timeout=settings.request_timeout,
        max_retries=0,
        http_client=openai.DefaultHttpxClient(proxy=proxy) if proxy else None,
    )


def models(settings: CernConfig, model: CernModel | None = None) -> list[str]:
    """Return the ids of the models that the key for `model` may use on the gateway."""
    try:
        return sorted(found.id for found in client(settings, model).models.list())
    except openai.APIConnectionError as e:
        raise GatewayError(UNREACHABLE) from e
    except openai.AuthenticationError as e:
        raise GatewayError(f"The gateway refuses the key: {e.message}. Make a new one at {KEYS_PAGE}.") from e


def passing(error: openai.APIError) -> bool:
    """Return whether the request that failed with `error` may succeed later: see `CernClient.chat`."""
    return dropped(error) or isinstance(error, (openai.RateLimitError, openai.InternalServerError))


class CernClient:
    """Chat with a model of the CERN AI Gateway, as `ModelClient` does with a server on the GPU pcs."""

    def __init__(
        self, settings: CernConfig, model: CernModel, max_tokens: int | None = None, effort: str | None = None
    ) -> None:
        self.settings = settings
        self.spec = model
        self.model = model.id
        self.n_ctx = model.context
        self.max_tokens = min(max_tokens or model.max_tokens, model.max_tokens)
        self.effort = effort or model.effort
        self._client = client(settings, model)

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = True,
        max_tokens: int | None = None,
        calls: bool = True,
    ) -> Reply:
        """Send `messages` and return the assembled reply, without thinking if not `think`, with `max_tokens`
        output tokens at most instead of the client's, and, without `calls`, with `tools` the model may not call. A
        dropped connection, an answer broken off, a busy gateway or a rate limit is tried again for a few minutes,
        then reported: the gateway unreachable, or its model failing.
        """
        extra = self.spec.extra_body(self.effort, think) or None
        limit = min(max_tokens or self.max_tokens, self.max_tokens)
        for attempt, wait in enumerate(RETRY_SECONDS, 1):
            try:
                return stream_reply(self._client, self.model, messages, tools, limit, extra, calls=calls)
            except openai.APIError as e:
                if not passing(e):
                    raise
                logger.info(
                    f"The gateway gave no whole answer ({type(e).__name__}), retry {attempt}/{len(RETRY_SECONDS)} in "
                    f"{wait} s"
                )
                time.sleep(wait)
        try:
            return stream_reply(self._client, self.model, messages, tools, limit, extra, calls=calls)
        except openai.APIError as e:
            if not passing(e):
                raise
            raise self._failed(e) from e

    def _failed(self, error: openai.APIError) -> GatewayError:
        """Return the error of a request that failed every attempt, the last with `error`: of the gateway, when it
        does not answer now either; else of the model, whose server at CERN fails while the gateway answers.
        """
        try:
            self._client.with_options(timeout=ANSWER_SECONDS).models.list()
        except openai.APIConnectionError:
            return GatewayError(UNREACHABLE)
        except openai.APIStatusError:
            pass  # a refusal is an answer
        attempts = len(RETRY_SECONDS) + 1
        return ModelFailing(
            f"The CERN AI Gateway answers, but its model {self.spec.name} failed {attempts} requests in a row "
            f"({type(error).__name__}): CERN's server of the model is busy or down."
        )
