"""Java subclasses used by the Android backend.

`BluetoothGattCallback`, `ScanCallback` and `BroadcastReceiver` are abstract
classes, which Chaquopy's `dynamic_proxy` can't extend, so these are static proxies that
Chaquopy generates when the app is built. Enable them by adding this to the
app's Briefcase configuration (the same mechanism Toga uses for its WebView):

    build_gradle_extra_content = '''
    chaquopy.defaultConfig.staticProxy("caerulea.backends.android_proxies")
    '''

Chaquopy's generator reads this file's source, so it must contain only
top-level imports and proxy classes. Each method forwards to a plain Python
handler in `android.py`, which does the work and never raises. Android calls
the callback methods on Binder threads, and `onReceive` on the main thread.

The overrides are the original (pre-API 33) callback signatures. On API 33
and later, Android's default implementations of the newer overloads call
these, so one set of overrides covers every version.
"""

from android.bluetooth import (
    BluetoothGatt,
    BluetoothGattCallback,
    BluetoothGattCharacteristic,
    BluetoothGattDescriptor,
)
from android.bluetooth.le import ScanCallback, ScanResult
from android.content import BroadcastReceiver, Context, Intent
from java import Override, jint, jvoid, static_proxy
from java.util import List


class CaeruleaGattCallback(static_proxy(BluetoothGattCallback)):
    def __init__(self, handler):
        self.handler = handler
        super().__init__()

    @Override(jvoid, [BluetoothGatt, jint, jint])
    def onConnectionStateChange(self, gatt, status, newState):
        self.handler.connection_state_changed(status, newState)

    @Override(jvoid, [BluetoothGatt, jint])
    def onServicesDiscovered(self, gatt, status):
        self.handler.services_discovered(status)

    @Override(jvoid, [BluetoothGatt, BluetoothGattCharacteristic, jint])
    def onCharacteristicRead(self, gatt, characteristic, status):
        self.handler.characteristic_read(characteristic, status)

    @Override(jvoid, [BluetoothGatt, BluetoothGattCharacteristic, jint])
    def onCharacteristicWrite(self, gatt, characteristic, status):
        self.handler.characteristic_written(characteristic, status)

    @Override(jvoid, [BluetoothGatt, BluetoothGattCharacteristic])
    def onCharacteristicChanged(self, gatt, characteristic):
        self.handler.characteristic_changed(characteristic)

    @Override(jvoid, [BluetoothGatt, BluetoothGattDescriptor, jint])
    def onDescriptorRead(self, gatt, descriptor, status):
        self.handler.descriptor_read(descriptor, status)

    @Override(jvoid, [BluetoothGatt, BluetoothGattDescriptor, jint])
    def onDescriptorWrite(self, gatt, descriptor, status):
        self.handler.descriptor_written(descriptor, status)

    @Override(jvoid, [BluetoothGatt, jint, jint])
    def onMtuChanged(self, gatt, mtu, status):
        self.handler.mtu_changed(mtu, status)


class CaeruleaScanCallback(static_proxy(ScanCallback)):
    def __init__(self, handler):
        self.handler = handler
        super().__init__()

    @Override(jvoid, [jint, ScanResult])
    def onScanResult(self, callbackType, result):
        self.handler.scan_result(result)

    @Override(jvoid, [List])
    def onBatchScanResults(self, results):
        # Chaquopy doesn't make Java collections iterable.
        for i in range(results.size()):
            self.handler.scan_result(results.get(i))

    @Override(jvoid, [jint])
    def onScanFailed(self, errorCode):
        self.handler.scan_failed(errorCode)


class CaeruleaBondReceiver(static_proxy(BroadcastReceiver)):
    def __init__(self, handler):
        self.handler = handler
        super().__init__()

    @Override(jvoid, [Context, Intent])
    def onReceive(self, context, intent):
        self.handler.bond_state_changed(intent)


class CaeruleaAdapterStateReceiver(static_proxy(BroadcastReceiver)):
    def __init__(self, handler):
        self.handler = handler
        super().__init__()

    @Override(jvoid, [Context, Intent])
    def onReceive(self, context, intent):
        self.handler.adapter_state_changed(intent)
