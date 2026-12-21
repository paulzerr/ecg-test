"""Small, checked fixes to the pinned SimpleBLE Android backend."""


def patch_android_ble(source, upstream_text, write_source):
    base = "third_party/SimpleBLE/simpleble/src/backends/android/"

    def patch(name, replacements):
        text = upstream_text(base + name)
        for before, after in replacements:
            if text.count(before) != 1:
                raise RuntimeError(f"Unexpected pinned Android BLE source in {name}: {before[:80]}")
            text = text.replace(before, after)
        write_source(source / (base + name), text)

    patch("AdapterAndroid.h", [
        ("#include <memory>", "#include <memory>\n#include <mutex>"),
        ("Android::BluetoothScanner _btScanner = _btAdapter.getBluetoothLeScanner();",
         "std::unique_ptr<Android::BluetoothScanner> _btScanner;\n    std::mutex scan_mutex_;\n    std::atomic<int> scan_error_{0};"),
    ])
    patch("AdapterAndroid.cpp", [
        ("        if (!this->scanning_) {", "        std::unique_lock<std::mutex> guard(scan_mutex_);\n        if (!this->scanning_) {"),
        ("            SAFE_CALLBACK_CALL(this->_callback_on_scan_found, peripheral);",
         "            guard.unlock();\n            SAFE_CALLBACK_CALL(this->_callback_on_scan_found, peripheral);"),
        ("            SAFE_CALLBACK_CALL(this->_callback_on_scan_updated, peripheral);",
         "            guard.unlock();\n            SAFE_CALLBACK_CALL(this->_callback_on_scan_updated, peripheral);"),
        ("    });\n}\n\nAdapterAndroid::~", "    });\n    _btScanCallback.set_callback_onScanFailed([this](int error) { scan_error_ = error; });\n}\n\nAdapterAndroid::~"),
        ("    seen_peripherals_.clear();\n    scanning_ = true;\n    _btScanner.startScan(_btScanCallback);", """    if (!_btAdapter.isEnabled()) throw std::runtime_error("Bluetooth is off");
    _btScanner = std::make_unique<Android::BluetoothScanner>(_btAdapter.getBluetoothLeScanner());
    { std::lock_guard<std::mutex> guard(scan_mutex_); seen_peripherals_.clear(); }
    scan_error_ = 0;
    scanning_ = true;
    try { _btScanner->startScan(_btScanCallback); }
    catch (...) { scanning_ = false; _btScanner.reset(); throw; }"""),
        ("    _btScanner.stopScan(_btScanCallback);", "    if (_btScanner && _btAdapter.isEnabled()) _btScanner->stopScan(_btScanCallback);\n    _btScanner.reset();\n    if (!_btAdapter.isEnabled()) throw std::runtime_error(\"Bluetooth is off\");\n    if (scan_error_) throw std::runtime_error(\"Android Bluetooth scan failed, status \" + std::to_string(scan_error_.load()));"),
        ("SharedPtrVector<PeripheralBase> AdapterAndroid::scan_get_results() { return Util::values(seen_peripherals_); }", """SharedPtrVector<PeripheralBase> AdapterAndroid::scan_get_results() {
    if (!_btAdapter.isEnabled()) throw std::runtime_error("Bluetooth is off");
    if (scan_error_) throw std::runtime_error("Android Bluetooth scan failed, status " + std::to_string(scan_error_.load()));
    std::lock_guard<std::mutex> guard(scan_mutex_);
    return Util::values(seen_peripherals_);
}"""),
    ])
    patch("types/android/bluetooth/le/BluetoothScanner.cpp", [
        ("BluetoothScanner::BluetoothScanner(SimpleJNI::Object<SimpleJNI::GlobalRef, jobject> obj) : _obj(obj) {}",
         """BluetoothScanner::BluetoothScanner(SimpleJNI::Object<SimpleJNI::GlobalRef, jobject> obj) : _obj(obj) {
    if (!obj) throw std::runtime_error("Bluetooth scanner unavailable; Bluetooth may still be turning on");
}"""),
        ("    _obj.call_void_method(_method_startScan, callback.get());", "    callback.startScan(_obj.get());"),
    ])
    patch("PeripheralAndroid.cpp", [
        ('#include "PeripheralAndroid.h"', '#include "PeripheralAndroid.h"\n#include "types/android/bluetooth/BluetoothAdapter.h"'),
        ("    _gatt = _device.connectGatt(false, _btGattCallback);", "    _btGattCallback.connected = false;\n    _btGattCallback.services_discovered = false;\n    _services.clear();\n    _gatt = _device.connectGatt(false, _btGattCallback);"),
        ("        _services = _gatt.getServices();", "        _services = _gatt.getServices();\n        _btGattCallback.services_discovered = true;"),
        ('        throw SimpleBLE::Exception::OperationFailed("Failed to disconnect from device");\n    }',
         '        throw SimpleBLE::Exception::OperationFailed("Failed to disconnect from device");\n    }\n    _gatt.close();'),
        ("bool PeripheralAndroid::is_connected() { return _btGattCallback.connected && _btGattCallback.services_discovered; }", """bool PeripheralAndroid::is_connected() {
    if (!Android::BluetoothAdapter::getDefaultAdapter().isEnabled()) {
        _btGattCallback.connected = false;
        _btGattCallback.services_discovered = false;
    }
    return _btGattCallback.connected && _btGattCallback.services_discovered;
}"""),
    ])
    patch("bridge/ScanCallback.h", [
        ("    jobject get() const", "    void startScan(jobject scanner);\n    jobject get() const"),
        ("    static jmethodID _constructor;", "    static jmethodID _constructor;\n    static jmethodID _startScan;"),
        ("void set_callback_onScanFailed(std::function<void()> callback);", "void set_callback_onScanFailed(std::function<void(int)> callback);"),
        ("kvn::safe_callback<void()> _callback_onScanFailed;", "kvn::safe_callback<void(int)> _callback_onScanFailed;"),
    ])
    patch("bridge/ScanCallback.cpp", [
        ('#include "ScanCallback.h"', '#include "ScanCallback.h"\n#include "types/java/util/List.h"'),
        ("jmethodID ScanCallback::_constructor = nullptr;", "jmethodID ScanCallback::_constructor = nullptr;\njmethodID ScanCallback::_startScan = nullptr;"),
        ('{"<init>", "()V", &_constructor}', '{"startScan", "(Landroid/bluetooth/le/BluetoothLeScanner;)V", &_startScan},\n     {"<init>", "()V", &_constructor}'),
        ("ScanCallback::~ScanCallback()", "void ScanCallback::startScan(jobject scanner) { _obj.call_void_method(_startScan, scanner); }\n\nScanCallback::~ScanCallback()"),
        ("void ScanCallback::set_callback_onScanFailed(std::function<void()> callback)", "void ScanCallback::set_callback_onScanFailed(std::function<void(int)> callback)"),
        ('    __android_log_write(ANDROID_LOG_DEBUG, "SimpleBLE", "onScanFailedCallback");\n    // TODO: Implement',
         "    SAFE_CALLBACK_CALL(callback_opt.value()->_callback_onScanFailed, int(error_code));"),
        ('    __android_log_write(ANDROID_LOG_DEBUG, "SimpleBLE", "onBatchScanResultsCallback");\n    // TODO: Implement', """    Android::List list(results);
    auto iterator = list.iterator();
    while (iterator.hasNext()) {
        Android::ScanResult result(iterator.next());
        SAFE_CALLBACK_CALL(callback_opt.value()->_callback_onScanResult, result);
    }"""),
    ])

    # Android suspends unfiltered discovery with the screen off. The app supplies
    # its exact selected target; other callers retain the original scan behavior.
    java = "third_party/SimpleBLE/simpledroidbridge/src/main/java/org/simpleble/android/bridge/ScanCallback.java"
    text = upstream_text(java)
    text = text.replace("    public ScanCallback() {}", """    private static volatile android.bluetooth.le.ScanFilter target;

    public static void setScanTarget(String name, String address) {
        android.bluetooth.le.ScanFilter.Builder filter = new android.bluetooth.le.ScanFilter.Builder();
        if (address != null) filter.setDeviceAddress(address);
        else if (name != null) filter.setDeviceName(name);
        target = name == null && address == null ? null : filter.build();
    }

    public void startScan(android.bluetooth.le.BluetoothLeScanner scanner) {
        android.bluetooth.le.ScanFilter filter = target;
        if (filter == null) scanner.startScan(this);
        else scanner.startScan(java.util.Collections.singletonList(filter),
            new android.bluetooth.le.ScanSettings.Builder()
                .setScanMode(android.bluetooth.le.ScanSettings.SCAN_MODE_LOW_LATENCY).build(), this);
    }

    public ScanCallback() {}""")
    write_source(source / java, text)

    # A completed Android operation can still have failed. Preserve its status
    # and reject it on the waiting thread instead of accepting cached values.
    header = upstream_text(base + "bridge/BluetoothGattCallback.h")
    cpp = upstream_text(base + "bridge/BluetoothGattCallback.cpp")
    header = header.replace("        bool flag = false;", "        bool flag = false;\n        int status = 0;")
    for kind in ("characteristicWrite", "characteristicRead", "descriptorWrite", "descriptorRead"):
        marker = f"clear_flag_{kind}Pending("
        start = header.index(marker)
        end = header.index(");", start)
        header = header[:end] + ", int status" + header[end:]
        start = cpp.index("void BluetoothGattCallback::" + marker)
        end = cpp.index(") {", start)
        cpp = cpp[:end] + ", int status" + cpp[end:]
        body_end = cpp.index("\n}", start)
        body = cpp[start:body_end].replace("        flag_data.flag = false;", "        flag_data.flag = false;\n        flag_data.status = status;")
        cpp = cpp[:start] + body + cpp[body_end:]
        call = f"obj->clear_flag_{kind}Pending("
        start = cpp.index(call)
        end = cpp.index(");", start)
        cpp = cpp[:end] + ", status" + cpp[end:]
        wait = cpp.index("BluetoothGattCallback::wait_flag_" + kind + "Pending(")
        end = cpp.index("\n}", wait)
        body = cpp[wait:end]
        insertion = body.index("\n    if (flag_data.flag)")
        body = body[:insertion] + f'''
    if (!flag_data.flag && flag_data.status != 0)
        throw std::runtime_error("Android GATT {kind} failed, status " + std::to_string(flag_data.status));
''' + body[insertion:]
        cpp = cpp[:wait] + body + cpp[end:]
    header = header.replace("    bool connected;", "    std::atomic<bool> connected;").replace(
        "    bool services_discovered;", "    std::atomic<bool> services_discovered;")
    cpp = cpp.replace("const bool connected = new_state == 2;", "const bool connected = status == 0 && new_state == 2;")
    cpp = cpp.replace("    obj->connected = connected;", "    obj->connected = connected;\n    if (!connected) obj->services_discovered = false;")
    cpp = cpp.replace("    obj->services_discovered = true;", "    if (status != 0) { obj->services_discovered = false; return; }")
    write_source(source / (base + "bridge/BluetoothGattCallback.h"), header)
    write_source(source / (base + "bridge/BluetoothGattCallback.cpp"), cpp)
