#pragma once
#include <array>
#include <cstdint>
#include <cstring>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

namespace movesense_gsp
{
inline uint32_t u32 (const uint8_t *p)
{
    return uint32_t (p[0]) | uint32_t (p[1]) << 8 | uint32_t (p[2]) << 16 | uint32_t (p[3]) << 24;
}
inline void number (std::vector<uint8_t> &out, uint64_t value, int bytes)
{
    for (int i = 0; i < bytes; ++i) out.push_back (uint8_t (value >> (i * 8)));
}
inline std::string hex (const std::vector<uint8_t> &data)
{
    static const char *digits = "0123456789abcdef";
    std::string out;
    for (uint8_t b : data) { out += digits[b >> 4]; out += digits[b & 15]; }
    return out;
}
inline std::vector<uint8_t> unhex (const std::string &text)
{
    if (text.size () % 2) throw std::runtime_error ("Odd hex length");
    std::vector<uint8_t> out;
    for (size_t i = 0; i < text.size (); i += 2)
    {
        unsigned value = 0;
        for (size_t j = i; j < i + 2; ++j)
        {
            char c = text[j];
            if (c >= '0' && c <= '9') value = value * 16 + c - '0';
            else if (c >= 'a' && c <= 'f') value = value * 16 + c - 'a' + 10;
            else if (c >= 'A' && c <= 'F') value = value * 16 + c - 'A' + 10;
            else throw std::runtime_error ("Invalid hex");
        }
        out.push_back (uint8_t (value));
    }
    return out;
}
struct Batch
{
    uint32_t preset, reference, count, device_ms, generation;
    uint64_t monotonic_ns, utc_ns, index = 0, batch_index = 0;
    std::vector<uint8_t> data;
};
class Decoder
{
    struct Profile { uint32_t preset, count; };
    struct Pending { std::vector<uint8_t> data; uint64_t mono, utc; };
    std::map<uint8_t, Profile> profiles;
    std::map<uint8_t, Pending> pending;
public:
    void profile (uint8_t reference, uint32_t preset, uint32_t count)
    {
        if (!reference || reference > 250 || preset > 1 || !count || count > 4096)
            throw std::runtime_error ("Invalid GSP profile");
        profiles[reference] = {preset, count};
    }
    bool feed (const std::vector<uint8_t> &packet, uint64_t mono, uint64_t utc,
        uint32_t generation, Batch &batch)
    {
        if (packet.size () < 3 || (packet[0] != 2 && packet[0] != 3) || !profiles.count (packet[1]))
            throw std::runtime_error ("Unknown/truncated GSP data packet");
        uint8_t reference = packet[1];
        auto profile = profiles.at (reference);
        Pending current;
        if (packet[0] == 2)
        {
            if (pending.count (reference)) throw std::runtime_error ("New DATA before fragment completed");
            current = {{}, mono, utc};
        }
        else
        {
            if (!pending.count (reference)) throw std::runtime_error ("Orphan GSP continuation");
            current = std::move (pending.at (reference));
            pending.erase (reference);
        }
        current.data.insert (current.data.end (), packet.begin () + 2, packet.end ());
        size_t expected = 4 + profile.count * (profile.preset == 0 ? 4 : 12);
        if (current.data.size () > expected) throw std::runtime_error ("GSP native shape exceeded");
        if (current.data.size () < expected) { pending[reference] = std::move (current); return false; }
        batch.preset = profile.preset; batch.reference = reference; batch.count = profile.count;
        batch.device_ms = u32 (current.data.data ()); batch.generation = generation;
        batch.monotonic_ns = current.mono; batch.utc_ns = current.utc;
        batch.data.assign (current.data.begin () + 4, current.data.end ());
        return true;
    }
    size_t incomplete () const { return pending.size (); }
};
inline std::vector<uint8_t> fingerprint (const Batch &b)
{
    std::vector<uint8_t> out;
    number (out, b.index, 8); number (out, b.batch_index, 8);
    number (out, b.generation, 4); number (out, b.device_ms, 4);
    number (out, b.count, 4); number (out, b.reference, 4);
    number (out, b.monotonic_ns, 8); number (out, b.utc_ns, 8);
    out.insert (out.end (), b.data.begin (), b.data.end ());
    return out;
}
inline std::vector<uint8_t> encode (const Batch &b)
{
    std::vector<uint8_t> out;
    number (out, b.preset, 4); number (out, b.count, 4);
    int axes = b.preset == 0 ? 1 : 3;
    for (uint32_t offset = 0; offset < b.count; ++offset)
    {
        double row[19] = {};
        row[0] = double (b.index + offset);
        for (int axis = 0; axis < axes; ++axis)
        {
            uint32_t raw = u32 (b.data.data () + (offset * axes + axis) * 4);
            row[4 + axis] = raw;
            if (b.preset == 0) { int32_t value; std::memcpy (&value, &raw, 4); row[1 + axis] = value; }
            else { float value; std::memcpy (&value, &raw, 4); row[1 + axis] = value; }
        }
        row[7] = b.device_ms; row[8] = offset; row[9] = b.count; row[10] = double (b.batch_index);
        row[11] = b.generation; row[12] = b.reference;
        row[13] = uint32_t (b.monotonic_ns); row[14] = b.monotonic_ns >> 32;
        row[15] = uint32_t (b.utc_ns); row[16] = b.utc_ns >> 32;
        row[17] = double (b.utc_ns) / 1e9;
        const uint8_t *bytes = reinterpret_cast<const uint8_t *> (row);
        out.insert (out.end (), bytes, bytes + sizeof (row));
    }
    return out;
}
}
