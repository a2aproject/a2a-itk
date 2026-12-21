"""Execute ACTS tests against one SUT (spec §9, §12, §13.3).

The runner is the part that decides *what happened*. Everything it needs in
order to decide already exists: `loader.py` produced the plan, `dispatcher/`
performs a call on one binding, and `assertions.py` and `variables.py` say
what a response means. This module sequences them and turns the outcome into
results the report writer can serialize.

Two distinctions carry most of the design.

**Fail is not error.** A `fail` is a statement about the SUT: it answered, and
its answer did not conform. An `error` is a statement about the run: the call
could not be completed, or the test referred to a variable nobody defined.
Reporting the second as the first would put a bug in our runner into someone
else's conformance record, so the two are kept apart everywhere.

**Skip is not fail either.** A SUT that does not advertise push notifications
is not non-conformant for lacking them (§12.5), and neither is one reached
over a binding the test does not target (§12.3). Missing `tck-*` behaviors are
the deliberate exception: those **fail**, because a skip would let an SDK's
lagging support disappear quietly from its own report.

Scope: operation, raw and `client_response` steps all execute, the last (§10)
by having the SUT's own client parse a canned payload, since no A2A operation
asks a server what its client would have read; a step whose operation streams
is read as a stream. `assertion` is the one step kind with no execution path,
and the corpus contains none. A test can still be skipped for four reasons: it
targets another binding, it needs a runner capability this run does not
provide, its preconditions are unmet, or it contains a step kind that does not
execute.

Steps run one after another, with one exception: a `background` step. Its
request is sent, the steps after it run while it is open, and it is evaluated
after the last of them. It is how a test sends a message to a task while a
subscription to that task is being read.

A `live` step is one step that does both at once: it reads the events of a
two-way exchange while it sends the requests of the test into it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import functools
import math
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Final, NamedTuple, TypeVar

from pyproto import a2a_pb2

from pydantic import BaseModel

from test_suite.acts.assertions import (
    AssertionResult,
    Failure,
    UntilError,
    evaluate_body,
    evaluate_headers,
    evaluate_error,
    evaluate_named,
    evaluate_status,
    evaluate_until,
)
from test_suite.acts.dispatcher.base import (
    DispatchError,
    Dispatcher,
    ExchangeEnded,
    LiveExchange,
    MalformedResponse,
    StreamEvent,
    StreamNotOpened,
    WireError,
    WireResponse,
)
from test_suite.acts.dispatcher.params import adapt, stream_request
from test_suite.acts.loader import LoadedSuite
from test_suite.acts.schema import (
    DEFAULT_SPEC_VERSION,
    Backoff,
    ExpectStream,
    Level,
    LiveRequest,
    Operation,
    RawBlock,
    RunnerRequirement,
    Step,
    StepKind,
    StreamPlan,
    Test,
    TransportBinding,
    UplinkRequest,
    parse_spec_version,
)
from test_suite.acts.streaming import (
    StreamedEvent,
    awaits_events,
    evaluate_events,
    evaluate_stream,
    event_matches,
    matched_event,
    normalize,
)
from test_suite.acts.wire_map import (
    VERSION_HEADER,
    binding_for_operation,
    card_interfaces,
    interface_serving,
    interface_version,
)
from test_suite.acts.variables import (
    MISSING,
    PathError,
    Scope,
    UnresolvedVariable,
    read_path,
)


_M = TypeVar('_M', bound=BaseModel)

#: Spec §9's defaults for a `repeat` block that does not give its own.
DEFAULT_MAX_ATTEMPTS = 10
DEFAULT_DELAY_MS = 1000

#: How long to read a stream whose `expect_stream` sets no `timeout_ms`.
#:
#: Every streaming step in the corpus is such a step — not one declares
#: `timeout_ms` and not one declares `max_count` — so without a backstop a SUT
#: that opens a stream and never closes it hangs the run indefinitely and
#: produces no report at all. §7 gives no default, so this is the runner's own.
#:
#: 30s is the budget the corpus already asks for on the unary path
#: (`delay_ms: 2000` × `max_attempts: 15`), which keeps a streaming step as
#: patient as a polled one rather than inventing a second notion of "too slow".
DEFAULT_STREAM_TIMEOUT_MS: Final = 30_000

#: The variable through which a test reads the version the run targets. A raw
#: step is sent exactly as written, so this is how one carries the run's
#: version in a header it spells out itself.
SPEC_VERSION_VARIABLE = 'specVersion'

#: How often a webhook step re-reads the receiver while waiting.
_WEBHOOK_POLL_S: Final = 0.25

#: Step kinds the runner can execute.
EXECUTABLE_KINDS: Final[frozenset[StepKind]] = frozenset({
    StepKind.OPERATION, StepKind.RAW, StepKind.CLIENT, StepKind.WEBHOOK,
    StepKind.LIVE,
})

#: How long a request of a live exchange that was on its way when the downlink
#: ended is given to be answered. On an HTTP binding such a request is a call
#: of its own, and the SUT may close the downlink before it has answered it.
_ACK_GRACE_S: Final = 5.0

#: The behaviour a `client_response` step is delivered through (ACTS §10).
#:
#: §10 defines the step format but not how a runner reaches the SUT's
#: *client* — no A2A operation asks a server "what would your client have
#: parsed from these bytes". So the payload rides an ordinary `send_message`
#: naming this prefix, and the agent runs it through its own client and
#: returns the result. That is a §11 behaviour like any other, which is why it
#: needs no new endpoint; it is nonetheless a contract §10 does not define, so
#: a SUT that has not implemented it fails these tests rather than skipping.
CLIENT_PARSE_BEHAVIOR: Final = 'tck-client-parse'


class Outcome(str, enum.Enum):
    """Per-test and per-step result (spec §13.3)."""

    PASS = 'pass'
    FAIL = 'fail'
    SKIP = 'skip'
    ERROR = 'error'


@dataclass(frozen=True, slots=True)
class FailureDetail:
    """Why something failed, shaped as §13.3's `failure-detail`."""

    message: str
    step_id: str | None = None
    expected: str | None = None
    actual: str | None = None
    assertion_path: str | None = None

    @classmethod
    def from_assertion(cls, failure: Failure, step_id: str | None = None) -> FailureDetail:
        detail = failure.as_detail()
        return cls(
            message=detail['message'],
            step_id=step_id,
            expected=detail.get('expected'),
            actual=detail.get('actual'),
            assertion_path=detail.get('assertion_path'),
        )

    def as_json(self) -> dict[str, str]:
        """Drop the fields §13.3 marks optional when they are unset."""
        out = {'message': self.message}
        for name in ('step_id', 'expected', 'actual', 'assertion_path'):
            value = getattr(self, name)
            if value is not None:
                out[name] = value
        return out


@dataclass(frozen=True, slots=True)
class StepResult:
    """One executed step.

    `attempts` and `checks` are ours rather than §13.3's: the first says
    whether a poll converged or ran out, the second how many comparisons
    actually ran. The report writer emits only the spec's fields.
    """

    id: str
    result: Outcome
    duration_ms: int
    failure: FailureDetail | None = None
    attempts: int = 1
    checks: int = 0


@dataclass(frozen=True, slots=True)
class TestResult:
    """One test's outcome (spec §13.3 `test-result`)."""

    # Named for the domain; without this pytest collects it wherever it is
    # imported, same as `schema.Test`.
    __test__ = False

    id: str
    name: str
    level: Level
    result: Outcome
    duration_ms: int
    skip_reason: str | None = None
    #: The deviation mode this verdict came from (spec §12.8), or None for the
    #: default SUT. A result obtained from a differently-configured instance is
    #: not interchangeable with one from the agent the rest of the run tested,
    #: and a report that does not say so overstates what was covered.
    configuration: str | None = None
    failure: FailureDetail | None = None
    steps: tuple[StepResult, ...] = ()


def _delay_seconds(base_ms: int, attempt: int, backoff: Backoff) -> float:
    """How long to wait before attempt ``attempt + 1``."""
    if backoff is Backoff.LINEAR:
        return base_ms * attempt / 1000
    if backoff is Backoff.EXPONENTIAL:
        return base_ms * (2 ** (attempt - 1)) / 1000
    return base_ms / 1000


def _declared_timeout_ms(expect: Any | None) -> int | None:
    """The step's own `timeout_ms`, or `None` if it left the stream unbounded.

    `expect` is absent when a streaming operation asserts only that the call
    fails, so "no block" and "a block that sets no timeout" mean the same thing
    here: nothing the SUT can be held to.
    """
    return None if expect is None else expect.timeout_ms


class _Reading(NamedTuple):
    """What reading one stream produced."""

    events: list[StreamedEvent]
    #: The HTTP status the stream opened with, where the binding has one.
    status: int | None
    #: The read was cut short by the step's deadline.
    timed_out: bool
    #: The SUT ended the stream, as against this runner ceasing to read it.
    closed_by_sut: bool


@dataclass(eq=False)
class _Background:
    """A background step whose request is out and whose result is to come."""

    step: Step
    started: float
    #: The exchange with the SUT. Its result is the response, or what reading
    #: the step's streams produced.
    exchange: asyncio.Future[Any]
    #: Turns what the exchange produced into the step's result.
    conclude: Callable[[Any], StepResult]
    #: The exchange was over before the next step started: the request could
    #: not be sent, or no stream of the step produced an event. Nothing a
    #: later step did can have changed how it went.
    over_at_once: bool = False
    #: Why the first event of its stream did not give the step's `capture`,
    #: if it did not. The steps that follow cannot use what was not captured.
    missed: str | None = None


@dataclass(eq=False)
class _Uplink:
    """How far the sending side of a live exchange has come.

    Kept apart from the coroutine that sends. That coroutine is stopped when
    the downlink ends, and what it had done by then is what the step reports.
    """

    #: The downlink events so far, in order.
    events: list[StreamedEvent] = field(default_factory=list)
    #: Set, and replaced, each time an event arrives.
    arrived: asyncio.Event = field(default_factory=asyncio.Event)
    #: Positions of the events that have released a held request. An event
    #: releases one request and is not considered for another.
    used: set[int] = field(default_factory=set)
    #: How many of the step's uplink requests have been sent.
    sent: int = 0
    #: A request is on its way and has not been answered.
    sending: bool = False
    #: The downlink has ended, so nothing more is to be sent.
    over: bool = False
    #: What became of the next request, in words that follow its name in a
    #: report.
    stopped: str = 'was never sent: the downlink produced no event'
    #: What the acknowledgments came to.
    result: AssertionResult = field(default_factory=AssertionResult)
    #: Why the first event did not give the step's `capture`, if it did not.
    #: The requests that follow name what it would have captured.
    missed: str | None = None

    def note(self, event: StreamedEvent) -> None:
        """Record one more downlink event."""
        self.events.append(event)
        arrived, self.arrived = self.arrived, asyncio.Event()
        arrived.set()

    async def first_event(self) -> None:
        """Wait until the downlink has produced an event."""
        while not self.events:
            await self.arrived.wait()

    async def released_by(self, wanted: Mapping[str, Any]) -> bool:
        """Wait for an event that matches ``wanted`` and has released nothing.

        ``False`` when the downlink ends without one.
        """
        seen = 0
        while True:
            while seen < len(self.events):
                if seen not in self.used and event_matches(wanted, self.events[seen]):
                    self.used.add(seen)
                    return True
                seen += 1
            if self.over:
                return False
            await self.arrived.wait()


def _uplink_label(request: UplinkRequest, index: int) -> str:
    """How a report names one uplink request: its id, or its position."""
    return repr(request.id) if request.id else f'#{index + 1}'


async def _until_either(exchange: asyncio.Future[Any], signal: Awaitable[Any]) -> None:
    """Wait for ``signal``, or for the exchange to be over, whichever is first.

    An exchange that is over will never give the signal: a request that was
    refused has no first event, and one that could not be sent never left.
    """
    waiter = asyncio.ensure_future(signal)
    try:
        await asyncio.wait({exchange, waiter}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        # The run is being torn down. Nothing else holds the exchange yet.
        exchange.cancel()
        raise
    finally:
        waiter.cancel()


def _plans(block: Any | None) -> tuple[StreamPlan | None, ...]:
    """The streams a step opens: one per `streams` entry, or a single one."""
    return tuple(block.streams) if block is not None and block.streams else (None,)


def _stays_open_ms(block: Any | None, plan: StreamPlan | None) -> int | None:
    """How long a stream has to stay open: the longer of its own bound and
    the step's, which applies to every stream."""
    bounds = [
        part.stays_open_ms for part in (block, plan)
        if part is not None and part.stays_open_ms is not None
    ]
    return max(bounds, default=None)


def _evaluate_duration(step: Step, elapsed_ms: float) -> AssertionResult:
    """Compare how long a response took with the step's duration bounds.

    The only way to observe that a server held a request open, or that it
    answered at once: no assertion on the response can show either.
    """
    result = AssertionResult()
    low, high = step.min_duration_ms, step.max_duration_ms
    if low is not None and elapsed_ms < low:
        took = math.floor(elapsed_ms)
        result += _duration_failure(
            'min_duration_ms', f'at least {low}ms', f'{took}ms',
            f'the response arrived after {took}ms',
        )
    elif low is not None:
        result += AssertionResult(checks=1)
    if high is not None and elapsed_ms > high:
        took = math.ceil(elapsed_ms)
        result += _duration_failure(
            'max_duration_ms', f'at most {high}ms', f'{took}ms',
            f'the response arrived after {took}ms',
        )
    elif high is not None:
        result += AssertionResult(checks=1)
    return result


def _held_too_long(step: Step) -> AssertionResult:
    """A request the SUT had not answered at the step's `max_duration_ms`.

    The request is abandoned then. Waiting on would show only how late the
    response is, and that after the transport's own timeout, minutes later.
    """
    longest = step.max_duration_ms
    return _duration_failure(
        'max_duration_ms', f'at most {longest}ms', 'no response',
        f'no response after {longest}ms',
    )


def _duration_failure(
    bound: str, wanted: str, actual: str, happened: str
) -> AssertionResult:
    """A step whose response time was outside ``bound``."""
    failure = Failure(
        'duration', bound, wanted, actual,
        f'{happened}; the step requires that it take {wanted}',
    )
    return AssertionResult((failure,), 1)


def _stream_label(index: int, total: int) -> str:
    """"stream 1 of 2 " when there are several, "" when there is one."""
    return '' if total == 1 else f'stream {index} of {total} '


def _within_stream(
    result: AssertionResult, index: int, plan: StreamPlan | None
) -> AssertionResult:
    """Attribute a failure to the stream of a set that produced it.

    The members of a set are not interchangeable, so "got 1 event" has to say
    which of them fell short.
    """
    if result.ok:
        return result
    named = (plan.description if plan is not None else None) or f'stream {index}'
    return AssertionResult(
        tuple(
            replace(
                failure,
                path=f'streams[{index}].{failure.path}',
                message=f'{named}: {failure.message}',
            )
            for failure in result.failures
        ),
        result.checks,
    )


async def _hang_up(source: AsyncIterator[StreamEvent], *, required: bool) -> None:
    """Close the stream now, rather than leaving it to a garbage collection.

    An async generator abandoned at a `yield` holds its response open until it
    is collected; closing it unwinds the dispatcher's `async with
    client.stream(...)`, which is what puts the disconnect on the wire.

    ``required`` raises rather than disconnecting nothing quietly.
    """
    aclose = getattr(source, 'aclose', None)
    if aclose is None:
        if required:
            raise DispatchError(
                f'{type(source).__name__} cannot be closed, so this binding '
                f'cannot disconnect mid-stream'
            )
        return
    try:
        await aclose()
    except RuntimeError:
        # Already closed, or closed from under us by the timeout's cancellation.
        pass


#: Capability names an agent card can carry, taken from the specification's own
#: `AgentCapabilities` message rather than written out here, so the set tracks
#: the proto instead of drifting from it. JSON names, because that is how a
#: card spells them: `pushNotifications`, not `push_notifications`.
KNOWN_CAPABILITIES: Final[frozenset[str]] = frozenset(
    field.json_name for field in a2a_pb2.AgentCapabilities.DESCRIPTOR.fields
)

#: Marks a skip nobody can clear by configuring the SUT differently. A test
#: gated on a capability that does not exist never runs against any agent, and
#: an ordinary "capability=False" skip reads as "not applicable here" — which
#: is how four MUST-level auth tests stayed invisible across every binding.
#:
#: It stays a *skip* rather than becoming an error on purpose. The SUT did
#: nothing wrong, and `report.is_conformant` counts errors against the verdict,
#: so erroring would publish a corpus defect as the SDK's non-conformance.
UNSATISFIABLE: Final = 'PRECONDITION CANNOT BE SATISFIED: '


def unsatisfiable_skips(results: Iterable[TestResult]) -> list[TestResult]:
    """The results skipped for a precondition no agent could ever meet."""
    return [
        r for r in results
        if r.result is Outcome.SKIP and (r.skip_reason or '').startswith(UNSATISFIABLE)
    ]


def _observed_error(error: WireError) -> dict[str, Any]:
    """An error as an assertion target for `expect_error` (spec §6.2).

    `error_type` is present only when the wire actually named the error — a
    JSON-RPC code or an `ErrorInfo.reason`. Leaving it out where the SUT gave
    nothing to map is deliberate: `MISSING` fails an `error_type` assertion,
    where inventing a plausible name would quietly pass one.
    """
    observed: dict[str, Any] = {'message': error.message}
    if error.error_type is not None:
        observed['error_type'] = error.error_type.value
    # ACTS spells the assertion key `code` on every binding, but only JSON-RPC
    # ever has an integer to put under it.
    if error.jsonrpc_code is not None:
        observed['code'] = error.jsonrpc_code
    # One key for the details array on every binding: JSON-RPC spells it
    # `error.data` (§9.5) and REST `error.details` (§11.6), and the dispatcher
    # has already normalized both into `WireError.details`.
    observed['details'] = list(error.details)
    return observed


def _unnamed_error_hint(error: WireError) -> str | None:
    """How the SUT spelled an error this suite declines to name, if at all.

    `None` when the error *was* named, or when the SUT gave nothing to quote.
    """
    if error.error_type is not None:
        return None
    if error.reason:
        return f'ErrorInfo.reason {error.reason!r}'
    if error.jsonrpc_code is not None:
        return f'JSON-RPC code {error.jsonrpc_code}'
    if error.status:
        return f'gRPC status {error.status}'
    return None


def _explain_unnamed(result: AssertionResult, error: WireError) -> AssertionResult:
    """Say what the SUT actually returned when `error_type` came out missing.

    A2A §11.6 makes status non-injective, so an error whose `ErrorInfo.reason`
    is not an A2A name is left unnamed rather than guessed at — but bare
    "error.error_type is missing" then sends the reader off to re-run on
    JSON-RPC just to learn what the SUT said. Quoting it costs nothing and is
    the difference between a report you can act on and one you cannot.
    """
    hint = _unnamed_error_hint(error)
    if hint is None or result.ok:
        return result
    return AssertionResult(
        tuple(
            replace(
                failure,
                message=(
                    f'{failure.message} — the SUT returned {hint}, '
                    f'which is not an A2A error name'
                ),
            )
            if failure.path.endswith('error_type')
            else failure
            for failure in result.failures
        ),
        result.checks,
    )


class Runner:
    """Runs tests against one SUT over one binding.

    One instance per (SUT, binding) pair: `dispatcher.binding` decides which
    tests apply, so running the same suite over three bindings means three
    runners. Each *test* gets a fresh :class:`~test_suite.acts.variables.Scope`
    — that is the isolation boundary (§3.2), and it is why a leaked capture
    cannot make one test depend on another having run first.
    """

    def __init__(
        self,
        dispatcher: Dispatcher,
        *,
        variables: Mapping[str, Any] | None = None,
        spec_version: str = DEFAULT_SPEC_VERSION,
        agent_card: Mapping[str, Any] | None = None,
        sut_behaviors: Iterable[str] | None = None,
        capabilities: Iterable[RunnerRequirement] = (),
        stream_timeout_ms: int = DEFAULT_STREAM_TIMEOUT_MS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        new_uuid: Callable[[], str] | None = None,
        read_webhook: Callable[[str], Awaitable[list[Mapping[str, Any]]]] | None = None,
        dispatcher_for_version: Callable[[str], Dispatcher | None] | None = None,
    ) -> None:
        self.dispatcher = dispatcher
        #: Given an A2A version, the dispatcher for the interface the agent
        #: card lists for it on this binding, or ``None`` when it lists none.
        #: Without it every step goes to ``dispatcher``.
        self._dispatcher_for_version = dispatcher_for_version
        #: Notifications delivered so far for one task id, oldest first.
        #: ``None`` when no receiver is running.
        self._read_webhook = read_webhook
        #: Overlaid on the document's own `variables`, so a runner-supplied
        #: value wins. The corpus references two variables no document
        #: defines and they can only arrive this way.
        #:
        #: The run version is added last, so nothing can make the variable
        #: disagree with the header the same run sends.
        self.variables = {
            **(variables or {}), SPEC_VERSION_VARIABLE: spec_version,
        }
        #: The A2A version this run targets. It decides which tests apply,
        #: what `A2A-Version` carries and what `{{specVersion}}` resolves to.
        self.spec_version = spec_version
        self.agent_card = agent_card
        #: The `tck-*` prefixes the SUT declares, from its own
        #: `acts/sut-behaviors.yaml`. ``None`` means no contract was supplied, so
        #: behavior gating is off rather than failing every test that needs one.
        self.sut_behaviors = None if sut_behaviors is None else frozenset(sut_behaviors)
        self.capabilities = frozenset(capabilities)
        #: Applies only where the test declares no `timeout_ms` of its own; a
        #: declared one always wins, however long it is.
        self.stream_timeout_ms = stream_timeout_ms
        self._sleep = sleep
        self._clock = clock
        self._new_uuid = new_uuid if new_uuid is not None else lambda: str(uuid.uuid4())

    @property
    def binding(self) -> TransportBinding:
        return self.dispatcher.binding

    # -- running -----------------------------------------------------------

    async def run_suite(self, suite: LoadedSuite) -> list[TestResult]:
        """Run every test in ``suite``, in load order.

        Sequential on purpose. Tests share one SUT whose task list and push
        configurations are global to it, so `CORE-LIST-*` asserting on what
        `list_tasks` returns is only meaningful if nothing else is creating
        tasks at the same time.
        """
        document_variables = dict(suite.variables)
        document_variables.update(self.variables)
        return [
            await self.run_test(loaded.test, variables=document_variables)
            for loaded in suite.tests
        ]

    async def run_test(
        self, test: Test, *, variables: Mapping[str, Any] | None = None
    ) -> TestResult:
        """Run one test in its own variable scope."""
        started = self._clock()

        try:
            skip = self._skip_reason(test)
        except RunError as exc:
            return self._result(
                test, Outcome.ERROR, started, failure=FailureDetail(message=str(exc))
            )
        if skip is not None:
            return self._result(test, Outcome.SKIP, started, skip_reason=skip)

        gap = self._behavior_gap(test)
        if gap is not None:
            return self._result(
                test,
                Outcome.FAIL,
                started,
                failure=FailureDetail(message=gap),
            )

        scope = Scope(
            {**(variables or {}), **self.variables}, new_uuid=self._new_uuid
        )

        background: list[_Background] = []
        try:
            return await self._run_steps(test, scope, started, background)
        finally:
            # Every background step is settled before `_run_steps` returns.
            # One is still open here only when the run is being torn down.
            for pending in background:
                pending.exchange.cancel()

    async def _run_steps(
        self,
        test: Test,
        scope: Scope,
        started: float,
        background: list[_Background],
    ) -> TestResult:
        """Run the steps of a test and say what they came to.

        ``background`` collects the background steps as they are started, so
        the caller can close them if this is interrupted.
        """
        by_id: dict[str, StepResult] = {}
        stopped = False
        for step in test.steps:
            if step.background:
                opened = await self._start_background(step, scope)
                if isinstance(opened, _Background):
                    background.append(opened)
                    continue
                result = opened
            else:
                result = await self._run_step(step, scope)
            by_id[step.id] = result
            if result.result is not Outcome.PASS:
                # Later steps read this one's captures, so continuing produces
                # a cascade of failures that all describe the same cause.
                stopped = True
                break

        for pending in background:
            result = await self._settle(pending, stopped=stopped)
            if result is not None:
                by_id[pending.step.id] = result

        # In the order the test writes them, whenever each was evaluated. The
        # first step that did not pass is the test's verdict: a background
        # stream that was refused is the cause of the later step that could
        # not use its captures, and not the other way round.
        steps = [by_id[step.id] for step in test.steps if step.id in by_id]
        failed = next((s for s in steps if s.result is not Outcome.PASS), None)
        if failed is not None:
            return self._result(
                test, failed.result, started, failure=failed.failure, steps=steps
            )

        try:
            outcome = self._evaluate_named(test.assertions, scope, step_id=None)
        except (UnresolvedVariable, PathError) as exc:
            # As in `_run_step`: the test names something nothing defines.
            return self._result(
                test, Outcome.ERROR, started,
                failure=FailureDetail(message=str(exc)), steps=steps,
            )
        if outcome is not None:
            return self._result(test, Outcome.FAIL, started, failure=outcome, steps=steps)

        return self._result(test, Outcome.PASS, started, steps=steps)

    # -- gating ------------------------------------------------------------

    def _skip_reason(self, test: Test) -> str | None:
        """Why this test should not run at all — never why it failed."""
        # A backstop for a caller that hands `run_suite` the whole corpus: the
        # pipeline narrows to the binding first (`acts_runner._in_scope`), so
        # a report never carries one of these. Left in because the alternative
        # is firing a jsonrpc raw step at a gRPC dispatcher and reporting the
        # wreckage as non-conformance.
        if not test.applies_to(self.binding):
            targets = ', '.join(t.value for t in test.transport or ())
            return f'targets {targets}; this runner speaks {self.binding.value}'

        # The same kind of backstop for the version range: the pipeline drops
        # these before the run (`acts_runner._for_version`), because a test
        # outside the range is not part of the run and must not be reported.
        if not test.applies_to_version(self.spec_version):
            return (
                f'applies to {test.version_range()}; '
                f'this run targets A2A {self.spec_version}'
            )

        deferred = {
            step.kind() for step in test.steps if step.kind() not in EXECUTABLE_KINDS
        }
        if deferred:
            kinds = ', '.join(sorted(k.value for k in deferred))
            return f'contains {kinds} step(s); not yet supported'

        missing = set(test.runner_requirements or ()) - self.capabilities
        if missing:
            needed = ', '.join(sorted(r.value for r in missing))
            return f'runner does not provide {needed}'

        return self._unmet_precondition(test)

    def _unmet_precondition(self, test: Test) -> str | None:
        """Evaluate `preconditions` against the agent card (spec §12.5)."""
        preconditions = test.preconditions
        if preconditions is None:
            return None
        card = self.agent_card
        if card is None:
            raise RunError(
                f'{test.id} declares preconditions but no agent card is '
                f'available to evaluate them against'
            )

        advertised = card.get('capabilities') or {}
        for name, expected in (preconditions.capabilities or {}).items():
            if name not in KNOWN_CAPABILITIES:
                return (
                    f'{UNSATISFIABLE}{name!r} is not a capability A2A defines '
                    f'({", ".join(sorted(KNOWN_CAPABILITIES))}), so no agent '
                    f'card can advertise it'
                )
            actual = advertised.get(name, False)
            if isinstance(expected, bool):
                # A card that omits a capability has not advertised it, which
                # is what `false` is asking for.
                if bool(actual) is not expected:
                    return f'agent card capability {name}={bool(actual)}, needs {expected}'
            elif actual != expected:
                return f'agent card capability {name}={actual!r}, needs {expected!r}'

        if preconditions.authentication is not None:
            # Presence of both, and nothing about their shape. `securitySchemes`
            # alone offers schemes a client *may* use; only a non-empty
            # `securityRequirements` says one is required, and an agent that
            # requires nothing is not obliged to reject anything (A2A §7.4).
            requires_auth = bool(
                card.get('securitySchemes') and card.get('securityRequirements')
            )
            if requires_auth is not preconditions.authentication:
                return (
                    f'agent card authentication={requires_auth}, '
                    f'needs {preconditions.authentication}'
                )

        wanted_skills = {s['id'] for s in (preconditions.skills or []) if 'id' in s}
        if wanted_skills:
            have = {s.get('id') for s in (card.get('skills') or [])}
            absent = wanted_skills - have
            if absent:
                return f'agent card lacks skill(s) {", ".join(sorted(absent))}'

        if preconditions.transport:
            have = {
                str(i.get('protocolBinding', '')).lower()
                for i in (card.get('supportedInterfaces') or [])
            }
            wanted = {t.value for t in preconditions.transport}
            if not wanted & have:
                return f'agent card advertises no binding among {", ".join(sorted(wanted))}'

        if preconditions.extensions:
            have = {
                e.get('uri') for e in (advertised.get('extensions') or [])
            }
            absent = set(preconditions.extensions) - have
            if absent:
                return f'agent card lacks extension(s) {", ".join(sorted(absent))}'

        if preconditions.protocol_versions:
            # For the binding under test only: an interface for the version on
            # another binding does not serve a request sent over this one. The
            # same rule picks the interface a run dials.
            absent = [
                version for version in preconditions.protocol_versions
                if interface_serving(card, self.binding, parse_spec_version(version)) is None
            ]
            if absent:
                interfaces = card_interfaces(card, self.binding)
                served = {interface_version(i) for i in interfaces} - {None}
                listed = ', '.join(f'{a}.{b}' for a, b in sorted(served)) or (
                    'no version' if interfaces else 'none'
                )
                return (
                    f'agent card lists no {self.binding.value} interface for '
                    f'A2A {", ".join(absent)}; it lists {listed}'
                )

        return None

    def _behavior_gap(self, test: Test) -> str | None:
        """A `tck-*` prefix the SUT does not implement — a failure, not a skip.

        Deliberate: a skip would let an SDK's missing behavior vanish from its
        own conformance report, which is the opposite of what the report is
        for. ``sut_behaviors=None`` means no contract file was supplied, so
        there is nothing to check against yet.
        """
        if self.sut_behaviors is None:
            return None
        missing = test.behaviors() - self.sut_behaviors
        if not missing:
            return None
        return (
            f'SUT does not declare behavior(s) {", ".join(sorted(missing))}; '
            f'the test cannot be satisfied without them'
        )

    # -- steps -------------------------------------------------------------

    async def _run_step(self, step: Step, scope: Scope) -> StepResult:
        started = self._clock()

        if step.delay_ms:
            await self._sleep(step.delay_ms / 1000)

        try:
            if step.kind() is StepKind.CLIENT:
                return await self._run_client_step(step, scope, started)
            if step.kind() is StepKind.WEBHOOK:
                return await self._run_webhook_step(step, scope, started)
            if step.kind() is StepKind.LIVE:
                return await self._run_live_step(step, scope, started)
            if _is_streaming(step):
                return await self._run_streaming_step(step, scope, started)
            return await self._run_unary_step(step, scope, started)
        except (DispatchError, UnresolvedVariable, PathError) as exc:
            return self._broken_step(step, started, exc)

    def _broken_step(self, step: Step, started: float, exc: Exception) -> StepResult:
        """The result of a step that ended in an exception."""
        if isinstance(exc, MalformedResponse):
            # The SUT answered in a shape the binding does not permit. That is
            # a finding about the SUT, so it must not be filed as a broken run.
            return self._step(step, Outcome.FAIL, started, message=str(exc))
        # A `DispatchError`: the exchange did not complete, so the SUT has not
        # been shown non-conformant. `UnsupportedByBinding` arrives here too,
        # which is right: a raw step on gRPC is a test that should have
        # declared a transport, not a defect in the agent.
        #
        # Otherwise an assertion names a variable nothing defines, or a path
        # that cannot be read: the test is wrong, not the SUT. Left to escape,
        # it would end the whole run and lose every other result.
        return self._step(step, Outcome.ERROR, started, message=str(exc))

    # -- background steps --------------------------------------------------

    async def _start_background(
        self, step: Step, scope: Scope
    ) -> _Background | StepResult:
        """Send a background step's request and return once the SUT has it.

        For a streaming operation that is when the first event of every
        stream has arrived, which shows the SUT has the stream in place. Any
        other request gives no such sign, so it is when the request has been
        written out.

        Returns a result instead when the request could not be built, which
        ends the test as it would for any step.
        """
        started = self._clock()
        if step.delay_ms:
            await self._sleep(step.delay_ms / 1000)
        try:
            if _is_streaming(step):
                return await self._open_in_background(step, scope, started)
            return await self._send_in_background(step, scope, started)
        except (UnresolvedVariable, PathError) as exc:
            # Raised before anything was sent.
            return self._step(step, Outcome.ERROR, started, message=str(exc))

    async def _send_in_background(
        self, step: Step, scope: Scope, started: float
    ) -> _Background:
        """A background step that is answered with one response."""
        params = self._prepare_params(step, scope)
        headers = self._headers(step)
        dispatcher = self._dispatcher_for(step)
        sent = asyncio.Event()

        longest = step.max_duration_ms

        async def exchange() -> tuple[WireResponse | None, float]:
            """The response and how long it took, or no response if the SUT
            was still holding the request at the step's `max_duration_ms`."""
            began = self._clock()
            try:
                async with asyncio.timeout(
                    None if longest is None else longest / 1000
                ) as bound:
                    response = await dispatcher.dispatch(
                        step.operation, params, headers, on_sent=sent.set
                    )
            except TimeoutError:
                if not bound.expired():
                    raise
                return None, longest
            return response, (self._clock() - began) * 1000

        def conclude(outcome: tuple[WireResponse | None, float]) -> StepResult:
            response, elapsed_ms = outcome
            if response is None:
                return self._finish(step, scope, _held_too_long(step), started, 1)
            return self._conclude_unary(
                step, scope, started, response, attempts=1, elapsed_ms=elapsed_ms
            )

        task = asyncio.ensure_future(exchange())
        await _until_either(task, sent.wait())
        return _Background(
            step, started, task, conclude,
            # It raised before the request was out. A reply that came before
            # the request was seen leaving is not that, however soon it came.
            over_at_once=task.done() and task.exception() is not None,
        )

    async def _open_in_background(
        self, step: Step, scope: Scope, started: float
    ) -> _Background:
        """A background step that opens a stream, or several."""
        open_stream = self._stream_opener(step, scope)
        streams = len(_plans(step.expect_stream))
        #: Per stream, its first event, or ``None`` if it ended without one.
        first: dict[int, StreamedEvent | None] = {}
        in_place = asyncio.Event()

        def arrived(index: int, event: StreamedEvent | None) -> None:
            if index not in first:
                first[index] = event
                if len(first) == streams:
                    in_place.set()

        task = asyncio.ensure_future(
            self._read_streams(step, open_stream, on_first_event=arrived)
        )
        await _until_either(task, in_place.wait())
        # Every read has ended without an event: the SUT refused the request,
        # or closed each stream empty.
        nothing_arrived = all(event is None for event in first.values())

        missed = None
        opening = first.get(0)
        if opening is not None:
            # `capture` reads the first event, and the steps that follow may
            # use what it captured. The step is evaluated later, and reads
            # the same event again then.
            try:
                missed = self._capture_from_stream(step, scope, [opening])
            except PathError:
                # The test wrote a path that cannot be read. The caller
                # reports it against this step.
                task.cancel()
                raise
        return _Background(
            step, started, task,
            lambda read: self._conclude_streams(step, scope, started, *read),
            over_at_once=nothing_arrived,
            missed=missed,
        )

    async def _settle(
        self, pending: _Background, *, stopped: bool
    ) -> StepResult | None:
        """Wait for a background step to end and evaluate it.

        Returns ``None`` for a step that is not reported.

        ``stopped`` says a step did not pass and the test ended early. A
        background step is then closed and not reported: how it went depended
        on steps that never ran, so evaluating it would produce a failure that
        only repeats the one that ended the test.

        A background step is reported all the same when it went wrong before
        the step after it began, because it is then the likely reason a later
        step did not pass: its request could not be sent, its stream was
        refused or ended without an event, or its first event did not give
        its `capture`.
        """
        if stopped and not pending.over_at_once:
            # Cancelling also marks what an exchange that already ended in an
            # exception ended with as read, so the event loop does not log it.
            pending.exchange.cancel()
            await asyncio.wait({pending.exchange})
            if pending.missed is not None:
                return self._step(
                    pending.step, Outcome.FAIL, pending.started,
                    message=pending.missed,
                )
            return None
        try:
            return pending.conclude(await pending.exchange)
        except UnresolvedVariable as exc:
            if stopped:
                # Its assertions refer to a step the test never reached. The
                # step that ended the test is the one to report.
                return None
            return self._broken_step(pending.step, pending.started, exc)
        except (DispatchError, PathError) as exc:
            return self._broken_step(pending.step, pending.started, exc)

    async def _run_webhook_step(
        self, step: Step, scope: Scope, started: float
    ) -> StepResult:
        """Assert on what the SUT delivered to the runner's own receiver.

        Polls rather than blocks, delivery being asynchronous. A missing
        receiver is the runner's gap, not the SUT's, so it lands as `error`.

        The step reads deliveries until `min_count` have arrived and every
        entry of `events` is decided, or until `timeout_ms` has passed. The
        other assertions apply to the deliveries read up to then.
        """
        block = step.expect_webhook
        if self._read_webhook is None:
            return self._step(
                step, Outcome.ERROR, started,
                message=(
                    f'{step.id} reads delivered notifications but no webhook '
                    f'receiver is wired; this runner offers `webhook_endpoint` '
                    f'without one, so the gate that should have skipped the '
                    f'test passed it through'
                ),
            )

        try:
            task_id = scope.substitute(block.task_id)
            expected = [_resolved(assertion, scope) for assertion in block.events or ()]
        except (UnresolvedVariable, PathError) as exc:
            return self._step(step, Outcome.ERROR, started, message=str(exc))

        deadline = self._clock() + block.timeout_ms / 1000
        delivered: list[Mapping[str, Any]] = []
        while True:
            delivered = list(await self._read_webhook(str(task_id)))
            events = [dict(n.get('event') or {}) for n in delivered]
            # A delivered payload is a stream event, and is addressed in the
            # same forms: by the name of its kind in either spelling, or
            # straight through to the fields of the payload.
            received = [normalize(event, index) for index, event in enumerate(events)]
            # A delivery still to come could match one of `events`.
            waiting = awaits_events(expected, received)
            if (
                len(delivered) >= block.min_count and not waiting
            ) or self._clock() >= deadline:
                break
            await self._sleep(_WEBHOOK_POLL_S)

        if len(delivered) < block.min_count:
            return self._step(
                step, Outcome.FAIL, started,
                failure=FailureDetail(
                    message=(
                        f'the SUT delivered {len(delivered)} notification(s) '
                        f'for task {task_id} in {block.timeout_ms}ms; the test '
                        f'needs {block.min_count}'
                    ),
                    step_id=step.id,
                    expected=block.min_count,
                    actual=len(delivered),
                    assertion_path='webhook.min_count',
                ),
                checks=1,
            )

        scope.record_response(step.id, events[-1])

        checks = 1
        if expected:
            result = evaluate_events(
                expected, received, path='webhook.events', had='the SUT delivered'
            )
            checks += result.checks
            if not result.ok:
                failure = FailureDetail.from_assertion(result.first, step.id)
                if waiting:
                    failure = dataclasses.replace(
                        failure,
                        message=(
                            f'{failure.message}; the step read deliveries '
                            f'for {block.timeout_ms}ms'
                        ),
                    )
                return self._step(
                    step, Outcome.FAIL, started, failure=failure, checks=checks
                )

        for name, subject, target in (
            ('each_event', block.each_event, received),
            ('final_event', block.final_event, received[-1:]),
        ):
            if subject is None:
                continue
            for index, event in enumerate(target):
                result = evaluate_body(
                    scope.substitute(subject),
                    event.view(),
                    path=f'webhook.{name}[{index}]',
                )
                checks += result.checks
                if not result.ok:
                    return self._step(
                        step, Outcome.FAIL, started,
                        failure=FailureDetail.from_assertion(result.first, step.id),
                        checks=checks,
                    )

        if block.headers is not None:
            for index, notification in enumerate(delivered):
                result = evaluate_headers(
                    scope.substitute(block.headers),
                    notification.get('headers') or {},
                    path=f'webhook.headers[{index}]',
                )
                checks += result.checks
                if not result.ok:
                    return self._step(
                        step, Outcome.FAIL, started,
                        failure=FailureDetail.from_assertion(result.first, step.id),
                        checks=checks,
                    )

        if block.token is not None:
            tokens = [n.get('token') for n in delivered]
            for index, token in enumerate(tokens):
                result = evaluate_body(
                    {'token': scope.substitute(block.token)},
                    {'token': token},
                    path=f'webhook.token[{index}]',
                )
                checks += result.checks
                if not result.ok:
                    return self._step(
                        step, Outcome.FAIL, started,
                        failure=FailureDetail.from_assertion(result.first, step.id),
                        checks=checks,
                    )

        named = self._evaluate_named(step.assertions, scope, step_id=step.id)
        if named is not None:
            return self._step(
                step, Outcome.FAIL, started, failure=named, checks=checks
            )
        return self._step(step, Outcome.PASS, started, checks=checks)

    async def _run_client_step(
        self, step: Step, scope: Scope, started: float
    ) -> StepResult:
        """ACTS §10: have the SUT's own client parse a canonical payload.

        Delivered as a `send_message` carrying `{operation, wire_payload}` in
        a data part; the agent replies with whatever its client produced, in
        the same shape a dispatcher's `payload` would take, so `expect_parsed`
        is evaluated exactly like `expect.body`.

        For a streaming response the data part carries `wire_stream`, the
        events in order, in place of `wire_payload`. The agent replies with
        `{events: [...]}`, the events its client surfaced, and each of them is
        then addressed as an event of a stream is.
        """
        block = step.client_response
        streamed = block.wire_stream is not None
        canned = (
            {'wire_stream': scope.substitute(block.wire_stream)} if streamed
            else {'wire_payload': scope.substitute(block.wire_payload)}
        )
        params = {
            'message': {
                'role': 'ROLE_USER',
                'messageId': self._new_uuid(),
                'parts': [
                    {'text': CLIENT_PARSE_BEHAVIOR},
                    {'data': {'operation': block.operation.value, **canned}},
                ],
            }
        }

        response = await self.dispatcher.dispatch(
            Operation.SEND_MESSAGE, params, self._headers()
        )
        if response.error is not None:
            return self._step(
                step, Outcome.FAIL, started,
                message=(
                    f'the SUT could not parse the payload: '
                    f'{_name_of(response.error)}: {response.error.message}'
                ),
            )

        parsed = _parsed_from(response.payload)
        if parsed is None:
            return self._step(
                step, Outcome.FAIL, started,
                message=(
                    f'the SUT returned no parsed payload; it may not implement '
                    f'{CLIENT_PARSE_BEHAVIOR}'
                ),
            )

        if streamed:
            parsed = _surfaced(parsed)
        scope.record_response(step.id, parsed)
        result = evaluate_body(
            scope.substitute(step.expect_parsed), parsed, path='parsed'
        )
        return self._finish(step, scope, result, started, attempts=1)

    async def _run_unary_step(
        self, step: Step, scope: Scope, started: float
    ) -> StepResult:
        """One request, one reply — an operation step or a raw one."""
        attempts = 1
        elapsed_ms: float | None = None

        if step.kind() is StepKind.RAW:
            try:
                raw = _resolved(step.raw, scope)
            except (UnresolvedVariable, PathError) as exc:
                return self._step(step, Outcome.ERROR, started, message=str(exc))
            response = await self.dispatcher.dispatch_raw(raw, self._raw_headers())
        else:
            try:
                params = self._prepare_params(step, scope)
                until = (
                    None if step.repeat is None
                    else scope.substitute(step.repeat.until)
                )
            except (UnresolvedVariable, PathError) as exc:
                # The test names something nothing defines: a problem with the
                # inputs, not with the SUT.
                return self._step(step, Outcome.ERROR, started, message=str(exc))

            sent = self._clock()
            longest = step.max_duration_ms
            try:
                async with asyncio.timeout(
                    None if longest is None else longest / 1000
                ) as bound:
                    response, attempts, converged = await self._dispatch(
                        step, params, until
                    )
            except UntilError as exc:
                return self._step(step, Outcome.ERROR, started, message=str(exc))
            except TimeoutError:
                if not bound.expired():
                    raise
                return self._finish(
                    step, scope, _held_too_long(step), started, attempts
                )
            elapsed_ms = (self._clock() - sent) * 1000

            if not converged:
                return self._step(
                    step, Outcome.FAIL, started, attempts=attempts,
                    message=(
                        f'polled {attempts} time(s) and `{step.repeat.until}` '
                        f'never became true'
                    ),
                )

        return self._conclude_unary(
            step, scope, started, response, attempts=attempts, elapsed_ms=elapsed_ms
        )

    def _conclude_unary(
        self,
        step: Step,
        scope: Scope,
        started: float,
        response: WireResponse,
        *,
        attempts: int,
        elapsed_ms: float | None,
    ) -> StepResult:
        """Capture from a response and evaluate the step against it.

        ``elapsed_ms`` is how long the response to an operation took.
        """
        scope.record_response(step.id, response.payload)
        missed = self._capture(step, scope, response.payload, error=response.error)
        try:
            result = self._evaluate_outcome(step, response, scope)
        except UnresolvedVariable:
            if missed is None:
                raise
            # The step's own assertions use a value its capture could not read.
            result = AssertionResult()
        if elapsed_ms is not None:
            result += _evaluate_duration(step, elapsed_ms)
        return self._finish(step, scope, result, started, attempts, missed=missed)

    async def _run_streaming_step(
        self, step: Step, scope: Scope, started: float
    ) -> StepResult:
        """A streaming operation, or a raw request answered with a stream.

        `expect_stream.streams` (§7.3) opens one stream per entry, at once and
        all from the same request.
        """
        if step.repeat is not None:
            return self._step(
                step, Outcome.ERROR, started,
                message='`repeat` cannot re-dispatch a streaming step',
            )

        try:
            open_stream = self._stream_opener(step, scope)
        except (UnresolvedVariable, PathError) as exc:
            return self._step(step, Outcome.ERROR, started, message=str(exc))

        gathered, duration = await self._read_streams(step, open_stream)
        return self._conclude_streams(step, scope, started, gathered, duration)

    # -- live exchanges ------------------------------------------------------

    async def _run_live_step(
        self, step: Step, scope: Scope, started: float
    ) -> StepResult:
        """A two-way exchange: read the downlink while sending the uplink.

        The request in `live.open` opens the exchange, and the events that
        follow are the downlink, to which `expect_stream` applies. The
        requests in `live.uplink` are sent in order, one at a time, and none
        before the first event has arrived, because `capture` reads that
        event and the requests name what it captured. The step ends when the
        downlink does: the SUT closes it, or the read reaches a bound of the
        step.
        """
        block = step.live
        expect = step.expect_stream
        if expect is not None and expect.streams:
            return self._step(
                step, Outcome.ERROR, started,
                message='a live step reads one downlink; `expect_stream.streams` '
                        'does not apply to it',
            )

        dispatcher = self._dispatcher_for(step)
        unrelated = _unrelatable(block.uplink or (), dispatcher.binding)
        if unrelated is not None:
            return self._step(step, Outcome.ERROR, started, message=unrelated)

        # Raises for a variable nothing defines, before anything is sent.
        opening = self._live_request(block.open, scope)
        exchange = dispatcher.live(opening, self._headers(step))
        uplink = _Uplink()

        def arrived(event: StreamedEvent) -> None:
            if not uplink.events:
                # `capture` reads the first event. Done as it arrives, so
                # that it does not depend on when the sender next runs.
                uplink.missed = self._capture_from_stream(step, scope, [event])
            uplink.note(event)

        sender = asyncio.ensure_future(self._send_uplink(step, scope, exchange, uplink))
        try:
            reading: _Reading | BaseException = await self._collect(
                exchange.events(), expect,
                # An exchange that opens where a refusal is expected has
                # failed the step with its first event.
                disconnect_after=None if step.expect_error is None else 1,
                stays_open_ms=_stays_open_ms(expect, None),
                on_event=arrived,
            )
        except DispatchError as exc:
            reading = exc
        else:
            uplink.over = True
            if uplink.sending:
                # A request that left before the downlink ended was sent.
                # Wait for its answer, which is what says so.
                await asyncio.wait({sender}, timeout=_ACK_GRACE_S)
        finally:
            sender.cancel()
            try:
                await asyncio.wait({sender})
            finally:
                # Also when the step is cancelled again while it waits.
                await exchange.aclose()

        if not sender.cancelled() and sender.exception() is not None:
            # A request the test wrote that cannot be built, or one that
            # could not be delivered: nothing to say about the SUT.
            raise sender.exception()
        if isinstance(reading, BaseException):
            return self._stream_refusal(step, scope, started, reading, AssertionResult())
        return self._conclude_streams(
            step, scope, started, [reading], AssertionResult(),
            leading=uplink.result + self._unsent(step, uplink),
        )

    def _live_request(self, request: LiveRequest, scope: Scope) -> dict[str, Any]:
        """One request of a live exchange, as the JSON form of a `StreamRequest`.

        A message is prepared as the `params` of `send_message` are: variables
        resolved, the task and context folded into the message, and a
        `messageId` added where the test gave none.
        """
        if request.unrecognized:
            return stream_request('unrecognized')
        if request.subscribe is not None:
            body = scope.substitute(request.subscribe.model_dump(exclude_none=True))
            return stream_request('subscribe', body)
        params = adapt(
            Operation.SEND_MESSAGE, scope.substitute(dict(request.send_message))
        )
        return stream_request('send_message', self._ensure_message_id(params))

    async def _send_uplink(
        self, step: Step, scope: Scope, exchange: LiveExchange, uplink: _Uplink
    ) -> None:
        """Send the step's uplink requests, each when it is due.

        Records in ``uplink`` what became of each request, which the step
        reads when the downlink has ended, possibly while a request here is
        still held. Raises for a request that cannot be built or delivered:
        that says nothing about the SUT.
        """
        await uplink.first_event()
        if uplink.missed is not None:
            # The requests name what `capture` would have read.
            return

        for index, request in enumerate(step.live.uplink or ()):
            label = _uplink_label(request, index)
            try:
                uplink.stopped = 'was never sent: the downlink had ended'
                if request.after_event is not None:
                    wanted = scope.substitute(request.after_event)
                    uplink.stopped = (
                        'was never sent: no downlink event matched its `after_event`'
                    )
                    if not await uplink.released_by(wanted):
                        return
                if uplink.over:
                    uplink.stopped = 'was never sent: the downlink had ended'
                    return
                message = self._live_request(request, scope)
                uplink.stopped = (
                    f'was sent and not answered: the SUT had not answered it '
                    f'{_ACK_GRACE_S:g}s after the downlink ended'
                )
                uplink.sending = True
                answer: WireResponse | MalformedResponse | None
                try:
                    answer = await exchange.send(message)
                except MalformedResponse as exc:
                    # The SUT has the request, and answered it in a form it
                    # may not. A finding about that request; the ones after
                    # it are still sent, so that the exchange can come to
                    # its end.
                    answer = exc
                finally:
                    uplink.sending = False
                uplink.sent = index + 1
                if isinstance(answer, MalformedResponse):
                    uplink.result += AssertionResult(
                        (
                            Failure(
                                f'uplink[{label}]', 'acknowledged',
                                'the current task', 'another form of answer',
                                f'uplink request {label}: {answer}',
                            ),
                        ),
                        1,
                    )
                elif answer is not None:
                    uplink.result += self._evaluate_ack(request, label, answer, scope)
            except ExchangeEnded as exc:
                uplink.stopped = f'was never sent: {exc}'
                return

    def _evaluate_ack(
        self,
        request: UplinkRequest,
        label: str,
        answer: WireResponse,
        scope: Scope,
    ) -> AssertionResult:
        """What the SUT answered to one uplink request, where it answers one.

        Only on a binding where such a request is a call of its own. Where it
        is not there is nothing to evaluate, and `expect_ack` is counted
        neither as passed nor as failed.
        """
        path = f'uplink[{label}]'
        if answer.error is not None:
            return AssertionResult(
                (
                    Failure(
                        path, 'acknowledged', 'the current task',
                        _observed_error(answer.error),
                        f'uplink request {label} was answered with an error: '
                        f'{_name_of(answer.error)}: {answer.error.message}',
                    ),
                ),
                1,
            )
        if request.expect_ack is None:
            return AssertionResult(checks=1)
        return evaluate_body(
            scope.substitute(request.expect_ack), answer.payload, path=f'{path}.ack'
        )

    def _unsent(self, step: Step, uplink: _Uplink) -> AssertionResult:
        """The failure for the first uplink request that did not go through.

        Only the first: the ones after it were waiting for it.
        """
        requests = step.live.uplink or ()
        if uplink.sent >= len(requests):
            return AssertionResult()
        if uplink.missed is not None:
            return AssertionResult(
                (
                    Failure(
                        'capture', 'capture', 'a value in the first event', None,
                        f'{uplink.missed}; no uplink request was sent',
                    ),
                ),
                1,
            )
        label = _uplink_label(requests[uplink.sent], uplink.sent)
        return AssertionResult(
            (
                Failure(
                    f'uplink[{label}]', 'sent', 'sent', 'not sent',
                    f'uplink request {label} {uplink.stopped} '
                    f'({len(uplink.events)} event(s) received)',
                ),
            ),
            1,
        )

    async def _read_streams(
        self,
        step: Step,
        open_stream: Callable[[], AsyncIterator[StreamEvent]],
        *,
        on_first_event: Callable[[int, StreamedEvent | None], None] | None = None,
    ) -> tuple[list[_Reading | BaseException], AssertionResult]:
        """Open the step's streams, all at once, and read each to its end.

        Returns what each stream produced, an exception for one that could
        not be read, and how the time taken compares with the step's duration
        bounds.

        ``on_first_event`` is called once per stream with its position among
        the step's streams: with the first event when it arrives, or with
        ``None`` when the read ends without one.
        """
        block = step.expect_stream

        async def read(
            index: int, plan: StreamPlan | None, source: AsyncIterator[StreamEvent]
        ) -> _Reading:
            try:
                return await self._collect(
                    source, block,
                    disconnect_after=None if plan is None else plan.disconnect_after,
                    stays_open_ms=_stays_open_ms(block, plan),
                    # Called with every event; the caller keeps the first.
                    on_event=(
                        None if on_first_event is None
                        else functools.partial(on_first_event, index)
                    ),
                )
            finally:
                if on_first_event is not None:
                    on_first_event(index, None)

        sent = self._clock()
        gathered = await asyncio.gather(
            *(
                read(index, plan, open_stream())
                for index, plan in enumerate(_plans(block))
            ),
            # `False` would propagate the first exception while the other
            # streams read on, leaking their connections for the rest of the run.
            return_exceptions=True,
        )
        # A streaming step without `expect_stream` may bound its duration. It
        # is timed over the whole call: until it is refused, or the stream ends.
        duration = _evaluate_duration(step, (self._clock() - sent) * 1000)
        return gathered, duration

    def _conclude_streams(
        self,
        step: Step,
        scope: Scope,
        started: float,
        gathered: list[_Reading | BaseException],
        duration: AssertionResult,
        *,
        leading: AssertionResult | None = None,
    ) -> StepResult:
        """Capture from what the step's streams produced and evaluate it.

        ``leading`` is what was established while the stream was read, and is
        reported before anything the events fail: on a live exchange a
        request that was never sent is why the events are not what the step
        expects.
        """
        block = step.expect_stream
        plans = _plans(block)

        raised = next((r for r in gathered if isinstance(r, BaseException)), None)
        if raised is not None:
            return self._stream_refusal(step, scope, started, raised, duration)

        collected: list[_Reading] = list(gathered)
        for index, (events, _, timed_out, _) in enumerate(collected):
            if timed_out and not _declared_timeout_ms(block):
                # The bound was ours, not the test's, so we cannot say the SUT
                # overran anything — only that this run could not finish
                # reading. `error` keeps an arbitrary deadline from being
                # published as a §7 violation, and still counts against `must`
                # conformance, so a SUT that never closes a stream cannot be
                # reported conformant either.
                return self._step(
                    step, Outcome.ERROR, started,
                    message=(
                        f'{_stream_label(index, len(plans))}still open after '
                        f'{self.stream_timeout_ms}ms and the step declares no '
                        f'`timeout_ms`; stopped reading at {len(events)} event(s)'
                    ),
                )

        # The first stream stands for the step, for `{{id.response}}` and for
        # `capture`. The schema rejects `capture` on a step that opens several.
        first_stream = collected[0].events
        scope.record_response(step.id, [event.payload for event in first_stream])
        missed = self._capture_from_stream(step, scope, first_stream)

        if block is not None:
            # `expect_stream` compares events with values earlier steps
            # captured, and with this step's own, like any other assertion.
            try:
                block = _resolved(block, scope)
            except UnresolvedVariable:
                if missed is None:
                    raise
                return self._step(step, Outcome.FAIL, started, message=missed)
            if block.streams:
                plans = tuple(block.streams)

        result = leading if leading is not None else AssertionResult()
        for index, (plan, (events, status, timed_out, closed_by_sut)) in enumerate(
            zip(plans, collected)
        ):
            one = AssertionResult()
            stays_open_ms = _stays_open_ms(block, plan)
            if stays_open_ms is not None and closed_by_sut:
                # Reported first: what the events were matters less than that
                # the stream they came on is gone.
                one += AssertionResult(
                    (
                        Failure(
                            'stream', 'stays_open_ms',
                            f'open {stays_open_ms}ms after its last event',
                            f'closed by the SUT after {len(events)} event(s)',
                            f'the SUT closed the stream after {len(events)} '
                            f'event(s); it had to stay open for {stays_open_ms}ms '
                            f'after its last event',
                        ),
                    ),
                    1,
                )
            elif stays_open_ms is not None and not timed_out:
                one += AssertionResult(checks=1)
            if block is not None:
                one += evaluate_stream(block, events, timed_out=timed_out)
            elif step.expect_error is not None:
                # The stream opened, so the error the step required did not
                # happen.
                one += _failed(
                    f'expected an error, but the stream opened and produced '
                    f'{len(events)} event(s)',
                    'an error', f'{len(events)} event(s)',
                )
            if plan is not None:
                one += evaluate_stream(plan, events)
            one += self._evaluate_stream_status(step, scope, status, len(events))
            result += one if len(plans) == 1 else _within_stream(one, index, plan)

        result += duration
        captured: dict[str, Any] = {}
        if block is not None and result.ok and missed is None:
            # One stream: its `events`, and those of its `streams` entry if
            # it has one. The schema refuses an entry `capture` on several.
            read = [block, *(p for p in plans if p is not None)] if len(plans) == 1 else [block]
            captured, missed = self._capture_from_events(step, read, first_stream)
        finished = self._finish(step, scope, result, started, attempts=1, missed=missed)
        if finished.result is Outcome.PASS:
            # Recorded after the step's own `assertions` ran: a value an
            # `events` entry captures is for later steps and the test's
            # `assertions` (§7).
            for name, value in captured.items():
                scope.record(step.id, name, value)
        return finished

    def _stream_refusal(
        self,
        step: Step,
        scope: Scope,
        started: float,
        exc: BaseException,
        duration: AssertionResult,
    ) -> StepResult:
        """What a stream that never opened means for the step.

        Only ever one stream's worth: a step cannot carry both `expect_stream`
        (where `streams` lives) and `expect_error`.

        ``duration`` is how the time the refusal took compares with the step's
        bounds, and is reported after the refusal itself.
        """
        if isinstance(exc, StreamNotOpened) and step.expect_error is not None:
            # Refusing to open the stream is the conformant answer to
            # `CORE-CAP-002` and `STREAM-SUB-003`, and the SUT said which error
            # it was in an ordinary error document. The dispatcher parsed it,
            # so this reads exactly like a unary failure.
            observed = (
                _observed_error(exc.response.error)
                if exc.response.error is not None
                else {'message': str(exc)}
            )
            result = evaluate_error(_resolved(step.expect_error, scope), observed)
            if exc.response.error is not None:
                result = _explain_unnamed(result, exc.response.error)
            return self._finish(step, scope, result + duration, started, attempts=1)

        if isinstance(exc, DispatchError) and step.expect_error is not None:
            # The call failed without producing an error document — a dropped
            # connection, say. There is nothing to name, so an `expect_error`
            # asserting a specific `error_type` still fails, honestly.
            result = evaluate_error(
                _resolved(step.expect_error, scope), {'message': str(exc)}
            )
            return self._finish(step, scope, result + duration, started, attempts=1)

        raise exc

    def _stream_opener(
        self, step: Step, scope: Scope
    ) -> Callable[[], AsyncIterator[StreamEvent]]:
        """A thunk that opens one more stream for this step, on demand.

        Resolved once, so an unresolved variable is reported before any
        connection is made and every stream of a set sends identical bytes —
        down to the `messageId` `_prepare_params` generates.
        """
        if step.kind() is StepKind.RAW:
            raw: RawBlock = _resolved(step.raw, scope)
            headers = self._raw_headers()
            return lambda: self.dispatcher.stream_raw(raw, headers)
        params = self._prepare_params(step, scope)
        headers = self._headers(step)
        dispatcher = self._dispatcher_for(step)
        return lambda: dispatcher.stream(step.operation, params, headers)

    async def _collect(
        self,
        source: AsyncIterator[StreamEvent],
        expect: Any | None,
        *,
        disconnect_after: int | None = None,
        stays_open_ms: int | None = None,
        on_event: Callable[[StreamedEvent], None] | None = None,
    ) -> _Reading:
        """Read a stream into a list, bounded by `timeout_ms` and `max_count`.

        One event past `max_count` is enough to prove the limit was broken, so
        collection stops there rather than reading a runaway stream to its end.

        Reading is always on a deadline: the step's `timeout_ms` when it
        declares one, `stream_timeout_ms` when it does not. Neither bound is a
        default the *other* can stand in for — `max_count` cuts a stream short
        only if events keep arriving, and a SUT that opens a stream and then
        goes quiet sends none.

        ``disconnect_after`` is a third bound, and the only deliberate one.

        ``stays_open_ms`` ends the read from this side as well, for a stream
        the SUT is required *not* to close: once an event has arrived, the
        read stops when that long passes without another. Whether the SUT
        closed the stream first is reported, since that is the failure.

        ``on_event`` is called with every event as soon as it has arrived,
        while the read goes on.
        """
        events: list[StreamedEvent] = []
        status: int | None = None
        closed_by_sut = False
        # `expect` is absent when a streaming operation asserts only that the
        # call fails — `STREAM-SUB-003` subscribes to a terminal task.
        limit = None if expect is None or expect.max_count is None else expect.max_count + 1
        if disconnect_after is not None:
            limit = disconnect_after if limit is None else min(limit, disconnect_after)

        async def pump() -> None:
            nonlocal status, closed_by_sut
            stream = source.__aiter__()
            while True:
                quiet_for = None
                if stays_open_ms is not None and events:
                    quiet_for = stays_open_ms / 1000
                try:
                    if quiet_for is None:
                        event = await anext(stream)
                    else:
                        try:
                            event = await asyncio.wait_for(anext(stream), quiet_for)
                        except (asyncio.TimeoutError, TimeoutError):
                            # Nothing for `stays_open_ms`, and no end of
                            # stream either: it is still open.
                            return
                except StopAsyncIteration:
                    closed_by_sut = True
                    return
                if status is None:
                    status = event.status
                events.append(normalize(event.data, event.index))
                if on_event is not None:
                    on_event(events[-1])
                    # A task the event woke runs before the next event is
                    # read, however many of them one network read delivered.
                    await asyncio.sleep(0)
                if limit is not None and len(events) >= limit:
                    return

        deadline = _declared_timeout_ms(expect) or self.stream_timeout_ms
        timed_out = False
        try:
            await asyncio.wait_for(pump(), deadline / 1000)
        except (asyncio.TimeoutError, TimeoutError):
            timed_out = True
        finally:
            await _hang_up(source, required=disconnect_after is not None)
        return _Reading(events, status, timed_out, closed_by_sut)

    def _evaluate_stream_status(
        self, step: Step, scope: Scope, status: int | None, count: int
    ) -> AssertionResult:
        """`expect.status` beside `expect_stream` — the stream's own status."""
        if step.expect is None or step.expect.status is None:
            return AssertionResult()
        if status is None:
            return _failed(
                f'expected a status, but the stream produced no observable one '
                f'({count} event(s); gRPC has no HTTP status)',
                scope.substitute(step.expect.status), None,
            )
        return evaluate_status(scope.substitute(step.expect.status), status)

    def _capture(
        self,
        step: Step,
        scope: Scope,
        response: Any,
        *,
        error: WireError | None = None,
    ) -> str | None:
        """Apply a step's `capture`; returns a failure message, or ``None``.

        A miss is a failure rather than an error: the path is well-formed and
        the SUT simply answered with a shape the test did not expect.

        The caller reports the message only if the step's own assertions
        passed (see :meth:`_finish`). A value is usually captured on the step
        that also asserts it, and "the generation should be >= 1 and is
        missing" says what the SUT got wrong where "cannot capture" does not.
        """
        if not step.capture:
            return None
        try:
            scope.capture(step.id, step.capture, response)
        except UnresolvedVariable as exc:
            if error is not None and step.kind() is not StepKind.RAW:
                # An error has no result to read from, so every path misses.
                # Saying which error it was is what explains the miss.
                return (
                    f'{exc}: the SUT returned {_name_of(error)}: {error.message}'
                )
            return str(exc)
        return None

    def _capture_from_stream(
        self, step: Step, scope: Scope, events: list[StreamedEvent]
    ) -> str | None:
        """Apply `capture` on a step that opens a stream.

        Read from the **first** event, with its kind named first:
        `task.id`, `status_update.taskId`. The first event is the one a later
        step can rely on, whatever follows it and however long the stream
        stays open. The kind is found under the name a test writes
        (`status_update`) and the name the wire uses (`statusUpdate`); an
        event of a kind the runner does not know is read as it arrived.
        """
        if not step.capture:
            return None
        if not events:
            names = ', '.join(repr(name) for name in step.capture)
            return (
                f'step {step.id!r} cannot capture {names}: '
                f'the stream produced no event'
            )
        view, kind = _discriminated(events[0])
        missed = self._capture(step, scope, view)
        if missed is not None:
            missed += f'; only the first event is read, and it is {kind}'
        return missed

    def _capture_from_events(
        self, step: Step, blocks: list[ExpectStream | StreamPlan], events: list[StreamedEvent]
    ) -> tuple[dict[str, Any], str | None]:
        """Read the `capture` of each `events` entry from the event it matched.

        Returns the values and a failure message, or ``None``. The values are
        not recorded here, because the step's own assertions must not see
        them. An entry that matched no event has already failed the step, so
        a miss is a path the matched event does not carry.
        """
        captured: dict[str, Any] = {}
        entries = [
            (position, entry)
            for block in blocks
            for position, entry in enumerate(block.events or ())
        ]
        for position, entry in entries:
            if not entry.capture:
                continue
            event = matched_event(entry, position, events)
            if event is None:
                return captured, (
                    f'step {step.id!r} cannot capture '
                    f'{", ".join(repr(name) for name in entry.capture)}: '
                    f'events[{position}] matched no event'
                )
            view, kind = _discriminated(event)
            for name, path in entry.capture.items():
                value = read_path(view, path)
                if value is MISSING:
                    return captured, (
                        f'step {step.id!r} cannot capture {name!r}: no value at '
                        f'path {path!r} in {kind}, the event events[{position}] '
                        f'matched'
                    )
                captured[name] = value
        return captured, None

    def _finish(
        self,
        step: Step,
        scope: Scope,
        result: AssertionResult,
        started: float,
        attempts: int,
        *,
        missed: str | None = None,
    ) -> StepResult:
        """Turn an evaluated step into its result, running `assertions` last.

        ``missed`` is what :meth:`_capture` returned. A failed assertion is
        reported in preference to it; a step whose assertions all passed still
        fails on it, because a later step needs the value. A step whose own
        assertions use the value never gets here: its caller reports the miss.
        """
        if not result.ok:
            return self._step(
                step, Outcome.FAIL, started, attempts=attempts,
                failure=FailureDetail.from_assertion(result.first, step.id),
                checks=result.checks,
            )

        if missed is not None:
            return self._step(
                step, Outcome.FAIL, started, attempts=attempts,
                message=missed, checks=result.checks,
            )

        named = self._evaluate_named(step.assertions, scope, step_id=step.id)
        if named is not None:
            return self._step(
                step, Outcome.FAIL, started, attempts=attempts,
                failure=named, checks=result.checks,
            )

        return self._step(
            step, Outcome.PASS, started, attempts=attempts, checks=result.checks
        )

    def _headers(self, step: Step | None = None) -> dict[str, str]:
        """The version header goes on every abstract operation.

        The run version, unless the step is sent as a client of another one.
        """
        version = self.spec_version
        if step is not None and step.a2a_version is not None:
            version = step.a2a_version
        return {VERSION_HEADER: version}

    def _dispatcher_for(self, step: Step) -> Dispatcher:
        """Where a step's request goes.

        A step sent as a client of another version goes to the interface the
        agent card lists for that version, where it lists one. An agent that
        does not serve the version lists none, and the step goes to the
        interface the run uses, which is expected to refuse it.
        """
        if step.a2a_version is not None and self._dispatcher_for_version is not None:
            other = self._dispatcher_for_version(step.a2a_version)
            if other is not None:
                return other
        return self.dispatcher

    def _raw_headers(self) -> dict[str, str]:
        """Nothing. A raw request goes exactly as the test wrote it.

        §12.4 requires `A2A-Version` on requests the runner builds, and
        explicitly excepts tests that alter or omit it deliberately — which is
        the whole of `VER-NEG-002`, whose raw block carries no version header
        and would be silently repaired if the runner added one.
        """
        return {}

    def _prepare_params(self, step: Step, scope: Scope) -> dict[str, Any]:
        """Resolve `{{...}}`, reshape for the request message, add a messageId.

        Order matters. Substitution first, so a `{{send.taskId}}` becomes a
        value before `adapt` decides where that value belongs; the messageId
        last, so it is not folded anywhere or overwritten.
        """
        substituted = scope.substitute(dict(step.params or {}))
        params = adapt(step.operation, substituted)
        return self._ensure_message_id(params)

    def _ensure_message_id(self, params: dict[str, Any]) -> dict[str, Any]:
        """§12.4: every message needs a `messageId`; generate one if absent."""
        message = params.get('message')
        if isinstance(message, Mapping) and not message.get('messageId'):
            params['message'] = {**message, 'messageId': self._new_uuid()}
        return params

    async def _dispatch(
        self, step: Step, params: Mapping[str, Any], until: str | None = None
    ) -> tuple[WireResponse, int, bool]:
        """Dispatch, re-dispatching while a `repeat.until` is unsatisfied.

        Returns the last response, how many attempts it took, and whether the
        condition ever held. §9.1 makes an exhausted poll a *failure*, so that
        last flag is a result rather than an exception.
        """
        headers = self._headers(step)
        dispatcher = self._dispatcher_for(step)
        operation: Operation = step.operation
        repeat = step.repeat

        if repeat is None:
            return await dispatcher.dispatch(operation, params, headers), 1, True

        attempts = repeat.max_attempts or DEFAULT_MAX_ATTEMPTS
        delay_ms = DEFAULT_DELAY_MS if repeat.delay_ms is None else repeat.delay_ms
        backoff = repeat.backoff or Backoff.NONE

        response = None
        for attempt in range(1, attempts + 1):
            response = await dispatcher.dispatch(operation, params, headers)
            if evaluate_until(until, response.payload):
                return response, attempt, True
            if attempt < attempts:
                await self._sleep(_delay_seconds(delay_ms, attempt, backoff))
        return response, attempts, False

    # -- assertions --------------------------------------------------------

    def _evaluate_outcome(
        self, step: Step, response: WireResponse, scope: Scope
    ) -> AssertionResult:
        """Check a step's `expect` / `expect_error` against what came back.

        Assertions are substituted, not only params: `expect.body` routinely
        asserts that a field equals a value an earlier step captured
        (`id: "{{send.taskId}}"`), and comparing against the literal template
        would fail every such test.
        """
        result = AssertionResult()

        if step.expect_error is not None:
            if response.error is None:
                return _failed(
                    'expected an error, but the call succeeded',
                    'an error', f'HTTP {response.status}',
                )
            result += _explain_unnamed(
                evaluate_error(
                    _resolved(step.expect_error, scope),
                    _observed_error(response.error),
                ),
                response.error,
            )

        if step.expect is not None:
            if step.expect.status is not None:
                result += evaluate_status(
                    scope.substitute(step.expect.status), response.status
                )
            if step.expect.headers is not None:
                result += evaluate_headers(
                    scope.substitute(step.expect.headers), response.headers
                )
            if step.expect.body is not None:
                if response.error is not None and step.kind() is not StepKind.RAW:
                    # On an operation step `payload` is the unwrapped result,
                    # so asserting a body against an error would report every
                    # expected field as missing and bury the real cause.
                    #
                    # A raw step is the opposite case: `dispatch_raw` returns
                    # the *whole* body, so an error envelope is precisely what
                    # `expect.body` describes — `JSONRPC-ERR-001` asserts
                    # `body.error.code: -32601`. Refusing here would fail every
                    # such test for a reason of our own making.
                    return _failed(
                        f'expected a response body, got error '
                        f'{_name_of(response.error)}: {response.error.message}',
                        'a successful response', _name_of(response.error),
                    )
                result += evaluate_body(
                    scope.substitute(step.expect.body), response.payload
                )

        return result

    def _evaluate_named(
        self, assertions: Any, scope: Scope, *, step_id: str | None
    ) -> FailureDetail | None:
        """Run a list of `named-assertion`s, resolving each `source` first."""
        for assertion in assertions or ():
            try:
                source = scope.substitute(assertion.source)
            except UnresolvedVariable as exc:
                return FailureDetail(message=str(exc), step_id=step_id)
            resolved = _resolved(assertion, scope, keep=('source',))
            outcome = evaluate_named(resolved, source)
            if not outcome.ok:
                return FailureDetail.from_assertion(outcome.first, step_id)
        return None

    # -- result plumbing ---------------------------------------------------

    def _elapsed_ms(self, started: float) -> int:
        return int((self._clock() - started) * 1000)

    def _result(
        self,
        test: Test,
        outcome: Outcome,
        started: float,
        *,
        skip_reason: str | None = None,
        failure: FailureDetail | None = None,
        steps: Iterable[StepResult] = (),
    ) -> TestResult:
        return TestResult(
            id=test.id,
            name=test.name,
            level=test.level,
            result=outcome,
            duration_ms=self._elapsed_ms(started),
            skip_reason=skip_reason,
            failure=failure,
            steps=tuple(steps),
        )

    def _step(
        self,
        step: Step,
        outcome: Outcome,
        started: float,
        *,
        message: str | None = None,
        failure: FailureDetail | None = None,
        attempts: int = 1,
        checks: int = 0,
    ) -> StepResult:
        if failure is None and message is not None:
            failure = FailureDetail(message=message, step_id=step.id)
        return StepResult(
            id=step.id,
            result=outcome,
            duration_ms=self._elapsed_ms(started),
            failure=failure,
            attempts=attempts,
            checks=checks,
        )


class RunError(RuntimeError):
    """A test cannot be evaluated — missing inputs, not a SUT defect.

    `run_test` converts it into an `error` verdict on the test that raised it
    rather than letting it escape, so a missing input costs one result instead
    of the whole suite.
    """


def _parsed_from(payload: Any) -> Any | None:
    """Dig the client's parse result out of the task the agent returned.

    The agent puts it in a data part on an artifact. Returns ``None`` when
    there is none — which is what a SUT that ignores the behaviour looks like,
    and must read as a failure rather than an empty pass.
    """
    if not isinstance(payload, Mapping):
        return None
    task = payload.get('task') if 'task' in payload else payload
    if not isinstance(task, Mapping):
        return None
    for artifact in task.get('artifacts') or ():
        for part in (artifact or {}).get('parts') or ():
            if isinstance(part, Mapping) and isinstance(part.get('data'), Mapping):
                return part['data']
    return None


def _surfaced(parsed: Mapping[str, Any]) -> Mapping[str, Any]:
    """What a client read from a canned stream, with each event addressable.

    The agent reports `{events: [...]}`, each event as the client surfaced
    it. An assertion addresses such an event as it does an event of a stream:
    by the name of its kind in either spelling, or straight through to the
    fields of its payload. A reply without a list of events is left as it is,
    and fails on the assertions that look for one.
    """
    events = parsed.get('events')
    if not isinstance(events, list):
        return parsed
    return {
        **parsed,
        'events': [normalize(event, index).view() for index, event in enumerate(events)],
    }


def _unrelatable(
    requests: Iterable[UplinkRequest], binding: TransportBinding
) -> str | None:
    """Why an uplink request cannot be sent on ``binding``, or ``None``.

    On gRPC every request is a message on the one stream of the exchange. On
    an HTTP binding each later request is sent as a non-blocking
    ``SendMessage`` call (A2A §5.9), so it must carry a ``SendMessageRequest``
    that names an existing task (via ``message.taskId`` or
    ``artifactUpdates[*].taskId``). A request that is not a ``send_message``
    or names no task belongs only on gRPC. This is a mistake in the test, and
    nothing is sent.
    """
    if binding is TransportBinding.GRPC:
        return None
    for index, request in enumerate(requests):
        label = _uplink_label(request, index)
        if request.send_message is None:
            kind = 'subscribe' if request.subscribe is not None else 'unrecognized'
            return (
                f'uplink request {label} is `{kind}`. On {binding.value} a later '
                f'request of a live exchange is sent with `SendMessage`, and '
                f'only a `send_message` request can be sent that way; the test '
                f'has to declare `transport: [grpc]`'
            )
        message = request.send_message.get('message')
        updates = request.send_message.get('artifactUpdates')
        named = (
            'taskId' in request.send_message
            or (isinstance(message, Mapping) and 'taskId' in message)
            or (
                isinstance(updates, list)
                and any(isinstance(u, Mapping) and 'taskId' in u for u in updates)
            )
        )
        if not named:
            return (
                f'uplink request {label} names no task. On {binding.value} a '
                f'later request of a live exchange is sent with `SendMessage` '
                f'and must name an existing task; give it `taskId`, or declare '
                f'`transport: [grpc]`'
            )
    return None


def _is_streaming(step: Step) -> bool:
    """Should this step be driven as a stream?

    Decided by the *operation*, not by the presence of `expect_stream`. Two
    corpus steps subscribe or send-streaming while asserting only that the
    call fails (`STREAM-SUB-003`, `CORE-CAP-002`), and routing those to the
    unary path makes the dispatcher refuse them — an error about our own
    dispatch, reported against the SUT.
    """
    if step.expect_stream is not None:
        return True
    if step.kind() is not StepKind.OPERATION:
        return False
    return binding_for_operation(step.operation).streaming


def _resolved(model: _M, scope: Scope, *, keep: tuple[str, ...] = ()) -> _M:
    """A copy of an assertion-bearing model with its `{{...}}` resolved.

    Round-tripping through the model rather than patching fields keeps nested
    assertion trees covered — a `collection-match.match` is as likely to name
    a captured variable as an `expect.body` is.

    ``keep`` names fields to leave as written. `named-assertion.source` is one:
    it is a *reference* to a prior response, resolved separately into the value
    the assertion runs against, and substituting it in place would put a whole
    response object where the model declares a string.
    """
    data = model.model_dump(exclude_none=True)
    held = {name: data.pop(name) for name in keep if name in data}
    return type(model).model_validate({**scope.substitute(data), **held})


def _discriminated(event: StreamedEvent) -> tuple[Any, str]:
    """An event as a `capture` path reads it, and how a message names it.

    With its kind named first, under both the spelling a test writes
    (`status_update`) and the one the wire uses (`statusUpdate`); an event of
    a kind the runner does not know is read as it arrived.
    """
    if event.kind is None:
        return event.raw, 'an event of an unknown kind'
    return {**event.raw, event.kind: event.payload}, f'a {event.kind} event'


def _name_of(error: WireError) -> str:
    return error.error_type.value if error.error_type else 'an unnamed error'


def _failed(message: str, expected: Any, actual: Any) -> AssertionResult:
    return AssertionResult((Failure('', 'outcome', expected, actual, message),), 1)


def summarize(results: Iterable[TestResult]) -> dict[Level, dict[Outcome, int]]:
    """Tally by conformance level, for §12.7's summary.

    An implementation is conformant iff every `must` test passes, skips
    excluded — so the shape a caller needs is level first, outcome second.
    """
    tally: dict[Level, dict[Outcome, int]] = {
        level: dict.fromkeys(Outcome, 0) for level in Level
    }
    for result in results:
        tally[result.level][result.result] += 1
    return tally


def is_conformant(results: Iterable[TestResult]) -> bool:
    """§12.7: conformant iff no `must` test failed or errored."""
    return not any(
        result.level is Level.MUST
        and result.result in (Outcome.FAIL, Outcome.ERROR)
        for result in results
    )


__all__ = [
    'DEFAULT_DELAY_MS',
    'DEFAULT_MAX_ATTEMPTS',
    'DEFAULT_STREAM_TIMEOUT_MS',
    'VERSION_HEADER',
    'FailureDetail',
    'Outcome',
    'RunError',
    'Runner',
    'StepResult',
    'TestResult',
    'is_conformant',
    'summarize',
]
