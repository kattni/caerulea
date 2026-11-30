# caerulea

An asyncio Bluetooth Low Energy central library, with one API for Android, iOS,
macOS, Linux and Windows.

caerulea is alpha software. It works, but the API may still change.

## Pronunciation

caerulea is pronounced **keye-roo-lee-ah**. **suh-roo-lee-ah**, like the start
of "cerulean", works too.

The name is Latin for sky blue, and it's where the English word "cerulean"
comes from.

## Features

- **One API on every platform.** caerulea has backends for:
  - Android (in apps packaged with Briefcase)
  - iOS and macOS (CoreBluetooth)
  - Linux (BlueZ)
  - Windows 10 and 11 (WinRT)
- **asyncio throughout.** Scans and notifications are async iterators, and
  scans, connections and subscriptions are async context managers that always
  clean up after themselves.
- **Scanning.** Run several scans at once, each with its own service filter.
  Scan passively, collect every peripheral nearby with `discover()`, or wait
  for the first one that matches with `find()`.
- **Connecting.** caerulea scans for a peripheral the OS hasn't seen yet,
  discovers every service or only the ones you name, and lists the peripherals
  the OS already has connected.
- **Reads, writes and notifications** on characteristics, and reads and writes
  on descriptors. Cached reads return the OS's copy of a value without asking
  the peripheral.
- **Pairing** on Linux, Windows and Android.
- **Safe concurrency.** GATT operations on a connection are queued and run one
  at a time, so you can start several at once without tripping up the
  platform's Bluetooth stack.
- **Flexible UUIDs.** Anywhere caerulea takes a UUID, you can pass `0x2A19`,
  `"2a19"`, a full UUID string or a `uuid.UUID`.
- **Clear errors.** A small exception hierarchy tells you what went wrong,
  including the ATT error code a peripheral sent back, and the reason a
  connection dropped.
- **The platform's own objects**, for anything caerulea doesn't decode.
- **A fake backend** for testing your code, or developing it, with no hardware
  nearby.
- **A command-line tool** for scanning, exploring a peripheral's GATT table,
  watching notifications and writing values.

## Installation

```console
$ python -m pip install caerulea
```

caerulea requires Python 3.11 or newer. It installs the right dependencies for
your platform: `dbus-fast` on Linux, `rubicon-objc` on Apple platforms, and the
`winrt` packages on Windows.

### Platform setup

**Linux.** caerulea talks to BlueZ (`bluetoothd`) over the D-Bus system bus.
Most distributions let any user do that. If you get a `PermissionDenied`, add
yourself to the `bluetooth` group.

**macOS.** macOS asks for permission to use Bluetooth the first time caerulea
opens the adapter. When you run Python from a terminal, it's the terminal app
that asks, and that gets the permission. If the request was refused, allow it
in System Settings → Privacy & Security → Bluetooth.

**iOS.** The CoreBluetooth backend should work on iOS, but it hasn't been
tested there yet.

**Android.** The Android backend runs in apps packaged with
[Briefcase](https://briefcase.readthedocs.io/). Add two things to your app's
Briefcase configuration in `pyproject.toml`:

```toml
[tool.briefcase.app.myapp]
permission.bluetooth = "This app connects to Bluetooth sensors."

[tool.briefcase.app.myapp.android]
build_gradle_extra_content = """
chaquopy.defaultConfig.staticProxy("caerulea.backends.android_proxies")
"""
```

The first line declares the Bluetooth permissions. The second builds the Java
classes caerulea uses to receive Bluetooth callbacks.

caerulea asks the user for the runtime permissions when it opens the adapter.
In a Toga app that happens automatically. Anywhere else, pass your own
permission requester (see [Backend options](#backend-options)).

**Windows.** Desktop apps don't need permission to use Bluetooth. Scans can
still fail with `PermissionDenied` if Bluetooth is turned off in Windows'
privacy settings, or disabled by policy.

## Quick start

```python
import asyncio

from caerulea import Central

BATTERY_LEVEL = 0x2A19


async def main():
    async with Central() as central:
        sensor = await central.find(name="My Sensor")
        async with await central.connect(sensor) as conn:
            level = await conn.read(BATTERY_LEVEL)
            print(f"Battery: {level[0]}%")


asyncio.run(main())
```

## Guide

### The central

`Central` is your computer or phone's Bluetooth adapter. Use it as an async
context manager:

```python
async with Central() as central:
    ...
```

On the way in, it waits for the adapter to be ready, and asks the user for
permission if the platform needs it. On the way out, it stops every scan and
disconnects every connection. `central.connections` lists the open
connections.

`Central()` picks the backend for the platform it's running on. To choose one
yourself, or set its options, pass `backend=` (see
[Backend options](#backend-options)).

### Scanning

`central.scan()` reports advertisements as they arrive:

```python
async with central.scan(timeout=10) as scanner:
    async for adv in scanner:
        print(adv.identifier, adv.name, adv.rssi)
```

The loop ends when `timeout` passes. With no timeout, it runs until you break
out of it. Leaving the `async with` block always stops the scan.

If Bluetooth is turned off, the loop raises `AdapterUnavailable`. The scan
doesn't resume when Bluetooth comes back on, so start a new one then.

Every advertising packet is reported, so expect to see each peripheral many
times. Pass `service_uuids=` to see only peripherals advertising one of those
services. Several scans can run at once, each with its own options, and each
sees only what it asked for.

To see what's nearby, `central.discover()` scans for a while (5 seconds by
default) and returns the latest advertisement from each peripheral, keyed by
identifier:

```python
peripherals = await central.discover(timeout=5)
for identifier, adv in peripherals.items():
    print(identifier, adv.name)
```

Each `Advertisement` has:

| Attribute | What it holds |
|---|---|
| `identifier` | How the platform addresses the peripheral (see below) |
| `name` | The advertised name, or `None` |
| `rssi` | Signal strength in dBm |
| `service_uuids` | Advertised service UUIDs |
| `manufacturer_data` | A dict of company ID to `bytes` |
| `service_data` | A dict of service UUID to `bytes` |
| `tx_power` | Advertised transmit power, or `None` |
| `connectable` | Whether the peripheral accepts connections, if known |
| `native` | What the platform reported, for anything caerulea doesn't decode. Its type depends on the backend |

On Android, Linux and Windows, `identifier` is the peripheral's MAC address. On
Apple platforms, which hide MAC addresses, it's a UUID that CoreBluetooth
assigns, and it's different on every computer.

#### Passive scanning

`scan()`, `discover()` and `find()` take `passive=True` to listen without
sending scan requests. Peripherals can't tell they've been seen, but their scan
responses, which often carry the name, don't arrive. Platforms differ:

- CoreBluetooth can't scan passively, and raises `BluetoothError`.
- BlueZ only scans passively for advertisements that match a pattern you give
  it (see [Backend options](#backend-options)).
- Android 16 QPR2 (API 36.1) and later scan passively. Earlier versions report
  only what other apps' scans find.

If one scan is passive and another isn't, the adapter scans actively for both.

### Finding a peripheral

`central.find()` scans until it sees an advertisement that matches every
criterion you give, and returns it:

```python
sensor = await central.find(name="My Sensor")
sensor = await central.find(identifier="AA:BB:CC:DD:EE:FF")
sensor = await central.find(service_uuid=0x180F)
sensor = await central.find(match=lambda adv: 0x0059 in adv.manufacturer_data)
```

`name` must match exactly, while `identifier` ignores case. `find()` gives up
after 10 seconds by default and raises `DeviceNotFound`. Pass `timeout=` to
change that, or `timeout=None` to wait forever.

### Connecting

`central.connect()` takes an `Advertisement` or an identifier, connects, and
discovers the peripheral's GATT table before it returns:

```python
async with await central.connect(sensor) as conn:
    print(f"Connected to {conn.name}, ATT MTU {conn.mtu}")
```

Leaving the block disconnects.

Linux, Windows and Apple platforms can only connect to a peripheral they've
seen advertising. If you pass an identifier the OS doesn't know yet,
`connect()` scans for it first.

Connecting gives up after 15 seconds by default, including any scanning and
pairing, and raises `TimeoutError`.

To discover only some services, which is quicker on Windows and Apple
platforms, name them. `conn.services` then holds only those the peripheral
has:

```python
conn = await central.connect(sensor, services=[0x180F, 0x180A])
```

To pair as you connect, pass `pair=True` (see [Pairing](#pairing)).

A peripheral that's already connected, through your app or any other, may not
be advertising. `central.connected_peripherals()` lists the peripherals the OS
has connected, as `Advertisement`s with only `identifier` and `name` filled in.
You can pass one to `connect()`:

```python
for peripheral in await central.connected_peripherals():
    print(peripheral.identifier, peripheral.name)
```

Pass `service_uuids=` to list only those with one of those services. That can
be slow on Windows and Android, which may have to look up each peripheral's
services. On Android, that means connecting to each one.

### The GATT table

`conn.services` lists the peripheral's services. Each `Service` has
`characteristics`, and each `Characteristic` has `descriptors` and
`properties`:

```python
for service in conn.services:
    print(service.uuid)
    for char in service.characteristics:
        print(" ", char.uuid, char.properties.describe())
```

To look something up by UUID:

```python
battery = conn.service(0x180F)
level = conn.characteristic(0x2A19)
level = conn.characteristic(0x2A19, service=0x180F)
user_description = level.descriptor(0x2901)
```

`properties` is a `Properties` flag, so you can test it with `in`:

```python
if Properties.NOTIFY in char.properties:
    ...
```

Every service, characteristic and descriptor also has a `handle`, which is
unique within the connection. `service_by_handle()`,
`characteristic_by_handle()` and `descriptor_by_handle()` look them up by it.
On Linux and Windows, a handle is the peripheral's ATT handle. CoreBluetooth
hides ATT handles, and Android only exposes its own IDs, so on those platforms
caerulea numbers them itself. There, take handles from the objects in
`conn.services` instead of hard-coding them.

Each object's `native` attribute holds the platform's own object for it.

### Reading and writing

Every method that works on a characteristic takes either a `Characteristic` or
its UUID:

```python
value = await conn.read(0x2A19)
await conn.write(char, b"\x01\x02")
```

A number there is always a UUID, never a handle.

`write()` uses a write request (which the peripheral acknowledges) if the
characteristic supports one, and a write command (which it doesn't) otherwise.
Pass `response=True` or `response=False` to choose. A write command carries at
most `conn.mtu - 3` bytes.

`read(cached=True)` returns the OS's own copy of the value, without asking the
peripheral. That's usually the last value read or notified, through any app.
Where the OS has no copy, it reads from the peripheral after all.

Descriptors have their own methods, which take a `Descriptor`:

```python
text = await conn.read_descriptor(char.descriptor(0x2901))
await conn.write_descriptor(descriptor, b"\x00")
```

Every operation gives up after 10 seconds by default and raises
`TimeoutError`. Pass `timeout=` to change that.

You can start several operations at once. caerulea queues them and runs them
one at a time:

```python
values = await asyncio.gather(conn.read(MODEL), conn.read(SERIAL))
```

### Notifications

`conn.subscribe()` turns on notifications, or indications if that's all the
characteristic supports, and gives you each value as `bytes`:

```python
async with conn.subscribe(HEART_RATE) as readings:
    async for data in readings:
        print(data.hex(" "))
```

The loop ends when the connection closes. Leaving the block turns
notifications off again.

Turning notifications on gives up after 10 seconds by default, and raises
`TimeoutError`. Pass `timeout=` to change that, or `timeout=None` to wait as
long as it takes.

To wait for one value, use `get()`. It raises `TimeoutError` if nothing
arrives in time, and `NotConnected` once the connection has closed and you've
read everything that arrived before it did:

```python
data = await readings.get(timeout=5)
```

Several subscriptions to one characteristic each get every value.

On Apple platforms, CoreBluetooth reports read results and notifications the
same way. While a read of a characteristic is in flight, the first value from
it is taken as the read's result, even if it was a notification. If you can
tell the two apart by their contents, pass `is_notification=`, a function that
takes the value and returns `True` for a notification. Other platforms tell
them apart themselves.

### Pairing

Some peripherals hide services, or refuse to read or write some
characteristics, until they're paired. Pair as you connect, or once you're
connected:

```python
conn = await central.connect(sensor, pair=True)
await conn.pair()
```

Neither does anything if the peripheral is already paired. Both raise
`PairingFailed` if pairing fails or is refused. `pair()` gives up after 60
seconds by default.

If pairing needs the user, the OS asks them: Android shows its own dialog, and
on Linux the desktop's Bluetooth agent asks for any passkey. Windows only
supports pairing that needs no input ("Just Works").

`conn.unpair()` removes the pairing and disconnects, on Linux and Windows.
Android only lets the user remove a pairing, in Bluetooth settings, so
`unpair()` raises `NotImplementedError` there.

Apple platforms have no pairing call. They pair when they need to, the first
time an encrypted characteristic is read or written. There, `pair()` and
`unpair()` raise `NotImplementedError`, and `connect()` ignores `pair=True`.
Subscribing can be that first time, so give `subscribe()` a `timeout=` long
enough for the user to answer the OS's pairing prompt.

A peripheral that's reset usually forgets its pairings, while this device keeps
its side of them. On Apple platforms and Android, caerulea then raises
`BondLost`, a kind of `PairingFailed`, from `connect()` or the operation that
ran into it. If the connection drops, `conn.disconnect_error` holds it. Remove
the pairing in this device's Bluetooth settings, if it's still listed there,
then pair again. Linux and Windows don't say why, so there you get some other
error, such as `ConnectionFailed`.

### Disconnections

Peripherals go out of range, run out of battery, and turn themselves off.
When a connection drops:

- `conn.is_connected` becomes `False`.
- `await conn.wait_disconnected()` returns.
- Every subscription's loop ends.
- Any operation in flight, and any you start later, raises `NotConnected`.
- `conn.disconnect_error` holds the reason. It's `None` if you disconnected.

### UUIDs

Anywhere caerulea takes a UUID, you can pass:

- a 16- or 32-bit number assigned by the Bluetooth SIG: `0x2A19`
- the same number as a string: `"2a19"` or `"0x2A19"`
- a full UUID string: `"6e400001-b5a3-f393-e0a9-e50e24dcca9e"`
- a `uuid.UUID`

Every UUID caerulea gives back is a full `uuid.UUID`. These helpers convert
between forms:

```python
>>> from caerulea import describe_uuid, format_uuid, normalize_uuid, short_uuid
>>> normalize_uuid(0x2A19)
UUID('00002a19-0000-1000-8000-00805f9b34fb')
>>> short_uuid("00002a19-0000-1000-8000-00805f9b34fb")
10777
>>> format_uuid(0x2A19)
'0x2a19'
>>> describe_uuid(0x2A19)
'0x2a19 (Battery Level)'
```

### Errors

Every Bluetooth failure raises a subclass of `BluetoothError`:

| Exception | Raised when |
|---|---|
| `AdapterUnavailable` | There's no usable adapter: none present, unsupported, or turned off |
| `PermissionDenied` | The OS or the user refused access to Bluetooth |
| `DeviceNotFound` | A scan saw nothing matching before its timeout |
| `ConnectionFailed` | The connection attempt was refused, or dropped before it was usable |
| `PairingFailed` | Pairing failed, or was refused or cancelled |
| `BondLost` | The peripheral no longer has the pairing this device kept, as after a reset. It's also a `PairingFailed` |
| `NotConnected` | The connection is closed. `__cause__` holds the reason, if there is one |
| `GattError` | The peripheral or the OS refused a GATT operation. `status` holds the reason code, if there is one |
| `AttributeNotFound` | No service, characteristic or descriptor had the UUID or handle, or more than one had the UUID. It's also a `LookupError` |

Timeouts raise the built-in `TimeoutError`, which is not a `BluetoothError`.
To handle every failure, catch both:

```python
try:
    value = await conn.read(char)
except (BluetoothError, TimeoutError) as exc:
    print(f"Couldn't read it: {exc}")
```

When the platform says which ATT error the peripheral sent, as Linux, Windows
and Apple platforms do, `GattError.status` is an `AttErrorCode`. Otherwise it's
a plain `int` in the platform's own numbering, and on Android it always is.
`AttErrorCode` is an `IntEnum`, so you can compare `status` with it either way:

```python
try:
    value = await conn.read(char)
except GattError as exc:
    if exc.status == AttErrorCode.INSUFFICIENT_AUTHENTICATION:
        print("Pair with the peripheral first.")
```

### Backend options

`Central()` picks the backend for the platform it's running on. To set a
backend's options, make it yourself and pass it to `Central`:

```python
from caerulea.backends.bluez import BlueZBackend

central = Central(backend=BlueZBackend(adapter="hci1"))
```

**`BlueZBackend`**, in `caerulea.backends.bluez`, takes:

- `adapter`: the adapter to use, such as `"hci1"`. By default, it's the first
  one BlueZ lists.
- `acquire_notify=True`: receive notifications through a socket instead of as
  D-Bus signals. That costs less at high notification rates, but some devices
  have trouble with it.
- `discovery_filter`: a `DiscoveryFilter`, which applies BlueZ's RSSI, path
  loss, name or address prefix, and discoverable filters to active scans.
- `or_patterns`: the patterns passive scans report advertisements for. Passive
  scans need at least one:

  ```python
  from caerulea.backends.bluez import BlueZBackend, OrPattern

  # Manufacturer data (AD type 0xFF) from Nordic Semiconductor (company ID 0x0059).
  backend = BlueZBackend(or_patterns=[OrPattern(0, 0xFF, b"\x59\x00")])
  ```

**`WinRTBackend`**, in `caerulea.backends.winrt`, takes:

- `cached_services=True`: let Windows answer service discovery from its cache,
  which is much quicker for a peripheral it has connected to before. Leave it
  off for a peripheral whose services can change, such as one you're
  developing.
- `address_type`: `"public"` or `"random"`, for a peripheral that Windows can't
  connect to without being told which kind of address it uses.

**`AndroidBackend`**, in `caerulea.backends.android`, takes:

- `request_permissions`: an async function that asks the user for the
  permissions it's given, and returns a dict of which were granted. Apps that
  don't use Toga need it.
- `context`: the Android `Context` to use. By default, it's the application
  context.

### Testing without hardware

`FakeBackend` is an in-memory backend with peripherals you script. Use it to
test code that talks to a peripheral:

```python
from caerulea import Central, Properties
from caerulea.backends.fake import FakeBackend, FakePeripheral


async def test_battery():
    sensor = FakePeripheral("AA:BB:CC:DD:EE:FF", name="My Sensor")
    battery = sensor.add_service(0x180F)
    battery.add_characteristic(0x2A19, Properties.READ | Properties.NOTIFY, b"\x64")

    async with Central(backend=FakeBackend([sensor])) as central:
        device = await central.find(name="My Sensor", timeout=1)
        async with await central.connect(device) as conn:
            assert await conn.read(0x2A19) == b"\x64"
            async with conn.subscribe(0x2A19) as levels:
                sensor.notify(0x2A19, b"\x63")
                assert await levels.get(timeout=1) == b"\x63"
```

A fake peripheral can also:

- answer writes, with `on_write=` on `add_characteristic()`, for
  command-and-response protocols
- compute values as they're read, with `on_read=`
- record every value written to it, in its characteristics' `writes` lists
- refuse to pair (`FakePeripheral(..., pairable=False)`), and report whether
  it's paired (`sensor.paired`)
- stop advertising (`sensor.advertising = False`) or drop its connections
  (`sensor.disconnect()`)

`FakeBackend(latency=...)` makes every operation take time, and
`unavailable="..."` and `permission_denied=True` make opening the adapter fail.
Like Android, the fake backend fails a GATT operation that starts while another
is in flight, so it catches code that gets around caerulea's queueing.

### Logging

caerulea logs to the `caerulea` logger. At `DEBUG` level, it logs every
operation and every notification:

```python
logging.getLogger("caerulea").setLevel(logging.DEBUG)
```

## Command-line tool

Installing caerulea also installs a `caerulea` command for exploring
peripherals. Run `caerulea <command> --help` for every option. Add `-v` before
the command to log every operation.

List advertising peripherals, printing each one when it first appears and when
what it advertises changes:

```console
$ caerulea scan
$ caerulea scan --timeout 30 --service 180f
$ caerulea scan --passive
```

Connect to a peripheral, and print its GATT table with every value it can
read:

```console
$ caerulea explore "My Sensor"
```

Print notifications as they arrive, from every characteristic that sends them
or just the ones you name:

```console
$ caerulea listen "My Sensor"
$ caerulea listen "My Sensor" 2a37 --reconnect --log readings.jsonl
```

`--reconnect` finds the peripheral and connects again whenever the connection
drops. `--log` appends each notification to a JSON Lines file.

Write bytes, given in hex, to a characteristic:

```console
$ caerulea write "My Sensor" 6e400002-b5a3-f393-e0a9-e50e24dcca9e "01 02 0a"
```

A peripheral can be named by its identifier, or by the start of its advertised
name. Matching on the start of the name helps with peripherals that add a
serial number to the end of it.

## Tips

- **Don't hard-code identifiers in code that runs on more than one platform.**
  A peripheral's identifier is a MAC address on most platforms, but a
  different UUID on every Apple computer. Find peripherals by name or service
  UUID instead.
- **Match on the start of a name** when a peripheral adds a serial number to
  it: `find(match=lambda adv: (adv.name or "").startswith("Sensor"))`.
- **If a scan can't find a peripheral, check whether it's already connected.**
  A connected peripheral may stop advertising. `connected_peripherals()` lists
  the ones the OS has connected, through any app.
- **Use `caerulea explore` first.** It shows you a peripheral's services,
  characteristics and values before you write any code.
- **Use `async with` for scans, connections and subscriptions.** It stops
  scans, turns notifications off and disconnects, even when an exception
  interrupts your code.
- **Pass a `service=`** when a peripheral has two characteristics with the same
  UUID in different services. Looking up a UUID that isn't unique raises
  `AttributeNotFound`.
- **Keep up with fast notifications.** Each subscription holds up to 1,024
  values you haven't read yet, and drops the oldest after that.
  `readings.dropped` counts what was lost. Pass `max_queued=` to `subscribe()`
  to hold more. Scans work the same way.
- **Reconnect in a loop** for long-running programs:

  ```python
  while True:
      device = await central.find(service_uuid=HEART_RATE_SERVICE, timeout=None)
      try:
          async with await central.connect(device) as conn:
              async with conn.subscribe(HEART_RATE) as readings:
                  async for data in readings:
                      handle(data)
      except (BluetoothError, TimeoutError) as exc:
          print(f"Lost the connection: {exc}")
  ```

## Development

Create a virtual environment, then install caerulea in editable mode with its
development tools:

```console
$ python -m pip install -U pip
$ python -m pip install --group dev -e .
$ pre-commit install
```

Run the test suite with tox:

```console
$ tox -m test
```

Every pull request needs a change note in the `changes` directory, named
`<PR number>.<type>.md`, where `<type>` is one of `feature`, `bugfix`,
`removal`, `doc` or `misc`.

### Releasing

1. Compile the change notes into `CHANGELOG.md`, and commit the result:

   ```console
   $ tox -e towncrier -- build --version <version>
   ```

2. Tag the release, and push the tag:

   ```console
   $ git tag v<version>
   $ git push origin v<version>
   ```

   CI builds and tests the package, uploads it to Test PyPI, and creates a draft
   GitHub release.

3. Publish the draft release on GitHub. This uploads the package to PyPI.
