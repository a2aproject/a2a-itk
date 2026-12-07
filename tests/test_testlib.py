"""testlib.execute_itk_test — scenario-level exception handling.

A hop error (_read_sync_response RuntimeError, httpx failure after
readiness) must become a failed result, not an uncaught exception.
SDK scenarios omit build_subtests, so the default path has to match
the subtest path: log and return passed=False.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx
import pytest

import test_suite
import testlib
from notifications_app import (
    _extract_task_id_v03,
    _extract_task_id_v1,
    create_notifications_app,
)
from pyproto import instruction_pb2
from test_suite.agent_table import AgentEndpoint, AgentTable
from test_suite.launcher import config


class TestExtractTaskIdV03:
    def test_status_update_uses_task_id(self):
        assert (
            _extract_task_id_v03(
                {
                    'kind': 'status-update',
                    'taskId': 't1',
                    'status': {'message': {'role': 'agent'}},
                }
            )
            == 't1'
        )

    def test_task_kind_still_uses_id(self):
        assert _extract_task_id_v03({'kind': 'task', 'id': 't2'}) == 't2'


class TestExtractTaskIdV10:
    """Which task an A2A 1.x push payload is about. A payload the receiver
    cannot place is refused, and no test can then assert on it."""

    @pytest.mark.parametrize(('payload', 'task_id'), [
        ({'task': {'id': 't1', 'status': {}}}, 't1'),
        ({'statusUpdate': {'taskId': 't2', 'status': {}}}, 't2'),
        ({'artifactUpdate': {'taskId': 't4', 'artifact': {'artifactId': 'a'}}}, 't4'),
        # From A2A 1.1: a client message added to the task.
        ({'messageUpdate': {'taskId': 't3', 'message': {'messageId': 'm'}}}, 't3'),
        ({'message': {'messageId': 'm', 'taskId': 't5'}}, 't5'),
    ])
    def test_the_kinds_it_stores(self, payload, task_id):
        assert _extract_task_id_v1(payload) == task_id

    @pytest.mark.parametrize('payload', [
        {'statusUpdate': {'status': {}}},
        {'message': {'messageId': 'm'}},
        {'statusUpdate': 'not an object'},
        {'messageUpdate': {'taskId': 123}},
        {'statusUpdate': {'taskId': ['t1']}},
        {'task': {'id': {'not': 'a string'}}},
        {},
    ])
    def test_a_payload_that_names_no_task(self, payload):
        """A task id that is not a string is not one: the delivery could not
        be read back under it."""
        assert _extract_task_id_v1(payload) is None

    @pytest.mark.parametrize('payload', [
        {'statusUpdate': {'taskId': ['t1']}},
        {'message': {'messageId': 'm', 'role': 'ROLE_AGENT'}},
    ])
    def test_a_delivery_that_names_no_task_is_refused(self, payload):
        async def deliver() -> int:
            client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_notifications_app()),
                base_url='http://receiver.test',
            )
            posted = await client.post('/notifications', json=payload)
            await client.aclose()
            return posted.status_code

        assert asyncio.run(deliver()) == 400

    def test_the_first_member_decides_a_payload_with_several(self):
        """A payload has one member. Given more, the receiver reads the first
        in its own order, so an empty `task` hides a usable status update."""
        assert _extract_task_id_v1({
            'statusUpdate': {'taskId': 't2'}, 'message': {'taskId': 't5'},
        }) == 't2'
        assert _extract_task_id_v1({'task': {}, 'statusUpdate': {'taskId': 't2'}}) is None

    @staticmethod
    def stored(*payloads: dict, task_id: str = 't3') -> list[dict]:
        """What the receiver keeps under ``task_id`` once ``payloads`` are delivered."""

        async def deliver() -> list[dict]:
            client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_notifications_app()),
                base_url='http://receiver.test',
            )
            for payload in payloads:
                posted = await client.post('/notifications', json=payload)
                assert posted.status_code == 200
            stored = await client.get(f'/{task_id}/notifications')
            await client.aclose()
            return stored.json()['notifications']

        return asyncio.run(deliver())

    @pytest.mark.parametrize('payload', [
        # So a test can see one that should not have been delivered.
        {'messageUpdate': {'taskId': 't3', 'message': {'messageId': 'm'}}},
        # So a test can assert on what an agent delivers for an artifact.
        {'artifactUpdate': {'taskId': 't3', 'artifact': {'artifactId': 'a'}}},
        # A2A delivers a message as well, and a test sees it as delivered.
        {'message': {'messageId': 'm', 'taskId': 't3', 'role': 'ROLE_AGENT'}},
    ])
    def test_a_stored_kind_is_kept_under_its_task(self, payload):
        assert [n['event'] for n in self.stored(payload)] == [payload]

    @pytest.mark.parametrize(('payload', 'kind', 'generation'), [
        ({'task': {'id': 't3', 'generation': '7'}}, 'task', 7),
        ({'statusUpdate': {'taskId': 't3', 'generation': '8'}}, 'statusUpdate', 8),
        ({'artifactUpdate': {'taskId': 't3', 'generation': 9}}, 'artifactUpdate', 9),
        ({'messageUpdate': {'taskId': 't3', 'generation': '10'}}, 'messageUpdate', 10),
        # A message has no generation, and neither has an A2A 1.0 payload.
        ({'message': {'messageId': 'm', 'taskId': 't3'}}, 'message', None),
        ({'statusUpdate': {'taskId': 't3', 'status': {}}}, 'statusUpdate', None),
        ({'statusUpdate': {'taskId': 't3', 'generation': 'soon'}}, 'statusUpdate', None),
        ({'statusUpdate': {'taskId': 't3', 'generation': True}}, 'statusUpdate', None),
        # Not a 64-bit generation: recorded as none, and the delivery is kept.
        ({'statusUpdate': {'taskId': 't3', 'generation': '²'}}, 'statusUpdate', None),
        ({'statusUpdate': {'taskId': 't3', 'generation': '9' * 5000}}, 'statusUpdate', None),
        ({'statusUpdate': {'taskId': 't3', 'generation': str(2**63)}}, 'statusUpdate', None),
        ({'statusUpdate': {'taskId': 't3', 'generation': str(2**63 - 1)}}, 'statusUpdate', 2**63 - 1),
        ({'statusUpdate': {'taskId': 't3', 'generation': '-5'}}, 'statusUpdate', None),
        ({'statusUpdate': {'taskId': 't3', 'generation': -5}}, 'statusUpdate', None),
        ({'statusUpdate': {'taskId': 't3', 'generation': 2**70}}, 'statusUpdate', None),
        # A2A 0.3 names the kind in the payload.
        ({'kind': 'status-update', 'taskId': 't3', 'status': {}}, 'status-update', None),
        ({'kind': 'task', 'id': 't3', 'status': {}}, 'task', None),
    ])
    def test_each_delivery_records_its_kind_and_generation(self, payload, kind, generation):
        [notification] = self.stored(payload)
        assert (notification['kind'], notification['generation']) == (kind, generation)

    @pytest.mark.parametrize('payload', [
        {'statusUpdate': {'taskId': 't3', 'status': {}}},
        {'kind': 'status-update', 'taskId': 't3', 'status': {}},
        {'message': {'messageId': 'm', 'taskId': 't3'}},
    ])
    def test_each_delivery_records_the_task_it_names(self, payload):
        [notification] = self.stored(payload)
        assert notification['task_id'] == 't3'

    def test_deliveries_are_kept_in_the_order_they_arrived(self):
        payloads = [
            {'task': {'id': 't3', 'generation': '1'}},
            {'messageUpdate': {'taskId': 't3', 'generation': '2'}},
            {'message': {'messageId': 'm', 'taskId': 't3'}},
            {'statusUpdate': {'taskId': 't3', 'generation': '3'}},
        ]
        assert [(n['kind'], n['generation']) for n in self.stored(*payloads)] == [
            ('task', 1), ('messageUpdate', 2), ('message', None), ('statusUpdate', 3),
        ]

    def test_traversal_reads_no_text_from_a_message_delivery(self):
        """The traversal suite reads only the agent's text in a status update,
        so a message delivery adds nothing to what it checks."""
        event = {'message': {
            'messageId': 'm', 'taskId': 't1', 'role': 'ROLE_AGENT',
            'parts': [{'text': 'in a message'}],
        }}
        assert testlib._read_v10_notif(event) == []

    def test_traversal_reads_no_text_from_an_artifact_update(self):
        """The traversal suite reads the same receiver, and looks only for the
        agent's text in a status update. An artifact update gives it none."""
        event = {'artifactUpdate': {
            'taskId': 't1',
            'artifact': {'artifactId': 'a', 'parts': [{'text': 'in an artifact'}]},
        }}
        assert testlib._read_v10_notif(event) == []
        assert testlib._read_v03_notif(event) == []


class TestTokenMatching:
    """A token must be said as itself, not as the start of a longer one."""

    @pytest.mark.parametrize(('token', 'text', 'said'), [
        ('[a -> b (jsonrpc)] served:1.1', '[a -> b (jsonrpc)] served:1.1\nnext', True),
        ('[a -> b (jsonrpc)] served:1.1', 'x [a -> b (jsonrpc)] served:1.1', True),
        ('[a -> b (jsonrpc)] served:1.1', '[a -> b (jsonrpc)] served:1.10', False),
        ('[a -> b (jsonrpc)] served:1.1', '[a -> b (jsonrpc)] served:1.1.0', True),
        ('traversal-completed:jsonrpc', 'traversal-completed:jsonrpc-ish', True),
        ('[a -> b (jsonrpc)]', 'nothing here', False),
    ])
    def test_said(self, token, text, said):
        assert testlib._said(token, text) is said

    @pytest.mark.parametrize(('text', 'said'), [
        ('long-poll:7', True),
        ('x\nlong-poll:12\ny', True),
        ('long-poll:', False),
        ('long-poll:soon', False),
        ('long-poll:OK', False),
    ])
    def test_a_token_that_ends_in_a_colon_is_followed_by_a_number(self, text, said):
        assert testlib._said('long-poll:', text) is said

    @pytest.mark.parametrize(('text', 'said'), [
        ('stream-error:INVALID_ARGUMENT', True),
        ('stream-error:NOT_FOUND\n', True),
        ('stream-error:', False),
        ('stream-error:invalid', False),
        ('stream-error:Invalid', False),
        ('stream-error:42', False),
    ])
    def test_a_token_that_ends_in_a_colon_may_be_followed_by_a_status_name(self, text, said):
        assert testlib._said('stream-error:', text) is said

    def test_a_token_expected_once_per_hop_has_to_be_said_that_often(self):
        expected = ['[a -> b (jsonrpc)]', 'long-poll:', 'long-poll:']
        once = '[a -> b (jsonrpc)]\nlong-poll:3'
        twice = '[a -> b (jsonrpc)]\nlong-poll:3\nlong-poll:3'
        assert testlib._missing(expected, once, [once]) == ['long-poll:']
        assert testlib._missing(expected, twice, [twice]) == []
        result = {'parts': [{'text': once}]}
        assert testlib._verify_send_message(result, expected, 'S') is False

    def test_a_reply_in_several_parts_is_counted_whole(self):
        """An agent may answer with one part per step, and two hops may poll
        to the same generation."""
        expected = ['[a -> b (jsonrpc)]', 'long-poll:', 'long-poll:']
        parts = ['[a -> b (jsonrpc)]', 'long-poll:4', 'long-poll:4']
        result = {'task': {'status': {'message': {'parts': [{'text': t} for t in parts]}}}}
        assert testlib._verify_send_message(result, expected, 'S') is True

    def test_a_reply_repeated_in_the_history_is_not_counted_twice(self):
        """However the history splits the message into parts."""
        expected = ['[a -> b (jsonrpc)]', 'long-poll:', 'long-poll:']
        status = {'role': 'ROLE_AGENT', 'parts': [{'text': '[a -> b (jsonrpc)]\nlong-poll:4'}]}
        split = {
            'role': 'ROLE_AGENT',
            'parts': [{'text': '[a -> b (jsonrpc)]'}, {'text': 'long-poll:4'}],
        }
        result = {'task': {'status': {'message': status}, 'history': [split]}}
        assert testlib._verify_send_message(result, expected, 'S') is False
        result = {'task': {'status': {'message': status}, 'history': [status]}}
        assert testlib._verify_send_message(result, expected, 'S') is False

    def test_events_of_a_stream_are_counted_one_at_a_time(self):
        """Each status event of a stream repeats what the agent said so far."""
        expected = ['[a -> b (jsonrpc)]', 'long-poll:', 'long-poll:']
        events = ['[a -> b (jsonrpc)]\nlong-poll:4', '[a -> b (jsonrpc)]\nlong-poll:4']
        result = {'status': {'message': {'parts': [{'text': '\n'.join(events)}]}}, 'events': events}
        assert testlib._verify_send_message(result, expected, 'S') is False
        events.append('[a -> b (jsonrpc)]\nlong-poll:4\nlong-poll:6')
        result['events'] = events
        assert testlib._verify_send_message(result, expected, 'S') is True

    def test_a_stream_is_read_until_a_token_is_said_as_often_as_expected(self):
        """The reader stops at the first event that says everything, and an
        event that only repeats an earlier one does not count again."""
        said = ['[a -> b (jsonrpc)]\nlong-poll:4', '[a -> b (jsonrpc)]\nlong-poll:4',
                '[a -> b (jsonrpc)]\nlong-poll:4\nlong-poll:6', 'after the end']
        body = ''.join(
            'data: ' + json.dumps({'jsonrpc': '2.0', 'id': '1', 'result': {'statusUpdate': {
                'taskId': 't', 'status': {'message': {'role': 'ROLE_AGENT', 'parts': [{'text': t}]}},
            }}}) + '\n\n'
            for t in said
        )

        async def read() -> dict:
            client = httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, text=body, headers={'Content-Type': 'text/event-stream'})
            ))
            expected = ['[a -> b (jsonrpc)]', 'long-poll:', 'long-poll:']
            result = await testlib._read_stream_response(
                client, 'http://agent.test', {}, {}, False, expected
            )
            await client.aclose()
            return result

        result = asyncio.run(read())
        assert result['events'] == said[:3]
        expected = ['[a -> b (jsonrpc)]', 'long-poll:', 'long-poll:']
        assert testlib._verify_send_message(result, expected, 'S') is True

    def test_a_reply_with_a_longer_version_fails(self):
        token = '[a -> b (jsonrpc)] served:1.1'
        result = {'parts': [{'text': '[a -> b (jsonrpc)] served:1.10'}]}
        assert testlib._verify_send_message(result, [token], 'S') is False
        result = {'parts': [{'text': token}]}
        assert testlib._verify_send_message(result, [token], 'S') is True

    def test_a_pushed_state_with_a_longer_version_fails(self):
        token = 'traversal-completed:jsonrpc served:1.1'
        verify = testlib._verify_push_notification
        longer = {'t1': ['traversal-completed:jsonrpc served:1.10']}
        assert asyncio.run(verify(longer, [token], 'S')) is False
        assert asyncio.run(verify({'t1': [token]}, [token], 'S')) is True


class TestPushedStates:
    """Each state of a push traversal has to come from a task of its own."""

    # The tokens as the compiler lists them: the innermost hop's first.
    CHAIN = ['[b -> a (jsonrpc)]', '[a -> b (jsonrpc)]', 'traversal-completed:jsonrpc']
    # The reply of each hop, from the entry agent's on.
    WHOLE = '[a -> b (jsonrpc)]\n[b -> a (jsonrpc)]\ntraversal-completed:jsonrpc'
    MIDDLE = '[b -> a (jsonrpc)]\ntraversal-completed:jsonrpc'
    LAST = 'traversal-completed:jsonrpc'

    @staticmethod
    def verify(by_task: dict[str, list[str]], tokens: list[str]) -> bool:
        return asyncio.run(testlib._verify_push_notification(by_task, tokens, 'S'))

    def test_every_hop_pushed(self):
        assert self.verify({'t1': [self.WHOLE], 't2': [self.MIDDLE], 't3': [self.LAST]}, self.CHAIN)

    @pytest.mark.parametrize('missing', ['t2', 't3'])
    def test_the_entry_push_does_not_stand_in_for_a_hop_that_pushed_nothing(self, missing):
        by_task = {'t1': [self.WHOLE], 't2': [self.MIDDLE], 't3': [self.LAST]}
        del by_task[missing]
        assert not self.verify(by_task, self.CHAIN)

    def test_a_task_may_say_more_than_its_own_state(self):
        """Each state is matched to a task that said it, even when one task
        could match several."""
        by_task = {'t1': [self.WHOLE], 't2': [self.WHOLE], 't3': [self.LAST]}
        assert self.verify(by_task, self.CHAIN)

    def test_a_task_counts_once_however_often_it_pushed(self):
        by_task = {'t1': [self.LAST, self.MIDDLE, self.WHOLE], 't3': [self.LAST]}
        assert not self.verify(by_task, self.CHAIN)

    def test_states_are_matched_whichever_order_the_tasks_arrived_in(self):
        by_task = {'t3': [self.LAST], 't1': [self.WHOLE], 't2': [self.MIDDLE]}
        assert self.verify(by_task, self.CHAIN)

    # Two chains in one scenario, as with two transports: the entry agent's
    # one task opens both.
    TWO = [
        '[b -> a (jsonrpc)]', '[a -> b (jsonrpc)]', 'traversal-completed:jsonrpc',
        '[b -> a (grpc)]', '[a -> b (grpc)]', 'traversal-completed:grpc',
    ]

    @staticmethod
    def chain(t: str) -> tuple[str, str, str]:
        """The reply of each hop of one chain over transport ``t``."""
        last = f'traversal-completed:{t}'
        middle = f'[b -> a ({t})]\n{last}'
        return f'[a -> b ({t})]\n{middle}', middle, last

    def test_one_entry_task_opens_every_chain(self):
        whole_j, middle_j, last_j = self.chain('jsonrpc')
        whole_g, middle_g, last_g = self.chain('grpc')
        by_task = {
            'entry': [f'{whole_j}\n{whole_g}'],
            'j2': [middle_j], 'j3': [last_j], 'g2': [middle_g], 'g3': [last_g],
        }
        assert self.verify(by_task, self.TWO)

    @pytest.mark.parametrize('missing', ['j2', 'g2', 'g3'])
    def test_a_hop_of_any_chain_that_pushed_nothing_fails(self, missing):
        whole_j, middle_j, last_j = self.chain('jsonrpc')
        whole_g, middle_g, last_g = self.chain('grpc')
        by_task = {
            'entry': [f'{whole_j}\n{whole_g}'],
            'j2': [middle_j], 'j3': [last_j], 'g2': [middle_g], 'g3': [last_g],
        }
        del by_task[missing]
        assert not self.verify(by_task, self.TWO)

    def test_the_outermost_states_come_from_one_task(self):
        """A task that opened one chain does not stand in for the entry task
        of the other: both outermost states have to be one task's."""
        whole_j, middle_j, last_j = self.chain('jsonrpc')
        whole_g, middle_g, last_g = self.chain('grpc')
        by_task = {
            'entry': [whole_j], 'other': [whole_g],
            'j2': [middle_j], 'j3': [last_j], 'g2': [middle_g], 'g3': [last_g],
        }
        assert not self.verify(by_task, self.TWO)

    def test_an_entry_task_that_pushed_nothing_fails(self):
        _, middle_j, last_j = self.chain('jsonrpc')
        _, middle_g, last_g = self.chain('grpc')
        by_task = {'j2': [middle_j], 'j3': [last_j], 'g2': [middle_g], 'g3': [last_g]}
        assert not self.verify(by_task, self.TWO)

    def test_notifications_are_read_by_task(self, monkeypatch):
        events = [
            {'task_id': 't1', 'event': {'statusUpdate': {'status': {'message': {
                'role': 'ROLE_AGENT', 'parts': [{'text': 'one'}, {'text': 'two'}]}}}}},
            {'task_id': 't2', 'event': {'status': {'message': {
                'role': 'agent', 'parts': [{'text': 'old'}]}}}},
            {'task_id': 't1', 'event': {'task': {'id': 't1'}}},
            {'task_id': 't1', 'event': {'statusUpdate': {'status': {'message': {
                'role': 'ROLE_AGENT', 'parts': [{'text': 'three'}]}}}}},
        ]

        class Client:
            def __init__(self, *_a, **_kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def get(self, _url):
                return httpx.Response(200, json={'notifications': events})

        monkeypatch.setattr(testlib.httpx, 'AsyncClient', Client)
        assert asyncio.run(testlib.read_push_notifications('http://receiver')) == {
            't1': ['one\ntwo', 'three'], 't2': ['old'],
        }


class TestFirstRequestVersion:
    """The first request is written in the dialect the entry agent speaks."""

    @staticmethod
    def _first_request(monkeypatch, entry, protocol_versions):
        sent = {}

        async def capture(http_client, target_url, json_rpc_request, headers):  # noqa: ARG001
            sent.update(method=json_rpc_request['method'], version=headers['A2A-Version'])
            return {}

        monkeypatch.setattr(testlib, '_read_sync_response', capture)
        monkeypatch.setattr(
            test_suite, 'create_test_suite',
            lambda *_a, **_kw: (instruction_pb2.Instruction(), []),
        )
        agents = AgentTable({entry: AgentEndpoint(8001, 9001, protocol_versions)})
        asyncio.run(testlib._execute_single_itk_test(
            sdks=[entry, 'other'], behavior='send_message', agents=agents,
        ))
        return sent

    @pytest.mark.parametrize(('entry', 'protocol_versions', 'method', 'version'), [
        ('python_v10', ('1.0', '0.3'), 'SendMessage', '1.0'),
        ('python_v03', ('0.3',), 'message/send', '0.3'),
        # The versions decide, not the name of the line.
        ('python_v03', ('1.0', '0.3'), 'SendMessage', '1.0'),
        ('python_v10', ('0.3',), 'message/send', '0.3'),
        # The newest version the agent speaks, in the request of 1.0 and later.
        ('python_v11', ('1.1', '1.0', '0.3'), 'SendMessage', '1.1'),
    ])
    def test_follows_the_versions_of_the_entry_agent(
        self, monkeypatch, entry, protocol_versions, method, version,
    ):
        sent = self._first_request(monkeypatch, entry, protocol_versions)
        assert sent == {'method': method, 'version': version}


class TestExecuteItkTestExceptions:
    def test_non_subtest_exception_is_a_failed_result(self, monkeypatch):
        async def raising_single(**_kw):
            raise RuntimeError("JSON-RPC error: bad")

        monkeypatch.setattr(testlib, '_execute_single_itk_test', raising_single)

        result = asyncio.run(
            testlib.execute_itk_test(
                sdks=['current', 'python_v10'],
                behavior='send_message',
                agents=AgentTable({}),
                scenario_name='t',
                build_subtests=False,
            )
        )

        assert result == {
            't': {
                'passed': False,
                'sdks': ['current', 'python_v10'],
                'edges': None,
            }
        }

    @pytest.mark.parametrize('build_subtests', [False, True])
    def test_the_forced_version_reaches_every_traversal(self, monkeypatch, build_subtests):
        forced = []

        async def recording(**kwargs):
            forced.append(kwargs['hop_protocol_version'])
            return True

        monkeypatch.setattr(testlib, '_execute_single_itk_test', recording)
        agents = AgentTable({
            name: AgentEndpoint(8001 + i, 9001 + i, ('1.1', '1.0'))
            for i, name in enumerate(['current', 'python_v11', 'go_v11'])
        })
        asyncio.run(testlib.execute_itk_test(
            sdks=list(agents), behavior='send_message', agents=agents,
            scenario_name='t', protocols=['jsonrpc'],
            build_subtests=build_subtests, hop_protocol_version='1.0',
        ))
        # With subtests: the entry agent with each peer, then all three.
        assert forced == ['1.0'] * (3 if build_subtests else 1)


class TestScenarioDeadline:
    """A traversal that never finishes must fail, not hold the run open."""

    @staticmethod
    def _short_deadline(monkeypatch):
        monkeypatch.setattr(testlib.itk_config, 'scenario_timeout', lambda: 0.05)

    def test_hung_scenario_is_a_failed_result(self, monkeypatch):
        async def hanging(**_kw):
            await asyncio.sleep(30)
            return True

        monkeypatch.setattr(testlib, '_execute_single_itk_test', hanging)
        self._short_deadline(monkeypatch)

        start = time.monotonic()
        result = asyncio.run(
            testlib.execute_itk_test(
                sdks=['current', 'dotnet_v10'],
                behavior='resubscribe',
                agents=AgentTable({}),
                scenario_name='t',
            )
        )

        assert time.monotonic() - start < 5
        assert result['t']['passed'] is False

    def test_each_subtest_gets_its_own_deadline(self, monkeypatch):
        async def single(**kw):
            if 'dotnet_v10' in kw['sdks']:
                await asyncio.sleep(30)
            return True

        monkeypatch.setattr(testlib, '_execute_single_itk_test', single)
        monkeypatch.setattr(
            test_suite,
            '_get_valid_subgraphs',
            lambda **_kw: [
                {'sdks': ['current', 'dotnet_v10'], 'edges': None},
                {'sdks': ['current', 'go_v10'], 'edges': None},
            ],
        )
        self._short_deadline(monkeypatch)

        result = asyncio.run(
            testlib.execute_itk_test(
                sdks=['current', 'dotnet_v10', 'go_v10'],
                behavior='send_message',
                agents=AgentTable({}),
                scenario_name='t',
                build_subtests=True,
            )
        )

        assert result['t-sub-current-dotnet_v10']['passed'] is False
        assert result['t-sub-current-go_v10']['passed'] is True

    def test_a_timeout_inside_the_traversal_is_not_blamed_on_the_deadline(
        self, monkeypatch, caplog,
    ):
        async def raising(**_kw):
            raise TimeoutError('peer socket timed out')

        monkeypatch.setattr(testlib, '_execute_single_itk_test', raising)

        with caplog.at_level(logging.ERROR, logger='testlib'):
            result = asyncio.run(
                testlib.execute_itk_test(
                    sdks=['current', 'go_v10'],
                    behavior='send_message',
                    agents=AgentTable({}),
                    scenario_name='t',
                )
            )

        assert result['t']['passed'] is False
        assert 'ITK_SCENARIO_TIMEOUT' not in caplog.text
        assert 'peer socket timed out' in caplog.text

    def test_env_overrides_the_default(self, monkeypatch):
        monkeypatch.delenv('ITK_SCENARIO_TIMEOUT', raising=False)
        assert config.scenario_timeout() == 60
        monkeypatch.setenv('ITK_SCENARIO_TIMEOUT', '7')
        assert config.scenario_timeout() == 7
