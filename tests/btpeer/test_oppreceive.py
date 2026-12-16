"""bt-peer oppreceive without the simulator: the virtual computer's OBEX
server (requests in any pieces, answers, what it keeps and the client's
faults), the phone's OBEX client against it, the simulator's push lines,
the run's judgement (of the computer's files, or of what a receiving
simulator saved) and the Object Push SDP record; and oppsend's
auto-accept key check."""

from __future__ import annotations

import asyncio
import importlib.util
import tempfile
from collections.abc import Callable
from pathlib import Path

from auto_rockbox.btpeer.obex import (
    CONTINUE,
    FORBIDDEN,
    HI_BODY,
    HI_CONNECTION_ID,
    HI_END_OF_BODY,
    HI_LENGTH,
    HI_NAME,
    OP_ABORT,
    OP_DISCONNECT,
    OP_PUT,
    OP_PUT_FINAL,
    SUCCESS,
    ObexClient,
    ObexServer,
    Sent,
    bytes_header,
    folder_headers,
    obex_packet,
    parse_headers,
    parse_push,
    pattern_bytes,
    text_header,
)
from auto_rockbox.btpeer.options import OppOptions, OppReceiveOptions
from tests import Skip

CONNECT = obex_packet(0x80, bytes([0x10, 0, 0xFF, 0xFF]))


def need_bumble() -> None:
    if importlib.util.find_spec("bumble") is None:
        raise Skip("Bumble is not installed (uv sync --extra bt)")


def server(answer: str = "yes", max_packet: int = 0xFFFF, connection_id: int | None = None,
           on_bytes: Callable[[int], bool] | None = None) -> tuple[ObexServer, list[bytes]]:
    """A server, and the responses it sends"""
    sent: list[bytes] = []
    return ObexServer(sent.append, answer=answer, max_packet=max_packet,
                      connection_id=connection_id, on_bytes=on_bytes), sent


def put(name: str | None, body: bytes, final: bool, length: int | None = None,
        conn_id: int | None = None, *,
        folders: tuple[str | None, str] | None = None) -> bytes:
    h = b""
    if conn_id is not None:
        h += bytes([HI_CONNECTION_ID]) + conn_id.to_bytes(4, "big")
    if name is not None:
        h += text_header(HI_NAME, name)
    if length is not None:
        h += bytes([HI_LENGTH]) + length.to_bytes(4, "big")
    h += folder_headers(folders)
    h += bytes_header(HI_END_OF_BODY if final else HI_BODY, body)
    return obex_packet(OP_PUT_FINAL if final else OP_PUT, h)


def test_headers_of_each_kind() -> None:
    data = (text_header(HI_NAME, "a.txt") + bytes([HI_LENGTH, 0, 0, 1, 0])
            + bytes([0x97, 0x05]) + bytes_header(HI_BODY, b"xyz"))
    assert parse_headers(data) == [(HI_NAME, "a.txt\0".encode("utf-16-be")),
                                   (HI_LENGTH, 256), (0x97, 5), (HI_BODY, b"xyz")]
    for bad in (data[:-1], bytes([HI_BODY, 0, 2]), bytes([HI_LENGTH, 0])):
        try:
            parse_headers(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} parsed")


def test_a_file_in_pieces_is_kept_whole() -> None:
    s, sent = server(max_packet=1024)
    stream = (CONNECT + put("a.bin", b"0123", False, length=10)
              + put(None, b"4567", False) + put(None, b"89", True)
              + obex_packet(OP_DISCONNECT, b""))
    for i in range(len(stream)):            # a byte at a time
        s.on_data(stream[i:i + 1])
    assert sent[0] == obex_packet(SUCCESS, bytes([0x10, 0, 0x04, 0x00]))
    assert [p[0] for p in sent[1:]] == [CONTINUE, CONTINUE, SUCCESS, SUCCESS]
    f = s.files[0]
    assert (f.name, f.length, bytes(f.body), f.outcome, f.packets) == (
        "a.bin", 10, b"0123456789", "complete", 3)
    assert s.connects == s.disconnects == 1 and not s.faults


def test_refused_aborted_cut_and_faults() -> None:
    s, sent = server(answer="no")
    s.on_data(CONNECT + put("x", b"abc", False, length=9))
    assert sent[-1][0] == FORBIDDEN and s.files[0].outcome == "refused"

    s, sent = server(max_packet=300, connection_id=7)
    s.on_data(CONNECT)
    assert sent[0][7:] == bytes([HI_CONNECTION_ID, 0, 0, 0, 7])
    s.on_data(put("y", b"a" * 400, False, conn_id=7) + obex_packet(OP_ABORT, b""))
    assert s.files[0].outcome == "aborted" and s.aborts == 1
    assert any("over our 300" in f for f in s.faults)
    s.on_data(put("z", b"b", False))         # no ConnectionID
    assert any("without our ConnectionID" in f for f in s.faults)
    s.closed()
    assert s.files[1].outcome == "cut"


def test_a_drop_stops_the_server() -> None:
    s, sent = server(on_bytes=lambda n: n >= 40)
    s.on_data(CONNECT + put("d", b"12345678", False, length=99))
    assert s.files[0].packets == 1 and len(sent) == 2
    s.on_data(put(None, b"more", False))
    assert s.stopped and s.files[0].outcome == "cut" and len(sent) == 2


def test_the_phone_puts_to_the_computer() -> None:
    """ObexClient (oppsend's phone) and ObexServer, packets of 1024 at most"""
    data = pattern_bytes(10_000)
    s, _ = server(max_packet=1024)
    client: ObexClient

    async def send(packet: bytes) -> None:
        s.on_data(packet)

    async def go() -> int | None:
        nonlocal client
        client = ObexClient(send)
        s.send = client.on_data
        await client.connect()
        f = Sent(Path("p.bin"), "p.bin", len(data), "")
        await client.put("p.bin", data, None, f)
        await client.disconnect()
        return f.code

    assert asyncio.run(go()) == SUCCESS
    assert bytes(s.files[0].body) == data and s.files[0].outcome == "complete"
    assert s.largest <= 1024 and not s.faults


def test_push_lines_give_each_files_result() -> None:
    text = "\n".join([
        "bt-test: push connecting ok 0 0/0",
        "bt-test: push ready ok 0 0/0",
        "bt-test: push offered ok 0 0/1000",
        "bt-test: push sending ok 0 500/1000",
        "bt-test: push ready ok 1 1000/1000",
        "noise",
        "bt-test: push ready declined 3 0/5",     # two files' lines missed
        "bt-test: push closed lost 3 0/0",
    ])
    p = parse_push(text)
    assert p.results == ["ok", "declined", "declined"]
    assert (p.state, p.result) == ("closed", "lost")
    assert p.states == ["connecting", "ready", "offered", "sending", "ready", "closed"]


def test_judge_the_files_and_results() -> None:
    need_bumble()
    from auto_rockbox.btpeer.oppreceive import Source, judge  # noqa: PLC0415
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "f.bin"
        path.write_bytes(pattern_bytes(2000))
        src = [Source(path, "/arb-oppreceive/f.bin")]
        opts = OppReceiveOptions(out=Path(tmp), sim=Path(tmp))
        s, _ = server()
        alone = "/arb-oppreceive/f.bin"
        s.on_data(CONNECT + put("f.bin", pattern_bytes(2000), True, length=2000,
                                folders=(None, "/arb-oppreceive")))
        assert judge(opts, src, s, parse_push("bt-test: push ready ok 1 2000/2000"), alone
                     ).reasons == []
        v = judge(opts, src, s, parse_push("bt-test: push ready ok 1 2000/2000"),
                  "/arb-oppreceive")
        assert v.reasons == ["f.bin: folders None, /arb-oppreceive; not arb-oppreceive, /"]
        s.files[0].body[100:164] = pattern_bytes(2000)[34:98]
        v = judge(opts, src, s, parse_push("bt-test: push ready ok 1 2000/2000"), alone)
        assert len(v.reasons) == 1 and "differs" in v.reasons[0] and "(-66)" in v.reasons[0]
        no = OppReceiveOptions(out=Path(tmp), sim=Path(tmp), answer="no")
        v = judge(no, src, s, parse_push("bt-test: push ready declined 1 0/2000"), alone)
        assert v.reasons == ["f.bin: kept, though refused"]
        none, _ = server()
        v = judge(opts, src, none, parse_push("bt-test: push closed noservice 0 0/0"), alone)
        assert len(v.reasons) == 2 and "never offered" in v.reasons[1]


def test_judge_what_a_receiving_simulator_saved() -> None:
    need_bumble()
    from bumble.link import LocalLink  # noqa: PLC0415

    from auto_rockbox.btpeer.logs import Tally  # noqa: PLC0415
    from auto_rockbox.btpeer.oppreceive import SimReceiver, Source, judge_sim  # noqa: PLC0415
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data = pattern_bytes(3000)
        (root / "f.bin").write_bytes(data)
        src = [Source(root / "f.bin", "/arb-oppreceive/f.bin")]
        opts = OppReceiveOptions(out=root / "out", sim=root, receiver_sim=root / "rx")
        rx = SimReceiver(opts, root / "rx", LocalLink(), Tally())
        (rx.out / "sim.log").write_text("bt-test: file 1 offered 0/3000 f.bin\n"
                                        "bt-test: file 1 receiving 1000/3000 f.bin\n"
                                        "bt-test: file 1 done 3000/3000 \n")
        rx.downloads.mkdir(parents=True)
        ok = parse_push("bt-test: push none ok 1 0/0")
        alone = "/arb-oppreceive/f.bin"
        v = judge_sim(opts, src, rx, ok, alone)
        assert v.reasons == ["f.bin: saved 0 times, not once"]
        assert v.lines == ["f.bin: 3000 bytes, done (3000 in), saved 0"]
        (rx.downloads / "f.bin").write_bytes(data)
        (rx.downloads / "g.bin").write_bytes(data)
        assert judge_sim(opts, src, rx, ok, alone).reasons == []
        assert judge_sim(opts, src, rx, ok, "/arb-oppreceive").reasons == [
            "f.bin: saved 0 times, not once"]          # not in Downloads/arb-oppreceive
        (rx.downloads / "f (1).bin").write_bytes(data[:100] + bytes(64) + data[164:])
        assert [p.name for p in sorted(rx.saved("f.bin"))] == ["f (1).bin", "f.bin"]
        (rx.downloads / "f.bin").unlink()
        v = judge_sim(opts, src, rx, ok, alone)
        assert len(v.reasons) == 1 and "differs" in v.reasons[0]
        no = OppReceiveOptions(out=root / "out", sim=root, receiver_sim=root / "rx",
                               answer="no")
        v = judge_sim(no, src, rx, parse_push("bt-test: push none declined 1 0/0"), alone)
        assert v.reasons == ["f.bin: saved, though not sent whole"]
        rx.stop()


def test_where_a_receiving_simulator_saves() -> None:
    need_bumble()
    from bumble.link import LocalLink  # noqa: PLC0415

    from auto_rockbox.btpeer.logs import Tally  # noqa: PLC0415
    from auto_rockbox.btpeer.oppreceive import SimReceiver  # noqa: PLC0415
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        deep = "/arb-oppreceive/sub/deeper/f.bin"
        for save_to, sent, where in (
                ("downloads", "/arb-oppreceive", "rx/simdisk/Downloads/arb-oppreceive/sub/deeper"),
                ("downloads", deep, "rx/simdisk/Downloads"),
                ("sender", "/arb-oppreceive", "rx/simdisk/arb-oppreceive/sub/deeper"),
                ("sender", "/arb-oppreceive/sub", "rx/simdisk/arb-oppreceive/sub/deeper"),
                ("sender", deep, "rx/simdisk/arb-oppreceive/sub/deeper")):
            opts = OppReceiveOptions(out=root / "out", sim=root, receiver_sim=root / "rx",
                                     save_to=save_to)
            rx = SimReceiver(opts, root / "rx", LocalLink(), Tally())
            rx.stop()                   # its btsnoop file closed
            assert rx.place(sent, deep) == root / where, (save_to, sent)


def test_the_object_push_record() -> None:
    need_bumble()
    from auto_rockbox.btpeer.oppreceive import opp_record  # noqa: PLC0415
    attrs = {a.id: bytes(a.value) for a in opp_record(0x10005, 9)}
    assert bytes([0x19, 0x11, 0x05]) in attrs[0x0001]          # class: Object Push
    protocols = attrs[0x0004]
    assert bytes([0x19, 0x00, 0x03, 0x08, 9]) in protocols     # RFCOMM, channel 9
    assert bytes([0x19, 0x00, 0x08]) in protocols              # OBEX
    assert bytes([0x19, 0x11, 0x05, 0x09, 0x01, 0x02]) in attrs[0x0009]    # OPP 1.2
    assert attrs[0x0303] == bytes([0x35, 0x02, 0x08, 0xFF])    # any format


def test_auto_accept_keys() -> None:
    need_bumble()
    from auto_rockbox.btpeer.opp import auto_accept_faults  # noqa: PLC0415
    files = [Sent(Path(n), n, 1, "", fresh=i == 0) for i, n in enumerate("abc")]
    opts = OppOptions(out=Path(), sim=Path(), auto_accept=True)
    assert auto_accept_faults(opts, files, ["1", "1"]) == []
    assert auto_accept_faults(opts, files, ["2"]) == [
        "a: paired on its link, yet taken with no key",
        "b: from a paired sender, yet 1 key(s) pressed"]
    opts.auto_accept = False
    assert auto_accept_faults(opts, files, []) == []


def test_the_computer_over_bumble() -> None:
    """A Bumble phone on the same link finds the computer's Object Push
    channel over SDP and puts a file to it in packets of 2000 at most"""
    need_bumble()
    from bumble import core, hci, rfcomm  # noqa: PLC0415
    from bumble.core import PhysicalTransport  # noqa: PLC0415
    from bumble.host import Host  # noqa: PLC0415
    from bumble.link import LocalLink  # noqa: PLC0415
    from bumble.transport.common import AsyncPipeSink  # noqa: PLC0415

    from auto_rockbox.btpeer.controller import PeerController  # noqa: PLC0415
    from auto_rockbox.btpeer.logs import Tally  # noqa: PLC0415
    from auto_rockbox.btpeer.oppreceive import OPP_CHANNEL, Pc  # noqa: PLC0415
    from auto_rockbox.btpeer.profiles import (  # noqa: PLC0415
        authenticate,
        classic_device,
        just_works,
    )
    data = pattern_bytes(30_000)

    async def go(tmp: Path) -> tuple[Pc, int | None, int | None]:
        link = LocalLink()
        tally = Tally()
        opts = OppReceiveOptions(out=tmp, sim=tmp, max_packet=2000)
        pc = Pc(opts, link, tally)
        ctrl = PeerController("C", link, "F0:F0:F0:F0:F0:09", tally, acl_size=1021,
                              acl_count=8, le=False)
        phone = classic_device("Phone", 0x5A020C, Host(ctrl, AsyncPipeSink(ctrl)),
                               tmp / "phone.json", just_works(), address="F0:F0:F0:F0:F0:09")
        for d in (pc.device, phone):
            await d.power_on()
        await pc.device.set_connectable(True)
        conn = await phone.connect(hci.Address(opts.receiver_address,
                                               hci.Address.PUBLIC_DEVICE_ADDRESS),
                                   transport=PhysicalTransport.BR_EDR)
        await authenticate(phone, conn)
        await conn.encrypt()
        channel = await rfcomm.find_rfcomm_channel_with_uuid(
            conn, core.BT_OBEX_OBJECT_PUSH_SERVICE)
        mux = await rfcomm.Client(conn).start()
        dlc = await mux.open_dlc(channel or 0)

        async def send(packet: bytes) -> None:
            dlc.write(packet)
        client = ObexClient(send)
        dlc.sink = client.on_data
        await client.connect()
        f = Sent(Path("p.bin"), "p.bin", len(data), "")
        await client.put("p.bin", data, None, f)
        await client.disconnect()
        await dlc.disconnect()
        return pc, channel, f.code

    with tempfile.TemporaryDirectory() as tmp:
        pc, channel, code = asyncio.run(asyncio.wait_for(go(Path(tmp)), 20))
    s = pc.server
    assert channel == OPP_CHANNEL and code == SUCCESS
    assert bytes(s.files[0].body) == data and s.files[0].name == "p.bin"
    assert s.largest <= 2000 and s.files[0].packets > 10 and not s.faults
