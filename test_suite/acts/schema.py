"""ACTS document models, from the CDDL grammar in the spec's Appendix A.

Mirrors [A2A#1882](https://github.com/a2aproject/A2A/pull/1882) — see
``scenarios/acts/PROVENANCE.md`` for the pinned snapshot.

This module states what the CDDL permits, and nothing else — a description of
the format rather than of one snapshot of one corpus.

**What this validates, and what it deliberately does not.** The document
envelope, the suite and test envelopes, and the *shape* of every step are
checked here. Assertion trees are not: ``expect.body``, ``expect_parsed``,
``params``, ``wire_payload``, ``final_event`` and friends stay as plain data.

That is not laziness. Spec §5.2 makes ``expect.body`` a nested map mirroring
the response, so ``{status: {state: FOO}}`` is two levels of path followed by
an exact match, while ``{type: array, count_gte: 1}`` is two operators on one
value — and *nothing in the syntax distinguishes them*. Only the evaluator,
walking a real response, can tell which a given map is. Modelling assertions
as pydantic types here would either reject valid documents or invent a
distinction the format does not have.

So: this module rejects a document no runner could execute, and passes
everything else through intact.
"""

from __future__ import annotations

import enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from test_suite.versions import parse_spec_version


ACTS_VERSION = '1.0'

#: The A2A version a run targets when its caller names none. Every place that
#: needs a default reads this one, so the header a run sends, the tests it
#: selects and the version its report claims cannot come apart.
DEFAULT_SPEC_VERSION = '1.0'

# A step's ``id`` is what ``{{step.var}}`` substitution resolves against, so
# these are identifiers, not prose.
StepId = Annotated[str, Field(min_length=1)]


class Level(str, enum.Enum):
    """RFC 2119 conformance level, per test.

    Drives the report's ``by_level`` breakdown (spec §13.2) and, downstream,
    whether a failure blocks: a ``MUST`` failure means non-conformant, a
    ``SHOULD`` failure is a warning, a ``MAY`` failure is informational.
    """

    MUST = 'must'
    SHOULD = 'should'
    MAY = 'may'


class TransportBinding(str, enum.Enum):
    """Which wire binding a test is restricted to.

    Deliberately **not** :class:`test_suite.transports.Transport`. The two
    vocabularies disagree: ACTS says ``rest`` where the traversal engine says
    ``http_json``. Sharing one enum would silently mistranslate whichever
    suite lost the coin toss, so they stay separate and the wire mapping
    owns the correspondence.
    """

    JSONRPC = 'jsonrpc'
    GRPC = 'grpc'
    REST = 'rest'


class Operation(str, enum.Enum):
    """Abstract, transport-agnostic operation (spec §4.1).

    A step names one of these; the dispatcher binds it to a concrete method,
    path or RPC. Tests never name wire methods, which is what lets one corpus
    run against all three bindings.
    """

    SEND_MESSAGE = 'send_message'
    SEND_STREAMING_MESSAGE = 'send_streaming_message'
    #: A two-way exchange, from A2A 1.1. An operation step cannot name it,
    #: because such a step sends one request and reads one response.
    SEND_LIVE_MESSAGE = 'send_live_message'
    GET_TASK = 'get_task'
    LIST_TASKS = 'list_tasks'
    CANCEL_TASK = 'cancel_task'
    SUBSCRIBE_TO_TASK = 'subscribe_to_task'
    GET_AGENT_CARD = 'get_agent_card'
    GET_EXTENDED_AGENT_CARD = 'get_extended_agent_card'
    CREATE_PUSH_CONFIG = 'create_push_config'
    GET_PUSH_CONFIG = 'get_push_config'
    LIST_PUSH_CONFIGS = 'list_push_configs'
    DELETE_PUSH_CONFIG = 'delete_push_config'


class ErrorType(str, enum.Enum):
    """Abstract A2A error name (spec §6.2).

    Abstract for the same reason operations are: ``TaskNotFoundError`` is
    JSON-RPC ``-32001``, HTTP 404 and gRPC ``NOT_FOUND`` depending on the
    binding, and a test should not have to care.
    """

    # A2A-specific errors, in the order of A2A §5.4.
    TASK_NOT_FOUND = 'TaskNotFoundError'
    TASK_NOT_CANCELABLE = 'TaskNotCancelableError'
    PUSH_NOTIFICATION_NOT_SUPPORTED = 'PushNotificationNotSupportedError'
    UNSUPPORTED_OPERATION = 'UnsupportedOperationError'
    CONTENT_TYPE_NOT_SUPPORTED = 'ContentTypeNotSupportedError'
    INVALID_AGENT_RESPONSE = 'InvalidAgentResponseError'
    EXTENDED_AGENT_CARD_NOT_CONFIGURED = 'ExtendedAgentCardNotConfiguredError'
    EXTENSION_SUPPORT_REQUIRED = 'ExtensionSupportRequiredError'
    VERSION_NOT_SUPPORTED = 'VersionNotSupportedError'
    #: A2A 1.1: a send guarded by a generation the task has moved past.
    TASK_GENERATION_MISMATCH = 'TaskGenerationMismatchError'

    # Standard JSON-RPC errors, from A2A §9.5. That binding only: A2A gives
    # them no gRPC or HTTP representation.
    JSON_PARSE = 'JSONParseError'
    INVALID_REQUEST = 'InvalidRequestError'
    METHOD_NOT_FOUND = 'MethodNotFoundError'
    INVALID_PARAMS = 'InvalidParamsError'
    INTERNAL = 'InternalError'


ERROR_TYPE_NAMES: frozenset[str] = frozenset(e.value for e in ErrorType)


class RunnerRequirement(str, enum.Enum):
    """A capability the *runner* must have, beyond speaking the protocol.

    Lets a runner skip honestly ("no webhook endpoint configured") instead of
    reporting a failure it caused itself.
    """

    WEBHOOK_ENDPOINT = 'webhook_endpoint'
    CONCURRENT_STREAMS = 'concurrent_streams'
    STREAM_DISCONNECT = 'stream_disconnect'
    AUTH_CREDENTIALS = 'auth_credentials'
    HEADER_INSPECTION = 'header_inspection'
    #: Keep one request open while issuing another: a `background` step.
    CONCURRENT_REQUESTS = 'concurrent_requests'
    #: Drive a two-way live exchange: a `live` step.
    LIVE_STREAM = 'live_stream'


class HttpMethod(str, enum.Enum):
    """HTTP method for a raw step."""

    GET = 'GET'
    POST = 'POST'
    PUT = 'PUT'
    DELETE = 'DELETE'


class Ordering(str, enum.Enum):
    """Ordering constraint over a stream's events (spec §7.1)."""

    #: Task states never regress.
    MONOTONIC_STATE = 'monotonic_state'
    #: `generation` only increases. A2A 1.1.
    MONOTONIC_GENERATION = 'monotonic_generation'
    #: Each update is exactly one above the latest `generation` before it.
    #: For a stream that is sent every event. A2A 1.1.
    CONTIGUOUS_GENERATION = 'contiguous_generation'


class Backoff(str, enum.Enum):
    """Delay growth between polling attempts."""

    NONE = 'none'
    LINEAR = 'linear'
    EXPONENTIAL = 'exponential'


class EventMatch(str, enum.Enum):
    """Whether a streamed-event assertion is positional."""

    EXACT_POSITION = 'exact_position'
    ANY_POSITION = 'any_position'


# An assertion subtree. Opaque here — see the module docstring.
Assertion = Any


class _Model(BaseModel):
    """Base for every ACTS model.

    ``extra='forbid'`` throughout: an unknown key is nearly always a typo or
    a stale field name, and silently ignoring it drops the assertion the
    author meant to make. That is the "no test silently dropped" requirement
    from the Phase 2 validator brief, applied here.
    """

    model_config = ConfigDict(extra='forbid')


class Metadata(_Model):
    """Human-facing description of a document. Carries no execution meaning."""

    title: str | None = None
    description: str | None = None
    authors: list[str] | None = None
    license: str | None = None


class Preconditions(_Model):
    """What the SUT must advertise for a test to be applicable (spec §3.3).

    Evaluated against the agent card before the test runs. Unmet means
    *skip*, not fail — a server that does not claim push notifications is not
    non-conformant for lacking them.
    """

    capabilities: dict[str, Any] | None = None
    #: Whether the agent must *require* a credential. Deliberately not a member
    #: of `capabilities`: A2A declares authentication at the top level of the
    #: card, in `securitySchemes` and `securityRequirements`, and
    #: `AgentCapabilities` has no member for it. The corpus gated four MUST-level
    #: tests on `capabilities.authentication` for exactly this reason and they
    #: skipped against every agent ever run.
    authentication: bool | None = None
    skills: list[dict[str, Any]] | None = None
    transport: list[TransportBinding] | None = None
    extensions: list[str] | None = None
    #: A2A versions the agent must serve on the binding under test, each as
    #: `Major.Minor`. For a test that sends a step as a client of a version
    #: other than the one the run targets: an agent that does not serve that
    #: version owes such a request nothing but a refusal.
    protocol_versions: list[str] | None = Field(default=None, min_length=1)
    description: str | None = None

    @model_validator(mode='after')
    def _protocol_versions_are_versions(self) -> Preconditions:
        """Each entry is compared with the versions an agent card lists, so
        one that is not a version could never be met by any agent."""
        for version in self.protocol_versions or ():
            try:
                parse_spec_version(version)
            except ValueError as exc:
                raise ValueError(f'`protocol_versions`: {exc}') from None
        return self


class CollectionMatch(_Model):
    """A wildcard path plus the assertions each matched element must satisfy.

    The escape hatch from `expect`'s positional nesting: `expect` can only say
    "artifact[0]", while `path: task.artifacts[*].parts[*]` says "some part,
    anywhere".
    """

    path: str
    match: dict[str, Assertion]


class NamedAssertion(_Model):
    """An assertion evaluated against a captured value rather than the
    response of the step it is attached to.

    ``source`` is what makes it cross-step — typically ``{{step.response}}``.
    Exactly one of ``match``/``any``/``all``/``none`` gives the check.
    """

    id: str | None = None
    description: str | None = None
    source: str
    path: str | None = None
    match: Assertion = None
    any: CollectionMatch | None = None
    all: CollectionMatch | None = None
    none: CollectionMatch | None = None

    @model_validator(mode='after')
    def _needs_exactly_one_check(self) -> NamedAssertion:
        given = [
            n for n in ('match', 'any', 'all', 'none')
            if getattr(self, n) is not None
        ]
        if not given:
            raise ValueError(
                'needs one of `match`, `any`, `all` or `none`; '
                'without one it asserts nothing'
            )
        if len(given) > 1:
            raise ValueError(
                f'set only one of `match`, `any`, `all`, `none`; got {given}'
            )
        return self


class InlineAssertion(_Model):
    """The body of a standalone ``assertion`` step."""

    source: str
    any: CollectionMatch | None = None
    all: CollectionMatch | None = None
    none: CollectionMatch | None = None

    @model_validator(mode='after')
    def _needs_exactly_one_check(self) -> InlineAssertion:
        given = [n for n in ('any', 'all', 'none') if getattr(self, n) is not None]
        if not given:
            raise ValueError('needs one of `any`, `all` or `none`')
        if len(given) > 1:
            raise ValueError(
                f'set only one of `any`, `all`, `none`; got {given}'
            )
        return self


class RawBlock(_Model):
    """A hand-built HTTP request, bypassing the dispatcher.

    For the tests that assert something about the wire itself — a malformed
    JSON body, an unknown method, a bad ``A2A-Version`` header — which an
    abstract operation cannot express because a well-behaved client would
    never send it.
    """

    method: HttpMethod
    path: str
    headers: dict[str, str] | None = None
    body: Any = None
    body_raw: str | None = Field(
        default=None,
        description='Literal request body, sent unparsed. For payloads that '
                    'are not valid JSON and so cannot go in `body` — the '
                    'ParseError tests need exactly that.',
    )

    @model_validator(mode='after')
    def _body_or_body_raw(self) -> RawBlock:
        if self.body is not None and self.body_raw is not None:
            raise ValueError('set either `body` or `body_raw`, not both')
        return self


class ClientResponseBlock(_Model):
    """A canned wire payload fed to the SDK's own client (spec §10).

    Inverts the usual direction: nothing is sent, and the assertion is about
    what the *client* parsed. Catches the interop bugs where two SDKs
    disagree about a payload neither server ever emits.

    The response is one payload (``wire_payload``), or for an operation that
    is answered with a stream, the events of that stream in order
    (``wire_stream``).
    """

    operation: Operation
    wire_payload: Any = None
    wire_stream: Annotated[list[Any], Field(min_length=1)] | None = Field(
        default=None,
        description='The events of a streaming response, in order, each as it '
                    'appears on the wire.',
    )

    @model_validator(mode='after')
    def _one_canned_response(self) -> ClientResponseBlock:
        given = sorted({'wire_payload', 'wire_stream'} & self.model_fields_set)
        if len(given) != 1:
            raise ValueError(
                f'needs exactly one of `wire_payload` and `wire_stream`; '
                f'got {given or "neither"}'
            )
        if given == ['wire_stream'] and self.wire_stream is None:
            raise ValueError('`wire_stream` lists the events of a stream; got null')
        return self


class Repeat(_Model):
    """Re-dispatch the step until ``until`` holds (spec §9).

    How a test waits for a long-running task without a fixed sleep.
    """

    until: str = Field(
        min_length=1,
        description='Expression over the latest response, e.g. '
                    '"status.state in [TASK_STATE_COMPLETED]". Evaluated by '
                    'the runner.',
    )
    max_attempts: int | None = Field(default=None, ge=1)
    delay_ms: int | None = Field(default=None, ge=0)
    backoff: Backoff | None = None


class ExpectBlock(_Model):
    """Assertions on a non-streaming response.

    Only ``status``, ``headers`` and ``body``. A response field placed directly
    here would make the runner look for a top-level ``task`` on the response
    and always fail, so ``extra='forbid'`` catches it.
    """

    status: Assertion = None
    #: Response header assertions, keyed by header name (case-insensitive).
    #: The only way to verify content types, caching directives and
    #: authentication challenges, none of which appear in the body.
    headers: dict[str, Assertion] | None = None
    body: dict[str, Assertion] | None = None


class ExpectError(_Model):
    """Assert the operation failed, and optionally how."""

    error_type: Assertion = Field(
        default=None,
        description='Abstract error name, or an assertion over it. Optional: '
                    'some requirements mandate that an operation fail without '
                    'mandating which error it fails with, and such a test '
                    'asserts only on `message` or `details`.',
    )
    message: Assertion = None
    #: The error details array — JSON-RPC ``error.data`` (§9.5) and REST
    #: ``error.details`` (§11.6) are the same list of ``@type``-tagged objects,
    #: so one transport-neutral key covers both.
    details: Assertion = None

    @model_validator(mode='after')
    def _known_error_name(self) -> ExpectError:
        """Catch a misspelled error name, without rejecting an assertion.

        A bare string here should be one of the spec's names; anything else
        would never match and the test would fail for the wrong reason. A
        mapping is an assertion (``one_of: [...]``) and is left to the
        evaluator.
        """
        if isinstance(self.error_type, str) and self.error_type not in ERROR_TYPE_NAMES:
            raise ValueError(
                f'unknown error_type {self.error_type!r}; '
                f'expected one of {sorted(ERROR_TYPE_NAMES)} '
                f'or an assertion object'
            )
        return self

    def literal_error_type(self) -> ErrorType | None:
        """The error name when it is a plain one, else ``None``.

        Lets the dispatcher map a single expected error to a wire code
        without re-deriving whether ``error_type`` is a name or an assertion.
        """
        if isinstance(self.error_type, str):
            return ErrorType(self.error_type)
        return None


class EventAssertion(_Model):
    """One expected event within a stream.

    Open-ended on purpose: the payload keys (``status_update``, ``artifact``,
    ``task``, …) are assertion subtrees like any other body, so they are
    accepted as extras rather than enumerated.
    """

    model_config = ConfigDict(extra='allow')

    description: str | None = None
    match: EventMatch | None = None
    index: int | None = Field(default=None, ge=0)
    capture: dict[str, str] | None = Field(
        default=None,
        min_length=1,
        description='Variable name -> dot-path into the event this entry '
                    'matched, in the discriminated form (spec §7). Later '
                    'steps read it as {{<step id>.<name>}}.',
    )


class StreamAssertions(_Model):
    """What may be asserted about the events of one stream (spec §7)."""

    min_count: int | None = Field(default=None, ge=0)
    max_count: int | None = Field(default=None, ge=0)
    timeout_ms: int | None = Field(default=None, ge=0)
    ordering: Ordering | Annotated[list[Ordering], Field(min_length=1)] | None = Field(
        default=None,
        description='One ordering rule, or a list of rules that all apply.',
    )
    events: list[EventAssertion] | None = None
    final_event: dict[str, Assertion] | None = None
    each_event: dict[str, Assertion] | None = None
    stays_open_ms: int | None = Field(
        default=None,
        gt=0,
        description='The stream must still be open this long after its last '
                    'event. The runner then ends the read itself; a stream '
                    'the SUT closes fails the step.',
    )

    def event_captures(self) -> dict[str, str]:
        """Every name an `events` entry captures, with its path."""
        captured: dict[str, str] = {}
        for entry in self.events or ():
            captured.update(entry.capture or {})
        return captured

    def orderings(self) -> frozenset[Ordering]:
        """The ordering rules that apply, however `ordering` was written."""
        if self.ordering is None:
            return frozenset()
        if isinstance(self.ordering, Ordering):
            return frozenset({self.ordering})
        return frozenset(self.ordering)

    @model_validator(mode='after')
    def _only_events_capture(self) -> StreamAssertions:
        for name in ('final_event', 'each_event'):
            if 'capture' in (getattr(self, name) or {}):
                raise ValueError(
                    f'`{name}` takes no `capture`; capture from an `events` '
                    f'entry, which names the one event it reads'
                )
        return self

    @model_validator(mode='after')
    def _one_entry_captures_a_name(self) -> StreamAssertions:
        seen: set[str] = set()
        for entry in self.events or ():
            for name in entry.capture or {}:
                if name in seen:
                    raise ValueError(
                        f'two `events` entries capture {name!r}; which value '
                        f'a later step reads would depend on their order'
                    )
                seen.add(name)
        return self

    @model_validator(mode='after')
    def _counts_are_consistent(self) -> StreamAssertions:
        if (
            self.min_count is not None
            and self.max_count is not None
            and self.min_count > self.max_count
        ):
            raise ValueError(
                f'min_count ({self.min_count}) exceeds '
                f'max_count ({self.max_count}); no stream can satisfy both'
            )
        return self


class StreamPlan(StreamAssertions):
    """One stream of a concurrent set (spec §7.3).

    Assertions about *its* stream, on top of the shared ones in the enclosing
    `expect_stream`.
    """

    description: str | None = None
    #: Read this many events, then hang up. The one control that makes the
    #: streams of a set differ from each other.
    disconnect_after: int | None = Field(default=None, ge=1)

    @model_validator(mode='after')
    def _is_about_its_own_stream(self) -> StreamPlan:
        """Reject a step-level bound here, and a cut that frees the assertions."""
        if self.timeout_ms is not None:
            raise ValueError(
                '`timeout_ms` bounds the step, not one stream of it; the '
                'streams of a set are read under a single deadline'
            )
        if self.disconnect_after is None:
            return self
        if self.stays_open_ms is not None:
            raise ValueError(
                f'disconnect_after ({self.disconnect_after}) has the runner '
                f'hang up, so `stays_open_ms` could not show that the SUT '
                f'kept the stream open'
            )
        if self.max_count is not None:
            raise ValueError(
                f'disconnect_after ({self.disconnect_after}) cuts the stream '
                f'short, so max_count ({self.max_count}) can never be exceeded '
                f'and asserts nothing'
            )
        if self.min_count is not None and self.min_count > self.disconnect_after:
            raise ValueError(
                f'min_count ({self.min_count}) exceeds disconnect_after '
                f'({self.disconnect_after}); the runner stops reading before '
                f'that many events can arrive'
            )
        return self


class ExpectStream(StreamAssertions):
    """Assertions over a stream of events (spec §7).

    Its own assertions apply to every stream the step opens. `streams` opens
    more than one at a time and says what is additionally true of each.
    """

    streams: list[StreamPlan] | None = Field(
        default=None,
        min_length=1,
        description='Open one stream per entry, concurrently, all with this '
                    'step\'s request. Omit for a single stream.',
    )

    @model_validator(mode='after')
    def _the_deadline_outlasts_the_wait(self) -> ExpectStream:
        """A stream is read for longer than it has to be seen open.

        Otherwise the step's deadline passes first, and an agent that keeps
        the stream open as required fails the step.
        """
        waits = [self.stays_open_ms, *(plan.stays_open_ms for plan in self.streams or ())]
        longest = max((wait for wait in waits if wait is not None), default=None)
        if (
            longest is not None
            and self.timeout_ms is not None
            and self.timeout_ms <= longest
        ):
            raise ValueError(
                f'timeout_ms ({self.timeout_ms}) ends the read before a stream '
                f'can be seen open {longest}ms after its last event'
            )
        return self

    def all_event_captures(self) -> dict[str, str]:
        """Every name an `events` entry captures, here or in a `streams` entry."""
        captured = self.event_captures()
        for plan in self.streams or ():
            captured.update(plan.event_captures())
        return captured

    @model_validator(mode='after')
    def _a_capture_names_one_stream(self) -> ExpectStream:
        """An `events` entry captures only on a step that opens one stream.

        With several `streams`, which stream a value came from would be
        decided by arrival order, as for the step's own `capture`.
        """
        plans = self.streams or ()
        if len(plans) > 1:
            if self.event_captures() or any(plan.event_captures() for plan in plans):
                raise ValueError(
                    '`capture` in an `events` entry reads one stream, and this '
                    f'step opens {len(plans)}'
                )
        elif plans:
            both = set(self.event_captures()) & set(plans[0].event_captures())
            if both:
                raise ValueError(
                    f'{sorted(both)} captured by an `events` entry of the step '
                    f'and of its `streams` entry'
                )
        return self

    @model_validator(mode='after')
    def _stays_open_is_not_cut_short(self) -> ExpectStream:
        """The shared block applies to every stream, a cut one included."""
        if self.stays_open_ms is None:
            return self
        for plan in self.streams or ():
            if plan.disconnect_after is not None:
                raise ValueError(
                    '`stays_open_ms` applies to every stream of the step, and '
                    'one of them sets `disconnect_after`; the runner hangs up '
                    'on that stream, so it cannot show the SUT kept it open'
                )
        return self


class ExpectWebhook(_Model):
    """Assertions over what the SUT pushed to the runner's webhook.

    The only assertion in ACTS whose subject is a request the *SUT* made: a
    push notification appears in no response, so without this a delivery test
    can only register a config and hope.

    The runner polls its receiver until `min_count` notifications for
    `task_id` arrive or `timeout_ms` elapses. With `events` it also polls
    until every entry of `events` is decided.
    """

    task_id: str
    min_count: int = Field(default=1, ge=1)
    timeout_ms: int = Field(default=10_000, ge=0)
    #: Asserted against individual deliveries, in the forms `expect_stream`
    #: uses for the events of a stream. How a step waits for one particular
    #: delivery, such as the one that reports the task completed. Unlike
    #: there, an entry takes no `capture` (spec §7).
    events: Annotated[list[EventAssertion], Field(min_length=1)] | None = None

    @model_validator(mode='after')
    def _no_capture_from_a_delivery(self) -> ExpectWebhook:
        if any(entry.capture for entry in self.events or ()) or any(
            'capture' in (getattr(self, name) or {}) for name in ('each_event', 'final_event')
        ):
            raise ValueError('`capture` is not allowed in an `expect_webhook` entry')
        return self
    #: Asserted against every delivered notification's payload.
    each_event: dict[str, Assertion] | None = None
    #: Asserted against the most recent delivery only.
    final_event: dict[str, Assertion] | None = None
    #: Headers on the delivery, matched case-insensitively. Where A2A §4.3.3's
    #: `authentication` credentials are visible, and the only place they are.
    headers: dict[str, Assertion] | None = None
    #: The `X-A2A-Notification-Token` echoed from the config's `token`. A2A
    #: defines that field but no header to carry it, so this is a convention
    #: the SDKs implement differently and a conformance test must not require.
    token: Assertion | None = None


class SubscribeParams(_Model):
    """A request to attach to an existing task, on a live exchange."""

    model_config = ConfigDict(extra='allow')

    id: str
    lastSeenGeneration: int | str | None = None  # noqa: N815 - the wire name


class LiveRequest(_Model):
    """One request a client sends on a live exchange.

    Exactly one of three kinds. The names are those of ACTS and not of the
    wire, so a test does not change if A2A renames a member.
    """

    send_message: dict[str, Any] | None = Field(
        default=None,
        description='A message, written as the `params` of `send_message` are.',
    )
    subscribe: SubscribeParams | None = None
    unrecognized: Literal[True] | None = Field(
        default=None,
        description='A request of a kind the SUT cannot know, as one from a '
                    'later minor version would be.',
    )

    @model_validator(mode='before')
    @classmethod
    def _unrecognized_is_written_true(cls, data: Any) -> Any:
        """`true` and nothing else: not `1`, which a literal would let pass."""
        if isinstance(data, dict) and data.get('unrecognized', True) is not True:
            raise ValueError('`unrecognized` takes only `true`')
        return data

    @model_validator(mode='after')
    def _exactly_one_kind_of_request(self) -> LiveRequest:
        given = [
            name for name in ('send_message', 'subscribe', 'unrecognized')
            if getattr(self, name) is not None
        ]
        if len(given) != 1:
            raise ValueError(
                f'a live request is exactly one of `send_message`, `subscribe` '
                f'and `unrecognized: true`; got {given or "none of them"}'
            )
        return self


class UplinkRequest(LiveRequest):
    """A request sent after the one that opened the exchange."""

    id: str | None = Field(default=None, min_length=1)
    description: str | None = None
    after_event: dict[str, Assertion] | None = Field(
        default=None,
        description='Hold this request until an event that matches has '
                    'arrived from the SUT.',
    )
    expect_ack: dict[str, Assertion] | None = Field(
        default=None,
        description='Asserted on the response to this request, on a binding '
                    'where a request of the exchange has one of its own.',
    )


class LiveExchange(_Model):
    """A two-way exchange with the SUT (`SendLiveMessage`, from A2A 1.1).

    The client keeps sending requests while the SUT streams events. ``open``
    is the request that starts it and ``uplink`` the requests that follow, in
    order.
    """

    open: LiveRequest
    uplink: Annotated[list[UplinkRequest], Field(min_length=1)] | None = None


class StepKind(str, enum.Enum):
    """Which of the step forms a step is (spec §4)."""

    OPERATION = 'operation'
    RAW = 'raw'
    CLIENT = 'client'
    WEBHOOK = 'webhook'
    ASSERTION = 'assertion'
    LIVE = 'live'


class Step(_Model):
    """One step of a test.

    The CDDL writes ``step`` as a union of disjoint records. This is one
    model with a validator instead, because a pydantic union reports a failure
    as parallel "did not match" branches — for a step with a typo, the
    real error is buried in whichever branch was closest. One model can say
    "a raw step cannot carry `params`" directly.

    Use :meth:`kind` rather than testing fields, so the runner's dispatch
    stays in one place.
    """

    id: StepId
    description: str | None = None

    # -- the step kinds; exactly one must be present ---------------------
    operation: Operation | None = None
    raw: RawBlock | None = None
    client_response: ClientResponseBlock | None = None
    expect_webhook: ExpectWebhook | None = None
    assertion: InlineAssertion | None = None
    live: LiveExchange | None = None

    # -- operation-step payload -----------------------------------------
    params: dict[str, Any] | None = None

    # -- outcome assertions ----------------------------------------------
    expect: ExpectBlock | None = None
    expect_error: ExpectError | None = None
    expect_stream: ExpectStream | None = None
    expect_parsed: dict[str, Assertion] | None = None

    # -- extras ------------------------------------------------------------
    capture: dict[str, str] | None = Field(
        default=None,
        description='Variable name -> dot-path into this step\'s response. '
                    'Later steps read it as {{<step id>.<name>}}.',
    )
    assertions: list[NamedAssertion] | None = None
    repeat: Repeat | None = None
    delay_ms: int | None = Field(default=None, ge=0)
    a2a_version: str | None = Field(
        default=None,
        min_length=1,
        description='Sent as `A2A-Version` on this step in place of the '
                    'version the run targets. The step is sent as a client of '
                    'that version would send it.',
    )
    min_duration_ms: int | None = Field(
        default=None,
        ge=0,
        description='The response must not arrive sooner than this after the '
                    'request was sent. Shows that the SUT held the request.',
    )
    max_duration_ms: int | None = Field(
        default=None,
        ge=0,
        description='The response must arrive within this long. Shows that '
                    'the SUT answered at once.',
    )
    background: bool | None = Field(
        default=None,
        description='Send the request, leave it open and go on to the next '
                    'step. The step is evaluated after the last step of the '
                    'test.',
    )

    def kind(self) -> StepKind:
        """Which form this step takes. Total, given validation passed."""
        if self.operation is not None:
            return StepKind.OPERATION
        if self.raw is not None:
            return StepKind.RAW
        if self.client_response is not None:
            return StepKind.CLIENT
        if self.expect_webhook is not None:
            return StepKind.WEBHOOK
        if self.live is not None:
            return StepKind.LIVE
        return StepKind.ASSERTION

    @model_validator(mode='after')
    def _exactly_one_kind(self) -> Step:
        present = [
            n for n in
            ('operation', 'raw', 'client_response', 'expect_webhook', 'assertion', 'live')
            if getattr(self, n) is not None
        ]
        if not present:
            raise ValueError(
                'a step needs one of `operation`, `raw`, `client_response`, '
                '`expect_webhook`, `assertion` or `live`'
            )
        if len(present) > 1:
            raise ValueError(
                f'a step has exactly one kind; got {present}'
            )
        return self

    @model_validator(mode='after')
    def _fields_match_the_kind(self) -> Step:
        """Reject fields the step's kind cannot act on.

        Left unchecked these read as working assertions and are simply never
        evaluated — a test that passes while testing nothing, which is worse
        than one that fails.
        """
        kind = self.kind()

        if self.operation is Operation.SEND_LIVE_MESSAGE:
            raise ValueError(
                '`send_live_message` is a two-way exchange; an operation step '
                'sends one request and reads one response, and cannot drive it'
            )

        if kind is not StepKind.OPERATION and self.params is not None:
            raise ValueError(f'`params` belongs to an operation step, not a {kind.value} step')

        if kind is not StepKind.CLIENT and self.expect_parsed is not None:
            raise ValueError(
                '`expect_parsed` belongs to a client_response step; use '
                '`expect` for a response from the SUT'
            )
        if kind is StepKind.CLIENT:
            if self.expect_parsed is None:
                raise ValueError(
                    'a client_response step needs `expect_parsed` — without it '
                    'the payload is parsed and nothing is asserted'
                )
            for name in ('expect', 'expect_error', 'expect_stream', 'capture', 'repeat'):
                if getattr(self, name) is not None:
                    raise ValueError(
                        f'`{name}` belongs to a step that talks to the SUT; a '
                        f'client_response step sends nothing'
                    )

        if kind is StepKind.WEBHOOK:
            for name in ('expect', 'expect_error', 'expect_stream', 'capture', 'repeat'):
                if getattr(self, name) is not None:
                    raise ValueError(
                        f'`{name}` asserts on a reply to a request the runner '
                        f'made; a webhook step reads what the SUT delivered '
                        f'out of band and has no reply to assert on'
                    )

        if kind is StepKind.LIVE:
            # The response to the request that opens the exchange is the
            # stream of the SUT's events, so the step is asserted as a stream
            # is, or as a refusal to open one.
            for name in ('expect', 'assertions', 'delay_ms'):
                if getattr(self, name) is not None:
                    raise ValueError(
                        f'`{name}` is not a field of a live step; it takes '
                        f'`expect_stream`, `expect_error`, `capture` and '
                        f'`a2a_version`'
                    )
            if self.expect_error is not None and self.live.uplink is not None:
                raise ValueError(
                    'set either `expect_error` or `live.uplink`, not both: a '
                    'SUT that refuses to open the exchange is sent nothing '
                    'further'
                )

        if kind is StepKind.ASSERTION:
            for name in ('expect', 'expect_error', 'expect_stream', 'capture', 'repeat'):
                if getattr(self, name) is not None:
                    raise ValueError(
                        f'`{name}` belongs to a step that talks to the SUT; an '
                        f'assertion step only re-checks captured values'
                    )

        # `expect_error` on a raw step is explicitly allowed (spec §4.4) — the
        # runner maps the wire error back to an abstract name — so it is not
        # checked here.

        if (
            self.expect is not None
            and self.expect.body is not None
            and self.expect_error is not None
        ):
            # `expect.status` alongside `expect_error` is coherent (a JSON-RPC
            # error rides an HTTP 200), but a success *body* and a failure are
            # not both assertable about one call.
            raise ValueError(
                'set either `expect.body` or `expect_error`, not both — a call '
                'cannot both return a body and fail'
            )
        if self.expect_error is not None and self.expect_stream is not None:
            raise ValueError('set either `expect_error` or `expect_stream`, not both')

        if self.expect_stream is not None and self.capture:
            both = set(self.capture) & set(self.expect_stream.all_event_captures())
            if both:
                raise ValueError(
                    f'{sorted(both)} captured both by the step and by an '
                    f'`events` entry; a later step could not tell which it reads'
                )

        streams = self.expect_stream.streams if self.expect_stream else None
        if self.capture and streams and len(streams) > 1:
            raise ValueError(
                f'`capture` reads one response, and this step opens '
                f'{len(streams)} streams; which of them a value came from '
                f'would be decided by arrival order'
            )

        if self.repeat is not None and kind is not StepKind.OPERATION:
            raise ValueError(f'`repeat` re-dispatches an operation; not valid on a {kind.value} step')

        if self.a2a_version is not None and kind not in (StepKind.OPERATION, StepKind.LIVE):
            if kind is StepKind.RAW:
                raise ValueError(
                    '`a2a_version` belongs to an operation step; a raw step '
                    'writes its own `A2A-Version` header'
                )
            raise ValueError(
                f'`a2a_version` belongs to an operation step or a live step, '
                f'not a {kind.value} step'
            )

        bounds = {
            name: getattr(self, name)
            for name in ('min_duration_ms', 'max_duration_ms')
            if getattr(self, name) is not None
        }
        for name in bounds:
            if kind is not StepKind.OPERATION:
                raise ValueError(
                    f'`{name}` times the response to an operation; not valid '
                    f'on a {kind.value} step'
                )
            if self.repeat is not None:
                raise ValueError(
                    f'`{name}` times one request, and `repeat` sends several; '
                    f'which of them it bounds would be undefined'
                )
            if self.expect_stream is not None:
                raise ValueError(
                    f'`{name}` times a single response, and this step reads a '
                    f'stream; bound a stream with `timeout_ms` or `stays_open_ms`'
                )
        if len(bounds) == 2 and self.min_duration_ms > self.max_duration_ms:
            raise ValueError(
                f'min_duration_ms ({self.min_duration_ms}) exceeds '
                f'max_duration_ms ({self.max_duration_ms}); no response can '
                f'satisfy both'
            )

        if self.background is not None and kind is not StepKind.OPERATION:
            raise ValueError(
                f'`background` keeps the request of an operation open; not '
                f'valid on a {kind.value} step'
            )
        if self.background and self.repeat is not None:
            raise ValueError(
                '`repeat` sends a request again once it is answered, and a '
                'background step is answered after the steps that follow it; '
                'set one or the other'
            )

        return self


class Test(_Model):
    """One conformance test: a precondition set and an ordered list of steps.

    Steps within a test share a scope — later ones read earlier captures — so
    a test is the isolation unit. The runner gives each a fresh scope.
    """

    # Named for the domain, not for pytest — which would otherwise try to
    # collect it as a test class wherever it is imported.
    __test__ = False

    id: str = Field(min_length=1)
    name: str
    description: str | None = None
    spec_ref: str | None = Field(
        default=None,
        description='Where in the A2A spec the requirement lives. What makes '
                    'a conformance report traceable rather than a bare tally.',
    )
    level: Level
    tags: list[str] | None = None
    transport: list[TransportBinding] | None = Field(
        default=None,
        description='Restrict to these bindings. Set when the test asserts '
                    'something binding-specific (a JSON-RPC envelope, an HTTP '
                    'status); omit for anything transport-agnostic.',
    )
    preconditions: Preconditions | None = None
    requires_behaviors: list[str] | None = Field(
        default=None,
        description='`tck-*` prefixes the SUT must implement. An SDK that '
                    'lacks one FAILS the test rather than skipping it — the '
                    'point is that lagging support stays visible.',
    )
    origin: str | None = None
    min_spec_version: str | None = Field(
        default=None,
        description='Oldest A2A version the test applies to, inclusive. Omit '
                    'for a requirement every version has.',
    )
    max_spec_version: str | None = Field(
        default=None,
        description='Newest A2A version the test applies to, inclusive. Omit '
                    'for a requirement later versions keep.',
    )
    runner_requirements: list[RunnerRequirement] | None = None
    steps: list[Step] = Field(min_length=1)
    assertions: list[NamedAssertion] | None = Field(
        default=None,
        description='Evaluated once, after every step. For cross-step checks '
                    'that belong to no single step.',
    )

    @model_validator(mode='after')
    def _step_ids_are_unique(self) -> Test:
        """Duplicate step ids make ``{{id.var}}`` ambiguous.

        Which of two same-named steps a capture refers to would be decided by
        iteration order — invisible in the file, and silently wrong.
        """
        seen: set[str] = set()
        for step in self.steps:
            if step.id in seen:
                raise ValueError(
                    f'duplicate step id {step.id!r}; capture references like '
                    f'{{{{{step.id}.x}}}} would be ambiguous'
                )
            seen.add(step.id)
        return self

    @model_validator(mode='after')
    def _version_range_is_well_formed(self) -> Test:
        """Both bounds must be versions, and the range must not be empty.

        A bound that does not parse cannot be compared with the run version,
        and a range whose minimum is above its maximum selects the test for no
        run at all, which would remove it from every report without a word.
        """
        low = self.min_spec_version
        high = self.max_spec_version
        for name, bound in (('min_spec_version', low), ('max_spec_version', high)):
            if bound is not None:
                try:
                    parse_spec_version(bound)
                except ValueError as exc:
                    raise ValueError(f'`{name}`: {exc}') from None
        if (
            low is not None
            and high is not None
            and parse_spec_version(low) > parse_spec_version(high)
        ):
            raise ValueError(
                f'`min_spec_version` {low} is newer than `max_spec_version` '
                f'{high}, so the test would apply to no version'
            )
        return self

    @model_validator(mode='after')
    def _raw_only_tests_name_a_transport(self) -> Test:
        """Spec §4.4: a test of only raw steps MUST set ``transport``.

        A raw step hard-codes one binding's method, path and body. Without the
        filter the test also runs against the other two, where it fails for a
        reason that has nothing to do with conformance.
        """
        if not self.steps or self.transport:
            return self
        if all(step.kind() is StepKind.RAW for step in self.steps):
            raise ValueError(
                'a test whose steps are all raw must declare `transport`; raw '
                'requests are binding-specific and would fail against the others'
            )
        return self

    @model_validator(mode='after')
    def _declares_the_runner_features_it_uses(self) -> Test:
        """These five MUST be declared, not left implied.

        §3.2 leaves `runner_requirements` optional in general; these are its
        exceptions, because here the alternative is silent. Declared in prose
        only, `STREAM-MULTI-001/002` and `STREAM-RESUB-001` demanded
        concurrency and a disconnect no runner had, ran a single undisturbed
        stream instead, and passed.
        """
        declared = set(self.runner_requirements or ())
        for step in self.steps:
            stream = step.expect_stream
            plans = (stream.streams if stream else None) or ()
            for requirement, used, feature in (
                (RunnerRequirement.WEBHOOK_ENDPOINT,
                 step.kind() is StepKind.WEBHOOK,
                 'reads what the SUT delivered out of band'),
                (RunnerRequirement.CONCURRENT_STREAMS, len(plans) > 1,
                 f'opens {len(plans)} streams at once'),
                (RunnerRequirement.STREAM_DISCONNECT,
                 any(plan.disconnect_after is not None for plan in plans),
                 'disconnects mid-stream'),
                (RunnerRequirement.CONCURRENT_REQUESTS, bool(step.background),
                 'stays open while the steps after it run'),
                (RunnerRequirement.LIVE_STREAM, step.kind() is StepKind.LIVE,
                 'drives a live exchange'),
            ):
                if used and requirement not in declared:
                    raise ValueError(
                        f'step {step.id!r} {feature}, so the test must declare '
                        f'`runner_requirements: [{requirement.value}]` — a runner '
                        f'without it has to skip rather than run something weaker'
                    )
        return self

    def behaviors(self) -> frozenset[str]:
        """The `tck-*` prefixes this test needs from the SUT."""
        return frozenset(self.requires_behaviors or ())

    def applies_to(self, transport: TransportBinding) -> bool:
        """Should this test run against ``transport``?

        An unrestricted test runs against every binding — that is the whole
        value of abstract operations.
        """
        return not self.transport or transport in self.transport

    def applies_to_version(self, spec_version: str) -> bool:
        """Is this test part of a run that targets ``spec_version``?

        Both bounds are inclusive, and a test that declares neither applies to
        every version.
        """
        version = parse_spec_version(spec_version)
        if (
            self.min_spec_version is not None
            and version < parse_spec_version(self.min_spec_version)
        ):
            return False
        return (
            self.max_spec_version is None
            or version <= parse_spec_version(self.max_spec_version)
        )

    def version_range(self) -> str:
        """The declared range in words, for a message about a test left out."""
        low, high = self.min_spec_version, self.max_spec_version
        if low and high:
            return f'A2A {low}' if low == high else f'A2A {low} to {high}'
        if low:
            return f'A2A {low} and newer'
        if high:
            return f'A2A {high} and older'
        return 'every A2A version'


class Suite(_Model):
    """A named group of tests. The unit the report is grouped by."""

    id: str = Field(min_length=1)
    name: str
    description: str | None = None
    tags: list[str] | None = None
    tests: list[Test] = Field(min_length=1)

    @model_validator(mode='after')
    def _test_ids_are_unique(self) -> Suite:
        seen: set[str] = set()
        for test in self.tests:
            if test.id in seen:
                raise ValueError(f'duplicate test id {test.id!r} in suite {self.id!r}')
            seen.add(test.id)
        return self


class ActsDocument(_Model):
    """One ``*.acts.yaml`` file.

    Two roles share this shape: a *manifest* (``include:``, listing other
    files — ``suite.acts.yaml``) and a *suite file* (``suites:``). A file may
    do both; it must do at least one, or it declares nothing.
    """

    acts_version: str
    spec_version: str
    spec_ref: str | None = None
    metadata: Metadata | None = None
    variables: dict[str, str] | None = Field(
        default=None,
        description='Document-scoped `{{name}}` substitutions. Values are '
                    'strings; a runner may inject its own (SUT_BASE_URL and '
                    'the like) over the top.',
    )
    include: list[str] | None = Field(
        default=None,
        description='Sibling files to pull in, resolved relative to this '
                    "file's directory.",
    )
    suites: list[Suite] | None = None

    @model_validator(mode='after')
    def _declares_something(self) -> ActsDocument:
        if not self.include and not self.suites:
            raise ValueError(
                'needs `include` or `suites`; a document with neither '
                'contributes no tests'
            )
        return self

    @model_validator(mode='after')
    def _suite_ids_are_unique(self) -> ActsDocument:
        seen: set[str] = set()
        for suite in self.suites or ():
            if suite.id in seen:
                raise ValueError(f'duplicate suite id {suite.id!r}')
            seen.add(suite.id)
        return self

    def tests_newer_than_document(self) -> list[Test]:
        """Tests whose `min_spec_version` is above the document's `spec_version`.

        A run may not go past the version a document was written against, and
        such a test is part of no run below its minimum, so no run selects it.
        Left alone it would be missing from every report without a word.

        Empty for a document whose `spec_version` is not a version: a run
        refuses that document as a whole.
        """
        try:
            newest = parse_spec_version(self.spec_version)
        except ValueError:
            return []
        return [
            test
            for suite in self.suites or ()
            for test in suite.tests
            if test.min_spec_version is not None
            and parse_spec_version(test.min_spec_version) > newest
        ]


def is_acts_document(raw: object) -> bool:
    """Does this parsed mapping look like an ACTS document?

    ``acts_version`` is the discriminator, mirroring how a traversal scenario
    is identified by its ``schema:`` key. Lets one directory hold both kinds
    without either loader guessing.
    """
    return isinstance(raw, dict) and 'acts_version' in raw


__all__ = [
    'ACTS_VERSION',
    'DEFAULT_SPEC_VERSION',
    'ERROR_TYPE_NAMES',
    'ActsDocument',
    'Assertion',
    'Backoff',
    'ClientResponseBlock',
    'CollectionMatch',
    'ErrorType',
    'EventAssertion',
    'EventMatch',
    'ExpectBlock',
    'ExpectError',
    'ExpectStream',
    'ExpectWebhook',
    'HttpMethod',
    'InlineAssertion',
    'Level',
    'Metadata',
    'NamedAssertion',
    'Operation',
    'Ordering',
    'Preconditions',
    'RawBlock',
    'Repeat',
    'RunnerRequirement',
    'Step',
    'StepKind',
    'StreamAssertions',
    'StreamPlan',
    'Suite',
    'Test',
    'TransportBinding',
    'is_acts_document',
    'parse_spec_version',
]
