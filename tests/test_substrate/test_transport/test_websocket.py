import asyncio
import contextlib
import json
import unittest.mock

import pytest
import websockets.asyncio.server
import websockets.exceptions

from turbobt.substrate._models import Request
from turbobt.substrate.transports.websocket import WebSocketTransport


@pytest.mark.asyncio
@unittest.mock.patch("websockets.asyncio.client.connect")
async def test_concurrent_sends(mock_connect):
    transport = WebSocketTransport("ws://localhost:9944")
    connecting = asyncio.Semaphore(1)

    async def connect(*args, **kwargs):
        async with connecting:
            await asyncio.sleep(0)

        for future_id, future in transport._futures.items():
            future.set_result(
                {
                    "result": future_id,
                }
            )

        return unittest.mock.AsyncMock()

    mock_connect.return_value.__aenter__ = connect

    result1, result2 = await asyncio.gather(
        transport.send(
            Request(
                method="state_call",
                params={
                    "name": "state_getRuntimeVersion",
                },
            )
        ),
        transport.send(
            Request(
                method="state_call",
                params={
                    "name": "state_getRuntimeVersion",
                },
            )
        ),
    )

    assert result1.result == 1
    assert result2.result == 2


@unittest.mock.patch("websockets.asyncio.client.connect")
def test_max_message_size(mock_connect):
    WebSocketTransport("ws://localhost:9944")

    assert mock_connect.call_args.kwargs["max_size"] == 2 * 2**20


@unittest.mock.patch("websockets.asyncio.client.connect")
def test_max_message_size_override(mock_connect):
    WebSocketTransport("ws://localhost:9944", max_size=None)

    assert mock_connect.call_args.kwargs["max_size"] is None


@contextlib.asynccontextmanager
async def serve(handler):
    async with websockets.asyncio.server.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}"


async def respond(websocket):
    request = json.loads(await websocket.recv())
    await websocket.send(
        json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": "ok"})
    )


def make_request():
    return Request(method="chain_getHeader", params={})


@pytest.mark.asyncio
async def test_pending_request_fails_when_server_closes_connection():
    async def handler(websocket):
        await websocket.recv()
        await websocket.close()

    async with serve(handler) as uri, WebSocketTransport(uri) as transport:
        with pytest.raises(websockets.exceptions.ConnectionClosedOK):
            async with asyncio.timeout(5):
                await transport.send(make_request())


@pytest.mark.asyncio
async def test_subscription_fails_when_server_closes_connection():
    async def handler(websocket):
        request = json.loads(await websocket.recv())
        await websocket.send(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": "sub-1"})
        )
        await asyncio.sleep(0.1)
        await websocket.close()

    async with serve(handler) as uri, WebSocketTransport(uri) as transport:
        response = await transport.send(make_request())
        subscription = transport.subscribe(response.result)

        async with asyncio.timeout(5):
            item = await subscription.get()

    assert isinstance(item, websockets.exceptions.ConnectionClosedOK)


@pytest.mark.asyncio
async def test_reconnects_after_server_closes_idle_connection():
    connections = 0

    async def handler(websocket):
        nonlocal connections
        connections += 1
        await respond(websocket)
        await websocket.close()

    async with serve(handler) as uri, WebSocketTransport(uri) as transport:
        first = await transport.send(make_request())
        await asyncio.sleep(0.1)
        async with asyncio.timeout(5):
            second = await transport.send(make_request())

    assert (first.result, second.result, connections) == ("ok", "ok", 2)


@pytest.mark.asyncio
async def test_connect_failure_is_raised():
    async with serve(respond) as uri:
        pass

    async with WebSocketTransport(uri) as transport:
        with pytest.raises(OSError):
            async with asyncio.timeout(5):
                await transport.send(make_request())

        with pytest.raises(OSError):
            async with asyncio.timeout(5):
                await transport.send(make_request())
