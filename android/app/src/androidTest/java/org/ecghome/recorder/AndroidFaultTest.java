package org.ecghome.recorder;

import android.app.*;
import android.content.*;
import android.net.Uri;
import android.widget.*;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import androidx.test.runner.lifecycle.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.BooleanSupplier;
import org.json.*;
import org.junit.*;
import org.junit.rules.TestName;
import org.junit.runner.RunWith;
import org.junit.runners.MethodSorters;
import static org.junit.Assert.*;

/** Real activity, service, SAF files and BrainFlow writer; acquisition alone is replaced. */
@RunWith(AndroidJUnit4.class)
@FixMethodOrder(MethodSorters.NAME_ASCENDING)
public class AndroidFaultTest {
    @Rule public TestName testName=new TestName();
    private final Instrumentation instrumentation=InstrumentationRegistry.getInstrumentation();
    private final Context context=instrumentation.getTargetContext();
    private MainActivity activity;
    private FaultReplayBoard replay;
    private boolean exported;
    private String scenario;

    @BeforeClass public static void clearOldTestEvidence()throws Exception {
        File root=new File(InstrumentationRegistry.getInstrumentation().getTargetContext().getFilesDir(),"qa-faults");
        delete(root);
        assertTrue(root.mkdirs());
    }
    private static void delete(File file)throws Exception {
        if(!file.exists())return;
        File[] children=file.listFiles();if(children!=null)for(File child:children)delete(child);
        if(!file.delete())throw new IOException("Cannot clear test evidence: "+file);
    }
    private void ui(Runnable action){instrumentation.runOnMainSync(action);}
    private void waitFor(BooleanSupplier condition,long milliseconds)throws Exception {
        long end=System.nanoTime()+milliseconds*1_000_000;
        while(!condition.getAsBoolean()&&System.nanoTime()<end)Thread.sleep(25);
        RecordingSession capture=RecordingService.session;
        assertTrue("Timed out: "+(capture==null?"no capture":capture.state+"; "+capture.error),condition.getAsBoolean());
    }
    @Before public void before()throws Exception {
        assertTrue("Previous connection still owns the service",RecordingService.connection==null||RecordingService.connection.finished);
        assertTrue("Previous recording is active",RecordingService.session==null||RecordingService.session.finished);
        assertNotNull("The actual folder picker must select the destination before instrumentation",RecordingFiles.location(context));
        activity=(MainActivity)instrumentation.startActivitySync(new Intent(context,MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
    }
    private void install(String selected,boolean diagnostics)throws Exception {
        scenario=selected;
        AcquisitionBoards.testFactory=params->{replay=new FaultReplayBoard(params,selected);return replay;};
        ui(()->{
            ((EditText)activity.findViewById(R.id.sensor)).setText("QA-SIMULATED");
            ((EditText)activity.findViewById(R.id.ecg_rate)).setText("512");
            ((EditText)activity.findViewById(R.id.acc_rate)).setText("104");
            ((CheckBox)activity.findViewById(R.id.diagnostics)).setChecked(diagnostics);
        });
    }
    private boolean enabled(int id){AtomicReference<Boolean> value=new AtomicReference<>();ui(()->value.set(activity.findViewById(id).isEnabled()));return value.get();}
    private String button(int id){AtomicReference<String> value=new AtomicReference<>();ui(()->value.set(((Button)activity.findViewById(id)).getText().toString()));return value.get();}
    private DeviceConnection connect()throws Exception {
        DeviceConnection previous=RecordingService.connection;
        waitFor(()->enabled(R.id.connect),5000);ui(()->activity.findViewById(R.id.connect).performClick());
        waitFor(()->RecordingService.connection!=null&&RecordingService.connection!=previous,5000);
        DeviceConnection connection=RecordingService.connection;
        waitFor(()->connection.deviceConnected||connection.finished,5000);
        assertFalse(connection.error,connection.finished);assertNotNull(replay);
        waitFor(()->enabled(R.id.start),5000);return connection;
    }
    private RecordingSession begin()throws Exception {
        RecordingSession previous=RecordingService.session;
        waitFor(()->enabled(R.id.start),5000);ui(()->activity.findViewById(R.id.start).performClick());
        waitFor(()->RecordingService.session!=null&&RecordingService.session!=previous,5000);return RecordingService.session;
    }
    private RecordingSession recording()throws Exception {
        connect();RecordingSession session=begin();waitFor(()->session.hasRecorded||session.finished,5000);
        assertFalse(session.error,session.finished);assertTrue(session.hasRecorded);
        waitFor(()->button(R.id.start).equals("Stop recording"),5000);replay.armFaults();return session;
    }
    private void stop(RecordingSession session)throws Exception {
        if(!session.finished) {
            waitFor(()->enabled(R.id.start),5000);ui(()->activity.findViewById(R.id.start).performClick());
            waitFor(()->session.finished,10_000);
        }
        assertFalse("Writer must close before a finalized result",session.writerOpen);
    }
    private void healthy(RecordingSession session,long milliseconds)throws Exception {
        long end=System.nanoTime()+milliseconds*1_000_000L;
        while(System.nanoTime()<end){assertFalse(session.error,session.finished);Thread.sleep(50);}
    }
    private JSONObject readPublicReport()throws Exception {
        Uri uri=Uri.parse(RecordingFiles.preferences(context).getString("last_report",null));
        try(InputStream input=context.getContentResolver().openInputStream(uri);ByteArrayOutputStream data=new ByteArrayOutputStream()) {
            assertNotNull(input);byte[] block=new byte[8192];int count;while((count=input.read(block))!=-1)data.write(block,0,count);
            return new JSONObject(data.toString(StandardCharsets.UTF_8.name()));
        }
    }
    private void export(RecordingSession session,String expectedState,String expectedAssessment,JSONObject checks)throws Exception {
        assertTrue(session.finished);JSONObject saved=readPublicReport();
        assertEquals(saved.toString(),expectedState,saved.getString("state"));
        assertEquals(expectedState,session.state);assertEquals("SIMULATED",saved.getJSONObject("metadata").getString("provenance"));
        assertEquals(saved.toString(),expectedAssessment,saved.getJSONObject("assessment").getString("driver_to_file"));
        JSONObject expected=replay.lastCapture().put("schema","android-fault-1").put("expected_state",expectedState)
            .put("expected_assessment",expectedAssessment).put("assertions",checks);
        File folder=new File(context.getFilesDir(),"qa-faults/"+testName.getMethodName()+"/"+session.files.name);
        assertTrue(folder.mkdirs());
        Files.write(new File(folder,"expected.json").toPath(),(expected.toString()+"\n").getBytes(StandardCharsets.UTF_8));
        Files.write(new File(folder,session.files.name+"_session.json").toPath(),(saved.toString()+"\n").getBytes(StandardCharsets.UTF_8));
        for(String key:session.accRate>0?new String[]{"ecg","acc"}:new String[]{"ecg"})
            try(InputStream input=session.files.read(key);OutputStream output=new FileOutputStream(new File(folder,session.files.name+"_"+key+".tsv"))) {
                byte[] block=new byte[8192];int count;while((count=input.read(block))!=-1)output.write(block,0,count);
            }
        exported=true;
    }
    @After public void after()throws Exception {
        try {
            RecordingSession session=RecordingService.session;
            if(session!=null&&!session.finished){session.requestStop();waitFor(()->session.finished,10_000);}
            DeviceConnection connection=RecordingService.connection;
            if(connection!=null&&!connection.finished){connection.requestDisconnect();waitFor(()->connection.finished,10_000);}
            if(!exported&&scenario!=null) {
                File folder=new File(context.getFilesDir(),"qa-faults/"+testName.getMethodName());folder.mkdirs();
                JSONObject incomplete=new JSONObject().put("scenario",scenario).put("test_failed_before_export",true)
                    .put("state",session==null?"none":session.state).put("error",session==null||session.error==null?JSONObject.NULL:session.error);
                Files.write(new File(folder,"incomplete.json").toPath(),incomplete.toString().getBytes(StandardCharsets.UTF_8));
            }
        } finally {
            RecordingSession session=RecordingService.session;
            DeviceConnection connection=RecordingService.connection;
            if((session==null||session.finished)&&(connection==null||connection.finished))AcquisitionBoards.testFactory=null;
            if(activity!=null)ui(()->activity.finish());
        }
    }
    private JSONObject quality(RecordingSession session,String key)throws Exception {return session.report.getJSONObject("assessment").getJSONObject("streams").getJSONObject(key).getJSONObject("quality");}
    private JSONObject checks()throws Exception{return new JSONObject().put("signal","finite ECG waveform and 3-axis motion; ECG512/ACC100 actual").put("raw_bytes_and_receipt_clocks_exact",true);}

    @Test public void aNormalRecordingUsesControlsServiceAndDirectFiles()throws Exception {
        install("normal",false);RecordingSession session=recording();healthy(session,1500);stop(session);
        assertTrue(quality(session,"ecg").getLong("samples_recorded")>=512);
        assertEquals(0,quality(session,"ecg").getInt("gap_count"));assertEquals(0,quality(session,"acc").getInt("gap_count"));
        export(session,"stopped","PASS",checks().put("minimum_ecg_samples",512).put("ecg_gap_count",0).put("acc_gap_count",0));
    }
    @Test public void bDisconnectReconnectKeepsTheSameRecordingAndReportsGap()throws Exception {
        install("disconnect",false);RecordingSession session=recording();
        waitFor(()->{try{return new JSONObject(replay.config_board("status")).getInt("generation")==2;}catch(Exception failure){throw new AssertionError(failure);}},5000);
        healthy(session,700);stop(session);assertEquals(2,session.report.getJSONArray("segments").length());
        assertTrue(quality(session,"ecg").getInt("gap_count")>=1);
        export(session,"stopped","PASS",checks().put("segments",2).put("minimum_ecg_gap_count",1).put("minimum_acc_gap_count",1));
    }
    @Test public void cMissingBatchesAreQuantifiedWithoutDisconnect()throws Exception {
        install("gap",false);RecordingSession session=recording();healthy(session,1700);stop(session);
        assertEquals(1,session.report.getJSONArray("segments").length());
        assertEquals(1,quality(session,"ecg").getInt("gap_count"));assertEquals(1,quality(session,"acc").getInt("gap_count"));
        assertEquals(32,quality(session,"ecg").getLong("missing_samples_estimated_from_gaps"));
        assertEquals(16,quality(session,"acc").getLong("missing_samples_estimated_from_gaps"));
        export(session,"stopped","PASS",checks().put("segments",1).put("ecg_gap_count",1).put("acc_gap_count",1).put("ecg_missing_estimate",32).put("acc_missing_estimate",16));
    }
    @Test public void dMissingAccelerationNeverDeclaresRecordingAndCancelWorks()throws Exception {
        install("missing_acc",false);connect();RecordingSession session=begin();healthy(session,1200);
        assertFalse(session.hasRecorded);assertEquals("starting",session.state);assertEquals("Cancel",button(R.id.start));
        stop(session);assertFalse(session.hasRecorded);assertEquals(0,replay.lastCapture().getJSONObject("source").getJSONObject("accepted").getJSONObject("acc").getInt("samples"));
        export(session,"cancelled","PASS",checks().put("never_ready",true).put("acc_samples",0));
    }
    @Test public void eDeviceClockWrapKeepsValuesAndDoesNotInventLoss()throws Exception {
        install("wrap",false);RecordingSession session=recording();healthy(session,1200);stop(session);
        assertEquals(0,quality(session,"ecg").getInt("gap_count"));
        JSONArray batches=replay.lastCapture().getJSONArray("batches");long previous=-1;boolean crossed=false;
        for(int i=0;i<batches.length();i++) {
            JSONObject batch=batches.getJSONObject(i);if(!batch.getString("stream").equals("ecg"))continue;
            long anchor=batch.getLong("anchor");if(previous>0xffff0000L&&anchor<0x10000L)crossed=true;previous=anchor;
        }
        assertTrue("The saved source ledger must actually cross the 32-bit device-clock boundary",crossed);
        export(session,"stopped","PASS",checks().put("device_clock_wrap",true).put("ecg_gap_count",0));
    }
    @Test public void fDeviceRestartStartsANewSegmentWithoutResettingFileIndices()throws Exception {
        install("reset",false);RecordingSession session=recording();healthy(session,1500);stop(session);
        assertEquals(2,session.report.getJSONArray("segments").length());
        export(session,"stopped","PASS",checks().put("segments",2).put("device_clock_reset",true));
    }
    @Test public void gWallClockStepPreservesReceiptAndDeviceClocks()throws Exception {
        install("utc_step",false);RecordingSession session=recording();healthy(session,1500);stop(session);
        assertEquals(0,quality(session,"ecg").getInt("gap_count"));
        export(session,"stopped","PASS",checks().put("utc_step_ns",2_000_000_000L).put("ecg_gap_count",0));
    }
    @Test public void hMalformedBatchFailsExplicitlyAndPreservesSavedPrefix()throws Exception {
        install("malformed",false);RecordingSession session=recording();waitFor(()->session.finished,5000);
        assertTrue(session.error,session.error.contains("malformed"));
        assertEquals(1,replay.lastCapture().getJSONObject("source").getInt("rejected_malformed_test_batches"));
        export(session,"failed","PASS",checks().put("rejected_malformed_test_batches",1).put("valid_prefix_retained",true));
    }
    @Test public void iDuplicateNativeBatchIsRejectedWithoutDuplicatingSamples()throws Exception {
        install("duplicate",false);RecordingSession session=recording();healthy(session,1400);stop(session);
        assertEquals(1,replay.lastCapture().getJSONObject("source").getInt("rejected_malformed_test_batches"));
        export(session,"stopped","PASS",checks().put("rejected_malformed_test_batches",1));
    }
    @Test public void jBurstDeliveryKeepsEveryAcceptedSample()throws Exception {
        install("burst",false);RecordingSession session=recording();healthy(session,1700);stop(session);
        assertEquals(0,quality(session,"ecg").getInt("gap_count"));
        export(session,"stopped","PASS",checks().put("burst_pause_ms",300).put("ecg_gap_count",0));
    }
    @Test public void kOptionalDiagnosticsFailureDoesNotStopMeasurementFiles()throws Exception {
        install("diagnostics_fail",true);RecordingSession session=recording();healthy(session,1300);stop(session);
        assertFalse(session.report.getJSONObject("completion").getJSONObject("diagnostics").getBoolean("complete"));
        assertEquals(1,session.report.getJSONObject("completion").getJSONObject("diagnostics").getInt("unwritten_records"));
        export(session,"stopped","PASS",checks().put("diagnostics_failure",true));
    }
    @Test public void lSourceToWriterOmissionCannotPassFinalVerification()throws Exception {
        install("counter_mismatch",false);RecordingSession session=recording();waitFor(()->session.finished,5000);
        assertTrue(session.error,session.error.contains("Independent counters disagree"));
        export(session,"failed","FAIL",checks().put("claimed_unwritten_ecg_samples",16).put("valid_prefix_retained",true));
    }
    @Test public void mCorruptedOutputCannotPassFinalVerification()throws Exception {
        install("file_corruption",false);RecordingSession session=recording();healthy(session,1200);stop(session);
        assertTrue(session.error,session.error.contains("Batch sequence mismatch"));
        export(session,"failed","FAIL",checks().put("corruption","first ECG file byte replaced with ASCII 9"));
    }
    @Test public void nRotationBackgroundNotificationStopUseTheSameCapture()throws Exception {
        install("normal",false);RecordingSession session=recording();DeviceConnection connection=RecordingService.connection;
        MainActivity previous=activity;ui(()->activity.recreate());
        AtomicReference<MainActivity> resumed=new AtomicReference<>();
        waitFor(()->{ui(()->{for(Activity current:ActivityLifecycleMonitorRegistry.getInstance().getActivitiesInStage(Stage.RESUMED))
            if(current instanceof MainActivity&&current!=previous)resumed.set((MainActivity)current);});return resumed.get()!=null;},5000);
        activity=resumed.get();assertSame(session,RecordingService.session);assertSame(connection,RecordingService.connection);
        ui(()->activity.moveTaskToBack(true));healthy(session,900);
        boolean sent=false;for(android.service.notification.StatusBarNotification entry:context.getSystemService(NotificationManager.class).getActiveNotifications()) {
            Notification.Action[] actions=entry.getNotification().actions;
            if(actions!=null&&actions.length>0){actions[0].actionIntent.send();sent=true;break;}
        }
        assertTrue("Notification action missing",sent);waitFor(()->session.finished,10_000);
        export(session,"stopped","PASS",checks().put("activity_recreated",true).put("notification_stop",true));
    }
    @Test public void oCancelBeforeSamplesThenReuseTheSameConnection()throws Exception {
        install("delayed_start",false);DeviceConnection connection=connect();RecordingSession first=begin();
        waitFor(()->replay!=null&&first.files!=null,5000);stop(first);
        assertFalse(first.hasRecorded);export(first,"cancelled","NO_DATA",checks().put("startup_cancel",true));
        // The next capture uses the retained prepared connection, without a second owner.
        waitFor(()->connection.deviceConnected,5000);RecordingSession second=begin();
        waitFor(()->second.hasRecorded||second.finished,8000);assertFalse(second.error,second.finished);
        healthy(second,300);stop(second);assertSame(connection,RecordingService.connection);
        export(second,"stopped","PASS",checks().put("connection_reused_after_cancel",true));
    }
}
