# Native batch container, version 1

No filtering, resampling, interpolation, deduplication or float conversion takes
place. ECG integers and vector float32 bytes remain in their native encodings.
This is a new Python container; earlier Android H10ECG1 files are not changed.

Each `native-NNNNNN.bin` starts with eight ASCII bytes `ECGBAT1\n`. Chunks rotate
between complete records. All framing integers use little endian, unsigned u32:

| Field | Bytes |
| --- | ---: |
| Total record length including framing and CRC | 4 |
| UTF-8 JSON header length | 4 |
| JSON header | header length |
| Original native sample bytes | header.data_length |
| Protocol metadata bytes | header.protocol_length |
| IEEE CRC32 over every preceding byte of this record | 4 |

Record length is `12 + header_length + data_length + protocol_length`, bounded
at 140,000 bytes by the reader. Each native/protocol byte field is at most
65,536 bytes; a batch has 1–4096 samples. Units/encoding/axes/rate live in immutable
session metadata. The header records session ID, connection generation, global
record sequence, per-stream starting sample index, channel, count, original device
anchor/provenance and host monotonic/UTC receipt nanoseconds. Sequence starts at
zero across all streams; sample indices count retained samples within each stream.
They do not prove continuity over a radio outage.

New sessions include Linux host boot identity, a process-instance UUID/PID and
paired host clocks in metadata. Each native header has a segment ID formed from
session UUID and connection generation. Essential `segment_start`/`segment_end`
events retain reasons and accepted boundaries; process restart creates a new
session, without appending to interrupted originals. Host identity is not proof
of sensor boot identity. Recording becomes ready only after every enabled stream
has fresh data durably committed in its current generation.

Movesense ECG is int32 little endian ADC counts; acceleration, gyro and magnetic
vectors are original little endian float32 words, in m/s², degrees/s and µT.
Each vector sample has three axes. Device timestamps are unsigned uint32 uptime
milliseconds, retained as batch-first anchors without per-sample interpolation.
Combined arrays preserve the original order within each channel. GSP protocol
metadata stores subscription reference plus original timestamp bytes. Fragment
assembly is bounded by the explicit stream shape; incomplete/new or orphaned
continuations fail explicitly. Motion profiles use 1/2/4 vectors at nominal
13/26/52 Hz and eight at 104 Hz and higher. These match the manufacturer's
[batching description](https://stackoverflow.com/a/61403784) and this unit's saved
ACC captures at 13–833 Hz. Combined motion and 1666 Hz still need physical
qualification; an advertised rate alone does not establish reliable coverage.

Polar ECG uses signed int24 little endian µV. Acceleration supports native signed
int8/16/24 little endian millig vectors when consistent with chosen settings.
The device's original uint64 nanosecond frame anchor is preserved with provenance
`polar_epoch2000_ns_batch_last_anchor_untrusted`. Protocol metadata retains the
original ten-byte PMD frame header. No SDK-derived intermediate sample timestamps
are generated. Compressed PMD frames are unsupported and fail explicitly.

`progress.json` is atomically replaced only after data fsync. It records counts,
record/batch totals, chunk byte prefixes, host commit/receipt clocks, per-stream
durable anchor/generation boundaries and maximum observed durable lag. Files and
directories are synced around creation and atomic rename. The one-second policy
applies while the writer progresses; backlog and stuck storage can make data at
risk older than one second. A crash can lose queued/in-flight/unsynced data.

`intent.json` persists desired running state before acquisition and desired Stop
before draining. Essential events record connection/gap detection and first data
on each stream/generation. The last durable sample boundary comes from progress;
gap detection time is not measurement time. Events are never used to assign an
unproven missing-sample count.

Optional `debug.jsonl` is produced by a separate diagnostic writer. Its queue is
bounded to 1024 records / 4 MiB and the file to 256 MiB. Full queues omit optional
records; logging errors disable that sink. Accounting retains written/omitted/
unwritten totals and the error. Neither condition rejects measurement data.
Raw GSP/PMD commands and notifications are traced only when diagnostics is enabled;
normal acquisition does not construct per-notification hex logs.

A POSIX `.writer.lock` prevents explicit recovery/finalization from racing an
active writer. The lock is released by process death and excluded from delivery.

`completion.json` records final state/counts after accepted data drains and native
files/progress are synced. Stop returns the session directory without full-file
scans, hashing, ZIP construction or format conversion. `check` explicitly scans
native files; recovery can save `assessment.json` for interrupted evidence.
Legacy archive/manifest/receipt readers remain available; new capture does not
produce these artifacts. Durability remains subject to filesystem/device guarantees.

Normal recording counts adjacent-anchor anomalies without stopping capture and
retains at most one essential warning per stream/connection segment. The offline
checker additionally compares physical host/device elapsed clocks in ten-second
windows. A disagreement over max(0.5 s, 2%) marks timing suspect; it does not prove
sample loss or distinguish source clock error from growing delivery backlog.
Nominal-rate mismatch alone is not this test: host/device clocks can agree at a
non-nominal sampling pace. Clock comparisons never span connection generations.

Known-input diagnostics record independent per-stream sample counts, batch counts
and SHA256 over concatenated native bytes in `known-input.json`. Comparing them
with the checker detects whole-batch omissions which CRCs cannot detect.

Recovery reads until the first invalid record in a chunk and reports its valid
prefix. It does not silently skip corruption, truncate, copy or alter original
native chunks. There is no automatic same-session Resume in this version.
