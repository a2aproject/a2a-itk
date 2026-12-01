import asyncio  # noqa: I001
import base64
import json
import logging
import re
import socket
from typing import Any
import subprocess
import uuid
import os

import httpx
from httpx_sse import aconnect_sse

import test_suite


from pyproto import instruction_pb2
from test_suite.agent_table import AgentTable
from test_suite.launcher import config as itk_config


logger = logging.getLogger(__name__)


def _get_free_port() -> int:
    """Finds an available TCP port on localhost."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('', 0))
        return s.getsockname()[1]


def _clean_ports(*ports: int) -> None:
    """Forcefully kills processes on host ports to ensure fresh startup.

    Args:
        *ports: Variable length argument list of port numbers (as integers) to clean up.
    """
    for port in ports:
        subprocess.run(  # noqa: S603
            ['fuser', '-k', f'{port}/tcp'],  # noqa: S607
            capture_output=True,
            check=False,
        )


async def start_notification_server(
    port: int, test_name: str
) -> subprocess.Popen:
    """Starts the mock notification server and waits for readiness."""
    _clean_ports(port)
    logger.info('Starting notification server on port %s...', port)

    cwd = os.path.dirname(os.path.abspath(__file__))

    log_level = os.environ.get('ITK_LOG_LEVEL', 'INFO').upper()
    stdout_target = subprocess.PIPE
    stderr_target = subprocess.PIPE

    if log_level == 'DEBUG':
        logs_dir = os.path.join(cwd, 'logs')
        os.makedirs(logs_dir, exist_ok=True)
        log_file = os.path.join(logs_dir, f'{test_name}_notifications.log')
        stdout_target = open(log_file, 'w')
        stderr_target = subprocess.STDOUT
        logger.info('Notification server logging to %s', log_file)

    proc = subprocess.Popen(
        [
            'uv',
            'run',
            'uvicorn',
            'notifications_app:create_notifications_app',
            '--factory',
            '--host',
            '127.0.0.1',
            '--port',
            str(port),
        ],
        cwd=cwd,
        stdout=stdout_target,
        stderr=stderr_target,
        text=True,
    )

    url = f'http://127.0.0.1:{port}'
    async with httpx.AsyncClient() as client:
        for _ in range(10):
            try:
                resp = await client.get(f'{url}/health')
                if resp.status_code == 200:
                    logger.info('Notification server is ready.')
                    break
            except Exception:
                await asyncio.sleep(0.5)
        else:
            proc.terminate()
            stdout, stderr = proc.communicate()
            logger.error(
                'Notification server failed to start. Stdout:\n%s\nStderr:\n%s',
                stdout,
                stderr,
            )
            raise RuntimeError('Notification server failed to start.')

    return proc


def _create_payload(
    is_v0: bool,
    test_instruction: instruction_pb2.Instruction,
    streaming: bool = False,
) -> dict:
    """Creates the JSON-RPC payload for the test instruction."""
    inst_bytes = test_instruction.SerializeToString()
    b64_inst = base64.b64encode(inst_bytes).decode('utf-8')

    if is_v0:
        method = 'message/stream' if streaming else 'message/send'
        params = {
            'message': {
                'role': 'user',
                'messageId': str(uuid.uuid4()),
                'parts': [
                    {
                        'kind': 'file',
                        'file': {
                            'bytes': b64_inst,
                            'mimeType': 'application/x-protobuf',
                            'name': 'instruction.bin',
                        },
                    }
                ],
                'metadata': {'a2a/protocol_version': '0.3'},
            }
        }
    else:
        method = 'SendStreamingMessage' if streaming else 'SendMessage'
        params = {
            'message': {
                'role': 'ROLE_USER',
                'messageId': str(uuid.uuid4()),
                'parts': [
                    {
                        'raw': b64_inst,
                        'mediaType': 'application/x-protobuf',
                        'filename': 'instruction.bin',
                    }
                ],
            }
        }

    return {
        'jsonrpc': '2.0',
        'method': method,
        'params': params,
        'id': str(uuid.uuid4()),
    }


def _extract_response_text(result: dict) -> str:
    """Extracts the response text from the JSON-RPC result."""
    responses = []

    def extract_from_parts(msg_data):
        if 'parts' in msg_data:
            for part in msg_data['parts']:
                if 'text' in part and part['text']:
                    responses.append(part['text'])

    message_data = None
    if 'parts' in result:
        message_data = result
    elif 'message' in result:
        message_data = result['message']
    elif 'status' in result and 'message' in result['status']:
        message_data = result['status']['message']
    elif (
        'task' in result
        and 'status' in result['task']
        and 'message' in result['task']['status']
    ):
        message_data = result['task']['status']['message']

    if message_data:
        extract_from_parts(message_data)

    # Extract from history if present
    history = []
    if 'history' in result:
        history = result['history']
    elif 'task' in result and 'history' in result['task']:
        history = result['task']['history']

    for msg in history:
        if msg.get('role') in ('agent', 'ROLE_AGENT'):
            extract_from_parts(msg)

    return ''.join(responses).strip()


def _reply_messages(result: dict) -> list[str]:
    """The text of each message in a reply, one string per message.

    What a token expected more than once is counted in. The reply's own
    message usually appears again as the last message of the history, so
    counting across messages would count it twice. The events of a stream
    read by :func:`_read_stream_response` are its messages.
    """
    if 'events' in result:
        return list(result['events'])
    task = result.get('task', result)
    messages = [
        result.get('message'),
        task.get('status', {}).get('message'),
        *(m for m in task.get('history', []) if m.get('role') in ('agent', 'ROLE_AGENT')),
    ]
    if 'parts' in result:
        messages.append(result)
    return [
        '\n'.join(_extract_text_from_parts(m)) for m in messages if isinstance(m, dict)
    ]


def _extract_text_from_parts(message_data: dict) -> list[str]:
    texts = []
    if 'parts' in message_data:
        for part in message_data['parts']:
            if 'text' in part and part['text']:
                texts.append(part['text'])
    return texts


def _read_v10_notif(event: dict) -> list[str]:
    # v1.0 notifications with agent messages should be in 'statusUpdate'
    update = event.get('statusUpdate') or event.get('status_update')
    if update and isinstance(update, dict) and 'status' in update:
        status = update['status']
        if isinstance(status, dict) and 'message' in status:
            message_data = status['message']
            if message_data and message_data.get('role') == 'ROLE_AGENT':
                return _extract_text_from_parts(message_data)
    return []


def _read_v03_notif(event: dict) -> list[str]:
    # v0.3 notifications have flat structure, agent messages in 'status.message'
    status_obj = event.get('status')
    if status_obj and isinstance(status_obj, dict) and 'message' in status_obj:
        message_data = status_obj['message']
        if message_data and message_data.get('role') == 'agent':
            return _extract_text_from_parts(message_data)
    return []


async def read_push_notifications(
    notification_server_url: str,
) -> dict[str, list[str]]:
    """The agent text of every push notification the receiver got, by task.

    One entry for each task that was pushed a notification with agent text,
    in the order the receiver got its first one; each holds the text of its
    notifications in the order they arrived.
    """
    url = f'{notification_server_url}/notifications'
    by_task: dict[str, list[str]] = {}

    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url)
            if response.status_code == 200:
                data = response.json()
                notifications = data.get('notifications', [])
                for notif in notifications:
                    event = notif.get('event', {})
                    texts = _read_v10_notif(event)
                    if not texts:
                        texts = _read_v03_notif(event)
                    if texts:
                        by_task.setdefault(notif.get('task_id') or '', []).append(
                            '\n'.join(texts)
                        )
        except Exception as e:
            logger.debug('Error reading notifications: %s', e)

    return by_task


def _match_states(slots: list[list[str]], by_task: dict[str, list[str]]) -> list[str]:
    """The states no task's notifications account for, one task per slot.

    Every hop of a traversal is a task of its own, and each pushes the reply
    of its hop: the state of the chain from that hop on. A slot is a state,
    or several that one task says together, and a task fills it when it said
    each of them in one of its notifications. No task fills two slots, so
    the push of the entry agent, which holds every later state as well, does
    not stand in for the hops that pushed nothing.
    """
    # A notification with no task id, from a receiver that records none,
    # is read as one task's.
    tasks = list(by_task)
    fills = {
        i: [
            t for t, task in enumerate(tasks)
            if all(any(_said(state, n) for n in by_task[task]) for state in slot)
        ]
        for i, slot in enumerate(slots)
    }
    holder: dict[int, int] = {}

    def assign(i: int, tried: set[int]) -> bool:
        for t in fills[i]:
            if t not in tried:
                tried.add(t)
                if t not in holder or assign(holder[t], tried):
                    holder[t] = i
                    return True
        return False

    return [state for i, slot in enumerate(slots) if not assign(i, set()) for state in slot]


#: What follows a token that ends in `:`, which stands for a value the
#: harness cannot know in advance: a generation, or the code of a refusal.
_VALUE_AFTER = {
    'long-poll:': r'[0-9]+',
    'stream-error:': r'[A-Z][A-Z_]*(?![A-Za-z0-9_])',
}


def _said(token: str, text: str) -> bool:
    """Does ``text`` contain ``token``, and not only as the start of a longer one?

    A token that ends in a version must not run on into more digits, so
    ``served:1.1`` is not found in ``served:1.10``. A token that ends in `:`
    is found followed by its value: digits for ``long-poll:``, a status name
    such as ``INVALID_ARGUMENT`` for ``stream-error:``. Every other token is
    found as a plain substring.
    """
    return _times_said(token, text) > 0


def _times_said(token: str, text: str) -> int:
    """How many times ``text`` says ``token``, matched as :func:`_said` does."""
    if token.endswith(':'):
        return len(re.findall(re.escape(token) + _VALUE_AFTER[token], text))
    if not token[-1:].isdigit():
        return text.count(token)
    return len(re.findall(re.escape(token) + r'(?![0-9])', text))


def _missing(expected: list[str], text: str, messages: list[str]) -> list[str]:
    """The expected tokens the reply does not say.

    A token expected once has to appear somewhere in ``text``, the whole
    reply. A token expected more than once, one for each hop that says it,
    has to be said that many times within one of ``messages``: one agent
    saying it does not stand in for the others, and a message that a reply
    repeats is not counted twice.
    """
    missing = []
    for token in dict.fromkeys(expected):
        wanted = expected.count(token)
        if wanted == 1:
            said = 1 if _said(token, text) else 0
        else:
            said = max((_times_said(token, m) for m in messages), default=0)
        missing += [token] * max(wanted - said, 0)
    return missing


def _verify_send_message(
    result: dict,
    expected_end_tokens: list[str],
    label: str,
) -> bool:
    full_response = _extract_response_text(result)

    logger.info('Test Result for %s: %s', label, full_response)

    missing = _missing(expected_end_tokens, full_response, _reply_messages(result))
    if not missing:
        logger.info('--- INTEGRATION TEST PASSED: %s ---', label)
        return True

    logger.error(
        '--- INTEGRATION TEST FAILED: Verification tokens missing for %s: %s ---',
        label,
        missing,
    )
    return False


async def _verify_push_notification(
    notification_texts: dict[str, list[str]],
    expected_end_tokens: list[str],
    label: str,
) -> bool:
    full_response = ''.join(t for texts in notification_texts.values() for t in texts)

    # Verify intermediate states to ensure every hop pushed: each state has
    # to come from a task of its own. The outermost states of the chains are
    # the exception: the chains of a scenario go out in one request, so the
    # entry agent's one task says them all, and they are one slot.
    # Split expected_end_tokens into chains by terminal token
    chains = []
    current_chain = []
    for token in expected_end_tokens:
        current_chain.append(token)
        if token.startswith('traversal-completed:'):
            chains.append(current_chain)
            current_chain = []
    if current_chain:
        chains.append(current_chain)

    expected_states = []
    entry_states = []
    for chain in chains:
        if not chain:
            continue
        terminal_token = chain[-1]
        states = [terminal_token]
        current_state = terminal_token
        for token in chain[:-1]:
            current_state = f'{token}\n{current_state}'
            states.append(current_state)
        if len(states) > 1:
            entry_states.append(states.pop())
        expected_states += states

    logger.info('Expected intermediate states: %s', [*expected_states, *entry_states])

    slots = [entry_states] if entry_states else []
    slots += [[state] for state in expected_states]
    remaining_states = _match_states(slots, notification_texts)

    if remaining_states:
        logger.error(
            '--- INTEGRATION TEST FAILED: Missing intermediate states: %s ---',
            remaining_states,
        )
        return False

    logger.info('Test Result for %s: %s', label, full_response)

    if all(_said(token, full_response) for token in expected_end_tokens):
        logger.info('--- INTEGRATION TEST PASSED: %s ---', label)
        return True

    logger.error(
        '--- INTEGRATION TEST FAILED: Verification tokens missing for %s ---',
        label,
    )
    return False


async def _read_stream_response(
    http_client: httpx.AsyncClient,
    target_url: str,
    json_rpc_request: dict,
    headers: dict,
    is_v0: bool,
    expected_end_tokens: list[str],
) -> dict:
    """Reads a streaming response using SSE and aggregates results."""
    logger.info('Starting streaming request to agent...')
    logger.info('POST %s payload=%s headers=%s', target_url, json.dumps(json_rpc_request, indent=2), headers)
    collected_text = []
    async with aconnect_sse(
        http_client, 'POST', target_url, json=json_rpc_request, headers=headers
    ) as event_source:
        logger.info(
            'SSE response: status=%s, content-type=%s, headers=%s',
            event_source.response.status_code,
            event_source.response.headers.get('content-type'),
            dict(event_source.response.headers),
        )
        async for sse in event_source.aiter_sse():
            logger.info('SSE Event: %s', sse.data)
            try:
                event_data = json.loads(sse.data)
                if 'result' in event_data:
                    res = event_data['result']
                    if is_v0:
                        text = _extract_response_text(res)
                    else:
                        texts = _read_v10_notif(res)
                        text = '\n'.join(texts)

                    if text:
                        collected_text.append(text)

                    # Check if traversal completed!
                    joined_text = '\n'.join(collected_text)
                    if not _missing(expected_end_tokens, joined_text, collected_text):
                        logger.info(
                            'Found all expected tokens in stream, breaking.'
                        )
                        break
            except Exception:
                logger.debug('Failed to parse SSE data', exc_info=True)

    return {
        'status': {'message': {'parts': [{'text': '\n'.join(collected_text)}]}},
        'events': collected_text,
    }


async def _read_sync_response(
    http_client: httpx.AsyncClient,
    target_url: str,
    json_rpc_request: dict,
    headers: dict,
) -> dict:
    """Reads a synchronous JSON-RPC response."""
    logger.info('POST %s payload=%s headers=%s', target_url, json.dumps(json_rpc_request, indent=2), headers)
    response = await http_client.post(
        target_url, json=json_rpc_request, headers=headers
    )
    response.raise_for_status()
    response_json = response.json()

    logger.info('!!!!!!!!!!!!Received response: %s!!!!!!!!!!!!!', response_json)

    if 'error' in response_json:
        raise RuntimeError(f'JSON-RPC Error: {response_json["error"]}')

    return response_json.get('result', {})


async def _execute_single_itk_test(  # noqa: PLR0913
    sdks: list[str],
    behavior: str,
    agents: AgentTable,
    edges: list[str] | None = None,
    scenario_name: str | None = None,
    protocols: list[str] | None = None,
    streaming: bool = False,
    hop_protocol_version: str | None = None,
) -> bool:
    """Executes a traversal test against an ALREADY RUNNING cluster.

    Args:
        sdks: List of SDK identifiers to include in the test.
        behavior: The behavior to test: 'send_message', 'push_notification',
            'resubscribe', 'resubscribe_from_generation', 'user_artifacts',
            'long_poll', 'multi_turn' or 'live_message'.
        agents: Where this run's agents are listening.
        edges: Optional custom edges.
        scenario_name: Optional label for logging.
        protocols: Optional list of protocols to test.
        streaming: Whether to use streaming.
        hop_protocol_version: The A2A version to force every hop to.
    """
    label = scenario_name or 'euler'

    notif_server_process = None
    notif_port = None
    notification_server_url = ''
    if behavior == 'push_notification':
        notif_port = _get_free_port()
        notification_server_url = f'http://127.0.0.1:{notif_port}'
        notif_server_process = await start_notification_server(
            notif_port, label
        )
        logger.info(
            'Started dedicated notification server on port %s for test %s',
            notif_port,
            label,
        )
    test_result = False
    try:
        (
            test_instruction,
            expected_end_tokens,
        ) = test_suite.create_test_suite(
            sdks,
            agents,
            edges=edges,
            protocols=protocols,
            streaming=streaming,
            behavior=behavior,
            notification_server_url=notification_server_url,
            hop_protocol_version=hop_protocol_version,
        )

        logger.info('Executing %s traversal test...', label)
        logger.info('Test instruction: %s', test_instruction)
        first_sdk = sdks[0]
        base_uri = agents.card_uri(first_sdk)
        # The first request is sent at the newest A2A version the entry agent
        # speaks. It is written as A2A 0.3 only for an agent that speaks
        # nothing newer; every later version has the same request.
        first_version = agents[first_sdk].protocol_versions[0]
        is_v0 = first_version == '0.3'

        target_url = f'{base_uri.rstrip("/")}/jsonrpc'

        mount = itk_config.mount_dir()
        is_go_env = (mount / 'go.mod').is_file() or os.path.exists(
            '/app/agents/repo/itk/go.mod'
        )
        is_rust_env = (mount / 'Cargo.toml').is_file() or os.path.exists(
            '/app/agents/repo/itk/Cargo.toml'
        )
        if (
            'go' in first_sdk
            or first_sdk.startswith('rust_')
            or (first_sdk == 'current' and (is_go_env or is_rust_env))
        ):
            target_url = target_url.rstrip('/')
        else:
            target_url = target_url.rstrip('/') + '/'

        json_rpc_request = _create_payload(is_v0, test_instruction, streaming)

        test_token = str(uuid.uuid4())

        if behavior == 'push_notification' and notification_server_url:
            config = {
                'url': f'{notification_server_url}/notifications',
                'token': test_token,
            }
            logger.info(
                'SETTING CONFIG: is_v0=%s, first_sdk=%s', is_v0, first_sdk
            )
            if is_v0:
                json_rpc_request['params']['configuration'] = {
                    'pushNotificationConfig': config
                }
            else:
                json_rpc_request['params']['configuration'] = {
                    'taskPushNotificationConfig': config
                }
            logger.info(
                'PAYLOAD CONFIG: %s',
                json_rpc_request['params']['configuration'],
            )

        headers = {'A2A-Version': first_version}

        async with httpx.AsyncClient(timeout=httpx.Timeout(15, read=120)) as http_client:
            if streaming:
                result = await _read_stream_response(
                    http_client,
                    target_url,
                    json_rpc_request,
                    headers,
                    is_v0,
                    expected_end_tokens,
                )
            else:
                result = await _read_sync_response(
                    http_client, target_url, json_rpc_request, headers
                )

            if behavior == 'push_notification':
                notification_texts = await read_push_notifications(
                    notification_server_url
                )
                test_result = await _verify_push_notification(
                    notification_texts, expected_end_tokens, label
                )
            elif behavior == 'send_message':
                test_result = _verify_send_message(
                    result, expected_end_tokens, label
                )
            elif behavior in (
                'resubscribe',
                'resubscribe_from_generation',
                'user_artifacts',
                'long_poll',
                'multi_turn',
                'live_message',
            ):
                test_result = _verify_send_message(
                    result,
                    expected_end_tokens,
                    label,
                )
            else:
                raise ValueError(f'Unsupported behavior: {behavior}')
    finally:
        if notif_server_process and notif_port:
            logger.info('Stopping notification server for test %s', label)
            notif_server_process.terminate()
            try:
                notif_server_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                notif_server_process.kill()
                notif_server_process.wait(timeout=5)
            if getattr(notif_server_process, 'stdout', None) not in (
                None,
                subprocess.PIPE,
                subprocess.DEVNULL,
            ):
                try:
                    notif_server_process.stdout.close()
                except Exception:
                    pass
            _clean_ports(notif_port)

    return test_result


async def _execute_with_deadline(**kwargs: Any) -> bool:
    """Runs one traversal, failing it if it outlives ``ITK_SCENARIO_TIMEOUT``."""
    timeout_s = itk_config.scenario_timeout()
    deadline = asyncio.timeout(timeout_s)
    try:
        async with deadline:
            return await _execute_single_itk_test(**kwargs)
    except TimeoutError:
        if not deadline.expired():
            raise
        logger.error(
            '--- INTEGRATION TEST FAILED: %s did not finish within %ss '
            '(ITK_SCENARIO_TIMEOUT) ---',
            kwargs.get('scenario_name'),
            timeout_s,
        )
        return False


async def execute_itk_test(  # noqa: PLR0913
    sdks: list[str],
    behavior: str,
    agents: AgentTable,
    edges: list[str] | None = None,
    scenario_name: str | None = None,
    protocols: list[str] | None = None,
    streaming: bool = False,
    build_subtests: bool = False,
    hop_protocol_version: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Executes a traversal test against an ALREADY RUNNING cluster, optionally expanding subtests."""
    label = scenario_name or 'euler'

    if not build_subtests:
        try:
            res = await _execute_with_deadline(
                sdks=sdks,
                behavior=behavior,
                agents=agents,
                edges=edges,
                scenario_name=label,
                protocols=protocols,
                streaming=streaming,
                hop_protocol_version=hop_protocol_version,
            )
        except Exception as e:
            logger.exception('Test %s failed with exception: %s', label, e)
            res = False
        return {label: {'passed': res, 'sdks': sdks, 'edges': edges}}

    from test_suite import _get_valid_subgraphs

    subgraphs = _get_valid_subgraphs(
        sdks=sdks,
        edges=edges,
        behavior=behavior,
        agents=agents,
        protocols=protocols,
        streaming=streaming,
    )

    results = []
    subtest_names = []
    subtest_sdks = []
    subtest_edges = []

    logger.info('Running %d subtests for scenario %s sequentially...', len(subgraphs), label)
    for subgraph in subgraphs:
        sub_sdks = subgraph['sdks']
        sub_edges = subgraph['edges']

        if len(sub_sdks) == len(sdks):
            sub_name = label
        else:
            sub_name = f"{label}-sub-{'-'.join(sub_sdks)}"

        subtest_names.append(sub_name)
        subtest_sdks.append(sub_sdks)
        subtest_edges.append(sub_edges)

        try:
            passed = await _execute_with_deadline(
                sdks=sub_sdks,
                behavior=behavior,
                agents=agents,
                edges=sub_edges,
                scenario_name=sub_name,
                protocols=protocols,
                streaming=streaming,
                hop_protocol_version=hop_protocol_version,
            )
        except Exception as e:
            logger.exception('Subtest %s failed with exception: %s', sub_name, e)
            passed = False
        results.append(passed)

    res_map = {}
    for name, passed, s_sdks, s_edges in zip(subtest_names, results, subtest_sdks, subtest_edges, strict=True):
        res_map[name] = {
            'passed': passed,
            'sdks': s_sdks,
            'edges': s_edges,
        }
    return res_map
