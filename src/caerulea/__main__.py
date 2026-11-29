"""Command-line tools for exploring BLE peripherals.

    caerulea scan [--timeout S] [--name NAME] [--service UUID] [--passive]
                  [--every-packet]
    caerulea explore TARGET [--no-read]
    caerulea listen TARGET [UUID ...] [--duration S] [--reconnect] [--log FILE]
    caerulea write TARGET UUID HEX [--no-response]

TARGET is a peripheral's identifier (a MAC address, or a UUID on Apple
platforms) or its advertised name.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import re
import sys
import time
from datetime import datetime

from . import (
    Advertisement,
    BluetoothError,
    Central,
    Connection,
    Properties,
    describe_uuid,
    normalize_uuid,
)

IDENTIFIER = re.compile(
    r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$|^[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}$",
    re.IGNORECASE,
)


def hexdump(data: bytes) -> str:
    text = "".join(chr(b) if 32 <= b < 127 else "." for b in data)
    return f"{data.hex(' ')}  |{text}|" if data else "(empty)"


def stamp() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


def describe_advertisement(adv: Advertisement) -> str:
    parts = [f"{adv.identifier}  {adv.name or '(no name)'}  rssi={adv.rssi}"]
    if adv.connectable is False:
        parts.append("not-connectable")
    if adv.tx_power is not None:
        parts.append(f"tx={adv.tx_power}")
    for u in adv.service_uuids:
        parts.append(f"service={describe_uuid(u)}")
    for company, data in adv.manufacturer_data.items():
        parts.append(f"mfr[{company:#06x}]={data.hex(' ')}")
    for u, data in adv.service_data.items():
        parts.append(f"data[{describe_uuid(u)}]={data.hex(' ')}")
    return "  ".join(parts)


async def find_target(central: Central, target: str, timeout: float) -> Advertisement:
    if IDENTIFIER.match(target):
        return await central.find(identifier=target, timeout=timeout)
    # Names often carry a serial-number suffix, so match on the prefix.
    return await central.find(
        match=lambda a: bool(a.name and a.name.startswith(target)), timeout=timeout
    )


async def cmd_scan(central: Central, args) -> None:
    services = [args.service] if args.service else []
    seen: dict[str, Advertisement] = {}
    content: dict[str, tuple] = {}
    async with central.scan(
        service_uuids=services, passive=args.passive, timeout=args.timeout
    ) as scanner:
        async for adv in scanner:
            if args.name and adv.name != args.name:
                continue
            # Print a device when first seen and whenever what it advertises
            # changes; RSSI alone doesn't count.
            key = (
                adv.name,
                adv.service_uuids,
                sorted(adv.manufacturer_data.items()),
                sorted((str(k), v) for k, v in adv.service_data.items()),
            )
            if args.every_packet or content.get(adv.identifier) != key:
                print(
                    f"{stamp()}  {'new ' if adv.identifier not in seen else 'chg '}"
                    f"{describe_advertisement(adv)}"
                )
            content[adv.identifier] = key
            seen[adv.identifier] = adv
    print(f"\n{len(seen)} peripheral(s) seen.")


async def cmd_explore(central: Central, args) -> None:
    adv = await find_target(central, args.target, args.timeout)
    print(describe_advertisement(adv))
    async with await central.connect(adv) as conn:
        print(f"Connected; ATT MTU {conn.mtu}\n")
        for svc in conn.services:
            print(
                f"Service {describe_uuid(svc.uuid)}"
                f"{'' if svc.primary else ' (secondary)'}"
            )
            for ch in svc.characteristics:
                print(
                    f"  Characteristic {describe_uuid(ch.uuid)}  "
                    f"[{ch.properties.describe()}]"
                )
                if Properties.READ in ch.properties and not args.no_read:
                    try:
                        print(f"    value: {hexdump(await conn.read(ch))}")
                    except (BluetoothError, TimeoutError) as exc:
                        print(f"    value: <{exc}>")
                for desc in ch.descriptors:
                    line = f"    Descriptor {describe_uuid(desc.uuid)}"
                    if not args.no_read:
                        try:
                            line += f": {hexdump(await conn.read_descriptor(desc))}"
                        except (BluetoothError, TimeoutError) as exc:
                            line += f": <{exc}>"
                    print(line)
            print()


async def _listen_once(
    conn: Connection, uuids: list, log_file, deadline: float | None
) -> None:
    if uuids:
        chars = [conn.characteristic(u) for u in uuids]
    else:
        chars = [
            c
            for s in conn.services
            for c in s.characteristics
            if c.properties & (Properties.NOTIFY | Properties.INDICATE)
        ]
    if not chars:
        print("Nothing on this peripheral can notify.")
        return
    merged: asyncio.Queue = asyncio.Queue()

    async def pump(sub):
        async for data in sub:
            await merged.put((sub.characteristic, data))

    async with contextlib.AsyncExitStack() as stack:
        tasks = []
        for ch in chars:
            sub = await stack.enter_async_context(conn.subscribe(ch))
            print(f"{stamp()}  subscribed to {describe_uuid(ch.uuid)}")
            tasks.append(asyncio.create_task(pump(sub)))
        closed = asyncio.create_task(conn.wait_disconnected())
        try:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return
                get = asyncio.create_task(merged.get())
                done, _ = await asyncio.wait(
                    {get, closed},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if get not in done:
                    get.cancel()
                    if closed in done:
                        reason = conn.disconnect_error
                        print(
                            f"{stamp()}  disconnected{f': {reason}' if reason else ''}"
                        )
                        return
                    continue
                ch, data = get.result()
                print(f"{stamp()}  {describe_uuid(ch.uuid)}  {hexdump(data)}")
                if log_file:
                    log_file.write(
                        json.dumps(
                            {
                                "time": datetime.now().isoformat(),
                                "identifier": conn.identifier,
                                "characteristic": str(ch.uuid),
                                "data": data.hex(),
                            }
                        )
                        + "\n"
                    )
                    log_file.flush()
        finally:
            closed.cancel()
            for t in tasks:
                t.cancel()


async def cmd_listen(central: Central, args) -> None:
    uuids = [normalize_uuid(u) for u in args.uuids]
    deadline = None if args.duration is None else time.monotonic() + args.duration
    log_file = open(args.log, "a") if args.log else None  # noqa: ASYNC230, SIM115
    try:
        while True:
            print(f"{stamp()}  looking for {args.target}…")
            try:
                adv = await find_target(central, args.target, args.timeout)
                print(f"{stamp()}  found {describe_advertisement(adv)}")
                async with await central.connect(adv) as conn:
                    print(f"{stamp()}  connected (ATT MTU {conn.mtu})")
                    await _listen_once(conn, uuids, log_file, deadline)
            except (BluetoothError, TimeoutError) as exc:
                print(f"{stamp()}  {type(exc).__name__}: {exc}")
                if not args.reconnect:
                    raise
            if not args.reconnect or (
                deadline is not None and time.monotonic() >= deadline
            ):
                return
    finally:
        if log_file:
            log_file.close()


async def cmd_write(central: Central, args) -> None:
    data = bytes.fromhex(args.hex.replace(":", " "))
    adv = await find_target(central, args.target, args.timeout)
    async with await central.connect(adv) as conn:
        await conn.write(args.uuid, data, response=False if args.no_response else None)
        print(f"Wrote {hexdump(data)} to {describe_uuid(normalize_uuid(args.uuid))}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="caerulea", description="Explore Bluetooth LE peripherals."
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="log every operation"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("scan", help="list advertising peripherals")
    p.add_argument("--timeout", type=float, default=10.0)
    p.add_argument("--name", help="only show peripherals with this name")
    p.add_argument("--service", help="only peripherals advertising this service UUID")
    p.add_argument(
        "--passive", action="store_true", help="scan without sending scan requests"
    )
    p.add_argument(
        "--every-packet",
        action="store_true",
        help="print every packet, not just changes",
    )
    p.set_defaults(func=cmd_scan)

    p = commands.add_parser(
        "explore", help="connect and print the GATT table with values"
    )
    p.add_argument("target")
    p.add_argument(
        "--timeout", type=float, default=20.0, help="how long to look for the target"
    )
    p.add_argument("--no-read", action="store_true", help="don't read values")
    p.set_defaults(func=cmd_explore)

    p = commands.add_parser("listen", help="print notifications as they arrive")
    p.add_argument("target")
    p.add_argument(
        "uuids", nargs="*", help="characteristics to subscribe to (default: all)"
    )
    p.add_argument(
        "--timeout", type=float, default=60.0, help="how long to look for the target"
    )
    p.add_argument("--duration", type=float, help="stop after this many seconds")
    p.add_argument(
        "--reconnect",
        action="store_true",
        help="find and reconnect after each disconnection",
    )
    p.add_argument("--log", help="append notifications to this JSON Lines file")
    p.set_defaults(func=cmd_listen)

    p = commands.add_parser("write", help="write bytes to a characteristic")
    p.add_argument("target")
    p.add_argument("uuid")
    p.add_argument("hex", help="bytes to write, e.g. '01 02 0a'")
    p.add_argument(
        "--timeout", type=float, default=20.0, help="how long to look for the target"
    )
    p.add_argument("--no-response", action="store_true", help="use a write command")
    p.set_defaults(func=cmd_write)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    async def run() -> None:
        async with Central() as central:
            await args.func(central, args)

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except (BluetoothError, TimeoutError) as exc:
        sys.exit(f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
