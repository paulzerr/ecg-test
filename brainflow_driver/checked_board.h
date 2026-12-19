#pragma once

#include "ble_lib_board.h"
#include <array>
#include <atomic>
#include <cstdint>
#include <cstring>
#include <vector>

// Checked native-word intake; device acquisition may supply these same frames.
class CheckedBoard : public BLELibBoard
{
protected:
    const bool polar;
    std::mutex intake_mutex;
    std::atomic<bool> prepared {false};
    std::atomic<bool> streaming {false};
    std::array<std::atomic<uint64_t>, 2> samples {};
    std::array<std::atomic<uint64_t>, 2> batches {};
    std::array<std::atomic<uint32_t>, 2> generations {};

public:
    const int rows;
    explicit CheckedBoard (BrainFlowInputParams params, bool is_polar = false, int identity = 0)
        : BLELibBoard (identity ? identity : (is_polar ? 1002 : 1001), params),
          polar (is_polar), rows (is_polar ? 23 : 19) {}
    ~CheckedBoard () override { release_session (); }

    int prepare_session () override
    {
        prepared = true;
        return 0;
    }

    int start_stream (int size, const char *streamer) override
    {
        if (!prepared) return 7;
        if (streaming) return 8;
        int result = prepare_for_acquisition (size, streamer);
        if (result) return result;
        for (size_t i = 0; i < samples.size (); ++i)
        { samples[i] = 0; batches[i] = 0; generations[i] = 0; }
        streaming = true;
        return 0;
    }

    int stop_stream () override
    {
        streaming = false;
        return 0;
    }

    int release_session () override
    {
        streaming = false;
        free_packages ();
        prepared = false;
        return 0;
    }

    int config_board (std::string config, std::string &response) override
    {
        if (config == "status")
        {
            // Read-only progress must not wait behind a blocked file streamer.
            // Live counters can be from adjacent instants; final checks run after Stop.
            response = json {{"contract", 1}, {"samples", {samples[0].load (),samples[1].load ()}},
                {"batches", {batches[0].load (),batches[1].load ()}},
                {"generations", {generations[0].load (),generations[1].load ()}},
                {"streaming", streaming.load ()}}.dump ();
            return 0;
        }
        std::lock_guard<std::mutex> guard (intake_mutex);
        if (streaming) return 8;
        try
        {
            json settings = json::parse (config);
            if (!settings.at ("ecg_rate").is_number_integer () ||
                !settings.at ("acc_rate").is_number_integer ()) return 13;
            int ecg = settings.at ("ecg_rate").get<int> ();
            int acc = settings.at ("acc_rate").get<int> ();
            if (ecg < 1 || ecg > 65535 || acc < 1 || acc > 65535) return 13;
            board_descr["default"]["sampling_rate"] = ecg;
            board_descr["auxiliary"]["sampling_rate"] = acc;
            response = "configured";
            return 0;
        }
        catch (json::exception &) { return 13; }
    }

    int config_board_with_bytes (const char *bytes, int length) override
    {
        std::lock_guard<std::mutex> guard (intake_mutex);
        if (!streaming) return 11;
        if (length < 8) return 13;
        uint32_t preset, count;
        std::memcpy (&preset, bytes, 4);
        std::memcpy (&count, bytes + 4, 4);
        if (preset > 1 || count < 1 || count > 4096 ||
            length != 8 + int (count) * rows * int (sizeof (double))) return 13;
        std::vector<double> data (count * rows);
        std::memcpy (data.data (), bytes + 8, count * rows * sizeof (double));
        const double *first = data.data ();
        const int integers[] = {0, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16};
        for (uint32_t i = 0; i < count; ++i)
        {
            const double *row = data.data () + i * rows;
            for (int c = 0; c < rows; ++c)
                if ((c < 1 || c > 3) && !std::isfinite (row[c])) return 13;
            for (int c : integers)
                if (row[c] < 0 || row[c] > 9007199254740991.0 ||
                    std::floor (row[c]) != row[c]) return 13;
            for (int c = 4; c <= 7; ++c)
                if (row[c] > 4294967295.0) return 13;
            for (int c = 13; c <= 16; ++c)
                if (row[c] > 4294967295.0) return 13;
            if (polar)
                for (int c = 19; c < rows; ++c)
                    if (!std::isfinite (row[c]) || row[c] < 0 ||
                        row[c] > 4294967295.0 || std::floor (row[c]) != row[c]) return 13;
            if (row[0] != double (samples[preset] + i) || row[8] != i ||
                row[9] != count || row[10] != double (batches[preset]) ||
                row[11] < generations[preset] || row[11] < 1 ||
                row[11] > 4294967295.0 ||
                (!polar && (row[12] < 1 || row[12] > 250))) return 13;
            const int shared[] = {7, 9, 10, 11, 12, 13, 14, 15, 16, 17};
            for (int c : shared)
                if (row[c] != first[c]) return 13;
            if (polar)
            {
                for (int c = 19; c < rows; ++c)
                    if (row[c] != first[c]) return 13;
                if (row[22] > 65535) return 13;
                uint32_t words[] = {uint32_t (row[20]), uint32_t (row[21]), uint32_t (row[22])};
                uint8_t header[12];
                std::memcpy (header, words, 12);
                uint64_t anchor;
                std::memcpy (&anchor, header + 1, 8);
                if (header[0] != (preset == 0 ? 0 : 2) ||
                    header[9] != (preset == 0 ? 0 : 1) || row[12] != header[9] ||
                    uint32_t (anchor) != uint32_t (row[7]) ||
                    uint32_t (anchor >> 32) != uint32_t (row[19])) return 13;
            }
            for (int axis = 0; axis < (preset == 0 ? 1 : 3); ++axis)
            {
                uint32_t raw = uint32_t (row[4 + axis]);
                double value;
                if (polar)
                {
                    int bits = preset == 0 ? 24 : 16;
                    if (raw >= (uint32_t (1) << bits)) return 13;
                    value = raw & (uint32_t (1) << (bits - 1))
                        ? double (int64_t (raw) - (int64_t (1) << bits)) : double (raw);
                }
                else if (preset == 0)
                {
                    int32_t decoded;
                    std::memcpy (&decoded, &raw, 4);
                    value = decoded;
                }
                else
                {
                    float decoded;
                    std::memcpy (&decoded, &raw, 4);
                    value = decoded;
                }
                if (row[1 + axis] != value &&
                    !(std::isnan (row[1 + axis]) && std::isnan (value))) return 13;
            }
        }
        // Validate the entire batch before admitting any of its frames.
        for (uint32_t i = 0; i < count; ++i) push_package (data.data () + i * rows, preset);
        samples[preset] += count;
        batches[preset]++;
        generations[preset] = uint32_t (first[11]);
        return 0;
    }
};
