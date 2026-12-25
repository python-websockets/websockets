import contextlib
import itertools
import logging
import sys
import unittest
import uuid
import weakref
from unittest.mock import patch

import trio.testing

from websockets.exceptions import (
    ConcurrencyError,
    ConnectionClosedError,
    ConnectionClosedOK,
    PayloadTooBig,
    TooManyFragments,
)
from websockets.frames import BINARY, CLOSE, CONT, PING, PONG, TEXT, CloseCode, Frame
from websockets.protocol import CLIENT, CLOSED, OPEN, SERVER, Protocol
from websockets.trio.connection import *
from websockets.trio.connection import broadcast

from ..protocol import RecordingProtocol
from ..utils import MS, LoggingTestCase, alist, assertDurationAtLeast
from .connection import InterceptingConnection
from .test_messages import few_fragments
from .utils import IsolatedTrioTestCase


# Connection implements symmetrical behavior between clients and servers.
# All tests run on the client side and the server side to validate this.


class ClientConnectionTests(LoggingTestCase, IsolatedTrioTestCase):
    LOCAL = CLIENT
    REMOTE = SERVER

    async def asyncSetUp(self):
        stream, remote_stream = trio.testing.memory_stream_pair()
        protocol = Protocol(self.LOCAL)
        remote_protocol = RecordingProtocol(self.REMOTE)
        self.connection = Connection(
            self.nursery,
            stream,
            protocol,
            close_timeout=2 * MS,
        )
        self.remote_connection = InterceptingConnection(
            self.nursery,
            remote_stream,
            remote_protocol,
        )

    async def asyncTearDown(self):
        await self.remote_connection.aclose()
        if hasattr(self, "connection"):
            await self.connection.aclose()

    # Test helpers built upon RecordingProtocol and InterceptingConnection.

    async def assertFrameSent(self, frame):
        """Check that a single frame was sent."""
        await trio.testing.wait_all_tasks_blocked()
        self.assertEqual(self.remote_connection.protocol.get_frames_rcvd(), [frame])

    async def assertFramesSent(self, frames):
        """Check that several frames were sent."""
        await trio.testing.wait_all_tasks_blocked()
        self.assertEqual(self.remote_connection.protocol.get_frames_rcvd(), frames)

    async def assertNoFrameSent(self):
        """Check that no frame was sent."""
        await trio.testing.wait_all_tasks_blocked()
        self.assertEqual(self.remote_connection.protocol.get_frames_rcvd(), [])

    @contextlib.asynccontextmanager
    async def delay_frames_rcvd(self, delay):
        """Delay frames before they're received by the connection."""
        with self.remote_connection.delay_frames_sent(delay):
            yield
            await trio.testing.wait_all_tasks_blocked()

    @contextlib.asynccontextmanager
    async def delay_eof_rcvd(self, delay):
        """Delay EOF before it's received by the connection."""
        with self.remote_connection.delay_eof_sent(delay):
            yield
            await trio.testing.wait_all_tasks_blocked()

    @contextlib.asynccontextmanager
    async def drop_frames_rcvd(self):
        """Drop frames before they're received by the connection."""
        with self.remote_connection.drop_frames_sent():
            yield
            await trio.testing.wait_all_tasks_blocked()

    @contextlib.asynccontextmanager
    async def drop_eof_rcvd(self):
        """Drop EOF before it's received by the connection."""
        with self.remote_connection.drop_eof_sent():
            yield
            await trio.testing.wait_all_tasks_blocked()

    # Test __aenter__ and __aexit__.

    async def test_aenter(self):
        """__aenter__ returns the connection itself."""
        async with self.connection as connection:
            self.assertIs(connection, self.connection)

    async def test_aexit(self):
        """__aexit__ closes the connection with code 1000."""
        async with self.connection:
            await self.assertNoFrameSent()
        await self.assertFrameSent(Frame(CLOSE, b"\x03\xe8"))

    async def test_aexit_with_exception(self):
        """__aexit__ with an exception closes the connection with code 1011."""
        with self.assertRaises(RuntimeError):
            async with self.connection:
                raise RuntimeError
        await self.assertFrameSent(Frame(CLOSE, b"\x03\xf3"))

    # Test __aiter__.

    async def test_aiter_text(self):
        """__aiter__ yields text messages."""
        iterator = aiter(self.connection)
        async with contextlib.aclosing(iterator):
            await self.remote_connection.send("😀")
            self.assertEqual(await anext(iterator), "😀")
            await self.remote_connection.send("😀")
            self.assertEqual(await anext(iterator), "😀")

    async def test_aiter_binary(self):
        """__aiter__ yields binary messages."""
        iterator = aiter(self.connection)
        async with contextlib.aclosing(iterator):
            await self.remote_connection.send(b"\x01\x02\xfe\xff")
            self.assertEqual(await anext(iterator), b"\x01\x02\xfe\xff")
            await self.remote_connection.send(b"\x01\x02\xfe\xff")
            self.assertEqual(await anext(iterator), b"\x01\x02\xfe\xff")

    async def test_aiter_mixed(self):
        """__aiter__ yields a mix of text and binary messages."""
        iterator = aiter(self.connection)
        async with contextlib.aclosing(iterator):
            await self.remote_connection.send("😀")
            self.assertEqual(await anext(iterator), "😀")
            await self.remote_connection.send(b"\x01\x02\xfe\xff")
            self.assertEqual(await anext(iterator), b"\x01\x02\xfe\xff")

    async def test_aiter_connection_closed_ok(self):
        """__aiter__ terminates after a normal closure."""
        iterator = aiter(self.connection)
        async with contextlib.aclosing(iterator):
            await self.remote_connection.aclose()
            with self.assertRaises(StopAsyncIteration):
                await anext(iterator)

    async def test_aiter_connection_closed_error(self):
        """__aiter__ raises ConnectionClosedError after an error."""
        iterator = aiter(self.connection)
        async with contextlib.aclosing(iterator):
            await self.remote_connection.aclose(code=CloseCode.INTERNAL_ERROR)
            with self.assertRaises(ConnectionClosedError):
                await anext(iterator)

    # Test recv.

    async def test_recv_text(self):
        """recv receives a text message."""
        await self.remote_connection.send("😀")
        self.assertEqual(await self.connection.recv(), "😀")

    async def test_recv_binary(self):
        """recv receives a binary message."""
        await self.remote_connection.send(b"\x01\x02\xfe\xff")
        self.assertEqual(await self.connection.recv(), b"\x01\x02\xfe\xff")

    async def test_recv_text_as_bytes(self):
        """recv receives a text message as bytes."""
        await self.remote_connection.send("😀")
        self.assertEqual(await self.connection.recv(decode=False), "😀".encode())

    async def test_recv_binary_as_text(self):
        """recv receives a binary message as a str."""
        await self.remote_connection.send("😀".encode())
        self.assertEqual(await self.connection.recv(decode=True), "😀")

    async def test_recv_fragmented_text(self):
        """recv receives a fragmented text message."""
        await self.remote_connection.send(["😀", "😀"])
        self.assertEqual(await self.connection.recv(), "😀😀")

    async def test_recv_fragmented_binary(self):
        """recv receives a fragmented binary message."""
        await self.remote_connection.send([b"\x01\x02", b"\xfe\xff"])
        self.assertEqual(await self.connection.recv(), b"\x01\x02\xfe\xff")

    async def test_recv_connection_closed_ok(self):
        """recv raises ConnectionClosedOK after a normal closure."""
        await self.remote_connection.aclose()
        with self.assertRaises(ConnectionClosedOK):
            await self.connection.recv()

    async def test_recv_connection_closed_error(self):
        """recv raises ConnectionClosedError after an error."""
        await self.remote_connection.aclose(code=CloseCode.INTERNAL_ERROR)
        with self.assertRaises(ConnectionClosedError):
            await self.connection.recv()

    @few_fragments()
    async def test_recv_too_many_frames(self):
        """recv closes the connection when a message has too many frames."""
        self.connection.recv_messages.put(Frame(BINARY, b"t", fin=False))
        self.connection.recv_messages.put(Frame(CONT, b"e", fin=False))
        self.connection.recv_messages.put(Frame(CONT, b"a", fin=True))
        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.recv()
        self.assertEqual(raised.exception.sent.code, CloseCode.MESSAGE_TOO_BIG)
        self.assertIsInstance(raised.exception.__cause__, TooManyFragments)

    async def test_recv_non_utf8_text(self):
        """recv receives a non-UTF-8 text message."""
        await self.remote_connection.send(b"\x01\x02\xfe\xff", text=True)
        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.recv()
        self.assertEqual(raised.exception.sent.code, CloseCode.INVALID_DATA)
        self.assertIsInstance(raised.exception.__cause__, UnicodeDecodeError)

    async def test_recv_during_recv(self):
        """recv raises ConcurrencyError when called concurrently."""
        async with trio.open_nursery() as nursery:
            nursery.start_soon(self.connection.recv)
            await trio.testing.wait_all_tasks_blocked()
            try:
                with self.assertRaises(ConcurrencyError) as raised:
                    await self.connection.recv()
            finally:
                nursery.cancel_scope.cancel()

        self.assertEqual(
            str(raised.exception),
            "cannot call recv while another coroutine "
            "is already running recv or recv_streaming",
        )

    async def test_recv_during_recv_streaming(self):
        """recv raises ConcurrencyError when called concurrently with recv_streaming."""
        async with trio.open_nursery() as nursery:
            nursery.start_soon(alist, self.connection.recv_streaming())
            await trio.testing.wait_all_tasks_blocked()
            try:
                with self.assertRaises(ConcurrencyError) as raised:
                    await self.connection.recv()
            finally:
                nursery.cancel_scope.cancel()

        self.assertEqual(
            str(raised.exception),
            "cannot call recv while another coroutine "
            "is already running recv or recv_streaming",
        )

    async def test_recv_cancellation_before_receiving(self):
        """recv can be canceled before receiving a message."""
        async with trio.open_nursery() as nursery:
            nursery.start_soon(self.connection.recv)
            await trio.testing.wait_all_tasks_blocked()
            nursery.cancel_scope.cancel()

        # Running recv again receives the next message.
        await self.remote_connection.send("😀")
        self.assertEqual(await self.connection.recv(), "😀")

    async def test_recv_cancellation_while_receiving(self):
        """recv can be canceled while receiving a fragmented message."""
        gate = trio.Event()

        async def fragments():
            yield "⏳"
            await gate.wait()
            yield "⌛️"

        self.nursery.start_soon(self.remote_connection.send, fragments())
        await trio.testing.wait_all_tasks_blocked()

        async with trio.open_nursery() as nursery:
            nursery.start_soon(self.connection.recv)
            await trio.testing.wait_all_tasks_blocked()
            nursery.cancel_scope.cancel()

        gate.set()

        # Running recv again receives the complete message.
        self.assertEqual(await self.connection.recv(), "⏳⌛️")

    # Test recv_streaming.

    async def test_recv_streaming_text(self):
        """recv_streaming receives a text message."""
        await self.remote_connection.send("😀")
        self.assertEqual(
            await alist(self.connection.recv_streaming()),
            ["😀"],
        )

    async def test_recv_streaming_binary(self):
        """recv_streaming receives a binary message."""
        await self.remote_connection.send(b"\x01\x02\xfe\xff")
        self.assertEqual(
            await alist(self.connection.recv_streaming()),
            [b"\x01\x02\xfe\xff"],
        )

    async def test_recv_streaming_text_as_bytes(self):
        """recv_streaming receives a text message as bytes."""
        await self.remote_connection.send("😀")
        self.assertEqual(
            await alist(self.connection.recv_streaming(decode=False)),
            ["😀".encode()],
        )

    async def test_recv_streaming_binary_as_str(self):
        """recv_streaming receives a binary message as a str."""
        await self.remote_connection.send("😀".encode())
        self.assertEqual(
            await alist(self.connection.recv_streaming(decode=True)),
            ["😀"],
        )

    async def test_recv_streaming_fragmented_text(self):
        """recv_streaming receives a fragmented text message."""
        await self.remote_connection.send(["😀", "😀"])
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.connection.recv_streaming()),
            ["😀", "😀", ""],
        )

    async def test_recv_streaming_fragmented_binary(self):
        """recv_streaming receives a fragmented binary message."""
        await self.remote_connection.send([b"\x01\x02", b"\xfe\xff"])
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.connection.recv_streaming()),
            [b"\x01\x02", b"\xfe\xff", b""],
        )

    async def test_recv_streaming_connection_closed_ok(self):
        """recv_streaming raises ConnectionClosedOK after a normal closure."""
        await self.remote_connection.aclose()
        with self.assertRaises(ConnectionClosedOK):
            async for _ in self.connection.recv_streaming():
                self.fail("did not raise")

    async def test_recv_streaming_connection_closed_error(self):
        """recv_streaming raises ConnectionClosedError after an error."""
        await self.remote_connection.aclose(code=CloseCode.INTERNAL_ERROR)
        with self.assertRaises(ConnectionClosedError):
            async for _ in self.connection.recv_streaming():
                self.fail("did not raise")

    @few_fragments()
    async def test_recv_streaming_many_frames(self):
        """recv_streaming accepts messages with more than the frame limit."""
        self.connection.recv_messages.put(Frame(BINARY, b"t", fin=False))
        self.connection.recv_messages.put(Frame(CONT, b"e", fin=False))
        self.connection.recv_messages.put(Frame(CONT, b"a", fin=True))
        self.assertEqual(
            await alist(self.connection.recv_streaming(decode=False)),
            [b"t", b"e", b"a"],
        )

    async def test_recv_streaming_non_utf8_text(self):
        """recv_streaming receives a non-UTF-8 text message."""
        await self.remote_connection.send(b"\x01\x02\xfe\xff", text=True)
        with self.assertRaises(ConnectionClosedError) as raised:
            await alist(self.connection.recv_streaming())
        self.assertEqual(raised.exception.sent.code, CloseCode.INVALID_DATA)
        self.assertIsInstance(raised.exception.__cause__, UnicodeDecodeError)

    async def test_recv_streaming_during_recv(self):
        """recv_streaming raises ConcurrencyError when called concurrently with recv."""
        async with trio.open_nursery() as nursery:
            nursery.start_soon(self.connection.recv)
            await trio.testing.wait_all_tasks_blocked()
            try:
                with self.assertRaises(ConcurrencyError) as raised:
                    async for _ in self.connection.recv_streaming():
                        self.fail("did not raise")
            finally:
                nursery.cancel_scope.cancel()

        self.assertEqual(
            str(raised.exception),
            "cannot call recv_streaming while another coroutine "
            "is already running recv or recv_streaming",
        )

    async def test_recv_streaming_during_recv_streaming(self):
        """recv_streaming raises ConcurrencyError when called concurrently."""
        async with trio.open_nursery() as nursery:
            nursery.start_soon(alist, self.connection.recv_streaming())
            await trio.testing.wait_all_tasks_blocked()
            try:
                with self.assertRaises(ConcurrencyError) as raised:
                    async for _ in self.connection.recv_streaming():
                        self.fail("did not raise")
            finally:
                nursery.cancel_scope.cancel()

        self.assertEqual(
            str(raised.exception),
            "cannot call recv_streaming while another coroutine "
            "is already running recv or recv_streaming",
        )

    async def test_recv_streaming_cancellation_before_receiving(self):
        """recv_streaming can be canceled before receiving a message."""
        async with trio.open_nursery() as nursery:
            nursery.start_soon(alist, self.connection.recv_streaming())
            await trio.testing.wait_all_tasks_blocked()
            nursery.cancel_scope.cancel()

        # Running recv_streaming again receives the next message.
        await self.remote_connection.send(["😀", "😀"])
        self.assertEqual(
            await alist(self.connection.recv_streaming()),
            ["😀", "😀", ""],
        )

    async def test_recv_streaming_cancellation_while_receiving(self):
        """recv_streaming cannot be canceled while receiving a fragmented message."""
        gate = trio.Event()

        async def fragments():
            yield "⏳"
            await gate.wait()
            yield "⌛️"

        self.nursery.start_soon(self.remote_connection.send, fragments())
        await trio.testing.wait_all_tasks_blocked()

        async with trio.open_nursery() as nursery:
            nursery.start_soon(alist, self.connection.recv_streaming())
            await trio.testing.wait_all_tasks_blocked()
            nursery.cancel_scope.cancel()

        gate.set()
        await trio.testing.wait_all_tasks_blocked()

        # Running recv_streaming again fails.
        with self.assertRaises(ConcurrencyError):
            async for _ in self.connection.recv_streaming():
                self.fail("did not raise")

    # Test send.

    async def test_send_text(self):
        """send sends a text message."""
        await self.connection.send("😀")
        self.assertEqual(await self.remote_connection.recv(), "😀")

    async def test_send_binary(self):
        """send sends a binary message."""
        await self.connection.send(b"\x01\x02\xfe\xff")
        self.assertEqual(await self.remote_connection.recv(), b"\x01\x02\xfe\xff")

    async def test_send_binary_from_str(self):
        """send sends a binary message from a str."""
        await self.connection.send("😀", text=False)
        self.assertEqual(await self.remote_connection.recv(), "😀".encode())

    async def test_send_text_from_bytes(self):
        """send sends a text message from bytes."""
        await self.connection.send("😀".encode(), text=True)
        self.assertEqual(await self.remote_connection.recv(), "😀")

    async def test_send_fragmented_text(self):
        """send sends a fragmented text message."""
        await self.connection.send(["😀", "😀"])
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.remote_connection.recv_streaming()),
            ["😀", "😀", ""],
        )

    async def test_send_fragmented_binary(self):
        """send sends a fragmented binary message."""
        await self.connection.send([b"\x01\x02", b"\xfe\xff"])
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.remote_connection.recv_streaming()),
            [b"\x01\x02", b"\xfe\xff", b""],
        )

    async def test_send_fragmented_binary_from_str(self):
        """send sends a fragmented binary message from a str."""
        await self.connection.send(["😀", "😀"], text=False)
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.remote_connection.recv_streaming()),
            ["😀".encode(), "😀".encode(), b""],
        )

    async def test_send_fragmented_text_from_bytes(self):
        """send sends a fragmented text message from bytes."""
        await self.connection.send(["😀".encode(), "😀".encode()], text=True)
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.remote_connection.recv_streaming()),
            ["😀", "😀", ""],
        )

    async def test_send_async_fragmented_text(self):
        """send sends a fragmented text message asynchronously."""

        async def fragments():
            yield "😀"
            yield "😀"

        await self.connection.send(fragments())
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.remote_connection.recv_streaming()),
            ["😀", "😀", ""],
        )

    async def test_send_async_fragmented_binary(self):
        """send sends a fragmented binary message asynchronously."""

        async def fragments():
            yield b"\x01\x02"
            yield b"\xfe\xff"

        await self.connection.send(fragments())
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.remote_connection.recv_streaming()),
            [b"\x01\x02", b"\xfe\xff", b""],
        )

    async def test_send_async_fragmented_binary_from_str(self):
        """send sends a fragmented binary message from a str asynchronously."""

        async def fragments():
            yield "😀"
            yield "😀"

        await self.connection.send(fragments(), text=False)
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.remote_connection.recv_streaming()),
            ["😀".encode(), "😀".encode(), b""],
        )

    async def test_send_async_fragmented_text_from_bytes(self):
        """send sends a fragmented text message from bytes asynchronously."""

        async def fragments():
            yield "😀".encode()
            yield "😀".encode()

        await self.connection.send(fragments(), text=True)
        # websockets sends an trailing empty fragment. That's an implementation detail.
        self.assertEqual(
            await alist(self.remote_connection.recv_streaming()),
            ["😀", "😀", ""],
        )

    async def test_send_connection_closed_ok(self):
        """send raises ConnectionClosedOK after a normal closure."""
        await self.remote_connection.aclose()
        with self.assertRaises(ConnectionClosedOK):
            await self.connection.send("😀")

    async def test_send_connection_closed_error(self):
        """send raises ConnectionClosedError after an error."""
        await self.remote_connection.aclose(code=CloseCode.INTERNAL_ERROR)
        with self.assertRaises(ConnectionClosedError):
            await self.connection.send("😀")

    async def test_send_during_send(self):
        """send waits for a previous call to send to complete."""
        # This test fails if the guard with send_in_progress is removed
        # from send() in the case when message is an AsyncIterable.
        gate = trio.Event()

        async def fragments():
            yield "⏳"
            await gate.wait()
            yield "⌛️"

        self.nursery.start_soon(self.connection.send, fragments())
        await trio.testing.wait_all_tasks_blocked()
        await self.assertFrameSent(
            Frame(TEXT, "⏳".encode(), fin=False),
        )

        self.nursery.start_soon(self.connection.send, "✅")
        await trio.testing.wait_all_tasks_blocked()
        await self.assertNoFrameSent()

        gate.set()
        await trio.testing.wait_all_tasks_blocked()
        await self.assertFramesSent(
            [
                Frame(CONT, "⌛️".encode(), fin=False),
                Frame(CONT, b"", fin=True),
                Frame(TEXT, "✅".encode()),
            ]
        )

    async def test_send_async_during_send_async(self):
        """send waits for a previous call to send that didn't send a frame yet."""
        # This test fails if send() doesn't check send_in_progress again after
        # anext() yields control to the event loop.
        start = trio.Event()
        resume = trio.Event()

        async def first_fragments():
            yield "⏳"
            await resume.wait()
            yield "⌛️"

        async def second_fragments():
            await start.wait()
            yield "✅"

        self.nursery.start_soon(self.connection.send, second_fragments())
        await trio.testing.wait_all_tasks_blocked()
        self.nursery.start_soon(self.connection.send, first_fragments())
        await trio.testing.wait_all_tasks_blocked()
        await self.assertFrameSent(
            Frame(TEXT, "⏳".encode(), fin=False),
        )

        # Let second_fragments() return its first fragment while
        # first_fragments() is still sending.
        start.set()
        await trio.testing.wait_all_tasks_blocked()
        await self.assertNoFrameSent()

        resume.set()
        await trio.testing.wait_all_tasks_blocked()
        await self.assertFramesSent(
            [
                Frame(CONT, "⌛️".encode(), fin=False),
                Frame(CONT, b"", fin=True),
                Frame(TEXT, "✅".encode(), fin=False),
                Frame(CONT, b"", fin=True),
            ]
        )

    # test_send_while_send_blocked and test_send_while_send_async_blocked aren't
    # implemented because I don't know how to simulate backpressure on writes.

    async def test_send_empty_iterable(self):
        """send does nothing when called with an empty iterable."""
        await self.connection.send([])
        await self.connection.aclose()
        self.assertEqual(await alist(self.remote_connection), [])

    async def test_send_mixed_iterable(self):
        """send raises TypeError when called with an iterable of inconsistent types."""
        with self.assertRaises(TypeError):
            await self.connection.send(["😀", b"\xfe\xff"])

    async def test_send_unsupported_iterable(self):
        """send raises TypeError when called with an iterable of unsupported type."""
        with self.assertRaises(TypeError):
            await self.connection.send([None])

    async def test_send_empty_async_iterable(self):
        """send does nothing when called with an empty async iterable."""

        async def fragments():
            return
            yield  # pragma: no cover

        await self.connection.send(fragments())
        await self.connection.aclose()
        self.assertEqual(await alist(self.remote_connection), [])

    async def test_send_mixed_async_iterable(self):
        """send raises TypeError when called with an iterable of inconsistent types."""

        async def fragments():
            yield "😀"
            yield b"\xfe\xff"

        iterator = fragments()
        async with contextlib.aclosing(iterator):
            with self.assertRaises(TypeError):
                await self.connection.send(iterator)

    async def test_send_unsupported_async_iterable(self):
        """send raises TypeError when called with an iterable of unsupported type."""

        async def fragments():
            yield None

        iterator = fragments()
        async with contextlib.aclosing(iterator):
            with self.assertRaises(TypeError):
                await self.connection.send(iterator)

    async def test_send_dict(self):
        """send raises TypeError when called with a dict."""
        with self.assertRaises(TypeError):
            await self.connection.send({"type": "object"})

    async def test_send_unsupported_type(self):
        """send raises TypeError when called with an unsupported type."""
        with self.assertRaises(TypeError):
            await self.connection.send(None)

    # Test aclose.

    async def test_aclose(self):
        """aclose sends a close frame."""
        await self.connection.aclose()
        await self.assertFrameSent(Frame(CLOSE, b"\x03\xe8"))

    async def test_aclose_explicit_code_reason(self):
        """aclose sends a close frame with a given code and reason."""
        await self.connection.aclose(CloseCode.GOING_AWAY, "bye!")
        await self.assertFrameSent(Frame(CLOSE, b"\x03\xe9bye!"))

    async def test_aclose_waits_for_close_frame(self):
        """aclose waits for a close frame then EOF before returning."""
        with assertDurationAtLeast(MS, trio.current_time):
            async with self.delay_frames_rcvd(MS):
                await self.connection.aclose()

        self.assertEqual(self.connection.state, CLOSED)
        self.assertEqual(self.connection.close_code, CloseCode.NORMAL_CLOSURE)

        with self.assertRaises(ConnectionClosedOK) as raised:
            await self.connection.recv()

        exc = raised.exception
        self.assertEqual(str(exc), "sent 1000 (OK); then received 1000 (OK)")
        self.assertIsNone(exc.__cause__)

    async def test_aclose_waits_for_connection_closed(self):
        """aclose waits for EOF before returning."""
        if self.LOCAL is SERVER:
            self.skipTest("only relevant on the client-side")

        with assertDurationAtLeast(MS, trio.current_time):
            async with self.delay_eof_rcvd(MS):
                await self.connection.aclose()

        self.assertEqual(self.connection.state, CLOSED)
        self.assertEqual(self.connection.close_code, CloseCode.NORMAL_CLOSURE)

        with self.assertRaises(ConnectionClosedOK) as raised:
            await self.connection.recv()

        exc = raised.exception
        self.assertEqual(str(exc), "sent 1000 (OK); then received 1000 (OK)")
        self.assertIsNone(exc.__cause__)

    async def test_aclose_no_timeout_waits_for_close_frame(self):
        """aclose without timeout waits for a close frame then EOF before returning."""
        self.connection.close_timeout = None

        with assertDurationAtLeast(MS, trio.current_time):
            async with self.delay_frames_rcvd(MS):
                await self.connection.aclose()

        self.assertEqual(self.connection.state, CLOSED)
        self.assertEqual(self.connection.close_code, CloseCode.NORMAL_CLOSURE)

        with self.assertRaises(ConnectionClosedOK) as raised:
            await self.connection.recv()

        exc = raised.exception
        self.assertEqual(str(exc), "sent 1000 (OK); then received 1000 (OK)")
        self.assertIsNone(exc.__cause__)

    async def test_aclose_no_timeout_waits_for_connection_closed(self):
        """aclose without timeout waits for EOF before returning."""
        if self.LOCAL is SERVER:
            self.skipTest("only relevant on the client-side")

        self.connection.close_timeout = None

        with assertDurationAtLeast(MS, trio.current_time):
            async with self.delay_eof_rcvd(MS):
                await self.connection.aclose()

        self.assertEqual(self.connection.state, CLOSED)
        self.assertEqual(self.connection.close_code, CloseCode.NORMAL_CLOSURE)

        with self.assertRaises(ConnectionClosedOK) as raised:
            await self.connection.recv()

        exc = raised.exception
        self.assertEqual(str(exc), "sent 1000 (OK); then received 1000 (OK)")
        self.assertIsNone(exc.__cause__)

    async def test_close_timeout_waiting_for_close_frame(self):
        """aclose times out if no close frame is received."""
        with assertDurationAtLeast(2 * MS, trio.current_time):
            async with self.drop_eof_rcvd(), self.drop_frames_rcvd():
                await self.connection.aclose()

        self.assertEqual(self.connection.state, CLOSED)
        self.assertEqual(self.connection.close_code, CloseCode.ABNORMAL_CLOSURE)

        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.recv()

        exc = raised.exception
        self.assertEqual(str(exc), "sent 1000 (OK); no close frame received")
        self.assertIsInstance(exc.__cause__, TimeoutError)

    async def test_close_timeout_waiting_for_connection_closed(self):
        """aclose times out if EOF isn't received."""
        if self.LOCAL is SERVER:
            self.skipTest("only relevant on the client-side")

        with assertDurationAtLeast(2 * MS, trio.current_time):
            async with self.drop_eof_rcvd():
                await self.connection.aclose()

        self.assertEqual(self.connection.state, CLOSED)
        self.assertEqual(self.connection.close_code, CloseCode.NORMAL_CLOSURE)

        with self.assertRaises(ConnectionClosedOK) as raised:
            await self.connection.recv()

        exc = raised.exception
        self.assertEqual(str(exc), "sent 1000 (OK); then received 1000 (OK)")
        self.assertIsInstance(exc.__cause__, TimeoutError)

    async def test_aclose_preserves_queued_messages(self):
        """aclose preserves messages buffered in the assembler."""
        await self.remote_connection.send("😀")
        await self.connection.aclose()

        self.assertEqual(await self.connection.recv(), "😀")
        with self.assertRaises(ConnectionClosedOK):
            await self.connection.recv()

    async def test_aclose_idempotency(self):
        """aclose does nothing if the connection is already closed."""
        await self.connection.aclose()
        await self.assertFrameSent(Frame(CLOSE, b"\x03\xe8"))

        await self.connection.aclose()
        await self.assertNoFrameSent()

    async def test_aclose_during_recv(self):
        """aclose aborts recv when called concurrently with recv."""

        async def closer():
            await trio.sleep(MS)
            await self.connection.aclose()

        self.nursery.start_soon(closer)
        with self.assertRaises(ConnectionClosedOK) as raised:
            await self.connection.recv()

        exc = raised.exception
        self.assertEqual(str(exc), "sent 1000 (OK); then received 1000 (OK)")
        self.assertIsNone(exc.__cause__)

    async def test_aclose_during_recv_streaming(self):
        """aclose aborts recv_streaming when called concurrently with recv_streaming."""

        async def closer():
            await trio.sleep(MS)
            await self.connection.aclose()

        self.nursery.start_soon(closer)
        with self.assertRaises(ConnectionClosedOK) as raised:
            async for _ in self.connection.recv_streaming():
                self.fail("did not raise")

        exc = raised.exception
        self.assertEqual(str(exc), "sent 1000 (OK); then received 1000 (OK)")
        self.assertIsNone(exc.__cause__)

    async def test_aclose_during_send(self):
        """aclose fails the connection when called concurrently with send."""
        close_gate = trio.Event()
        exit_gate = trio.Event()

        async def closer():
            await close_gate.wait()
            await self.connection.aclose()
            exit_gate.set()

        async def fragments():
            yield "⏳"
            close_gate.set()
            await exit_gate.wait()
            yield "⌛️"

        self.nursery.start_soon(closer)
        iterator = fragments()
        async with contextlib.aclosing(iterator):
            with self.assertRaises(ConnectionClosedError) as raised:
                await self.connection.send(iterator)

        exc = raised.exception
        self.assertEqual(
            str(exc),
            "sent 1011 (internal error) close during fragmented message; "
            "no close frame received",
        )
        self.assertIsNone(exc.__cause__)

    # Test wait_closed.

    async def test_wait_closed(self):
        """wait_closed waits for the connection to close."""
        closed = trio.Event()

        async def waiter():
            await self.connection.wait_closed()
            closed.set()

        self.nursery.start_soon(waiter)
        await trio.testing.wait_all_tasks_blocked()
        self.assertFalse(closed.is_set())

        await self.connection.aclose()
        await trio.testing.wait_all_tasks_blocked()
        self.assertTrue(closed.is_set())

    # Test ping.

    @patch("random.getrandbits")
    async def test_ping(self, getrandbits):
        """ping sends a ping frame with a random payload."""
        getrandbits.side_effect = itertools.count(1918987876)
        await self.connection.ping()
        getrandbits.assert_called_once_with(32)
        await self.assertFrameSent(Frame(PING, b"rand"))

    async def test_ping_explicit_text(self):
        """ping sends a ping frame with a payload provided as text."""
        await self.connection.ping("ping")
        await self.assertFrameSent(Frame(PING, b"ping"))

    async def test_ping_explicit_binary(self):
        """ping sends a ping frame with a payload provided as binary."""
        await self.connection.ping(b"ping")
        await self.assertFrameSent(Frame(PING, b"ping"))

    async def test_acknowledge_ping(self):
        """ping is acknowledged by a pong with the same payload."""
        async with self.drop_frames_rcvd():  # drop automatic response to ping
            pong_received = await self.connection.ping("this")
        await self.remote_connection.pong("this")
        with trio.fail_after(MS):
            await pong_received.wait()

    async def test_acknowledge_ping_non_matching_pong(self):
        """ping isn't acknowledged by a pong with a different payload."""
        async with self.drop_frames_rcvd():  # drop automatic response to ping
            pong_received = await self.connection.ping("this")
        await self.remote_connection.pong("that")
        with self.assertRaises(trio.TooSlowError):
            with trio.fail_after(MS):
                await pong_received.wait()

    async def test_acknowledge_previous_ping(self):
        """ping is acknowledged by a pong for a later ping."""
        async with self.drop_frames_rcvd():  # drop automatic response to ping
            pong_received = await self.connection.ping("this")
            await self.connection.ping("that")
        await self.remote_connection.pong("that")
        with trio.fail_after(MS):
            await pong_received.wait()

    async def test_acknowledge_ping_on_close(self):
        """ping with ack_on_close is acknowledged when the connection is closed."""
        async with self.drop_frames_rcvd():  # drop automatic response to ping
            pong_received_aoc = await self.connection.ping("this", ack_on_close=True)
            pong_received = await self.connection.ping("that")
        await self.connection.aclose()
        with trio.fail_after(MS):
            await pong_received_aoc.wait()
        with self.assertRaises(trio.TooSlowError):
            with trio.fail_after(MS):
                await pong_received.wait()

    async def test_ping_duplicate_payload(self):
        """ping rejects the same payload until receiving the pong."""
        async with self.drop_frames_rcvd():  # drop automatic response to ping
            pong_received = await self.connection.ping("idem")

        with self.assertRaises(ConcurrencyError) as raised:
            await self.connection.ping("idem")

        self.assertEqual(
            str(raised.exception),
            "already waiting for a pong with the same data",
        )

        await self.remote_connection.pong("idem")
        with trio.fail_after(MS):
            await pong_received.wait()

        await self.connection.ping("idem")  # doesn't raise an exception

    async def test_ping_unsupported_type(self):
        """ping raises TypeError when called with an unsupported type."""
        with self.assertRaises(TypeError):
            await self.connection.ping([])

    # Test pong.

    async def test_pong(self):
        """pong sends a pong frame."""
        await self.connection.pong()
        await self.assertFrameSent(Frame(PONG, b""))

    async def test_pong_explicit_text(self):
        """pong sends a pong frame with a payload provided as text."""
        await self.connection.pong("pong")
        await self.assertFrameSent(Frame(PONG, b"pong"))

    async def test_pong_explicit_binary(self):
        """pong sends a pong frame with a payload provided as binary."""
        await self.connection.pong(b"pong")
        await self.assertFrameSent(Frame(PONG, b"pong"))

    async def test_pong_unsupported_type(self):
        """pong raises TypeError when called with an unsupported type."""
        with self.assertRaises(TypeError):
            await self.connection.pong([])

    # Test keepalive.

    def keepalive_task_is_running(self):
        return any(
            task.name == "websockets.trio.connection.Connection.keepalive"
            for task in self.nursery.child_tasks
        )

    @patch("random.getrandbits")
    async def test_keepalive(self, getrandbits):
        """keepalive sends pings at ping_interval and measures latency."""
        getrandbits.side_effect = itertools.count(1918987876)
        self.connection.ping_interval = 4 * MS
        self.connection.start_keepalive()
        self.assertTrue(self.keepalive_task_is_running())
        self.assertEqual(self.connection.latency, 0)
        # 4 ms: keepalive() sends a ping frame.
        # 4.x ms: a pong frame is received.
        await trio.sleep(6 * MS)
        # 6 ms: check that the ping frame was sent.
        await self.assertFrameSent(Frame(PING, b"rand"))
        self.assertGreater(self.connection.latency, 0)
        self.assertLess(self.connection.latency, MS)

    async def test_disable_keepalive(self):
        """keepalive is disabled when ping_interval is None."""
        self.connection.ping_interval = None
        self.connection.start_keepalive()
        self.assertFalse(self.keepalive_task_is_running())

    @patch("random.getrandbits")
    async def test_keepalive_times_out(self, getrandbits):
        """keepalive closes the connection if ping_timeout elapses."""
        getrandbits.side_effect = itertools.count(1918987876)
        self.connection.ping_interval = 4 * MS
        self.connection.ping_timeout = 2 * MS
        async with self.drop_frames_rcvd():
            self.connection.start_keepalive()
            # 4 ms: keepalive() sends a ping frame.
            # 4.x ms: a pong frame is dropped.
            await trio.sleep(6 * MS)
        # 6 ms: no pong frame is received; the connection is closed.
        await trio.sleep(2 * MS)
        # 8 ms: check that the connection is closed.
        self.assertEqual(self.connection.state, CLOSED)

    @patch("random.getrandbits")
    async def test_keepalive_ignores_timeout(self, getrandbits):
        """keepalive ignores timeouts if ping_timeout isn't set."""
        getrandbits.side_effect = itertools.count(1918987876)
        self.connection.ping_interval = 4 * MS
        self.connection.ping_timeout = None
        async with self.drop_frames_rcvd():
            self.connection.start_keepalive()
            # 4 ms: keepalive() sends a ping frame.
            # 4.x ms: a pong frame is dropped.
            await trio.sleep(6 * MS)
        # 6 ms: no pong frame is received; the connection remains open.
        await trio.sleep(2 * MS)
        # 8 ms: check that the connection is still open.
        self.assertEqual(self.connection.state, OPEN)

    async def test_keepalive_terminates_while_sleeping(self):
        """keepalive task terminates while waiting to send a ping."""
        self.connection.ping_interval = 3 * MS
        self.connection.start_keepalive()
        await trio.testing.wait_all_tasks_blocked()
        self.assertTrue(self.keepalive_task_is_running())
        await self.connection.aclose()
        await trio.testing.wait_all_tasks_blocked()
        self.assertFalse(self.keepalive_task_is_running())

    async def test_keepalive_terminates_when_sending_ping_fails(self):
        """keepalive task terminates when sending a ping fails."""
        self.connection.ping_interval = MS
        self.connection.start_keepalive()
        self.assertTrue(self.keepalive_task_is_running())
        async with self.drop_eof_rcvd(), self.drop_frames_rcvd():
            await self.connection.aclose()
        await trio.testing.wait_all_tasks_blocked()
        self.assertFalse(self.keepalive_task_is_running())

    async def test_keepalive_terminates_while_waiting_for_pong(self):
        """keepalive task terminates while waiting to receive a pong."""
        self.connection.ping_interval = MS
        self.connection.ping_timeout = 4 * MS
        async with self.drop_frames_rcvd():
            self.connection.start_keepalive()
            # 1 ms: keepalive() sends a ping frame.
            # 1.x ms: a pong frame is dropped.
            await trio.sleep(2 * MS)
        # 2 ms: close the connection before ping_timeout elapses.
        await self.connection.aclose()
        await trio.testing.wait_all_tasks_blocked()
        self.assertFalse(self.keepalive_task_is_running())

    async def test_keepalive_reports_errors(self):
        """keepalive reports unexpected errors in logs."""
        self.connection.ping_interval = 2 * MS
        self.connection.start_keepalive()
        # Inject a fault when waiting to receive a pong.
        with self.assertLogs("websockets", logging.ERROR) as logs:
            with patch("trio.Event.wait", side_effect=Exception("BOOM")):
                # 2 ms: keepalive() sends a ping frame.
                # 2.x ms: a pong frame is dropped.
                await trio.sleep(3 * MS)
        self.assertExceptionLogged(logs, "keepalive ping failed", "BOOM")

    # Test parameters.

    async def test_close_timeout(self):
        """close_timeout parameter configures close timeout."""
        stream, remote_stream = trio.testing.memory_stream_pair()
        async with contextlib.aclosing(remote_stream):
            connection = Connection(
                self.nursery,
                stream,
                Protocol(self.LOCAL),
                close_timeout=42 * MS,
            )
            self.assertEqual(connection.close_timeout, 42 * MS)

    async def test_max_queue(self):
        """max_queue configures high-water mark of frames buffer."""
        stream, remote_stream = trio.testing.memory_stream_pair()
        async with contextlib.aclosing(remote_stream):
            connection = Connection(
                self.nursery,
                stream,
                Protocol(self.LOCAL),
                max_queue=4,
            )
            self.assertEqual(connection.recv_messages.high, 4)

    async def test_max_queue_none(self):
        """max_queue disables high-water mark of frames buffer."""
        stream, remote_stream = trio.testing.memory_stream_pair()
        async with contextlib.aclosing(remote_stream):
            connection = Connection(
                self.nursery,
                stream,
                Protocol(self.LOCAL),
                max_queue=None,
            )
            self.assertEqual(connection.recv_messages.high, None)
            self.assertEqual(connection.recv_messages.low, None)

    async def test_max_queue_tuple(self):
        """max_queue configures high-water and low-water marks of frames buffer."""
        stream, remote_stream = trio.testing.memory_stream_pair()
        async with contextlib.aclosing(remote_stream):
            connection = Connection(
                self.nursery,
                stream,
                Protocol(self.LOCAL),
                max_queue=(4, 2),
            )
            self.assertEqual(connection.recv_messages.high, 4)
            self.assertEqual(connection.recv_messages.low, 2)

    # Test attributes.

    async def test_id(self):
        """Connection has an id attribute."""
        self.assertIsInstance(self.connection.id, uuid.UUID)

    async def test_logger(self):
        """Connection has a logger attribute."""
        self.assertIsInstance(self.connection.logger, logging.LoggerAdapter)

    @contextlib.asynccontextmanager
    async def get_server_and_client_streams(self):
        listeners = await trio.open_tcp_listeners(0, host="127.0.0.1")
        assert len(listeners) == 1
        listener = listeners[0]
        client_stream = await trio.testing.open_stream_to_socket_listener(listener)
        client_port = client_stream.socket.getsockname()[1]
        server_stream = await listener.accept()
        server_port = listener.socket.getsockname()[1]
        try:
            yield client_stream, server_stream, client_port, server_port
        finally:
            await server_stream.aclose()
            await client_stream.aclose()
            await listener.aclose()

    async def test_local_address(self):
        """Connection has a local_address attribute."""
        async with self.get_server_and_client_streams() as (
            client_stream,
            server_stream,
            client_port,
            server_port,
        ):
            stream = {CLIENT: client_stream, SERVER: server_stream}[self.LOCAL]
            port = {CLIENT: client_port, SERVER: server_port}[self.LOCAL]
            connection = Connection(self.nursery, stream, Protocol(self.LOCAL))
            self.assertEqual(connection.local_address, ("127.0.0.1", port))

    async def test_remote_address(self):
        """Connection has a remote_address attribute."""
        async with self.get_server_and_client_streams() as (
            client_stream,
            server_stream,
            client_port,
            server_port,
        ):
            stream = {CLIENT: client_stream, SERVER: server_stream}[self.LOCAL]
            remote_port = {CLIENT: server_port, SERVER: client_port}[self.LOCAL]
            connection = Connection(self.nursery, stream, Protocol(self.LOCAL))
            self.assertEqual(connection.remote_address, ("127.0.0.1", remote_port))

    async def test_state(self):
        """Connection has a state attribute."""
        self.assertIs(self.connection.state, OPEN)

    async def test_request(self):
        """Connection has a request attribute."""
        self.assertIsNone(self.connection.request)

    async def test_response(self):
        """Connection has a response attribute."""
        self.assertIsNone(self.connection.response)

    async def test_subprotocol(self):
        """Connection has a subprotocol attribute."""
        self.assertIsNone(self.connection.subprotocol)

    async def test_close_code(self):
        """Connection has a close_code attribute."""
        self.assertIsNone(self.connection.close_code)

    async def test_close_reason(self):
        """Connection has a close_reason attribute."""
        self.assertIsNone(self.connection.close_reason)

    # Test backpressure.

    async def test_backpressure(self):
        """Connection stops reading from the network when the buffer fills up."""
        self.connection.recv_messages.high = 1
        self.connection.recv_messages.low = 0
        frames_buffer = self.connection.recv_messages.recv_frames

        await self.remote_connection.send("A")
        await self.remote_connection.send("B")

        # Assembler buffer is above the high water mark. Backpressure kicks in.
        await trio.testing.wait_all_tasks_blocked()
        self.assertIsNotNone(self.connection.recv_flow_control)
        self.assertFalse(self.connection.recv_flow_control.is_set())
        self.assertEqual(frames_buffer.statistics().current_buffer_used, 2)

        await self.remote_connection.send("C")

        # A third frame is sent by the peer but the connection doesn't read it.
        await trio.testing.wait_all_tasks_blocked()
        self.assertEqual(frames_buffer.statistics().current_buffer_used, 2)

        self.assertEqual(await self.connection.recv(), "A")
        self.assertEqual(await self.connection.recv(), "B")

        # Draining the assembler buffer below the low water mark resumes reading.
        await trio.testing.wait_all_tasks_blocked()
        self.assertIsNone(self.connection.recv_flow_control)
        self.assertEqual(frames_buffer.statistics().current_buffer_used, 1)

        self.assertEqual(await self.connection.recv(), "C")

    # Test reporting of errors.

    async def test_writing_in_recv_events_fails(self):
        """Error when responding to incoming frames is correctly reported."""
        # Inject a fault by closing the stream for writing. Don't close the
        # stream for reading because that would terminate the connection.
        self.connection.stream.send_stream.close()
        # Receive a ping. Responding with a pong will fail.
        await self.remote_connection.ping()
        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.recv()
        self.assertIsInstance(raised.exception.__cause__, trio.ClosedResourceError)

    async def test_writing_in_send_context_fails(self):
        """Error when sending outgoing frame is correctly reported."""
        # Inject a fault by closing the stream for writing. Don't close the
        # stream for reading because that would terminate the connection.
        self.connection.stream.send_stream.close()
        # Sending a pong will fail.
        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.pong()
        self.assertIsInstance(raised.exception.__cause__, trio.ClosedResourceError)

    async def test_invalid_close_frame(self):
        """Error parsing a close frame is correctly reported."""
        async with self.remote_connection.send_context():
            self.remote_connection.protocol.send_frame(Frame(CLOSE, b"\x03\xe8\xff"))
        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.recv()
        self.assertIsInstance(raised.exception.__cause__, UnicodeDecodeError)

    async def test_payload_too_big(self):
        """PayloadTooBig is correctly reported."""
        self.connection.protocol.max_message_size = 1
        await self.remote_connection.send("😀")
        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.recv()
        self.assertIsInstance(raised.exception.__cause__, PayloadTooBig)

    # Test safety nets — catching all exceptions in case of bugs.

    @patch("trio.testing.MemoryReceiveStream.receive_some", side_effect=AssertionError)
    async def test_unexpected_failure_in_receive_some(self, receive_some):
        """Unexpected internal error in receive_some() is correctly reported."""
        await self.remote_connection.send("😀")
        # Reading the message will trigger the injected fault.
        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.recv()
        self.assertIsInstance(raised.exception.__cause__, AssertionError)

    @patch("websockets.protocol.Protocol.events_received", side_effect=AssertionError)
    async def test_unexpected_failure_in_recv_events(self, events_received):
        """Unexpected internal error in recv_events() is correctly reported."""
        await self.remote_connection.send("😀")
        # Reading the message will trigger the injected fault.
        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.recv()
        self.assertIsInstance(raised.exception.__cause__, AssertionError)

    @patch("websockets.protocol.Protocol.send_text", side_effect=AssertionError)
    async def test_unexpected_failure_in_send_context(self, send_text):
        """Unexpected internal error in send_context() is correctly reported."""
        # Sending a message will trigger the injected fault.
        with self.assertRaises(ConnectionClosedError) as raised:
            await self.connection.send("😀")
        self.assertIsInstance(raised.exception.__cause__, AssertionError)

    # Test garbage collection.

    @unittest.skipUnless(
        sys.implementation.name == "cpython",
        "this test checks the behavior of CPython's garbage collector",
    )
    async def test_no_reference_cycle(self):
        """Connection is garbage collected immediately after deletion."""
        self.connection.start_keepalive()
        await trio.testing.wait_all_tasks_blocked()
        await self.connection.aclose()
        # Wait for recv_events(), which runs in self.nursery, to terminate.
        await trio.testing.wait_all_tasks_blocked()

        connection_ref = weakref.ref(self.connection)
        del self.connection
        self.assertIsNone(connection_ref(), "still alive after deletion")

    # Test broadcast.

    async def test_broadcast_text(self):
        """broadcast broadcasts a text message."""
        await broadcast([self.connection], "😀")
        await self.assertFrameSent(Frame(TEXT, "😀".encode()))

    async def test_broadcast_text_reports_no_errors(self):
        """broadcast broadcasts a text message without raising exceptions."""
        await broadcast([self.connection], "😀", raise_exceptions=True)
        await self.assertFrameSent(Frame(TEXT, "😀".encode()))

    async def test_broadcast_binary(self):
        """broadcast broadcasts a binary message."""
        await broadcast([self.connection], b"\x01\x02\xfe\xff")
        await self.assertFrameSent(Frame(BINARY, b"\x01\x02\xfe\xff"))

    async def test_broadcast_binary_reports_no_errors(self):
        """broadcast broadcasts a binary message without raising exceptions."""
        await broadcast([self.connection], b"\x01\x02\xfe\xff", raise_exceptions=True)
        await self.assertFrameSent(Frame(BINARY, b"\x01\x02\xfe\xff"))

    async def test_broadcast_text_from_bytes(self):
        """broadcast broadcasts a text message from bytes."""
        await broadcast([self.connection], "😀".encode(), text=True)
        await self.assertFrameSent(Frame(TEXT, "😀".encode()))

    async def test_broadcast_binary_from_str(self):
        """broadcast broadcasts a binary message from a str."""
        await broadcast([self.connection], "😀", text=False)
        await self.assertFrameSent(Frame(BINARY, "😀".encode()))

    async def test_broadcast_no_clients(self):
        """broadcast does nothing when called with an empty list of clients."""
        await broadcast([], "😀")
        await self.assertNoFrameSent()

    async def test_broadcast_two_clients(self):
        """broadcast broadcasts a message to several clients."""
        await broadcast([self.connection, self.connection], "😀")
        await self.assertFramesSent(
            [
                Frame(TEXT, "😀".encode()),
                Frame(TEXT, "😀".encode()),
            ]
        )

    async def test_broadcast_skips_closed_connection(self):
        """broadcast ignores closed connections."""
        await self.connection.aclose()
        await self.assertFrameSent(Frame(CLOSE, b"\x03\xe8"))

        with self.assertNoLogs("websockets", logging.WARNING):
            await broadcast([self.connection], "😀")
        await self.assertNoFrameSent()

    async def test_broadcast_skips_closing_connection(self):
        """broadcast ignores closing connections."""
        async with self.delay_frames_rcvd(MS):
            self.nursery.start_soon(self.connection.aclose)
            await trio.testing.wait_all_tasks_blocked()
            await self.assertFrameSent(Frame(CLOSE, b"\x03\xe8"))

            with self.assertNoLogs("websockets", logging.WARNING):
                await broadcast([self.connection], "😀")
            await self.assertNoFrameSent()

    async def test_broadcast_skips_connection_with_send_blocked(self):
        """broadcast logs a warning when a connection is blocked in send."""
        gate = trio.Event()

        async def fragments():
            yield "⏳"
            await gate.wait()

        self.nursery.start_soon(self.connection.send, fragments())
        await trio.testing.wait_all_tasks_blocked()
        await self.assertFrameSent(Frame(TEXT, "⏳".encode(), fin=False))

        with self.assertLogs("websockets", logging.WARNING) as logs:
            await broadcast([self.connection], "😀")

        self.assertEqual(
            [record.getMessage() for record in logs.records],
            ["skipped broadcast: sending a fragmented message"],
        )

        gate.set()

    async def test_broadcast_reports_connection_with_send_blocked(self):
        """broadcast raises exceptions for connections blocked in send."""
        gate = trio.Event()

        async def fragments():
            yield "⏳"
            await gate.wait()

        self.nursery.start_soon(self.connection.send, fragments())
        await trio.testing.wait_all_tasks_blocked()
        await self.assertFrameSent(Frame(TEXT, "⏳".encode(), fin=False))

        with self.assertRaises(ExceptionGroup) as raised:
            await broadcast([self.connection], "😀", raise_exceptions=True)

        self.assertEqual(str(raised.exception), "skipped broadcast (1 sub-exception)")
        exc = raised.exception.exceptions[0]
        self.assertEqual(str(exc), "sending a fragmented message")
        self.assertIsInstance(exc, ConcurrencyError)

        gate.set()

    async def test_broadcast_skips_connection_failing_to_send(self):
        """broadcast logs a warning when a connection fails to send."""
        # Inject a fault by closing the stream for writing. Don't close the
        # stream for reading because that would terminate the connection.
        self.connection.stream.send_stream.close()

        with self.assertLogs("websockets", logging.WARNING) as logs:
            await broadcast([self.connection], "😀")

        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                "skipped broadcast: failed to write message: "
                "trio.ClosedResourceError: virtual connection closed"
            ],
        )

    async def test_broadcast_reports_connection_failing_to_send(self):
        """broadcast raises exceptions for connections failing to send."""
        # Inject a fault by closing the stream for writing. Don't close the
        # stream for reading because that would terminate the connection.
        self.connection.stream.send_stream.close()

        with self.assertRaises(ExceptionGroup) as raised:
            await broadcast([self.connection], "😀", raise_exceptions=True)

        self.assertEqual(str(raised.exception), "skipped broadcast (1 sub-exception)")
        exc = raised.exception.exceptions[0]
        self.assertEqual(str(exc), "failed to write message")
        self.assertIsInstance(exc, RuntimeError)
        cause = exc.__cause__
        self.assertEqual(str(cause), "virtual connection closed")
        self.assertIsInstance(cause, trio.ClosedResourceError)

    async def test_broadcast_type_error(self):
        """broadcast raises TypeError when called with an unsupported type."""
        with self.assertRaises(TypeError):
            await broadcast([self.connection], ["⏳", "⌛️"])


class ServerConnectionTests(ClientConnectionTests):
    LOCAL = SERVER
    REMOTE = CLIENT
