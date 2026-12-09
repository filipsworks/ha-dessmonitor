"""Async transport tests with a simulated EyeBond collector."""

from __future__ import annotations

import asyncio
import socket

import pytest

from custom_components.dessmonitor.local.protocol import (
    FC_FORWARD_TO_DEVICE,
    FC_HEARTBEAT,
    HEADER_SIZE,
    ProtocolError,
    decode_header,
    encode_header,
)
from custom_components.dessmonitor.local.server import (
    CollectorIdentity,
    CollectorServer,
)

pytestmark = pytest.mark.usefixtures("socket_enabled")


async def _read_frame(
    reader: asyncio.StreamReader,
) -> tuple[object, bytes]:
    """Read one complete transport frame from the simulated collector side."""
    header = decode_header(await reader.readexactly(HEADER_SIZE))
    payload = await reader.readexactly(header.payload_length)
    return header, payload


async def _identify(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    product_number: bytes = b"PN123456789012",
) -> None:
    """Answer the server's first heartbeat."""
    header, _payload = await _read_frame(reader)
    assert header.function_code == FC_HEARTBEAT
    writer.write(
        encode_header(
            header.transaction_id,
            2452,
            HEADER_SIZE + len(product_number),
            1,
            FC_HEARTBEAT,
        )
        + product_number
    )
    await writer.drain()


async def test_server_round_trip_and_identity() -> None:
    """The pinned collector can identify and complete a matching request."""
    ready = asyncio.Event()
    identities: list[CollectorIdentity] = []

    async def on_ready(identity: CollectorIdentity) -> None:
        identities.append(identity)
        ready.set()

    server = CollectorServer(
        "127.0.0.1",
        0,
        "127.0.0.1",
        heartbeat_interval=30,
        on_ready=on_ready,
    )
    await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.listening_port)
    try:
        await _identify(reader, writer)
        await asyncio.wait_for(ready.wait(), 1)

        request_task = asyncio.create_task(
            server.send_command(b"read-only", device_code=2452, device_address=1)
        )
        header, payload = await _read_frame(reader)
        assert header.function_code == FC_FORWARD_TO_DEVICE
        assert payload == b"read-only"

        response = b"validated response"
        writer.write(
            encode_header(
                header.transaction_id,
                header.device_code,
                HEADER_SIZE + len(response),
                header.device_address,
                FC_FORWARD_TO_DEVICE,
            )
            + response
        )
        await writer.drain()

        assert await request_task == response
        assert identities == [CollectorIdentity("PN123456789012", "127.0.0.1", 2452)]
    finally:
        writer.close()
        await writer.wait_closed()
        await server.stop()


async def test_server_rejects_response_metadata_mismatch() -> None:
    """A transaction ID alone cannot redirect a response to the wrong request."""
    ready = asyncio.Event()

    async def on_ready(_identity: CollectorIdentity) -> None:
        ready.set()

    server = CollectorServer("127.0.0.1", 0, "127.0.0.1", on_ready=on_ready)
    await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.listening_port)
    try:
        await _identify(reader, writer)
        await asyncio.wait_for(ready.wait(), 1)
        request_task = asyncio.create_task(
            server.send_command(b"query", device_code=2452, device_address=1)
        )
        header, _payload = await _read_frame(reader)
        writer.write(
            encode_header(
                header.transaction_id,
                2452,
                HEADER_SIZE,
                2,
                FC_FORWARD_TO_DEVICE,
            )
        )
        await writer.drain()
        with pytest.raises(ProtocolError, match="metadata"):
            await request_task
    finally:
        writer.close()
        await writer.wait_closed()
        await server.stop()


async def test_server_rejects_unconfigured_peer() -> None:
    """Connections from another source address are closed before heartbeats."""
    server = CollectorServer("127.0.0.1", 0, "127.0.0.1")
    await server.start()
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", server.listening_port, local_addr=("127.0.0.2", 0)
    )
    try:
        assert await asyncio.wait_for(reader.read(), 1) == b""
        assert not server.connected
    finally:
        writer.close()
        await writer.wait_closed()
        await server.stop()


async def test_server_pins_expected_product_number() -> None:
    """A peer at the right IP still has to match the optional collector ID."""
    server = CollectorServer(
        "127.0.0.1",
        0,
        "127.0.0.1",
        expected_product_number="EXPECTED",
    )
    await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.listening_port)
    try:
        await _identify(reader, writer, product_number=b"SOMETHING-ELSE")
        assert await asyncio.wait_for(reader.read(), 1) == b""
        assert not server.connected
    finally:
        writer.close()
        await writer.wait_closed()
        await server.stop()


async def test_server_stop_closes_active_session_before_listener() -> None:
    """Unloading a final listener cannot wait forever on its own connection."""
    ready = asyncio.Event()

    async def on_ready(_identity: CollectorIdentity) -> None:
        ready.set()

    server = CollectorServer("127.0.0.1", 0, "127.0.0.1", on_ready=on_ready)
    await server.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.listening_port)
    try:
        await _identify(reader, writer)
        await asyncio.wait_for(ready.wait(), 1)
        await asyncio.wait_for(server.stop(), 1)
        assert await asyncio.wait_for(reader.read(), 1) == b""
    finally:
        writer.close()
        await writer.wait_closed()
        await server.stop()


async def test_servers_share_listener_and_keep_exact_peer_ownership() -> None:
    """Multiple entries share one port without weakening per-IP routing."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])

    first_ready = asyncio.Event()
    second_ready = asyncio.Event()

    async def first_on_ready(_identity: CollectorIdentity) -> None:
        first_ready.set()

    async def second_on_ready(_identity: CollectorIdentity) -> None:
        second_ready.set()

    first = CollectorServer("127.0.0.1", port, "127.0.0.1", on_ready=first_on_ready)
    second = CollectorServer("127.0.0.1", port, "127.0.0.2", on_ready=second_on_ready)
    await first.start()
    await second.start()
    first_reader, first_writer = await asyncio.open_connection(
        "127.0.0.1", port, local_addr=("127.0.0.1", 0)
    )
    second_reader, second_writer = await asyncio.open_connection(
        "127.0.0.1", port, local_addr=("127.0.0.2", 0)
    )
    try:
        await _identify(first_reader, first_writer, product_number=b"FIRST12345678")
        await _identify(second_reader, second_writer, product_number=b"SECOND1234567")
        await asyncio.wait_for(first_ready.wait(), 1)
        await asyncio.wait_for(second_ready.wait(), 1)

        await first.stop()
        request_task = asyncio.create_task(
            second.send_command(b"still-running", device_code=2452, device_address=1)
        )
        header, payload = await _read_frame(second_reader)
        assert payload == b"still-running"
        second_writer.write(
            encode_header(
                header.transaction_id,
                header.device_code,
                HEADER_SIZE,
                header.device_address,
                FC_FORWARD_TO_DEVICE,
            )
        )
        await second_writer.drain()
        assert await request_task == b""
    finally:
        first_writer.close()
        second_writer.close()
        await first_writer.wait_closed()
        await second_writer.wait_closed()
        await first.stop()
        await second.stop()


async def test_unassigned_listen_address_falls_back_to_all_interfaces() -> None:
    """A NAT-mapped container binds every interface, not the advertised IP.

    The configured address is the one the collector dials. Behind port mapping
    it belongs to the host, so binding it fails and the server must still come
    up; the exact peer-IP route is what limits who gets served.
    """
    server = CollectorServer(
        host="10.255.255.254",  # RFC1918, but assigned to no local interface
        port=0,
        allowed_peer_ip="127.0.0.1",
    )

    await server.start()
    try:
        assert server.host == "10.255.255.254"
        bound = server._listener.server.sockets[0].getsockname()
        assert bound[0] == "0.0.0.0"
        assert bound[1] == server.listening_port != 0
    finally:
        await server.stop()


async def test_assigned_listen_address_is_bound_as_configured() -> None:
    """An address this machine really owns is still bound exactly."""
    server = CollectorServer(host="127.0.0.1", port=0, allowed_peer_ip="127.0.0.2")

    await server.start()
    try:
        assert server._listener.server.sockets[0].getsockname()[0] == "127.0.0.1"
    finally:
        await server.stop()


def test_peer_pin_accepts_any_ipv4_but_rejects_garbage() -> None:
    """The pin is only compared with incoming sources, so any IPv4 may be set."""
    server = CollectorServer(host="127.0.0.1", port=0, allowed_peer_ip=" 172.69.69.1 ")
    assert server.allowed_peer_ip == "172.69.69.1"
    with pytest.raises(ValueError):
        CollectorServer(host="127.0.0.1", port=0, allowed_peer_ip="docker-gateway")
