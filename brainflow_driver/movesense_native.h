#pragma once
#include "checked_board.h"
#include "gsp_protocol.h"
#include "gsp_diagnostics.h"
#include "third_party/picosha2.h"
#include <atomic>
#include <algorithm>
#include <cctype>
#include <cmath>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <deque>
#include <fstream>
#include <iostream>
#include <memory>
#include <thread>

class MovesenseNativeBoard : public CheckedBoard
{
    struct TransportError : std::runtime_error { using std::runtime_error::runtime_error; };
    struct Token
    {
        MovesenseNativeBoard *owner;
        uint32_t generation;
        std::atomic<bool> active;
        Token (MovesenseNativeBoard *p, uint32_t g) : owner (p), generation (g), active (true) {}
    };
    std::mutex state_mutex;
    std::condition_variable changed;
    std::atomic<bool> running {false};
    bool managed_connection = false, measuring = false, measurement_requested = false;
    std::array<uint8_t,2> subscriptions {};
    uint32_t ecg_count = 0;
    size_t stop_incomplete_fragments = 0;
    std::thread worker;
    simpleble_adapter_t adapter = nullptr;
    simpleble_peripheral_t peripheral = nullptr;
    std::vector<std::unique_ptr<Token>> tokens;
    Token *token = nullptr;
    bool notified = false, connection_attempted = false;
    movesense_gsp::Decoder decoder;
    std::deque<movesense_gsp::Batch> queue;
    std::array<uint64_t,2> received {}, admitted {}, source_batches {}, rejected {}, last_ns {};
    std::array<uint64_t,2> timing_warnings {}, previous_counts {}, previous_anchors {};
    std::array<picosha2::hash256_one_by_one,2> digests;
    uint64_t high_water = 0, fenced = 0;
    uint32_t generation = 0;
    int ecg_rate = 512, acc_rate = 104, adapter_index = 0;
    size_t queue_limit = 8192;
    double stall_seconds = 10, scan_seconds = 20;
    std::string evidence_folder, pinned_serial, state = "stopped", error, callback_error;
    std::string diagnostics_path;
    std::unique_ptr<GspDiagnostics> diagnostics;
    json identity = json::object (), capabilities = json::object ();
    json segments = json::array (), attempts = json::array ();
    uint8_t reference = 0, pending_ref = 0;
    bool reply_ready = false;
    std::vector<uint8_t> reply;
    uint64_t segment_started_ns = 0;

    static uint64_t mono ()
    {
        return std::chrono::duration_cast<std::chrono::nanoseconds> (
            std::chrono::steady_clock::now ().time_since_epoch ()).count ();
    }
    static uint64_t utc ()
    {
        return std::chrono::duration_cast<std::chrono::nanoseconds> (
            std::chrono::system_clock::now ().time_since_epoch ()).count ();
    }
    static simpleble_uuid_t uuid (const char *text)
    {
        simpleble_uuid_t out {};
        std::strncpy (out.value, text, sizeof (out.value) - 1);
        return out;
    }
    static simpleble_uuid_t service () { return uuid ("34802252-7185-4d5d-b431-630e7050e8f0"); }
    static simpleble_uuid_t command_uuid () { return uuid ("34800001-7185-4d5d-b431-630e7050e8f0"); }
    static simpleble_uuid_t notify_uuid () { return uuid ("34800002-7185-4d5d-b431-630e7050e8f0"); }
    std::string transport_error (const char *operation)
    {
        const char *detail = gsp_simpleble_last_error ();
        return std::string (operation) + (detail && *detail ? ": " + std::string (detail) : "");
    }
    static void notification (simpleble_peripheral_t, simpleble_uuid_t, simpleble_uuid_t,
        const uint8_t *data, size_t size, void *context)
    {
        Token *t = static_cast<Token *> (context);
        if (t->active.load ()) t->owner->notify (t, data, size);
    }
    json counters (const std::array<uint64_t,2> &values) const
    {
        json out = {{"ecg",values[0]}};
        if (acc_rate) out["acc"] = values[1];
        return out;
    }
    json accepted () const
    {
        json out;
        for (int i = 0; i < (acc_rate ? 2 : 1); ++i)
        {
            auto digest = digests[i]; digest.finish ();
            out[i ? "acc" : "ecg"] = {{"samples",admitted[i]}, {"batches",source_batches[i]},
                {"sha256",picosha2::get_hash_hex_string (digest)}};
        }
        return out;
    }
    void save (const std::string &name, const json &value)
    {
        std::string target = evidence_folder + "/" + name + "-" + std::to_string (generation) + "-" + std::to_string (utc ()) + ".json";
        std::string temporary = target + ".partial";
        { std::ofstream file (temporary); file << value.dump (2) << '\n'; file.close ();
          if (!file) throw std::runtime_error ("Could not save original device state"); }
        if (std::rename (temporary.c_str (), target.c_str ()))
            throw std::runtime_error ("Could not publish original device state");
        std::cout << "Saved " << target << "; planned changes: " << value.value ("planned",json ()).dump () << std::endl;
    }
    void notify (Token *t, const uint8_t *data, size_t size)
    {
        uint64_t receipt_mono = mono (), receipt_utc = utc ();
        std::lock_guard<std::mutex> guard (state_mutex);
        if (diagnostics) diagnostics->emit ("notification",receipt_mono,receipt_utc,data,size);
        if (!running || !t->active || t->generation != generation) { ++fenced; return; }
        try
        {
            if (size < 2) throw std::runtime_error ("Short GSP packet");
            if (data[0] == 1)
            {
                if (data[1] != pending_ref || reply_ready)
                    throw std::runtime_error ("Unmatched GSP response");
                reply.assign (data + 2, data + size); reply_ready = true;
            }
            else
            {
                if (!measuring || (data[1] != subscriptions[0] && data[1] != subscriptions[1]))
                { ++fenced; return; }
                movesense_gsp::Batch batch;
                if (decoder.feed (std::vector<uint8_t> (data,data+size),receipt_mono,receipt_utc,generation,batch))
                {
                    size_t key = batch.preset;
                    received[key] += batch.count;
                    if (previous_counts[key])
                    {
                        int64_t delta = int64_t (batch.device_ms) - int64_t (previous_anchors[key]);
                        if (previous_anchors[key] > 0xf0000000 && batch.device_ms < 0x0fffffff) delta += int64_t (1) << 32;
                        double expected = previous_counts[key] * 1000.0 / (key ? acc_rate : ecg_rate);
                        if (delta <= 0 || std::abs (delta - expected) > std::max (2.0,expected * .2)) ++timing_warnings[key];
                    }
                    previous_anchors[key] = batch.device_ms; previous_counts[key] = batch.count;
                    if (queue.size () >= queue_limit)
                    {
                        rejected[key] += batch.count;
                        throw std::runtime_error ("Native intake queue exhausted: software loss");
                    }
                    batch.index = admitted[key]; batch.batch_index = source_batches[key];
                    auto fingerprint = movesense_gsp::fingerprint (batch);
                    digests[key].process (fingerprint.begin (),fingerprint.end ());
                    admitted[key] += batch.count; ++source_batches[key]; last_ns[key] = receipt_mono;
                    queue.push_back (std::move (batch)); high_water = std::max<uint64_t> (high_water,queue.size ());
                }
            }
        }
        catch (const std::exception &failure) { callback_error = failure.what (); }
        changed.notify_all ();
    }
    std::vector<uint8_t> command (uint8_t code, const std::string &path = "")
    {
        std::vector<uint8_t> packet;
        {
            std::lock_guard<std::mutex> guard (state_mutex);
            if (!running) throw TransportError ("Stop requested");
            if (reference >= 250) throw std::runtime_error ("GSP reference budget exhausted");
            pending_ref = ++reference; reply_ready = false; reply.clear ();
            packet = {code,reference}; packet.insert (packet.end (),path.begin (),path.end ());
            if (diagnostics) diagnostics->emit ("command",mono (),utc (),packet.data (),packet.size ());
        }
        if (simpleble_peripheral_write_request (peripheral,service (),command_uuid (),packet.data (),packet.size ()) != SIMPLEBLE_SUCCESS)
            throw TransportError (transport_error ("GSP write failed"));
        std::unique_lock<std::mutex> guard (state_mutex);
        if (!changed.wait_for (guard,std::chrono::seconds (5),[&] { return !running || reply_ready || !callback_error.empty (); }))
            throw std::runtime_error ("GSP command timed out; device outcome unknown: " + path);
        if (!running) throw TransportError ("Stop requested");
        if (!callback_error.empty ()) throw std::runtime_error (callback_error);
        auto result = reply; pending_ref = 0;
        if (code)
        {
            if (result.size () < 2 || (result[0] | int (result[1]) << 8) != 200)
                throw std::runtime_error ("GSP non-200 response for " + path + ": " + movesense_gsp::hex (result));
            result.erase (result.begin (),result.begin () + 2);
        }
        if (code == 4) capabilities[path] = movesense_gsp::hex (result);
        return result;
    }
    static std::vector<int> rates (const std::vector<uint8_t> &data, size_t offset, size_t &end)
    {
        if (data.size () <= offset || !data[offset]) throw std::runtime_error ("Missing advertised rates");
        end = offset + 1 + data[offset] * 2;
        if (end > data.size ()) throw std::runtime_error ("Truncated advertised rates");
        std::vector<int> out;
        for (size_t i = offset + 1; i < end; i += 2)
        {
            int rate = data[i] | int (data[i+1]) << 8;
            if (!rate) throw std::runtime_error ("Zero advertised rate");
            out.push_back (rate);
        }
        return out;
    }
    void connect ()
    {
        { std::lock_guard<std::mutex> guard (state_mutex); state = "discovering"; }
        if (!init_dll_loader ()) throw std::runtime_error ("BrainFlow SimpleBLE library unavailable");
        if (!simpleble_adapter_is_bluetooth_enabled ()) throw TransportError ("Bluetooth is off or unavailable");
        if (size_t (adapter_index) >= simpleble_adapter_get_count ()) throw TransportError ("No selected Bluetooth adapter");
        adapter = simpleble_adapter_get_handle (adapter_index);
        if (!adapter) throw TransportError ("Bluetooth adapter unavailable");
        if (simpleble_adapter_scan_start (adapter) != SIMPLEBLE_SUCCESS)
            throw TransportError (transport_error ("Bluetooth scan failed"));
        try
        {
            std::unique_lock<std::mutex> guard (state_mutex);
            changed.wait_for (guard,std::chrono::duration<double> (scan_seconds),[&] { return !running; });
        }
        catch (...) { simpleble_adapter_scan_stop (adapter); throw; }
        if (simpleble_adapter_scan_stop (adapter) != SIMPLEBLE_SUCCESS)
            throw TransportError (transport_error ("Bluetooth scan Stop failed"));
        if (!running) throw TransportError ("Stop requested");
        // The backend's result collection is read only after scanning stops.
        for (size_t i = 0; i < simpleble_adapter_scan_get_results_count (adapter); ++i)
        {
            auto candidate = simpleble_adapter_scan_get_results_handle (adapter,i);
            if (!candidate) continue;
            char *raw_name = simpleble_peripheral_identifier (candidate);
            char *raw_address = simpleble_peripheral_address (candidate);
            std::string name = raw_name ? raw_name : "", address = raw_address ? raw_address : "";
            if (raw_name) simpleble_free (raw_name);
            if (raw_address) simpleble_free (raw_address);
            std::transform (address.begin (),address.end (),address.begin (),[] (unsigned char c) { return std::toupper (c); });
            bool matching = name.find ("Movesense ") == 0 &&
                (pinned_serial.empty () || name == "Movesense " + pinned_serial) &&
                (params.mac_address.empty () || params.mac_address == address);
            if (matching && !peripheral) peripheral = candidate;
            else simpleble_peripheral_release_handle (candidate);
        }
        if (!peripheral) throw TransportError ("Selected Movesense not found");
        bool connected = false;
        if (simpleble_peripheral_is_connected (peripheral,&connected) != SIMPLEBLE_SUCCESS)
            throw TransportError ("Original connection state cannot be captured");
        save ("connection-before",{{"original_connected",connected},{"planned","connect; disconnect on cleanup"}});
        if (connected) throw std::runtime_error ("Selected Movesense already connected; refusing replacement");
        { std::lock_guard<std::mutex> guard (state_mutex); state = "connecting"; }
        if (!running) throw TransportError ("Stop requested");
        connection_attempted = true;
        if (simpleble_peripheral_connect (peripheral) != SIMPLEBLE_SUCCESS)
            throw TransportError (transport_error ("Movesense connection failed"));
        if (!running) throw TransportError ("Stop requested");
        uint8_t *original = nullptr; size_t length = 0;
        if (simpleble_peripheral_read_descriptor (peripheral,service (),notify_uuid (),
                uuid ("00002902-0000-1000-8000-00805f9b34fb"),&original,&length) != SIMPLEBLE_SUCCESS)
            throw std::runtime_error (transport_error ("Original notification state cannot be captured"));
        std::vector<uint8_t> before (original,original+length); simpleble_free (original);
        save ("notifications-before",{{"original_hex",movesense_gsp::hex (before)}, {"planned","0100"}});
        if (before != std::vector<uint8_t> ({0,0})) throw std::runtime_error ("Notifications already active; refusing replacement");
        if (!running) throw TransportError ("Stop requested");
        tokens.emplace_back (new Token (this,generation)); token = tokens.back ().get ();
        if (simpleble_peripheral_notify (peripheral,service (),notify_uuid (),notification,token) != SIMPLEBLE_SUCCESS)
            throw TransportError (transport_error ("Enabling GSP notifications failed"));
        notified = true;
        auto hello = command (0);
        if (hello.size () < 2 || hello[0] != 1 || hello.back () != 0) throw std::runtime_error ("Unsupported GSP HELLO");
        std::vector<std::string> fields; std::string field;
        for (size_t i = 1; i < hello.size (); ++i)
            if (hello[i]) field += char (hello[i]); else { fields.push_back (field); field.clear (); }
        if (fields.size () != 5 || fields[0].empty ()) throw std::runtime_error ("Incomplete GSP identity");
        if (!pinned_serial.empty () && pinned_serial != fields[0]) throw std::runtime_error ("Sensor serial changed");
        json observed = {{"family","movesense"},{"serial",fields[0]},{"model",fields[1]},
            {"dfu_address",fields[2]},{"app",fields[3]},{"firmware",fields[4]},{"app_version",fields[4]},
            {"firmware_provenance","GSP HELLO AppVersion; core firmware not independently verified"}};
        {
            std::lock_guard<std::mutex> guard (state_mutex);
            if (!identity.empty () && identity != observed) throw std::runtime_error ("Sensor identity/firmware changed");
            identity = observed; pinned_serial = fields[0];
        }
        { std::lock_guard<std::mutex> guard (state_mutex); state = "verifying"; }
        size_t end = 0; auto info = command (4,"/Meas/ECG/Info"); std::vector<int> offered;
        try { offered = rates (info,0,end); } catch (const std::runtime_error &) { offered = rates (info,2,end); }
        if (std::find (offered.begin (),offered.end (),ecg_rate) == offered.end () || info.size () < end + 2)
            throw std::runtime_error ("Requested ECG rate not advertised");
        ecg_count = info[end] | uint32_t (info[end+1]) << 8;
        if (!ecg_count || ecg_count > 4096) throw std::runtime_error ("Invalid ECG ArraySize");
        if (acc_rate)
        {
            auto acc_info = command (4,"/Meas/Acc/Info"); auto acc_rates = rates (acc_info,0,end);
            if (std::find (acc_rates.begin (),acc_rates.end (),acc_rate) == acc_rates.end ())
                throw std::runtime_error ("Requested ACC rate not advertised");
        }
        command (4,"/Meas/ECG/Config"); if (acc_rate) command (4,"/Meas/Acc/Config");
        { std::lock_guard<std::mutex> guard (state_mutex); state = "connected"; }
    }
    void start_measurements ()
    {
        { std::lock_guard<std::mutex> guard (state_mutex);
          if (!measurement_requested) return;
          measuring = true; state = "starting"; }
        std::vector<std::string> paths = {"/Meas/ECG/" + std::to_string (ecg_rate)};
        if (acc_rate) paths.push_back ("/Meas/Acc/" + std::to_string (acc_rate));
        json plan = json::array ();
        for (size_t i = 0; i < paths.size (); ++i)
        {
            std::vector<uint8_t> start = {1,uint8_t (reference+i+1)};
            start.insert (start.end (),paths[i].begin (),paths[i].end ());
            plan.push_back ({{"path",paths[i]}, {"subscribe_hex",movesense_gsp::hex (start)},
                {"unsubscribe_hex",movesense_gsp::hex ({2,uint8_t (reference+i+1)})}});
        }
        save ("sensor-before",{{"identity",identity},{"original_responses",capabilities},
            {"connection_owned_subscriptions",json::array ()},{"planned",plan}});
        {
            std::lock_guard<std::mutex> guard (state_mutex);
            if (!measurement_requested)
            { measuring = false; state = "connected"; changed.notify_all (); return; }
            segment_started_ns = mono (); state = "starting";
            decoder = movesense_gsp::Decoder (); subscriptions.fill (0); last_ns.fill (0); previous_counts.fill (0);
            segments.push_back ({{"generation",generation},{"identity",identity},{"capabilities",capabilities},
                {"started_monotonic_ns",segment_started_ns},{"started_utc_ns",utc ()},
                {"sample_start",counters (admitted)},{"sensor_boot_id",nullptr}});
            subscriptions[0] = reference+1; decoder.profile (subscriptions[0],0,ecg_count);
        }
        command (1,paths[0]);
        if (acc_rate)
        {
            { std::lock_guard<std::mutex> guard (state_mutex);
              if (!measurement_requested) return;
              subscriptions[1] = reference+1;
              decoder.profile (subscriptions[1],1,acc_rate==13 ? 1 : acc_rate==26 ? 2 : acc_rate==52 ? 4 : 8); }
            command (1,paths[1]);
        }
    }
    void stop_measurements ()
    {
        // Default Firmware UNSUBSCRIBE uses the original subscription reference
        // and sends NO GSP response. A GATT write response is not a sensor ack.
        for (size_t i = 0; i < subscriptions.size (); ++i)
        {
            uint8_t ref;
            { std::lock_guard<std::mutex> guard (state_mutex); ref = subscriptions[i]; }
            if (!ref) continue;
            uint8_t packet[] = {2,ref};
            { std::lock_guard<std::mutex> guard (state_mutex);
              if (diagnostics) diagnostics->emit ("command",mono (),utc (),packet,sizeof packet); }
            if (simpleble_peripheral_write_request (peripheral,service (),command_uuid (),packet,sizeof packet) != SIMPLEBLE_SUCCESS)
                throw TransportError (transport_error ("GSP unsubscribe write failed"));
            { std::lock_guard<std::mutex> guard (state_mutex); subscriptions[i] = 0; }
        }
        { std::lock_guard<std::mutex> guard (state_mutex);
          stop_incomplete_fragments += decoder.incomplete (); }
        drain ();
        { std::lock_guard<std::mutex> guard (state_mutex);
          if (!segments.empty ())
          { segments.back ()["ended_monotonic_ns"] = mono (); segments.back ()["sample_end"] = counters (admitted);
            segments.back ()["reason"] = "Stop requested"; }
          measuring = false; state = "connected"; }
        changed.notify_all ();
    }
    json disconnect ()
    {
        json result = {{"errors",json::array ()},{"connection_attempted",connection_attempted},{"disconnected",nullptr}};
        if (token) token->active = false;
        if (peripheral)
        {
            if (notified && simpleble_peripheral_unsubscribe (peripheral,service (),notify_uuid ()) != SIMPLEBLE_SUCCESS)
                result["errors"].push_back (transport_error ("Disabling notifications failed"));
            if (connection_attempted)
            {
                if (simpleble_peripheral_disconnect (peripheral) != SIMPLEBLE_SUCCESS)
                    result["errors"].push_back (transport_error ("Bluetooth disconnect failed"));
                bool connected = true;
                result["disconnected"] = simpleble_peripheral_is_connected (peripheral,&connected) == SIMPLEBLE_SUCCESS && !connected;
            }
            simpleble_peripheral_release_handle (peripheral);
        }
        if (adapter) simpleble_adapter_release_handle (adapter);
        peripheral = nullptr; adapter = nullptr; token = nullptr; notified = connection_attempted = false;
        return result;
    }
    void drain ()
    {
        while (true)
        {
            movesense_gsp::Batch batch;
            { std::lock_guard<std::mutex> guard (state_mutex);
              if (queue.empty ()) return;
              batch = std::move (queue.front ()); queue.pop_front (); }
            auto bytes = movesense_gsp::encode (batch);
            if (CheckedBoard::config_board_with_bytes (reinterpret_cast<const char *> (bytes.data ()),int (bytes.size ())))
                throw std::runtime_error ("Native checked admission failed");
        }
    }
    void acquire ()
    {
        unsigned failures = 0;
        while (running)
        {
            std::string reason = "Stop requested"; bool fatal = false;
            {
                std::lock_guard<std::mutex> guard (state_mutex);
                ++generation; state = generation == 1 ? "connecting" : "reconnecting";
                attempts.push_back ({{"generation",generation},{"started_monotonic_ns",mono ()},{"started_utc_ns",utc ()}});
                reference = pending_ref = 0; reply_ready = false; callback_error.clear ();
                capabilities = json::object (); decoder = movesense_gsp::Decoder (); last_ns.fill (0);
                previous_counts.fill (0);
            }
            try
            {
                connect ();
                uint64_t healthy_started = mono ();
                while (running)
                {
                    bool requested, active;
                    { std::lock_guard<std::mutex> guard (state_mutex); requested = measurement_requested; active = measuring; }
                    if (requested && !active) start_measurements ();
                    if (!requested && active) stop_measurements ();
                    drain ();
                    bool connected = false;
                    if (simpleble_peripheral_is_connected (peripheral,&connected) != SIMPLEBLE_SUCCESS || !connected)
                        throw TransportError ("Bluetooth link disconnected");
                    std::unique_lock<std::mutex> guard (state_mutex);
                    if (!callback_error.empty ()) throw std::runtime_error (callback_error);
                    if (!measuring)
                    {
                        if (reference > 230) throw TransportError ("Refreshing idle connection reference budget");
                        state = "connected";
                        changed.wait_for (guard,std::chrono::milliseconds (100),[&] { return !running || measurement_requested; });
                        continue;
                    }
                    bool all = true;
                    for (int i = 0; i < (acc_rate ? 2 : 1); ++i)
                    {
                        if (mono () - (last_ns[i] ? last_ns[i] : segment_started_ns) > stall_seconds * 1e9)
                            throw TransportError (i ? "Silent ACC stream" : "Silent ECG stream");
                        all &= last_ns[i] != 0;
                    }
                    state = all ? "recording" : "starting";
                    if (all && mono () - healthy_started >= uint64_t (stall_seconds * 1e9)) failures = 0;
                    changed.wait_for (guard,std::chrono::milliseconds (20),[&] { return !running || !queue.empty () || !callback_error.empty (); });
                }
            }
            catch (const TransportError &failure) { reason = failure.what (); ++failures; }
            catch (const std::exception &failure) { reason = failure.what (); fatal = true; }
            json cleanup = disconnect ();
            if (cleanup["connection_attempted"].get<bool> () && !cleanup["disconnected"].get<bool> ())
            { reason += "; Bluetooth disconnect could not be confirmed"; fatal = true; }
            try { drain (); } catch (const std::exception &failure) { reason += "; drain failed: " + std::string (failure.what ()); fatal = true; }
            {
                std::lock_guard<std::mutex> guard (state_mutex);
                measuring = false; subscriptions.fill (0); changed.notify_all ();
                attempts.back ()["ended_monotonic_ns"] = mono (); attempts.back ()["reason"] = reason;
                attempts.back ()["cleanup"] = cleanup;
                if (!segments.empty () && segments.back ()["generation"] == generation && !segments.back ().contains ("ended_monotonic_ns"))
                { segments.back ()["ended_monotonic_ns"] = mono (); segments.back ()["sample_end"] = counters (admitted); segments.back ()["reason"] = reason; }
                if (fatal) { error = reason; state = "failed"; running = false; }
            }
            if (running)
            {
                std::unique_lock<std::mutex> guard (state_mutex); state = "reconnecting";
                changed.wait_for (guard,std::chrono::seconds (std::min (30u,1u << std::min (failures,4u))),[&] { return !running; });
            }
        }
        std::lock_guard<std::mutex> guard (state_mutex);
        if (error.empty ()) state = "stopped";
    }
public:
    explicit MovesenseNativeBoard (BrainFlowInputParams params) : CheckedBoard (params,false,1003) {}
    ~MovesenseNativeBoard () override { release_session (); }
    int prepare_session () override
    {
        try
        {
            json settings = params.other_info.empty () ? json::object () : json::parse (params.other_info);
            evidence_folder = settings.value ("evidence_folder",std::string ());
            diagnostics_path = settings.value ("diagnostics_path",std::string ());
            if ((settings.contains ("adapter_index") && !settings["adapter_index"].is_number_integer ()) ||
                (settings.contains ("queue_batches") && !settings["queue_batches"].is_number_integer ())) return 13;
            adapter_index = settings.value ("adapter_index",0); queue_limit = settings.value ("queue_batches",8192);
            stall_seconds = settings.value ("stall_seconds",10.0); pinned_serial = params.serial_number;
            scan_seconds = settings.value ("scan_seconds",20.0);
            std::transform (params.mac_address.begin (),params.mac_address.end (),params.mac_address.begin (),[] (unsigned char c) { return std::toupper (c); });
            if (evidence_folder.empty () || adapter_index < 0 || !queue_limit || queue_limit > 1000000 ||
                !std::isfinite (stall_seconds) || stall_seconds <= 0 || !std::isfinite (scan_seconds) || scan_seconds <= 0) return 13;
        }
        catch (const json::exception &) { return 13; }
        return CheckedBoard::prepare_session ();
    }
    void launch_connection ()
    {
        if (worker.joinable ()) worker.join ();
        { std::lock_guard<std::mutex> guard (state_mutex);
          error.clear (); state = "connecting"; running = true; }
        worker = std::thread (&MovesenseNativeBoard::acquire,this);
    }
    int start_stream (int size, const char *streamer) override
    {
        if (managed_connection)
        { std::lock_guard<std::mutex> guard (state_mutex);
          if (!running || state != "connected" || measuring || measurement_requested) return 7; }
        int result = CheckedBoard::start_stream (size,streamer); if (result) return result;
        { std::lock_guard<std::mutex> guard (state_mutex);
          received.fill (0); admitted.fill (0); source_batches.fill (0); rejected.fill (0); last_ns.fill (0);
          for (auto &digest : digests) digest.init ();
          queue.clear (); segments = json::array (); high_water = fenced = 0; stop_incomplete_fragments = 0;
          timing_warnings.fill (0); measurement_requested = true;
          if (!managed_connection) { attempts = json::array (); identity = json::object (); generation = 0; }
          if (!diagnostics_path.empty ()) diagnostics.reset (new GspDiagnostics (diagnostics_path));
          else diagnostics.reset ();
        }
        if (!managed_connection) launch_connection ();
        changed.notify_all (); return 0;
    }
    int stop_stream () override
    {
        if (managed_connection)
        {
            std::unique_lock<std::mutex> guard (state_mutex); measurement_requested = false;
            changed.notify_all ();
            // Wait for unsubscribe and draining before callers close file streamers.
            if (!changed.wait_for (guard,std::chrono::seconds (15),[&] { return !measuring || !running; }))
            { error = "Measurement stop timed out; disconnecting"; running = false; }
            bool disconnected = !running; guard.unlock ();
            if (disconnected) { changed.notify_all (); if (worker.joinable ()) worker.join (); }
        }
        else
        {
            { std::lock_guard<std::mutex> guard (state_mutex); running = false; measurement_requested = false; }
            changed.notify_all (); if (worker.joinable ()) worker.join ();
        }
        { std::lock_guard<std::mutex> guard (state_mutex); if (diagnostics) diagnostics->close (); }
        return CheckedBoard::stop_stream ();
    }
    int release_session () override
    {
        { std::lock_guard<std::mutex> guard (state_mutex); running = false; measurement_requested = false; }
        changed.notify_all (); if (worker.joinable ()) worker.join ();
        if (diagnostics) diagnostics->close ();
        return CheckedBoard::release_session ();
    }
    int config_board (std::string config, std::string &response) override
    {
        if (config == "connect")
        {
            if (!prepared) return 7;
            if (running || streaming) return 8;
            managed_connection = true; launch_connection (); response = "connecting"; return 0;
        }
        if (config.find ("recording_context:") == 0)
        {
            std::lock_guard<std::mutex> guard (state_mutex);
            if (!managed_connection || !running || streaming || measuring || measurement_requested || state != "connected") return 8;
            try
            {
                auto context = json::parse (config.substr (18));
                evidence_folder = context.at ("evidence_folder").get<std::string> ();
                diagnostics_path = context.value ("diagnostics_path",std::string ());
                if (evidence_folder.empty ()) return 13;
                response = "configured"; return 0;
            }
            catch (const json::exception &) { return 13; }
        }
        if (config.find ("segment:") == 0 || config.find ("attempt:") == 0)
        {
            try
            {
                size_t colon = config.find (':'); size_t index = std::stoul (config.substr (colon+1));
                std::lock_guard<std::mutex> guard (state_mutex);
                const json &list = config[0] == 's' ? segments : attempts;
                if (index >= list.size ()) return 13;
                response = list[index].dump (); return 0;
            }
            catch (const std::exception &) { return 13; }
        }
        if (config != "status")
        {
            if (running) return 8;
            json settings;
            try
            {
                settings = json::parse (config);
                if (!settings.at ("ecg_rate").is_number_integer () ||
                    !settings.at ("acc_rate").is_number_integer ()) return 13;
            }
            catch (const json::exception &) { return 13; }
            int requested_acc;
            try { requested_acc = settings.value ("acc_rate",104); } catch (const json::exception &) { return 13; }
            if (requested_acc < 0) return 13;
            if (!requested_acc) settings["acc_rate"] = 104;
            int result = CheckedBoard::config_board (settings.dump (),response);
            if (!result)
            {
                ecg_rate = settings.at ("ecg_rate"); acc_rate = requested_acc;
            }
            return result;
        }
        CheckedBoard::config_board (config,response); json status = json::parse (response);
        std::lock_guard<std::mutex> guard (state_mutex);
        status["transport"] = "native_gsp"; status["state"] = state;
        status["managed_connection"] = managed_connection;
        status["stop_incomplete_fragments"] = stop_incomplete_fragments;
        status["diagnostics"] = diagnostics ? diagnostics->status () : json {{"requested",false}};
        status["error"] = error.empty () ? json (nullptr) : json (error);
        status["identity"] = identity; status["generation"] = generation;
        status["segment_count"] = segments.size (); status["attempt_count"] = attempts.size ();
        status["queued_batches"] = queue.size ();
        status["last_arrival_ns"] = counters (last_ns);
        status["source"] = {{"received",counters (received)},{"accepted",accepted ()},
            {"rejected",counters (rejected)},{"high_water_batches",high_water},{"fenced_notifications",fenced},
            {"timing_warnings",counters (timing_warnings)}};
        response = status.dump (); return 0;
    }
    int config_board_with_bytes (const char *, int) override { return 13; }
};
