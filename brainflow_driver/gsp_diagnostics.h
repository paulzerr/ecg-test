#pragma once
#include "gsp_protocol.h"
#include <condition_variable>
#include <deque>
#include <fstream>
#include <mutex>
#include <thread>

// Optional bounded log writer. Never serializes JSON or writes files on BLE callbacks.
class GspDiagnostics
{
    struct Record { std::string kind; uint64_t mono, utc; std::vector<uint8_t> data; };
    std::mutex mutex;
    std::condition_variable changed;
    std::deque<Record> queue;
    std::thread writer;
    bool done = false, finished = false;
    uint64_t accepted = 0, omitted = 0, written = 0, bytes = 0, pending_bytes = 0;
    std::string error;
    void write (const std::string &path)
    {
        std::ofstream file (path);
        if (!file) { std::lock_guard<std::mutex> guard (mutex); error = "Could not open diagnostic log"; finished = true; return; }
        while (true)
        {
            Record record;
            {
                std::unique_lock<std::mutex> guard (mutex);
                changed.wait (guard,[&] { return done || !queue.empty (); });
                if (queue.empty () && done) break;
                record = std::move (queue.front ()); queue.pop_front ();
                pending_bytes -= record.data.size ();
            }
            std::string line = json {{"kind",record.kind},{"source","gsp"},
                {"monotonic_ns",record.mono},{"utc_ns",record.utc},
                {"raw",movesense_gsp::hex (record.data)}}.dump () + "\n";
            file << line;
            std::lock_guard<std::mutex> guard (mutex);
            if (!file || bytes + line.size () > 256u * 1024u * 1024u)
            { error = "Diagnostic write/size limit failure"; break; }
            ++written; bytes += line.size ();
        }
        file.close ();
        std::lock_guard<std::mutex> guard (mutex);
        if (!file && error.empty ()) error = "Diagnostic close failed";
        queue.clear (); pending_bytes = 0; finished = true;
    }
public:
    explicit GspDiagnostics (const std::string &path) { writer = std::thread (&GspDiagnostics::write,this,path); }
    ~GspDiagnostics () { close (); }
    void emit (const std::string &kind, uint64_t mono, uint64_t utc, const uint8_t *data, size_t length)
    {
        std::lock_guard<std::mutex> guard (mutex);
        if (done || !error.empty () || queue.size () >= 1024 || pending_bytes + length > 4u*1024u*1024u)
        { ++omitted; return; }
        queue.push_back ({kind,mono,utc,{data,data+length}}); ++accepted; pending_bytes += length;
        changed.notify_one ();
    }
    void close ()
    {
        { std::lock_guard<std::mutex> guard (mutex); done = true; }
        changed.notify_all (); if (writer.joinable ()) writer.join ();
    }
    json status ()
    {
        std::lock_guard<std::mutex> guard (mutex);
        return {{"requested",true},{"written_records",written},{"omitted_records",omitted},
            {"unwritten_records",accepted-written},{"pending_bytes",pending_bytes},{"bytes",bytes},
            {"error",error.empty () ? json (nullptr) : json (error)},{"finished",finished},
            {"complete",finished && error.empty () && omitted == 0 && accepted == written}};
    }
};
