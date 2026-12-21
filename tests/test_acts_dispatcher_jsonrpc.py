"""The JSON-RPC adapter (A2A §9).

Driven against an :class:`httpx.MockTransport`, so the assertions are about
the request this adapter *builds* and the reply it *reads*, with no server in
the way. Tests are sync and call ``asyncio.run``, matching the rest of the
suite — the repo has no async pytest plugin.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

import httpx
import pytest

from test_suite.acts.dispatcher import DispatchError, JsonRpcDispatcher
from test_suite.acts.dispatcher.base import MalformedResponse, StreamNotOpened
from test_suite.acts.dispatcher.params import stream_request
from test_suite.acts.schema import (
    ErrorType,
    HttpMethod,
    Operation,
    RawBlock,
    TransportBinding,
)


def make(
    handler: Callable[[httpx.Request], httpx.Response],
    **kwargs: Any,
) -> JsonRpcDispatcher:
    """A dispatcher wired to an in-process handler."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return JsonRpcDispatcher('http://sut.test', client=client, **kwargs)


def replying(payload: Any, *, status: int = 200, headers: dict | None = None):
    """A handler that records the request it saw and returns ``payload``."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if isinstance(payload, str):
            return httpx.Response(status, text=payload, headers=headers)
        return httpx.Response(status, json=payload, headers=headers)

    handler.seen = seen  # type: ignore[attr-defined]
    return handler


def result(value: Any, *, id_: int = 1) -> dict:
    return {'jsonrpc': '2.0', 'id': id_, 'result': value}


def error(code: int, message: str = 'boom', data: Any = None) -> dict:
    err: dict[str, Any] = {'code': code, 'message': message}
    if data is not None:
        err['data'] = data
    return {'jsonrpc': '2.0', 'id': 1, 'error': err}


class TestRequestConstruction:
    def test_binding_is_jsonrpc(self):
        assert JsonRpcDispatcher('http://x').binding is TransportBinding.JSONRPC

    def test_posts_a_jsonrpc_envelope_to_the_rpc_path(self):
        handler = replying(result({'id': 't1'}))
        asyncio.run(
            make(handler).dispatch(Operation.GET_TASK, {'id': 't1'})
        )
        request = handler.seen[0]
        assert request.method == 'POST'
        assert request.url.raw_path == b'/'
        body = json.loads(request.content)
        assert body['jsonrpc'] == '2.0'
        assert body['method'] == 'GetTask'
        assert body['params'] == {'id': 't1'}

    def test_the_advertised_endpoint_is_posted_to_verbatim(self):
        """A trailing slash on the card's URL is kept, and one is never added.

        SDKs disagree about how they publish the endpoint and each serves only
        its own spelling — a2a-python advertises `/jsonrpc/` and 307s the bare
        form, a2a-rs and a2a-go advertise `/jsonrpc` and 404 the slashed one.
        Since redirects are deliberately not followed, normalizing either way
        makes the run unable to reach half the SDKs.
        """
        for advertised, expected in (
            ('http://sut.test/jsonrpc', b'/jsonrpc'),
            ('http://sut.test/jsonrpc/', b'/jsonrpc/'),
        ):
            handler = replying(result({'id': 't1'}))
            dispatcher = JsonRpcDispatcher(
                advertised, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
            )
            asyncio.run(dispatcher.dispatch(Operation.GET_TASK, {'id': 't1'}))
            assert handler.seen[0].url.raw_path == expected, advertised

    def test_method_names_come_from_the_wire_map(self):
        """Notably the push-config names, where ACTS §4.1 is stale."""
        handler = replying(result({}))
        asyncio.run(
            make(handler).dispatch(
                Operation.CREATE_PUSH_CONFIG,
                {'taskId': 't1', 'pushNotificationConfig': {'url': 'http://cb'}},
            )
        )
        body = json.loads(handler.seen[0].content)
        assert body['method'] == 'CreateTaskPushNotificationConfig'

    def test_rpc_path_is_configurable(self):
        handler = replying(result({}))
        asyncio.run(
            make(handler, rpc_path='/rpc').dispatch(Operation.LIST_TASKS)
        )
        assert str(handler.seen[0].url) == 'http://sut.test/rpc'

    def test_request_ids_increment(self):
        handler = replying(result({}))
        dispatcher = make(handler)
        asyncio.run(dispatcher.dispatch(Operation.LIST_TASKS))
        asyncio.run(dispatcher.dispatch(Operation.LIST_TASKS))
        ids = [json.loads(r.content)['id'] for r in handler.seen]
        assert ids == [1, 2]

    def test_sends_the_jsonrpc_content_type(self):
        handler = replying(result({}))
        asyncio.run(make(handler).dispatch(Operation.LIST_TASKS))
        assert handler.seen[0].headers['content-type'] == 'application/json'

    def test_step_headers_override_defaults(self):
        """Several tests set a deliberately wrong Content-Type and assert the
        SUT rejects it; a default must never win over the step."""
        handler = replying(result({}))
        dispatcher = make(handler, default_headers={'A2A-Version': '1.0'})
        asyncio.run(
            dispatcher.dispatch(
                Operation.LIST_TASKS,
                headers={'Content-Type': 'text/plain', 'A2A-Version': '0.3'},
            )
        )
        headers = handler.seen[0].headers
        assert headers['content-type'] == 'text/plain'
        assert headers['a2a-version'] == '0.3'

    def test_params_are_adapted_before_sending(self):
        """`taskId` belongs on the Message, not on SendMessageRequest."""
        handler = replying(result({}))
        asyncio.run(
            make(handler).dispatch(
                Operation.SEND_MESSAGE,
                {'taskId': 't1', 'message': {'role': 'ROLE_USER'}},
            )
        )
        params = json.loads(handler.seen[0].content)['params']
        assert 'taskId' not in params
        assert params['message']['taskId'] == 't1'

    def test_a_page_request_is_sent_as_written(self):
        """`CORE-LIST-004` and `-005` read a context one task per page."""
        handler = replying(result({'tasks': [], 'nextPageToken': ''}))
        asyncio.run(make(handler).dispatch(
            Operation.LIST_TASKS, {'contextId': 'c1', 'pageSize': 1, 'pageToken': 'p2'},
        ))
        params = json.loads(handler.seen[0].content)['params']
        assert params == {'contextId': 'c1', 'pageSize': 1, 'pageToken': 'p2'}

    def test_a_task_view_is_sent_as_written(self):
        """A2A 1.1's `view` and `taskView` go into the params unchanged."""
        handler = replying(result({}))
        asyncio.run(make(handler).dispatch(
            Operation.GET_TASK, {'id': 't1', 'view': 'TASK_VIEW_SUMMARY'}
        ))
        asyncio.run(make(handler).dispatch(
            Operation.SEND_MESSAGE,
            {'message': {'role': 'ROLE_USER'}, 'configuration': {'taskView': 'TASK_VIEW_FULL'}},
        ))
        first, second = (json.loads(r.content)['params'] for r in handler.seen)
        assert first == {'id': 't1', 'view': 'TASK_VIEW_SUMMARY'}
        assert second['configuration'] == {'taskView': 'TASK_VIEW_FULL'}


class TestResponseReading:
    def test_payload_is_the_result_not_the_envelope(self):
        """`expect.body` mirrors the response message; if the envelope came
        back, every assertion would have to start with `result:`."""
        handler = replying(result({'task': {'id': 't1'}}))
        response = asyncio.run(make(handler).dispatch(Operation.SEND_MESSAGE))
        assert response.payload == {'task': {'id': 't1'}}
        assert response.ok

    def test_status_and_headers_are_exposed(self):
        handler = replying(result({}), headers={'X-Trace': 'abc'})
        response = asyncio.run(make(handler).dispatch(Operation.LIST_TASKS))
        assert response.status == 200
        assert response.headers['x-trace'] == 'abc'

    def test_raw_body_is_preserved(self):
        handler = replying(result({'a': 1}))
        response = asyncio.run(make(handler).dispatch(Operation.LIST_TASKS))
        assert json.loads(response.raw_body)['result'] == {'a': 1}


class TestErrorReading:
    def test_error_maps_to_the_abstract_name(self):
        handler = replying(error(-32001, 'Task not found'))
        response = asyncio.run(make(handler).dispatch(Operation.GET_TASK, {'id': 'x'}))
        assert not response.ok
        assert response.error.error_type is ErrorType.TASK_NOT_FOUND
        assert response.error.jsonrpc_code == -32001
        assert response.error.message == 'Task not found'

    def test_a_jsonrpc_error_rides_http_200(self):
        """Which is why `expect.status` beside `expect_error` is coherent."""
        handler = replying(error(-32001))
        response = asyncio.run(make(handler).dispatch(Operation.GET_TASK, {'id': 'x'}))
        assert response.status == 200
        assert response.error is not None

    def test_unknown_code_is_reported_unnamed(self):
        """A code this suite cannot name is a finding, not something to map
        onto the nearest plausible error."""
        handler = replying(error(-31999))
        response = asyncio.run(make(handler).dispatch(Operation.LIST_TASKS))
        assert response.error.jsonrpc_code == -31999
        assert response.error.error_type is None

    def test_error_info_reason_is_extracted_from_data(self):
        handler = replying(
            error(
                -32001,
                data=[
                    {
                        '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
                        'reason': 'TASK_NOT_FOUND',
                        'domain': 'a2a-protocol.org',
                    }
                ],
            )
        )
        response = asyncio.run(make(handler).dispatch(Operation.LIST_TASKS))
        assert response.error.reason == 'TASK_NOT_FOUND'
        assert len(response.error.details) == 1

    def test_http_error_without_an_envelope_is_still_reported(self):
        """A SUT answering 500 with an HTML page has failed visibly."""
        handler = replying('<html>oops</html>', status=500)
        response = asyncio.run(make(handler).dispatch(Operation.LIST_TASKS))
        assert not response.ok
        assert '500' in response.error.message
        assert response.status == 500

    def test_success_is_not_mistaken_for_an_error(self):
        handler = replying(result({'tasks': []}))
        response = asyncio.run(make(handler).dispatch(Operation.LIST_TASKS))
        assert response.error is None


class TestAgentCard:
    def test_card_is_fetched_from_the_well_known_path(self):
        """Not an RPC on any binding — the card is what names the bindings."""
        handler = replying({'name': 'agent'})
        response = asyncio.run(make(handler).dispatch(Operation.GET_AGENT_CARD))
        request = handler.seen[0]
        assert request.method == 'GET'
        assert str(request.url) == 'http://sut.test/.well-known/agent-card.json'
        assert response.payload == {'name': 'agent'}

    def test_card_request_is_not_a_jsonrpc_envelope(self):
        handler = replying({'name': 'agent'})
        asyncio.run(make(handler).dispatch(Operation.GET_AGENT_CARD))
        assert not handler.seen[0].content


class TestDispatchRaw:
    def test_body_is_sent_verbatim(self):
        handler = replying(error(-32601))
        raw = RawBlock(
            method=HttpMethod.POST,
            path='/',
            headers={'Content-Type': 'application/json'},
            body={'jsonrpc': '2.0', 'id': 1, 'method': 'DoesNotExist', 'params': {}},
        )
        asyncio.run(make(handler).dispatch_raw(raw))
        sent = json.loads(handler.seen[0].content)
        assert sent['method'] == 'DoesNotExist'

    def test_invalid_json_is_sent_unparsed(self):
        """The ParseError tests depend on this reaching the SUT intact."""
        handler = replying(error(-32700))
        raw = RawBlock(
            method=HttpMethod.POST,
            path='/',
            body_raw='{this is not valid json',
        )
        asyncio.run(make(handler).dispatch_raw(raw))
        assert handler.seen[0].content == b'{this is not valid json'

    def test_payload_is_the_whole_envelope(self):
        """A raw test asserts on the envelope, down to `error.code`."""
        handler = replying(error(-32601))
        raw = RawBlock(method=HttpMethod.POST, path='/', body={})
        response = asyncio.run(make(handler).dispatch_raw(raw))
        assert response.payload['error']['code'] == -32601
        assert response.payload['jsonrpc'] == '2.0'

    def test_dispatcher_defaults_do_not_reach_a_raw_request(self):
        """A raw block is literal, and the runner's credential is not part of it.

        `SEC-EXTCARD-001` proves an *unauthenticated* fetch is refused. If the
        dispatcher's default `Authorization` were merged in behind its back the
        test would authenticate, get a 200 and fail — or worse, pass somewhere
        that accepts anything, having proved nothing.
        """
        handler = replying({})
        dispatcher = make(handler, default_headers={'Authorization': 'Bearer x'})
        raw = RawBlock(method=HttpMethod.GET, path='/extendedAgentCard')
        asyncio.run(dispatcher.dispatch_raw(raw))
        assert 'authorization' not in handler.seen[0].headers

    def test_a_raw_block_may_still_set_its_own_authorization(self):
        """`SEC-EXTCARD-002` sends a deliberately insufficient token."""
        handler = replying({})
        dispatcher = make(handler, default_headers={'Authorization': 'Bearer x'})
        raw = RawBlock(
            method=HttpMethod.GET,
            path='/extendedAgentCard',
            headers={'Authorization': 'Bearer insufficient'},
        )
        asyncio.run(dispatcher.dispatch_raw(raw))
        assert handler.seen[0].headers['authorization'] == 'Bearer insufficient'

    def test_defaults_do_reach_an_abstract_operation(self):
        """The other half: `CARD-EXT-001` needs the credential to be sent."""
        handler = replying(result({}))
        dispatcher = make(handler, default_headers={'Authorization': 'Bearer x'})
        asyncio.run(dispatcher.dispatch(Operation.LIST_TASKS))
        assert handler.seen[0].headers['authorization'] == 'Bearer x'

    def test_error_is_also_surfaced(self):
        """§4.4 permits `expect_error` on a raw step."""
        handler = replying(error(-32601))
        raw = RawBlock(method=HttpMethod.POST, path='/', body={})
        response = asyncio.run(make(handler).dispatch_raw(raw))
        assert response.error.error_type is ErrorType.METHOD_NOT_FOUND

    def test_unparseable_reply_leaves_payload_none_and_keeps_raw(self):
        handler = replying('not json at all')
        raw = RawBlock(method=HttpMethod.POST, path='/', body={})
        response = asyncio.run(make(handler).dispatch_raw(raw))
        assert response.payload is None
        assert response.raw_body == 'not json at all'

    def test_raw_headers_reach_the_wire(self):
        handler = replying(result({}))
        raw = RawBlock(
            method=HttpMethod.GET,
            path='/.well-known/agent-card.json',
            headers={'A2A-Version': '99.0'},
        )
        asyncio.run(make(handler).dispatch_raw(raw))
        assert handler.seen[0].headers['a2a-version'] == '99.0'


def sse(*events: dict) -> str:
    return ''.join(f'data: {json.dumps(e)}\n\n' for e in events)


class TestStreaming:
    @staticmethod
    def _collect(dispatcher, operation, params=None):
        async def run():
            return [e async for e in dispatcher.stream(operation, params)]

        return asyncio.run(run())

    def test_events_are_yielded_in_order_and_unwrapped(self):
        """Each SSE event is its own JSON-RPC envelope; without unwrapping,
        streaming assertions would need a `result:` prefix on this binding
        only."""
        body = sse(
            result({'task': {'id': 't1'}}),
            result({'statusUpdate': {'state': 'TASK_STATE_WORKING'}}),
        )

        def handler(request):
            return httpx.Response(
                200, text=body, headers={'Content-Type': 'text/event-stream'}
            )

        events = self._collect(
            make(handler), Operation.SEND_STREAMING_MESSAGE, {'message': {}}
        )
        assert [e.index for e in events] == [0, 1]
        assert events[0].data == {'task': {'id': 't1'}}
        assert events[1].data == {'statusUpdate': {'state': 'TASK_STATE_WORKING'}}

    def test_raw_event_text_is_kept(self):
        body = sse(result({'a': 1}))

        def handler(request):
            return httpx.Response(
                200, text=body, headers={'Content-Type': 'text/event-stream'}
            )

        events = self._collect(
            make(handler), Operation.SEND_STREAMING_MESSAGE, {'message': {}}
        )
        assert json.loads(events[0].raw)['result'] == {'a': 1}

    def test_accept_header_requests_an_event_stream(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(
                200, text=sse(result({})), headers={'Content-Type': 'text/event-stream'}
            )

        self._collect(make(handler), Operation.SUBSCRIBE_TO_TASK, {'id': 't1'})
        assert seen[0].headers['accept'] == 'text/event-stream, application/json, application/a2a+json'

    def test_non_streaming_operation_is_rejected(self):
        handler = replying(result({}))
        with pytest.raises(DispatchError, match='not a streaming operation'):
            self._collect(make(handler), Operation.GET_TASK, {'id': 't1'})

    def test_a_refusal_arrives_as_a_jsonrpc_error_not_a_406(self):
        """`CORE-CAP-002` and `STREAM-SUB-003`: the conformant answer is a
        JSON-RPC error, not a stream."""
        def handler(request):
            accepted = [t.split(';')[0].strip() for t in request.headers['accept'].split(',')]
            if 'application/json' not in accepted:
                return httpx.Response(406)
            return httpx.Response(
                200, json=error(-32004), headers={'Content-Type': 'application/json'}
            )

        with pytest.raises(StreamNotOpened) as refused:
            self._collect(make(handler), Operation.SUBSCRIBE_TO_TASK, {'id': 't1'})
        assert refused.value.response.error.error_type is ErrorType.UNSUPPORTED_OPERATION

    def test_sse_media_type_is_exact_and_case_insensitive(self):
        """RFC 9110 media types ignore case. A longer type that only contains
        the SSE name is not a stream."""
        def collect(content_type):
            def handler(request):
                return httpx.Response(
                    200,
                    text=sse(result({'task': {'id': 't1'}})),
                    headers={'Content-Type': content_type},
                )

            return self._collect(
                make(handler), Operation.SEND_STREAMING_MESSAGE, {'message': {}}
            )

        events = collect('Text/Event-Stream; charset=utf-8')
        assert events[0].data == {'task': {'id': 't1'}}
        with pytest.raises(StreamNotOpened):
            collect('text/event-streamextra')

    def test_the_observed_http_status_rides_every_event(self):
        """A step may assert `expect.status` beside `expect_stream`; the value
        has to be observed rather than inferred from the stream working."""
        def handler(request):
            return httpx.Response(
                200, text=sse(result({}), result({})),
                headers={'Content-Type': 'text/event-stream'},
            )

        events = self._collect(
            make(handler), Operation.SEND_STREAMING_MESSAGE, {'message': {}}
        )
        assert [e.status for e in events] == [200, 200]


class TestStreamRaw:
    """§4.4 plus §7 — `JSONRPC-SSE-001` needs both at once."""

    @staticmethod
    def _collect(dispatcher, raw, headers=None):
        async def run():
            return [e async for e in dispatcher.stream_raw(raw, headers)]

        return asyncio.run(run())

    def _handler(self, seen):
        def handler(request):
            seen.append(request)
            return httpx.Response(
                200,
                text=sse(result({'task': {'id': 't1'}}), result({'task': {'id': 't1'}})),
                headers={'Content-Type': 'text/event-stream'},
            )

        return handler

    def test_events_are_not_unwrapped(self):
        """A raw streaming test asserts on the envelope — `each_event:
        {jsonrpc: "2.0"}` — so unwrapping would delete the thing under test."""
        seen = []
        raw = RawBlock(method=HttpMethod.POST, path='/', body={'jsonrpc': '2.0'})
        events = self._collect(make(self._handler(seen)), raw)
        assert events[0].data['jsonrpc'] == '2.0'
        assert 'result' in events[0].data

    def test_the_request_goes_as_written(self):
        seen = []
        raw = RawBlock(
            method=HttpMethod.POST,
            path='/',
            headers={'A2A-Version': '99.0'},
            body={'jsonrpc': '2.0', 'method': 'SendStreamingMessage'},
        )
        self._collect(make(self._handler(seen)), raw)
        assert seen[0].headers['a2a-version'] == '99.0'
        assert json.loads(seen[0].content)['method'] == 'SendStreamingMessage'

    def test_body_raw_is_sent_unparsed(self):
        seen = []
        raw = RawBlock(method=HttpMethod.POST, path='/', body_raw='{not json')
        self._collect(make(self._handler(seen)), raw)
        assert seen[0].content == b'{not json'

    def test_the_status_is_observed(self):
        seen = []
        raw = RawBlock(method=HttpMethod.POST, path='/', body={'jsonrpc': '2.0'})
        events = self._collect(make(self._handler(seen)), raw)
        assert events[0].status == 200


class _MustNotBeRead(httpx.AsyncByteStream):
    """A response body that fails the test if any of it is read."""

    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self):
        raise AssertionError('the event stream was read')
        yield b''  # pragma: no cover - makes this an async generator

    async def aclose(self) -> None:
        self.closed = True


class TestLiveExchange:
    """`SendLiveMessage` over JSON-RPC (A2A §5.9, §9.4.9): one call opens
    the exchange and is answered with the event stream that stays open, and
    every later request is sent via `SendMessage` with
    `configuration.returnImmediately: true`, answered with a
    `SendMessageResponse`."""

    OPENING = stream_request(
        'send_message', {'message': {'messageId': 'm1', 'role': 'ROLE_USER'}}
    )
    LATER = stream_request(
        'send_message', {'message': {'messageId': 'm2', 'taskId': 'T1'}}
    )
    TASK = {'id': 'T1', 'status': {'state': 'TASK_STATE_WORKING'}}
    SEND_RESPONSE = {'task': TASK}

    @staticmethod
    def serving(later: Callable[[httpx.Request], httpx.Response]):
        """An agent that opens a downlink on `SendLiveMessage` and hands
        `SendMessage` calls to ``later``."""
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            envelope = json.loads(request.content)
            if envelope['method'] == 'SendMessage':
                return later(request)
            body = sse(
                result({'task': {'id': 'T1'}}),
                result({'statusUpdate': {'taskId': 'T1'}}),
            )
            return httpx.Response(
                200, text=body, headers={'Content-Type': 'text/event-stream'}
            )

        handler.seen = seen  # type: ignore[attr-defined]
        return handler

    def acknowledging(self):
        return self.serving(
            lambda request: httpx.Response(200, json=result(self.SEND_RESPONSE))
        )

    def test_nothing_is_sent_until_the_downlink_is_read(self):
        handler = self.acknowledging()
        make(handler).live(self.OPENING, {'A2A-Version': '1.1'})
        assert handler.seen == []

    def test_the_opening_request_is_a_call_answered_with_the_events(self):
        handler = self.acknowledging()

        async def run():
            exchange = make(handler).live(self.OPENING, {'A2A-Version': '1.1'})
            return [event async for event in exchange.events()]

        events = asyncio.run(run())
        (request,) = handler.seen
        envelope = json.loads(request.content)
        assert request.method == 'POST'
        assert envelope['method'] == 'SendLiveMessage'
        # The request as it was given: the member names are the caller's.
        assert envelope['params'] == self.OPENING
        assert request.headers['a2a-version'] == '1.1'
        assert request.headers['accept'].startswith('text/event-stream')
        # Each event is taken out of its envelope, as on any stream.
        assert [event.data for event in events] == [
            {'task': {'id': 'T1'}}, {'statusUpdate': {'taskId': 'T1'}},
        ]

    def test_a_subscribe_opening_call_accepts_an_event_stream(self):
        handler = self.acknowledging()
        opening = stream_request('subscribe', {'id': 'T1'})

        async def run():
            exchange = make(handler).live(opening, {'A2A-Version': '1.1'})
            return [event async for event in exchange.events()]

        events = asyncio.run(run())
        (request,) = handler.seen
        envelope = json.loads(request.content)
        assert envelope['method'] == 'SendLiveMessage'
        assert envelope['params'] == {'subscribe': {'id': 'T1'}}
        assert [event.data for event in events] == [
            {'task': {'id': 'T1'}}, {'statusUpdate': {'taskId': 'T1'}},
        ]

    def test_a_later_request_is_sent_as_non_blocking_send_message(self):
        handler = self.acknowledging()

        async def run():
            # The dispatcher's own headers go on a later call as they do on
            # the opening one. The pipeline puts its credential there.
            dispatcher = make(handler, default_headers={'Authorization': 'Bearer t'})
            exchange = dispatcher.live(self.OPENING, {'A2A-Version': '1.1'})
            return await exchange.send(self.LATER)

        answer = asyncio.run(run())
        (request,) = handler.seen
        assert request.method == 'POST'
        assert request.url.path == '/'
        assert request.headers['authorization'] == 'Bearer t'
        assert request.headers['a2a-version'] == '1.1'
        assert 'text/event-stream' not in request.headers.get('accept', '')
        envelope = json.loads(request.content)
        assert envelope['method'] == 'SendMessage'
        assert envelope['params'] == {
            'message': {'messageId': 'm2', 'taskId': 'T1'},
            'configuration': {'returnImmediately': True},
        }
        assert 'configuration' not in self.LATER['request']
        assert answer.status == 200
        assert answer.error is None
        assert answer.payload == self.SEND_RESPONSE

    def test_a_later_request_preserves_existing_configuration_and_sets_return_immediately(self):
        handler = self.acknowledging()
        later = stream_request(
            'send_message',
            {
                'message': {'messageId': 'm2', 'taskId': 'T1'},
                'configuration': {'historyLength': 5},
            },
        )

        async def run():
            return await make(handler).live(self.OPENING).send(later)

        answer = asyncio.run(run())
        assert answer.error is None
        params = json.loads(handler.seen[0].content)['params']
        assert params['configuration'] == {'historyLength': 5, 'returnImmediately': True}
        assert later['request']['configuration'] == {'historyLength': 5}

    def test_a_non_send_message_uplink_is_rejected_before_dispatch(self):
        handler = self.acknowledging()

        async def run():
            return await make(handler).live(self.OPENING).send(
                stream_request('subscribe', {'id': 'T1'})
            )

        with pytest.raises(DispatchError, match='HTTP live uplink requires'):
            asyncio.run(run())
        assert handler.seen == []

    def test_a_later_request_answered_with_an_event_stream_is_refused_unread(self):
        """An agent that answered a later `SendMessage` call with an event
        stream. Its stream would stay open, so it must not be read to find out."""
        body = _MustNotBeRead()
        handler = self.serving(
            lambda request: httpx.Response(
                200, headers={'Content-Type': 'text/event-stream'}, stream=body
            )
        )

        async def run():
            exchange = make(handler).live(self.OPENING)
            return await exchange.send(self.LATER)

        with pytest.raises(MalformedResponse, match='with an event stream'):
            asyncio.run(run())
        assert body.closed

    @pytest.mark.parametrize(('code', 'message', 'expected_type'), [
        (-32001, 'no such task', ErrorType.TASK_NOT_FOUND),
        (-32603, 'not accepting input', ErrorType.INTERNAL),
    ])
    def test_a_later_request_answered_with_an_error_is_returned_with_it(
        self, code, message, expected_type
    ):
        handler = self.serving(
            lambda request: httpx.Response(200, json=error(code, message))
        )

        async def run():
            return await make(handler).live(self.OPENING).send(self.LATER)

        answer = asyncio.run(run())
        assert answer.payload is None
        assert answer.error.error_type is expected_type
        assert answer.error.jsonrpc_code == code
        assert answer.error.message == message

    def test_a_later_request_that_cannot_be_delivered_raises(self):
        def unreachable(request):
            raise httpx.ConnectError('refused', request=request)

        async def run():
            return await make(self.serving(unreachable)).live(self.OPENING).send(self.LATER)

        with pytest.raises(DispatchError, match='ConnectError'):
            asyncio.run(run())

    def test_an_agent_that_refuses_to_open_the_exchange(self):
        handler = replying(error(-32004, 'streaming is not supported'))

        async def run():
            exchange = make(handler).live(self.OPENING)
            return [event async for event in exchange.events()]

        with pytest.raises(StreamNotOpened) as refused:
            asyncio.run(run())
        assert refused.value.response.error.error_type is ErrorType.UNSUPPORTED_OPERATION

    def test_a_request_of_a_kind_no_version_defines_is_sent_as_written(self):
        handler = self.acknowledging()
        unknown = stream_request('unrecognized')

        async def run():
            exchange = make(handler).live(unknown)
            return [event async for event in exchange.events()]

        asyncio.run(run())
        params = json.loads(handler.seen[0].content)['params']
        assert params == unknown
        assert list(params) == ['actsUnrecognizedRequest']


class TestRequestWritten:
    """`on_sent`: the caller is told when the request has been written out.

    A step that stays open while later steps run starts the next step then,
    and not when the reply arrives.
    """

    def test_it_is_called_before_the_reply_arrives(self):
        order: list[str] = []

        class Connection(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                # What the HTTP client does on a real connection: it reports
                # each stage of the exchange to the request's `trace` hook.
                trace = request.extensions['trace']
                await trace('http11.send_request_headers.complete', {})
                order.append('headers written')
                await trace('http11.send_request_body.complete', {})
                order.append('reply')
                return httpx.Response(200, json=result({'id': 't1'}))

        dispatcher = JsonRpcDispatcher(
            'http://sut.test', client=httpx.AsyncClient(transport=Connection())
        )
        response = asyncio.run(dispatcher.dispatch(
            Operation.GET_TASK, {'id': 't1'}, on_sent=lambda: order.append('sent')
        ))
        assert order == ['headers written', 'sent', 'reply']
        assert response.payload == {'id': 't1'}

    def test_a_request_that_never_left_is_not_reported_as_sent(self):
        def handler(request):
            raise httpx.ConnectError('refused', request=request)

        sent: list[bool] = []
        with pytest.raises(DispatchError):
            asyncio.run(make(handler).dispatch(
                Operation.GET_TASK, {'id': 't1'}, on_sent=lambda: sent.append(True)
            ))
        assert sent == []

    def test_a_call_that_does_not_ask_is_sent_as_before(self):
        handler = replying(result({'id': 't1'}))
        asyncio.run(make(handler).dispatch(Operation.GET_TASK, {'id': 't1'}))
        assert 'trace' not in handler.seen[0].extensions


class TestTransportFailure:
    def test_connection_failure_raises_rather_than_returning_an_error(self):
        """A failure to reach the SUT is a broken run, not a test result."""

        def handler(request):
            raise httpx.ConnectError('refused')

        with pytest.raises(DispatchError, match='ConnectError'):
            asyncio.run(make(handler).dispatch(Operation.LIST_TASKS))


class TestRedirectsAreNotFollowed:
    """A 3xx is a conformance result, not something to chase.

    Chasing one swaps the response under assertion for the response to a
    different request — httpx rewrites POST to GET and drops the body on a
    301/302/303 — so a SUT that redirected every call would pass the suite on
    the strength of replies it never made.
    """

    def test_the_client_the_dispatcher_owns_leaves_them_alone(self):
        dispatcher = JsonRpcDispatcher('http://sut.test')
        try:
            assert dispatcher._client.follow_redirects is False
        finally:
            asyncio.run(dispatcher.aclose())

    def test_a_redirect_comes_back_as_the_response(self):
        handler = replying('', status=302, headers={'Location': '/elsewhere'})
        response = asyncio.run(make(handler).dispatch(Operation.LIST_TASKS))
        assert response.status == 302
        assert len(handler.seen) == 1
