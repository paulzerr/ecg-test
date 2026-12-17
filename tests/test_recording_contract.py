import asyncio
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from bleak.exc import BleakDBusError
from ecg_recorder.model import Batch, Stream
from ecg_recorder.recorder import Recorder
from ecg_recorder.sensor import BleSource
from ecg_recorder.store import Store


class ControlledSource:
    label = 'controlled'
    provenance = 'SIMULATED'
    streams = {'ecg': Stream(512, 'int32le', 'ADC counts'),
               'acc': Stream(104, 'float32le', 'm/s^2', 3)}
    identity = {'serial': 'controlled', 'family': 'test', 'model': 'fixture', 'firmware': '1'}

    def __init__(self):
        self.connected = asyncio.Queue()
        self.outage = asyncio.Event()
        self.emits = []

    async def run(self, emit, ready):
        await ready()
        self.emits.append(emit)
        self.connected.put_nowait(len(self.emits))
        await self.outage.wait()
        self.outage.clear()
        raise ConnectionError('controlled outage')

    def send(self, key):
        count, width = (16, 4) if key == 'ecg' else (8, 12)
        self.emits[-1](Batch.received(key, bytes(count * width), count, 0,
                                     'movesense_uptime_ms_batch_first_anchor'))


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


class ContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.output = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    async def test_every_stream_needs_fresh_durable_data_after_reconnect(self):
        source = ControlledSource()
        recorder = await Recorder(source, self.output, retry_seconds=.001,
            store_factory=lambda *a, **k: Store(*a, commit_seconds=.02, **k)).start()
        try:
            self.assertEqual(await source.connected.get(), 1)
            self.assertEqual(recorder.state, 'starting')
            self.assertEqual(recorder.last_arrival, {})
            source.send('ecg')
            await until(lambda: recorder.store.snapshot()['counts'].get('ecg'))
            self.assertEqual(recorder.state, 'starting')
            source.send('acc')
            await until(lambda: recorder.state == 'recording')
            source.outage.set()
            self.assertEqual(await source.connected.get(), 2)
            self.assertEqual(recorder.state, 'starting')
            self.assertEqual(recorder.last_arrival, {})
            source.send('ecg')
            await until(lambda: recorder.store.snapshot()['stream_boundaries']['ecg']['generation'] == 2)
            self.assertEqual(recorder.state, 'starting')
            source.send('acc')
            await until(lambda: recorder.state == 'recording')
        finally:
            await recorder.stop()
        metadata = json.loads((recorder.store.path/'metadata.json').read_text())
        self.assertTrue(metadata['host']['boot_id'])
        self.assertTrue(metadata['host']['process_id'])
        events = [json.loads(line) for line in (recorder.store.path/'events.jsonl').read_text().splitlines()]
        segments = [e for e in events if e['kind'].startswith('segment_')]
        self.assertEqual([e['kind'] for e in segments], ['segment_start', 'segment_end'] * 2)
        self.assertNotEqual(segments[0]['segment_id'], segments[2]['segment_id'])

    async def test_blocked_commit_cannot_report_recording_and_stop_wins(self):
        entered, release = threading.Event(), threading.Event()
        class Held(Store):
            def commit(self):
                if self.sequence and not release.is_set():
                    entered.set()
                    release.wait(3)
                super().commit()
        source = ControlledSource()
        recorder = await Recorder(source, self.output,
            store_factory=lambda *a, **k: Held(*a, commit_seconds=.02, **k)).start()
        try:
            await source.connected.get()
            source.send('ecg'); source.send('acc')
            await until(entered.is_set)
            self.assertEqual(recorder.state, 'starting')
            self.assertEqual(recorder.store.snapshot()['counts'], {})
            stopping = asyncio.create_task(recorder.stop())
            await asyncio.sleep(0)
            release.set()
            await stopping
            self.assertEqual(recorder.state, 'stopped')
            self.assertEqual(recorder.store.snapshot()['counts'], {'ecg': 16, 'acc': 8})
        finally:
            release.set()
            await recorder.stop()

    async def test_starting_stream_watchdog_runs_without_any_samples(self):
        source = ControlledSource()
        recorder = await Recorder(source, self.output, stall_seconds=.04, retry_seconds=0).start()
        try:
            await source.connected.get()
            self.assertEqual(await asyncio.wait_for(source.connected.get(), 1), 2)
            self.assertTrue(recorder.gaps)
            self.assertIn('Silent streams', recorder.gaps[0]['reason'])
        finally:
            await recorder.stop()

    async def test_inflight_append_remains_in_backlog(self):
        entered, release = threading.Event(), threading.Event()
        class Held(Store):
            def append(self, batch, generation):
                entered.set(); release.wait(3)
                super().append(batch, generation)
        source = ControlledSource()
        recorder = await Recorder(source, self.output, store_factory=Held).start()
        try:
            await source.connected.get(); source.send('ecg')
            await until(entered.is_set)
            account = recorder.accounting()
            self.assertEqual(account['queued_batches'], 1)
            self.assertEqual(account['inflight_batches'], 1)
            self.assertEqual(account['queued_bytes'], 64)
        finally:
            release.set(); await recorder.stop()

    async def test_failed_progress_publication_does_not_publish_durability(self):
        source = ControlledSource()
        recorder = await Recorder(source, self.output,
            store_factory=lambda *a, **k: Store(*a, commit_seconds=.02, **k)).start()
        try:
            await source.connected.get()
            from ecg_recorder.store import atomic_json
            def fail(path, value):
                if path.name == 'progress.json': raise OSError('injected progress failure')
                return atomic_json(path, value)
            with patch('ecg_recorder.store.atomic_json', side_effect=fail):
                source.send('ecg'); source.send('acc')
                await until(lambda: recorder.error is not None)
                self.assertEqual(recorder.store.snapshot()['counts'], {})
                self.assertNotEqual(recorder.state, 'recording')
                await recorder.stop()
        finally:
            await recorder.stop()

    async def test_scanner_errors_use_transport_retry_classification(self):
        source = BleSource(remember=False)
        source._locate = AsyncMock(side_effect=BleakDBusError('org.bluez.Error.Failed', ['adapter vanished']))
        with self.assertRaisesRegex(ConnectionError, 'adapter vanished'):
            await source.run(lambda _: None, AsyncMock())

    async def test_optional_trace_pressure_does_not_reject_samples(self):
        from ecg_recorder.trace import DiagnosticLog
        original = DiagnosticLog._write
        entered, release = threading.Event(), threading.Event()
        def blocked(sink):
            entered.set(); release.wait(3); original(sink)
        source = ControlledSource()
        with patch.object(DiagnosticLog, '_write', blocked):
            recorder = await Recorder(source, self.output, logs=True,
                store_factory=lambda *a, **k: Store(*a, commit_seconds=.02, **k)).start()
            try:
                await source.connected.get()
                await until(entered.is_set)
                for index in range(3000):
                    recorder.diagnostic('detail', index=index)
                source.send('ecg'); source.send('acc')
                await until(lambda: recorder.state == 'recording')
                self.assertIsNone(recorder.error)
                self.assertFalse(recorder.rejected)
                self.assertGreater(recorder.accounting()['diagnostics']['omitted_records'], 0)
            finally:
                release.set(); await recorder.stop()
        self.assertEqual(recorder.store.snapshot()['counts'], {'ecg': 16, 'acc': 8})

    async def test_diagnostic_disk_budget_and_large_records_are_bounded(self):
        from ecg_recorder.trace import DiagnosticLog
        sink = DiagnosticLog(self.output/'limited.jsonl', limit_bytes=64, queue_bytes=4096)
        try:
            sink.emit('too_large', nested={'raw': b'x'*5000})
            self.assertEqual(sink.status()['omitted_records'], 1)
            sink.emit('fits_queue', raw=b'hello')
            await until(lambda: sink.status()['error'] is not None)
            self.assertIn('size limit', sink.status()['error'])
            self.assertFalse(sink.status()['complete'])
        finally:
            sink.close()

    async def test_stop_returns_native_files_without_packaging_or_scanning(self):
        from ecg_recorder.replay import SyntheticSource
        source = SyntheticSource(.1)
        with patch('ecg_recorder.checker.check_session', side_effect=AssertionError('online scan')):
            recorder = await Recorder(source, self.output).start()
            await source.finished.wait()
            session = await recorder.stop()
        self.assertEqual(session, recorder.store.path)
        self.assertTrue((session/'completion.json').exists())
        self.assertFalse((session/'assessment.json').exists())
        self.assertFalse((session/'manifest.json').exists())
        self.assertFalse(list(self.output.glob('*.zip')))
