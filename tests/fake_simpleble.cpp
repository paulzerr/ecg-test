// Test-only C ABI transport. It never uses Bluetooth or any external device.
#include "simplecble/types.h"
#include <atomic>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>
#include <thread>
#include <vector>
using Callback = void (*) (simpleble_peripheral_t,simpleble_uuid_t,simpleble_uuid_t,const uint8_t *,size_t,void *);
std::atomic<bool> scanning {false};
struct Device
{
    std::atomic<bool> connected {false}, active {false}, ecg {false}, acc {false};
    Callback callback = nullptr;
    void *context = nullptr;
    std::atomic<uint8_t> ecg_ref {0}, acc_ref {0};
    std::thread thread;
};
std::string mode () { const char *s = std::getenv ("GSP_TEST_MODE"); return s ? s : "good"; }
void bytes (std::vector<uint8_t> &out, uint64_t value, int width)
{ for (int i = 0; i < width; ++i) out.push_back (uint8_t (value >> (i*8))); }
void send (Device *d, const std::vector<uint8_t> &packet)
{ if (d->active && d->callback) d->callback (d,{}, {},packet.data (),packet.size (),d->context); }
void produce (Device *d)
{
    uint32_t n = 0;
    while (d->active && d->connected)
    {
        if (d->ecg)
        {
            std::vector<uint8_t> out = {2,d->ecg_ref.load ()}; bytes (out,1000 + (n*125)/4,4);
            for (int i = 0; i < 16; ++i) bytes (out,uint32_t (int (n*16+i)-1024),4);
            if (mode () == "malformed" && n == 4) out.push_back (0);
            if (mode () == "fragmented")
            {
                send (d,{out.begin (),out.begin ()+21});
                std::vector<uint8_t> part = {3,d->ecg_ref.load ()}; part.insert (part.end (),out.begin ()+21,out.end ()); send (d,part);
            }
            else send (d,out);
        }
        if (d->acc && mode () != "silentacc" && mode () != "managedfirststream")
        {
            std::vector<uint8_t> out = {2,d->acc_ref.load ()}; bytes (out,1000+n*80,4);
            for (int i = 0; i < 24; ++i) bytes (out,(i%3 == 0 ? 0x80000000u : i%3 == 1 ? 0x7fc01234u : 0x3f123456u),4);
            send (d,out);
        }
        if (mode () == "disconnect" && n == 40) { d->connected = false; break; }
        ++n;
        if (mode () != "flood") std::this_thread::sleep_for (std::chrono::milliseconds (10));
    }
}
extern "C"
{
const char *gsp_simpleble_last_error () { return "org.bluez.Error.Failed: fixture connection rejected"; }
bool simpleble_adapter_is_bluetooth_enabled () { return mode () != "powered_off"; }
size_t simpleble_adapter_get_count () { return 1; }
simpleble_adapter_t simpleble_adapter_get_handle (size_t) { return reinterpret_cast<void *> (1); }
void simpleble_adapter_release_handle (simpleble_adapter_t) {}
simpleble_err_t simpleble_adapter_scan_for (simpleble_adapter_t,int)
{ std::this_thread::sleep_for (std::chrono::milliseconds (10)); return SIMPLEBLE_SUCCESS; }
simpleble_err_t simpleble_adapter_scan_start (simpleble_adapter_t) { scanning = true; return SIMPLEBLE_SUCCESS; }
simpleble_err_t simpleble_adapter_scan_stop (simpleble_adapter_t) { scanning = false; return SIMPLEBLE_SUCCESS; }
size_t simpleble_adapter_scan_get_results_count (simpleble_adapter_t)
{
    // The upstream backend does not synchronize its live result map.
    if (scanning) std::abort ();
    return mode () == "absent" ? 0 : 1;
}
simpleble_peripheral_t simpleble_adapter_scan_get_results_handle (simpleble_adapter_t,size_t) { return new Device; }
char *simpleble_peripheral_identifier (simpleble_peripheral_t)
{ return ::strdup (mode () == "serial_prefix" ? "Movesense fixture-extra" : "Movesense fixture"); }
char *simpleble_peripheral_address (simpleble_peripheral_t) { return ::strdup ("00:11:22:33:44:55"); }
void simpleble_free (void *p) { std::free (p); }
simpleble_err_t simpleble_peripheral_connect (simpleble_peripheral_t p)
{
    if (mode () == "connect_fail") return SIMPLEBLE_FAILURE;
    if (mode () == "cancel_connect") std::this_thread::sleep_for (std::chrono::milliseconds (100));
    static_cast<Device *> (p)->connected = true; return SIMPLEBLE_SUCCESS;
}
simpleble_err_t simpleble_peripheral_is_connected (simpleble_peripheral_t p,bool *value)
{ *value = mode () == "already_connected" || static_cast<Device *> (p)->connected; return SIMPLEBLE_SUCCESS; }
simpleble_err_t simpleble_peripheral_read_descriptor (simpleble_peripheral_t,simpleble_uuid_t,
    simpleble_uuid_t,simpleble_uuid_t,uint8_t **data,size_t *size)
{
    if (mode () == "cccd_fail") return SIMPLEBLE_FAILURE;
    *size = 2; *data = static_cast<uint8_t *> (std::calloc (2,1)); return SIMPLEBLE_SUCCESS;
}
simpleble_err_t simpleble_peripheral_notify (simpleble_peripheral_t p,simpleble_uuid_t,simpleble_uuid_t,Callback cb,void *context)
{
    auto d = static_cast<Device *> (p); d->callback = cb; d->context = context; d->active = true;
    d->thread = std::thread (produce,d); return SIMPLEBLE_SUCCESS;
}
simpleble_err_t simpleble_peripheral_unsubscribe (simpleble_peripheral_t p,simpleble_uuid_t,simpleble_uuid_t)
{
    auto d = static_cast<Device *> (p); d->active = false;
    if (d->thread.joinable ()) d->thread.join ();
    // Exercise a callback racing unsubscribe: the retired connection token must fence it.
    std::vector<uint8_t> stale = {2,99,0};
    if (d->callback) d->callback (p,{}, {},stale.data (),stale.size (),d->context);
    return SIMPLEBLE_SUCCESS;
}
simpleble_err_t simpleble_peripheral_disconnect (simpleble_peripheral_t p)
{
    if (mode () == "disconnect_fail") return SIMPLEBLE_FAILURE;
    static_cast<Device *> (p)->connected = false; return SIMPLEBLE_SUCCESS;
}
void simpleble_peripheral_release_handle (simpleble_peripheral_t p)
{ auto d = static_cast<Device *> (p); d->active = false; if (d->thread.joinable ()) d->thread.join (); delete d; }
simpleble_err_t simpleble_peripheral_write_request (simpleble_peripheral_t p,simpleble_uuid_t,simpleble_uuid_t,
    uint8_t *raw,size_t size)
{
    auto d = static_cast<Device *> (p);
    if (const char *path = std::getenv ("GSP_TEST_COMMAND_LOG"))
    {
        std::ofstream file (path,std::ios::app);
        for (size_t i = 0; i < size; ++i) { char hex[3]; std::snprintf (hex,3,"%02x",raw[i]); file << hex; } file << '\n';
    }
    if (mode () == "write_fail") return SIMPLEBLE_FAILURE;
    uint8_t code = raw[0], ref = raw[1]; std::string path (raw+2,raw+size);
    if (mode () == "cancel_capability" && code == 4 && path == "/Meas/ECG/Info")
        std::this_thread::sleep_for (std::chrono::milliseconds (100));
    if (code == 2)
    {
        if (ref == d->ecg_ref) d->ecg = false;
        if (ref == d->acc_ref) d->acc = false;
        return SIMPLEBLE_SUCCESS; // Default Firmware sends no UNSUBSCRIBE ack.
    }
    if (code == 1 && mode () == "managedcancel")
        std::this_thread::sleep_for (std::chrono::milliseconds (60));
    std::vector<uint8_t> response = {1,ref};
    if (!code)
    {
        std::vector<std::string> fields = {mode () == "wrong_identity" ? "other" : "fixture","Movesense","DFU","Default Firmware","1.0.1"};
        response.push_back (1);
        for (const auto &field : fields) { response.insert (response.end (),field.begin (),field.end ()); response.push_back (0); }
    }
    else
    {
        bytes (response,mode () == "status429" ? 429 : (mode () == "acc_start_fail" && path == "/Meas/Acc/104") ? 507 : 200,2);
        if (code == 4 && path == "/Meas/ECG/Info") { response.insert (response.end (),{1,0,2,16,0,0}); }
        else if (code == 4 && path == "/Meas/Acc/Info") { response.insert (response.end (),{1,104,0}); }
        else if (code == 4 && path == "/Meas/ECG/Config") { response.insert (response.end (),{40,0,0,0,0,63}); }
        else if (code == 4 && path == "/Meas/Acc/Config") response.push_back (8);
        else if (code == 1 && path == "/Meas/ECG/512") { d->ecg_ref = ref; d->ecg = true; }
        else if (code == 1 && path == "/Meas/Acc/104" && mode () != "acc_start_fail") { d->acc_ref = ref; d->acc = true; }
    }
    send (d,response); return SIMPLEBLE_SUCCESS;
}
}
