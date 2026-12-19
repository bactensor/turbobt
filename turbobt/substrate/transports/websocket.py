import asyncio
import contextlib
import json
import logging
import traceback
import types
import typing

import websockets.asyncio.client
import websockets.protocol

from .._models import Request, Response
from .base import BaseTransport, Timeout

T = typing.TypeVar("T", bound="WebSocketTransport")

__all__ = [
    "WebSocketTransport",
]

logger = logging.getLogger(__name__)

# Largest incoming message accepted. The websockets default (1 MiB) is too small:
# since Subtensor runtime 509 the V15 metadata response is ~1.06 MB.
MAX_MESSAGE_SIZE = 2 * 2**20

_CLOSED_STATES = (websockets.protocol.State.CLOSING, websockets.protocol.State.CLOSED)


def _connection_closed_exception(
    connection: websockets.asyncio.client.ClientConnection,
) -> websockets.exceptions.ConnectionClosed:
    try:
        return connection.protocol.close_exc
    except AssertionError:
        # The connection is still closing (or the receiving task was cancelled).
        return websockets.exceptions.ConnectionClosedError(None, None)


class WebSocketTransport(BaseTransport):
    def __init__(
        self,
        uri: str,
        retries: int = 0,
        timeout: Timeout = Timeout(
            connect=15.0,
            read=60.0,
            write=5.0,
        ),
        **kwargs,
    ):
        self.__lock = asyncio.Lock()
        self.__connections = self._connections_generator(
            websockets.asyncio.client.connect(
                uri,
                open_timeout=timeout.connect,
                **{"max_size": MAX_MESSAGE_SIZE, **kwargs},
            ),
        )

        self._retries = retries
        self._timeout = timeout
        self._futures: dict[int, asyncio.Future] = {}
        self._sent_over: dict[int, websockets.asyncio.client.ClientConnection] = {}
        self._subscriptions: dict[str, asyncio.Queue] = {}
        self._connection: websockets.asyncio.client.ClientConnection | None = None

        self._id = 0

    async def __aenter__(self: T) -> T:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: types.TracebackType | None = None,
    ) -> None:
        await self.close()

    @contextlib.asynccontextmanager
    async def connected(self):
        async with self.__lock:
            connection = await self.__connections.__anext__()

        if isinstance(connection, Exception):
            raise connection

        try:
            yield connection
        except websockets.exceptions.ConnectionClosed as e:
            async with self.__lock:
                # Another request may have already replaced this connection.
                if connection is self._connection:
                    await self.__connections.athrow(e)
            raise

    async def _connections_generator(
        self,
        connect: websockets.asyncio.client.connect,
    ):
        delays = None
        retries_left = self._retries

        while True:
            established = False

            try:
                async with connect as connection:
                    self._connection = connection
                    established = True
                    task = asyncio.create_task(self._recv(connection))
                    delays = None
                    retries_left = self._retries

                    try:
                        # A connection closed by the server is replaced on the next request.
                        while connection.state not in _CLOSED_STATES:
                            yield connection
                    finally:
                        task.cancel()
            except Exception as exc:
                self._connection = None

                if established and isinstance(
                    exc, websockets.exceptions.ConnectionClosed
                ):
                    # Thrown in by connected(); reconnect on the next request.
                    logger.info(f"Connection closed: {exc}")
                    yield None
                    continue

                retries_left -= 1

                try:
                    new_exc = connect.process_exception(exc)
                except Exception as raised_exc:
                    new_exc = raised_exc

                if new_exc or retries_left < 0:
                    connect.logger.exception("connect failed", exc_info=new_exc or exc)
                    retries_left = self._retries
                    delays = None
                    # connected() raises it to the caller.
                    yield new_exc or exc
                    continue

                if delays is None:
                    delays = websockets.asyncio.client.backoff()

                delay = next(delays)

                connect.logger.info(
                    "connect failed; reconnecting in %.1f seconds: %s",
                    delay,
                    traceback.format_exception_only(exc)[0].strip(),
                )

                await asyncio.sleep(delay)

    async def _recv(
        self,
        connection: websockets.asyncio.client.ClientConnection,
    ) -> None:
        try:
            async for message in connection:
                message_body = json.loads(message)

                try:
                    future = self._futures.pop(message_body["id"])
                    self._sent_over.pop(message_body["id"], None)
                except KeyError:
                    try:
                        subscription = self._subscriptions[
                            message_body["params"]["subscription"]
                        ]
                    except KeyError:
                        # TODO capture notifications automatically?
                        continue

                    subscription.put_nowait(message_body["params"]["result"])
                    continue

                future.set_result(message_body)
                await asyncio.sleep(0)  # gives time for subscription?
        except asyncio.CancelledError:  # TODO WS Closed
            pass
            # await connection.close()
        except websockets.exceptions.ConnectionClosed as exc:
            for subscription in self._subscriptions.values():
                subscription.put_nowait(exc)
        else:
            # A clean close (code 1000) ends `async for` without raising.
            for subscription in self._subscriptions.values():
                subscription.put_nowait(_connection_closed_exception(connection))
        finally:
            self._fail_pending(connection)

    def _fail_pending(
        self,
        connection: websockets.asyncio.client.ClientConnection,
    ) -> None:
        """
        Fail requests sent over a connection that will not deliver their responses anymore.
        """

        exc = _connection_closed_exception(connection)

        for future_id, sent_over in list(self._sent_over.items()):
            if sent_over is not connection:
                continue

            future = self._futures.get(future_id)

            if future and not future.done():
                future.set_exception(exc)

    async def send(self, request: Request) -> Response:
        """
        Send a JSON-RPC request over the WebSocket connection

        :param request: The JSON-RPC request to be sent.
        :type request: Request
        :return: The response received from the WebSocket connection.
        :rtype: Response
        """

        self._id += 1

        future = asyncio.get_event_loop().create_future()
        future_id = self._id

        try:
            self._futures[future_id] = future

            async with self.connected() as connection:
                self._sent_over[future_id] = connection

                async with asyncio.timeout(self._timeout.write):
                    await connection.send(
                        json.dumps(
                            {
                                "method": request.method,
                                "params": request.params,
                                "id": future_id,
                                "jsonrpc": "2.0",
                            }
                        ),
                    )

            async with asyncio.timeout(self._timeout.read):
                response = await future

            if "error" in response:
                return Response(
                    error=response["error"],
                    request=request,
                    result=None,
                )

            return Response(
                request=request,
                result=response["result"],
            )
        except Exception:
            del self._futures[future_id]
            self._sent_over.pop(future_id, None)
            raise

    async def close(self):
        for future in self._futures.values():
            future.cancel()

        self._futures.clear()
        self._sent_over.clear()
        self._subscriptions.clear()

        await self.__connections.aclose()

        try:
            if self._connection:
                await self._connection.close()
        except Exception as e:
            logger.info(f"Error when closing connection: {e!r}")

    def subscribe(self, subscription_id) -> asyncio.Queue:
        subscription = self._subscriptions[subscription_id] = asyncio.Queue()
        return subscription

    def unsubscribe(self, subscription_id) -> asyncio.Queue | None:
        return self._subscriptions.pop(subscription_id, None)
