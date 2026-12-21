"""Shared HTTP machinery.

JSON-RPC and REST differ in how a call is addressed and how an error is
spelled, and in nothing else: both are HTTP, both stream with Server-Sent
Events, both fetch the agent card from the same well-known path, and both send
raw steps verbatim. That common half lives here so the two adapters are left
stating only what actually distinguishes them.

The module-level helpers go one binding further. Fetching the agent card is
plain HTTP on *all three* bindings — see :func:`fetch_agent_card` — so the gRPC
adapter reaches in here too rather than keeping a second copy of the same GET.
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator, Callable, Mapping

import httpx
from httpx_sse import EventSource, SSEError

from test_suite.acts.dispatcher.base import (
    DispatchError,
    LiveExchange,
    MalformedResponse,
    Dispatcher,
    StreamEvent,
    StreamNotOpened,
    WireError,
    WireResponse,
)
from test_suite.acts.dispatcher.params import LIVE_REQUEST_MEMBERS
from test_suite.acts.schema import Operation, RawBlock
from test_suite.acts.wire_map import (
    ERROR_INFO_TYPE,
    SSE_CONTENT_TYPE,
    JSONRPC_CONTENT_TYPE,
    REST_CONTENT_TYPE,
    WELL_KNOWN_AGENT_CARD_PATH,
    binding_for_operation,
)


#: Read timeout for a streaming call. Long, because a streaming test's own
#: ``timeout_ms`` is the assertion — the transport should not pre-empt it.
STREAM_READ_TIMEOUT = 300.0

#: What the HTTP client reports, through its `trace` extension, when the last
#: byte of a request has been handed to the connection. Prefixed with the
#: protocol in use (`http11.`, `http2.`).
REQUEST_WRITTEN = 'send_request_body.complete'

#: Redirects are never followed. A conformance run asserts on the response the
#: SUT gave to the request as sent, and following a redirect replaces it with
#: the response to a *different* request: httpx rewrites POST to GET and drops
#: the body on a 301/302/303, so a SUT that redirects every call would sail
#: through the suite on the strength of replies it never made. A 3xx is a
#: result like any other and is handed to the assertions as one.
FOLLOW_REDIRECTS = False


#: What a streaming call says it accepts. A refusal (`CORE-CAP-002`,
#: `STREAM-SUB-003`) is an ordinary error document, not a stream. Admitting the
#: JSON types lets a SUT that honours Accept send it rather than a 406.
STREAM_ACCEPT = f'{SSE_CONTENT_TYPE}, {JSONRPC_CONTENT_TYPE}, {REST_CONTENT_TYPE}'


def parse_json_body(response: httpx.Response) -> tuple[Any, str]:
    """Return ``(parsed_body_or_None, raw_text)``.

    A body that is not JSON is not an error here: the ParseError tests expect
    the SUT to answer a malformed request, and the answer itself might be
    malformed too. The raw text is always preserved so an assertion can speak
    about it.
    """
    text = response.text
    if not text.strip():
        return None, text
    try:
        return json.loads(text), text
    except ValueError:
        return None, text


def http_status_error(response: httpx.Response, parsed: Any) -> WireError | None:
    """Error reader for an endpoint that is plain HTTP and nothing more.

    Used for the agent card, which carries no binding envelope to read an
    error out of — the status is all there is to go on.
    """
    if response.status_code < 400:
        return None
    return WireError(message=f'HTTP {response.status_code}', raw=parsed)


async def fetch_agent_card(
    client: httpx.AsyncClient,
    url: str,
    headers: Mapping[str, str] | None,
    *,
    error_from: Callable[[httpx.Response, Any], WireError | None],
) -> WireResponse:
    """GET the unauthenticated agent card and normalize the reply.

    Plain HTTP on every binding, gRPC included: the card is what tells a
    client which bindings the agent speaks, so retrieving it cannot presuppose
    one. There is no ``GetAgentCard`` RPC.

    ``error_from`` is the caller's error reader, because the bindings do not
    agree on what a failed fetch looks like — the two HTTP adapters can read
    their own envelope out of the body, while gRPC has only the status.
    """
    try:
        response = await client.get(url, headers=dict(headers or {}))
    except httpx.HTTPError as exc:
        raise DispatchError(f'{type(exc).__name__}: {exc}') from exc

    parsed, text = parse_json_body(response)
    return WireResponse(
        status=response.status_code,
        payload=parsed,
        error=error_from(response, parsed),
        headers=dict(response.headers),
        raw_body=text,
    )


class HttpDispatcher(Dispatcher):
    """A dispatcher that speaks HTTP. Not usable directly.

    Owns an :class:`httpx.AsyncClient` unless one is injected, which is how
    the tests drive it against a :class:`httpx.MockTransport` without a
    server.
    """

    #: Media type this binding sends. Set by the subclass.
    content_type: str

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
        default_headers: Mapping[str, str] | None = None,
        agent_card_url: str | None = None,
    ) -> None:
        """
        Args:
          base_url: Where this binding's operations hang off.
          agent_card_url: Base URL for the well-known agent card. Defaults to
            ``base_url``, which is right when the binding is mounted at the
            root and wrong when it is not — an agent serving REST under
            ``/rest`` still publishes its card at the host root, because the
            card is what tells a client which bindings exist and so cannot
            live behind one of them.
        """
        # Kept exactly as the card advertised it, trailing slash and all —
        # see `_url`.
        self.base_url = base_url
        self.agent_card_url = (agent_card_url or base_url).rstrip('/')
        self._default_headers = dict(default_headers or {})
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, read=STREAM_READ_TIMEOUT),
            follow_redirects=FOLLOW_REDIRECTS,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # -- request plumbing --------------------------------------------------

    def _url(self, path: str) -> str:
        """Resolve a binding-relative path against the advertised base.

        ``/`` means the binding's own endpoint, and the endpoint is the URL
        the card gave us — **verbatim**. SDKs disagree about whether that URL
        ends in a slash and each serves only its own spelling: a2a-python
        publishes `/jsonrpc/` and 307s the bare form, a2a-rs and a2a-go
        publish `/jsonrpc` and 404 the slashed one. Normalizing either way
        therefore breaks somebody, and following the redirect is not an option
        because a conformance run must not quietly go somewhere it was not
        told to.

        Any deeper path is joined onto the base with exactly one slash.
        """
        if path == '/':
            return self.base_url
        return f'{self.base_url.rstrip("/")}{path if path.startswith("/") else "/" + path}'

    def _headers(
        self,
        headers: Mapping[str, str] | None,
        *,
        content_type: str | None = None,
        accept: str | None = None,
        defaults: bool = True,
    ) -> dict[str, str]:
        """Merge defaults, per-binding media types, and the step's headers.

        The step wins: several tests set a deliberately wrong ``Content-Type``
        and assert the SUT rejects it, so a default must never override one
        that was passed in.

        ``defaults=False`` drops the dispatcher's own headers, for a raw step.
        A raw block is a literal request — the runner already declines to add
        ``A2A-Version`` to one (§12.4), because `VER-NEG-002` omits it on
        purpose and a helpful runner would repair the test away. A dispatcher
        default is the same hazard one layer down, and a sharper one once it
        carries credentials: `SEC-EXTCARD-001` proves an *unauthenticated*
        fetch is refused, so a default ``Authorization`` merged in behind its
        back would make it prove nothing and pass.
        """
        merged = dict(self._default_headers) if defaults else {}
        if content_type:
            merged['Content-Type'] = content_type
        if accept:
            merged['Accept'] = accept
        merged.update(headers or {})
        return merged

    async def _request(
        self,
        *args: Any,
        on_sent: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send, translating transport failure into :class:`DispatchError`.

        An HTTP error *status* is a result, not a failure, and is returned as
        a response. Only never reaching the SUT raises.

        ``on_sent`` is called when the request has been written out.
        """
        if on_sent is not None:

            async def trace(event: str, info: Mapping[str, Any]) -> None:
                if event.endswith(REQUEST_WRITTEN):
                    on_sent()

            kwargs['extensions'] = {'trace': trace}
        try:
            return await self._client.request(*args, **kwargs)
        except httpx.HTTPError as exc:
            raise DispatchError(f'{type(exc).__name__}: {exc}') from exc

    # -- pieces the subclass fills in --------------------------------------

    def _error_from(self, response: httpx.Response, parsed: Any) -> WireError | None:
        """Extract the binding's error representation, or ``None``."""
        raise NotImplementedError

    # -- shared operations --------------------------------------------------

    async def _get_agent_card(
        self, headers: Mapping[str, str] | None
    ) -> WireResponse:
        """Fetch the unauthenticated agent card.

        The binding's own ``_error_from`` reads a failure here, unlike on
        gRPC: an agent serving its card from the same app as its RPC endpoint
        will answer a 404 in that app's error dialect, and reading it costs
        nothing when it is absent.
        """
        return await fetch_agent_card(
            self._client,
            f'{self.agent_card_url}{WELL_KNOWN_AGENT_CARD_PATH}',
            self._headers(headers),
            error_from=self._error_from,
        )

    async def dispatch_raw(
        self,
        raw: RawBlock,
        headers: Mapping[str, str] | None = None,
    ) -> WireResponse:
        """Send a hand-built request exactly as written.

        ``payload`` here is the *whole* parsed body, not an unwrapped result:
        a raw test asserts on the envelope it expected to get back, down to
        ``error.code``.
        """
        merged = self._headers(headers, defaults=False)
        merged.update(raw.headers or {})

        content: str | None = None
        if raw.body_raw is not None:
            content = raw.body_raw
        elif raw.body is not None:
            content = json.dumps(raw.body)

        response = await self._request(
            raw.method.value,
            self._url(raw.path),
            headers=merged,
            content=content,
        )
        parsed, text = parse_json_body(response)
        return WireResponse(
            status=response.status_code,
            payload=parsed,
            error=self._error_from(response, parsed),
            headers=dict(response.headers),
            raw_body=text,
        )

    async def stream_raw(
        self,
        raw: RawBlock,
        headers: Mapping[str, str] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream the response to a hand-built request.

        Events are **not** unwrapped, for the same reason `dispatch_raw` does
        not unwrap a reply: a raw streaming test asserts on the transport
        envelope each event arrives in, and removing it would delete the thing
        under test.
        """
        merged = self._headers(headers, defaults=False)
        merged.update(raw.headers or {})

        content: str | None = None
        if raw.body_raw is not None:
            content = raw.body_raw
        elif raw.body is not None:
            content = json.dumps(raw.body)

        async for event in self._stream_sse(
            raw.method.value,
            raw.path,
            payload=None,
            headers=merged,
            content=content,
            unwrap=False,
            defaults=False,
        ):
            yield event

    async def _stream_sse(
        self,
        method: str,
        path: str,
        *,
        payload: Any,
        headers: Mapping[str, str] | None,
        content: str | None = None,
        query: Mapping[str, str] | None = None,
        unwrap: bool = True,
        defaults: bool = True,
    ) -> AsyncIterator[StreamEvent]:
        """Yield parsed SSE events from a streaming endpoint.

        ``query`` is sent as the query string, for a request whose method
        carries no body.
        """
        merged = self._headers(
            headers,
            content_type=self.content_type,
            accept=STREAM_ACCEPT,
            defaults=defaults,
        )
        if content is None and payload is not None:
            content = json.dumps(payload)
        try:
            # Opened by hand rather than through `aconnect_sse`, which checks
            # the content type from inside its own `client.stream` block and
            # so closes the response before the caller can read it. The body
            # of a non-SSE reply is exactly what is needed here: it is where a
            # refusal says which error it is.
            async with self._client.stream(
                method,
                self._url(path),
                headers=merged,
                content=content,
                params=query,
            ) as response:
                if not self._is_sse(response):
                    await response.aread()
                    raise StreamNotOpened(
                        f'the SUT answered a streaming request with content type '
                        f'{response.headers.get("content-type", "<none>")!r} '
                        f'instead of opening a stream',
                        self._refusal(response),
                    )
                # The SSE parser compares the media type as written. RFC 9110
                # says that comparison is case-insensitive, so fold it first.
                response.headers['content-type'] = response.headers['content-type'].lower()
                index = 0
                async for sse in EventSource(response).aiter_sse():
                    try:
                        data = json.loads(sse.data)
                    except ValueError:
                        data = None
                    yield StreamEvent(
                        index=index,
                        data=self._unwrap_stream_event(data) if unwrap else data,
                        raw=sse.data,
                        event=sse.event or None,
                        status=response.status_code,
                    )
                    index += 1
        except SSEError as exc:
            # httpx-sse files this under TransportError, but it means the SUT
            # replied with the wrong Content-Type — an answer, not a failure
            # to get one.
            raise MalformedResponse(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise DispatchError(f'{type(exc).__name__}: {exc}') from exc

    # -- live exchanges -----------------------------------------------------

    def live(
        self,
        request: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
    ) -> LiveExchange:
        return _HttpLiveExchange(self, request, headers)

    @staticmethod
    def _uplink_send_message_params(request: Mapping[str, Any]) -> dict[str, Any]:
        """Turn a ``StreamRequest`` JSON mapping into a ``SendMessageRequest``
        with ``configuration.returnImmediately`` set to ``true`` (A2A §5.9).
        """
        member = LIVE_REQUEST_MEMBERS['send_message']
        inner = request.get(member)
        if not isinstance(inner, Mapping):
            raise DispatchError(
                f'HTTP live uplink requires a `{member}` payload; got {sorted(request)}'
            )
        params = dict(inner)
        if 'tenant' in request and 'tenant' not in params:
            params['tenant'] = request['tenant']
        config = dict(params.get('configuration') or {})
        config['returnImmediately'] = True
        params['configuration'] = config
        return params

    async def _live_uplink(
        self, request: Mapping[str, Any], headers: Mapping[str, str] | None
    ) -> WireResponse:
        """Send one later request of a live exchange via ``SendMessage``.

        Implemented by each subclass with :meth:`_one_document`.
        """
        raise NotImplementedError

    async def _one_document(
        self,
        method: str,
        path: str,
        *,
        payload: Any,
        headers: Mapping[str, str] | None,
    ) -> tuple[httpx.Response, Any, str]:
        """Make a call that has to be answered with one document.

        Returns the response, its parsed body and the body as text. On the
        HTTP bindings a later request of a live exchange is sent as a
        non-blocking ``SendMessage`` call (A2A §5.9) and answered with a
        single ``SendMessageResponse`` (or error), never an event stream. An
        answer that is an event stream is refused here without being read: the
        stream would stay open for as long as the SUT keeps it.
        """
        merged = self._headers(headers, content_type=self.content_type)
        try:
            async with self._client.stream(
                method, self._url(path), headers=merged, content=json.dumps(payload)
            ) as response:
                if self._is_sse(response):
                    raise MalformedResponse(
                        'the SUT answered a later request of a live exchange '
                        'with an event stream; it is answered with a '
                        'SendMessageResponse and no events'
                    )
                await response.aread()
                parsed, text = parse_json_body(response)
                return response, parsed, text
        except httpx.HTTPError as exc:
            raise DispatchError(f'{type(exc).__name__}: {exc}') from exc

    @staticmethod
    def _is_sse(response: httpx.Response) -> bool:
        # RFC 9110 section 8.3.1: the type and subtype are case-insensitive.
        # Parameters are part of the media type, and a parameter value may
        # be case-sensitive, so this compares the type and subtype only.
        # A substring check accepts text/event-streamextra and nottext/event-stream.
        media_type = (
            response.headers.get('content-type', '').partition(';')[0].strip().lower()
        )
        return media_type == SSE_CONTENT_TYPE

    def _refusal(self, response: httpx.Response) -> WireResponse:
        """A non-SSE reply to a streaming call, parsed as an ordinary one."""
        parsed, text = parse_json_body(response)
        return WireResponse(
            status=response.status_code,
            payload=parsed,
            error=self._error_from(response, parsed),
            headers=dict(response.headers),
            raw_body=text,
        )

    def _error_from(self, response: httpx.Response, parsed: Any) -> WireError | None:
        """This binding's error document, if the reply carries one.

        Implemented by each subclass, which already needs it for the unary
        path; declared here so :meth:`_refusal` can reach it.
        """
        raise NotImplementedError

    def _unwrap_stream_event(self, data: Any) -> Any:
        """Per-binding unwrapping of one event's payload. Identity by default."""
        return data

    # -- helpers for the subclasses ----------------------------------------

    @staticmethod
    def _error_info(details: Any) -> tuple[str | None, tuple[Any, ...]]:
        """Pull ``ErrorInfo.reason`` out of a ``details``/``data`` array.

        A2A mandates this object precisely because status codes are not
        injective (§11.6): ``TaskNotCancelableError`` and
        ``PushNotificationNotSupportedError`` are both HTTP 400, so only the
        reason distinguishes them.
        """
        if not isinstance(details, list):
            return None, ()
        for item in details:
            if isinstance(item, dict) and item.get('@type') == ERROR_INFO_TYPE:
                reason = item.get('reason')
                return (reason if isinstance(reason, str) else None), tuple(details)
        return None, tuple(details)

    @staticmethod
    def _streaming_binding(operation: Operation) -> None:
        """Reject a non-streaming operation passed to :meth:`stream`."""
        if not binding_for_operation(operation).streaming:
            raise DispatchError(
                f'{operation.value} is not a streaming operation; '
                f'use dispatch()'
            )


class _HttpLiveExchange(LiveExchange):
    """A live exchange over an HTTP binding (A2A §5.9).

    The response to the opening ``SendLiveMessage`` call is the downlink and
    stays open. Each later request is sent as a non-blocking ``SendMessage``
    call with ``configuration.returnImmediately: true``.
    """

    def __init__(
        self,
        dispatcher: HttpDispatcher,
        request: Mapping[str, Any],
        headers: Mapping[str, str] | None,
    ) -> None:
        self._dispatcher = dispatcher
        self._opening = request
        self._headers = headers

    def events(self) -> AsyncIterator[StreamEvent]:
        return self._dispatcher.stream(
            Operation.SEND_LIVE_MESSAGE, self._opening, self._headers
        )

    async def send(self, request: Mapping[str, Any]) -> WireResponse | None:
        return await self._dispatcher._live_uplink(request, self._headers)
