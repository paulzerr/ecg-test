package org.ecghome.recorder;

import android.app.*;
import android.bluetooth.*;
import android.content.*;
import android.os.ParcelFileDescriptor;
import android.widget.*;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import androidx.test.runner.lifecycle.*;
import brainflow.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.BooleanSupplier;
import org.json.*;
import org.junit.*;
import org.junit.runner.RunWith;
import org.junit.runners.MethodSorters;
import static org.junit.Assert.*;

/** Opt-in recordings through the actual app, phone radio and physical sensor. */
@RunWith(AndroidJUnit4.class)
@FixMethodOrder(MethodSorters.NAME_ASCENDING)
public class PhysicalRecordingTest {
    private final Instrumentation instrumentation=InstrumentationRegistry.getInstrumentation();
    private final Context context=instrumentation.getTargetContext();
    private MainActivity activity;
    private BluetoothAdapter adapter;
    private String sensor;
    private void waitFor(BooleanSupplier condition,long milliseconds)throws Exception {
        long end=System.nanoTime()+milliseconds*1_000_000;
        while(!condition.getAsBoolean() && System.nanoTime()<end)Thread.sleep(100);
        RecordingSession session=RecordingService.session;
        assertTrue("Timed out: "+(session==null?"no session":session.state+"; "+session.error+"; "+session.lastConnectionFailure),condition.getAsBoolean());
    }
    private void ui(Runnable action){instrumentation.runOnMainSync(action);}
    private void shell(String command)throws Exception {
        try(ParcelFileDescriptor result=instrumentation.getUiAutomation().executeShellCommand(command);
            InputStream input=new ParcelFileDescriptor.AutoCloseInputStream(result)){while(input.read()!=-1){} }
    }
    private void bluetooth(boolean enabled)throws Exception {
        shell("svc bluetooth "+(enabled?"enable":"disable"));
        waitFor(()->adapter.getState()==(enabled?BluetoothAdapter.STATE_ON:BluetoothAdapter.STATE_OFF),20_000);
    }
    private JSONObject read(File file)throws Exception {
        return new JSONObject(new String(Files.readAllBytes(file.toPath()),StandardCharsets.UTF_8));
    }
    private JSONObject readPublicReport()throws Exception {
        android.net.Uri uri=android.net.Uri.parse(RecordingFiles.preferences(context).getString("last_report",null));
        try(InputStream input=context.getContentResolver().openInputStream(uri);ByteArrayOutputStream data=new ByteArrayOutputStream()) {
            byte[] buffer=new byte[8192];int size;while((size=input.read(buffer))!=-1)data.write(buffer,0,size);
            return new JSONObject(data.toString(StandardCharsets.UTF_8.name()));
        }
    }
    @Before public void before()throws Exception {
        sensor=InstrumentationRegistry.getArguments().getString("physical_sensor");
        Assume.assumeTrue("Specify physical_sensor to authorize real recording",sensor!=null&&!sensor.isEmpty());
        shell("input keyevent KEYCODE_WAKEUP");shell("wm dismiss-keyguard");
        adapter=context.getSystemService(BluetoothManager.class).getAdapter();assertNotNull(adapter);
        if(RecordingService.session!=null&&!RecordingService.session.finished)throw new AssertionError("Recording already active");
        if(RecordingService.connection!=null&&!RecordingService.connection.finished)throw new AssertionError("Connection already active");
        activity=(MainActivity)instrumentation.startActivitySync(new Intent(context,MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        ui(()->{
            ((EditText)activity.findViewById(R.id.sensor)).setText(sensor);
            ((EditText)activity.findViewById(R.id.ecg_rate)).setText("512");
            ((EditText)activity.findViewById(R.id.acc_rate)).setText("104");
            ((CheckBox)activity.findViewById(R.id.diagnostics)).setChecked(false);
        });
    }
    @After public void after()throws Exception {
        if(sensor==null)return;
        shell("input keyevent KEYCODE_WAKEUP");
        RecordingSession session=RecordingService.session;
        if(session!=null&&!session.finished){session.requestStop();waitFor(()->session.finished,40_000);}
        disconnect();
        if(activity!=null)ui(()->activity.finish());
    }
    private MainActivity resumed() {
        AtomicReference<MainActivity> found=new AtomicReference<>();
        ui(()->{for(Activity current:ActivityLifecycleMonitorRegistry.getInstance().getActivitiesInStage(Stage.RESUMED))
            if(current instanceof MainActivity)found.set((MainActivity)current);});
        return found.get();
    }
    private void rotate()throws Exception {
        MainActivity previous=activity;ui(()->activity.recreate());
        waitFor(()->resumed()!=null&&resumed()!=previous,5_000);activity=resumed();
    }
    private boolean buttonEnabled(int id) {
        AtomicReference<Boolean> enabled=new AtomicReference<>();ui(()->enabled.set(activity.findViewById(id).isEnabled()));return enabled.get();
    }
    private java.util.Set<String> publicFiles()throws Exception {
        android.net.Uri tree=RecordingFiles.location(context);assertNotNull(tree);
        android.net.Uri children=android.provider.DocumentsContract.buildChildDocumentsUriUsingTree(tree,
            android.provider.DocumentsContract.getTreeDocumentId(tree));
        java.util.Set<String> files=new java.util.TreeSet<>();
        try(android.database.Cursor cursor=context.getContentResolver().query(children,
            new String[]{android.provider.DocumentsContract.Document.COLUMN_DOCUMENT_ID},null,null,null)) {
            assertNotNull(cursor);while(cursor.moveToNext())files.add(cursor.getString(0));
        }
        return files;
    }
    private DeviceConnection connect()throws Exception {
        DeviceConnection existing=RecordingService.connection;
        if(existing!=null&&!existing.finished) {
            waitFor(()->existing.deviceConnected||existing.finished,65_000);
            assertFalse(existing.error,existing.finished);return existing;
        }
        shell("input keyevent KEYCODE_WAKEUP");shell("wm dismiss-keyguard");
        waitFor(()->buttonEnabled(R.id.connect),5_000);
        ui(()->activity.findViewById(R.id.connect).performClick());
        waitFor(()->RecordingService.connection!=null&&RecordingService.connection!=existing,5_000);
        DeviceConnection connection=RecordingService.connection;
        waitFor(()->connection.deviceConnected||connection.finished,65_000);
        assertFalse("Connect failed: "+connection.error+"; "+connection.lastConnectionFailure,connection.finished);
        waitFor(()->buttonEnabled(R.id.start),5_000);
        return connection;
    }
    private void disconnect()throws Exception {
        DeviceConnection connection=RecordingService.connection;
        if(connection!=null&&!connection.finished) {
            ui(()->activity.startService(new Intent(activity,RecordingService.class).setAction("disconnect")));
            waitFor(()->connection.finished,35_000);
        }
    }
    private RecordingSession start()throws Exception {
        connect();
        shell("input keyevent KEYCODE_WAKEUP");shell("wm dismiss-keyguard");
        waitFor(()->buttonEnabled(R.id.start),5_000);
        RecordingSession previous=RecordingService.session;
        // A real tap resets Android's user-activity timer; performClick() does not.
        AtomicReference<int[]> tap=new AtomicReference<>();
        ui(()->{android.view.View button=activity.findViewById(R.id.start);int[] point=new int[2];button.getLocationOnScreen(point);
            point[0]+=button.getWidth()/2;point[1]+=button.getHeight()/2;tap.set(point);});
        shell("input tap "+tap.get()[0]+" "+tap.get()[1]);
        waitFor(()->RecordingService.session!=null&&RecordingService.session!=previous,5_000);
        RecordingSession session=RecordingService.session;
        waitFor(()->session.state.equals("recording")||session.finished,65_000);
        assertFalse("Start failed: "+session.error+"; "+session.lastConnectionFailure,session.finished);
        waitFor(()->{AtomicReference<Boolean> ready=new AtomicReference<>();ui(()->ready.set(
            "Stop recording".contentEquals(((Button)activity.findViewById(R.id.start)).getText())&&activity.findViewById(R.id.start).isEnabled()));return ready.get();},5000);
        ui(()->{
            assertEquals("Stop recording",((Button)activity.findViewById(R.id.start)).getText().toString());
            assertTrue(activity.findViewById(R.id.start).isEnabled());
            assertEquals("Device found",activity.findViewById(R.id.device_lamp).getContentDescription());
            assertTrue(((TextView)activity.findViewById(R.id.details)).getText().toString().contains(session.folder.getName()));
        });
        assertTrue(session.files.name,session.files.name.matches("movesense_hr2_[0-9]{8}_[0-9]{6}_[0-9]{3}"));
        return session;
    }
    private void healthy(RecordingSession session,long milliseconds)throws Exception {
        long end=System.nanoTime()+milliseconds*1_000_000L;
        while(System.nanoTime()<end){assertFalse(session.error,session.finished);assertEquals("recording",session.state);Thread.sleep(200);}
    }
    private JSONObject stop(RecordingSession session)throws Exception {
        ui(()->activity.findViewById(R.id.start).performClick());
        waitFor(()->session.finished,40_000);
        assertEquals(session.error,"stopped",session.state);assertFalse(session.writerOpen);
        waitFor(()->{AtomicReference<Boolean> ready=new AtomicReference<>();ui(()->ready.set("Start recording".contentEquals(((Button)activity.findViewById(R.id.start)).getText())));return ready.get();},5000);
        JSONObject assessment=session.report.getJSONObject("assessment");
        assertEquals(assessment.toString(),"PASS",assessment.getString("driver_to_file"));
        assertTrue(assessment.toString(),assessment.getDouble("recording_timeline_seconds_estimated")>0);
        assertTrue(assessment.getJSONObject("streams").getJSONObject("ecg").getJSONObject("quality").has("gap_percent_of_recording_estimated"));
        assertTrue(assessment.toString(),assessment.getJSONObject("streams").getJSONObject("ecg").getLong("samples")>0);
        return assessment;
    }
    @Test public void aBluetoothOffThenOnRecordsWithScreenOff()throws Exception {
        bluetooth(false);
        // Construct the native backend while off, reproducing the original cache bug.
        File evidence=new File(context.getCacheDir(),"off-evidence-"+System.nanoTime());assertTrue(evidence.mkdir());
        BrainFlowInputParams params=new BrainFlowInputParams();params.serial_number=sensor;
        params.other_info=new JSONObject().put("evidence_folder",evidence.getAbsolutePath()).toString();
        BoardShim board=new BoardShim(1003,params);board.prepare_session();
        try {
            board.start_stream(1024);
            waitFor(()->{try{return new JSONObject(board.config_board("status")).getInt("attempt_count")>0&&
                new JSONObject(board.config_board("attempt:0")).optString("reason","").contains("Bluetooth is off");
            }catch(Exception failure){throw new AssertionError(failure);}},5_000);
        }finally{board.release_session();}
        RecordingSession previous=RecordingService.session;
        ui(()->activity.findViewById(R.id.connect).performClick());
        AtomicReference<String> message=new AtomicReference<>();
        Thread.sleep(1200);ui(()->message.set(((TextView)activity.findViewById(R.id.status)).getText().toString()));
        assertTrue(message.get(),message.get().contains("Bluetooth is off"));assertSame(previous,RecordingService.session);
        bluetooth(true);RecordingSession session=start();healthy(session,15_000);
        ui(()->activity.moveTaskToBack(true));shell("input keyevent KEYCODE_SLEEP");
        healthy(session,45_000);
        shell("input keyevent KEYCODE_WAKEUP");
        // Use the same notification action available to the user while backgrounded.
        boolean sent=false;
        for(android.service.notification.StatusBarNotification entry:context.getSystemService(NotificationManager.class).getActiveNotifications()) {
            Notification.Action[] actions=entry.getNotification().actions;
            if(actions!=null&&actions.length>0){actions[0].actionIntent.send();sent=true;break;}
        }
        assertTrue("Missing notification Stop",sent);waitFor(()->session.finished,40_000);
        assertEquals(session.error,"stopped",session.state);assertFalse(session.writerOpen);
        JSONObject assessment=session.report.getJSONObject("assessment");
        assertEquals(assessment.toString(),"PASS",assessment.getString("driver_to_file"));
        assertTrue(assessment.toString(),assessment.getDouble("recording_timeline_seconds_estimated")>0);
        assertTrue(assessment.getJSONObject("streams").getJSONObject("ecg").getJSONObject("quality").has("gap_percent_of_recording_estimated"));
        assertTrue(assessment.toString(),assessment.getJSONObject("streams").getJSONObject("ecg").getLong("samples")>=25_000);
        assertTrue(assessment.toString(),assessment.getJSONObject("streams").getJSONObject("acc").getLong("samples")>=5_000);
    }
    @Test public void bBluetoothPowerLossReconnectsSameSession()throws Exception {
        bluetooth(true);RecordingSession session=start();
        for(int cycle=0;cycle<2;cycle++) {
            Thread.sleep(5000);bluetooth(false);
            waitFor(()->session.state.contains("Bluetooth is off")||session.finished,4000);assertFalse(session.error,session.finished);
            Thread.sleep(3000);bluetooth(true);
            waitFor(()->session.state.equals("recording")||session.finished,65_000);assertFalse(session.error,session.finished);
        }
        Thread.sleep(10_000);stop(session);
        JSONArray segments=session.report.getJSONArray("segments");
        assertTrue(segments.toString(),segments.length()>=3);
    }
    @Test public void cEcgOnlyDiagnosticsThenAnotherNormalStart()throws Exception {
        bluetooth(true);ui(()->{
            ((EditText)activity.findViewById(R.id.acc_rate)).setText("0");
            ((CheckBox)activity.findViewById(R.id.diagnostics)).setChecked(true);
        });
        RecordingSession first=start();Thread.sleep(10_000);stop(first);
        assertFalse(first.files.dataUris.containsKey("acc"));assertTrue(readPublicReport().getJSONArray("diagnostics_log").length()>0);
        assertFalse("Finalized private journal remains",first.folder.exists());
        disconnect();
        ui(()->{
            ((EditText)activity.findViewById(R.id.acc_rate)).setText("104");
            ((CheckBox)activity.findViewById(R.id.diagnostics)).setChecked(false);
        });
        RecordingSession second=start();Thread.sleep(10_000);stop(second);
        assertNotEquals(first.folder,second.folder);assertFalse(readPublicReport().has("diagnostics_log"));assertEquals(2,second.files.dataUris.size());
    }
    @Test public void dIdleDiscoveryThenShortRecording()throws Exception {
        bluetooth(true);
        waitFor(()->{AtomicReference<Boolean> found=new AtomicReference<>();ui(()->found.set("Device found".equals(activity.findViewById(R.id.device_lamp).getContentDescription())));return found.get();},30_000);
        ui(()->{Button toggle=activity.findViewById(R.id.toggle_terminal);if(toggle.getText().toString().equals("Show terminal"))toggle.performClick();
            activity.findViewById(R.id.settings).performClick();assertEquals(android.view.View.VISIBLE,activity.findViewById(R.id.settings_panel).getVisibility());activity.findViewById(R.id.apply_settings).performClick();});
        RecordingSession session=start();healthy(session,10_000);
        ui(()->{
            assertFalse(((TextView)activity.findViewById(R.id.status)).getText().toString().contains("00:00:00"));
            ScrollView console=activity.findViewById(R.id.status_scroll);console.fullScroll(android.view.View.FOCUS_DOWN);
        });
        Thread.sleep(500);ui(()->{
            ScrollView console=activity.findViewById(R.id.status_scroll);
            if(console.getChildAt(0).getHeight()>console.getHeight())assertTrue(console.getScrollY()>0);
        });
        stop(session);
    }

    @Test public void eConnectedIdleCreatesNoRecordingAndKeepsConnectionAcrossTwoCaptures()throws Exception {
        bluetooth(true);java.util.Set<String> beforeFiles=publicFiles();RecordingSession before=RecordingService.session;
        DeviceConnection connection=connect();
        assertNotNull(connection.status);long generation=connection.status.getLong("generation");
        Thread.sleep(3_000);
        assertSame(before,RecordingService.session);assertEquals(beforeFiles,publicFiles());
        assertTrue(connection.deviceConnected);assertEquals("connected",connection.state);
        ui(()->{
            assertEquals("Disconnect",((Button)activity.findViewById(R.id.connect)).getText().toString());
            assertTrue(activity.findViewById(R.id.start).isEnabled());
        });
        RecordingSession first=start();healthy(first,5_000);stop(first);
        waitFor(()->connection.deviceConnected&&"connected".equals(connection.state),5_000);
        assertEquals(generation,connection.status.getLong("generation"));
        ui(()->activity.startService(new Intent(activity,RecordingService.class).setAction("stop")));
        Thread.sleep(500);assertTrue("Repeated Stop disconnected retained connection",connection.deviceConnected);
        assertFalse(connection.finished);
        RecordingSession second=start();healthy(second,5_000);stop(second);
        assertSame(connection,RecordingService.connection);
        waitFor(()->connection.deviceConnected&&"connected".equals(connection.state),5_000);
        assertEquals(generation,connection.status.getLong("generation"));
        assertNotEquals(first.files.name,second.files.name);
    }
    @Test public void fCancelRecordingBeforeFirstOutputThenRecordNormally()throws Exception {
        bluetooth(true);DeviceConnection connection=connect();RecordingSession previous=RecordingService.session;
        // Both clicks occur before the main thread delivers the queued service commands.
        ui(()->{activity.findViewById(R.id.start).performClick();
            assertTrue(activity.findViewById(R.id.start).isEnabled());
            assertEquals("Cancel",((Button)activity.findViewById(R.id.start)).getText().toString());
            activity.findViewById(R.id.start).performClick();});
        waitFor(()->RecordingService.session!=null&&RecordingService.session!=previous,5_000);
        RecordingSession cancelled=RecordingService.session;
        waitFor(()->cancelled.finished,35_000);
        assertFalse(cancelled.error,cancelled.hasRecorded);assertFalse(cancelled.writerOpen);
        assertEquals(cancelled.error,"cancelled",cancelled.state);Thread.sleep(1_000);
        assertFalse("Cancelled session became recording",cancelled.hasRecorded);
        waitFor(()->connection.deviceConnected&&buttonEnabled(R.id.start),5_000);
        RecordingSession next=start();healthy(next,5_000);stop(next);
        assertSame(connection,RecordingService.connection);
    }
    @Test public void gCancelConnectingDoesNotAcquireLateAndCanConnectAgain()throws Exception {
        bluetooth(true);DeviceConnection before=RecordingService.connection;java.util.Set<String> beforeFiles=publicFiles();
        ui(()->{activity.findViewById(R.id.connect).performClick();
            assertEquals("Cancel connection",((Button)activity.findViewById(R.id.connect)).getText().toString());
            assertTrue(activity.findViewById(R.id.connect).isEnabled());activity.findViewById(R.id.connect).performClick();});
        waitFor(()->RecordingService.connection!=null&&RecordingService.connection!=before,5_000);
        DeviceConnection cancelled=RecordingService.connection;waitFor(()->cancelled.finished,35_000);
        Thread.sleep(1_000);assertFalse(cancelled.deviceConnected);assertEquals(beforeFiles,publicFiles());
        DeviceConnection next=connect();assertNotSame(cancelled,next);assertTrue(next.deviceConnected);
    }

    @Test public void hActivityRecreationKeepsConnectedAndRecordingOwners()throws Exception {
        bluetooth(true);DeviceConnection connection=connect();rotate();
        waitFor(()->buttonEnabled(R.id.start),5_000);assertSame(connection,RecordingService.connection);
        RecordingSession session=start();healthy(session,3_000);rotate();
        assertSame(connection,RecordingService.connection);assertSame(session,RecordingService.session);
        waitFor(()->buttonEnabled(R.id.start),5_000);
        ui(()->assertEquals("Stop recording",((Button)activity.findViewById(R.id.start)).getText().toString()));
        healthy(session,3_000);stop(session);
    }

    @Test public void iEnduranceTargetProfileScreenOff()throws Exception {
        String argument=InstrumentationRegistry.getArguments().getString("endurance_seconds");
        Assume.assumeTrue("Endurance requires explicit endurance_seconds",argument!=null);
        long seconds=Long.parseLong(argument);
        assertTrue("Endurance duration must be 1..604800 seconds",seconds>0&&seconds<=604800);
        bluetooth(true);RecordingSession session=start();
        ui(()->activity.moveTaskToBack(true));shell("input keyevent KEYCODE_SLEEP");
        long deadline=System.nanoTime()+seconds*1_000_000_000L;
        // QA telemetry once a minute, never individual samples. The production
        // recorder has no extra deadline or monitoring added by this test.
        while(System.nanoTime()<deadline) {
            assertFalse(session.error,session.finished);
            System.out.println("QA_ENDURANCE elapsed_seconds="+(seconds-(deadline-System.nanoTime())/1_000_000_000L)
                +" state="+session.state+" heap_bytes="+(Runtime.getRuntime().totalMemory()-Runtime.getRuntime().freeMemory())
                +" battery_percent="+context.getSystemService(android.os.BatteryManager.class).getIntProperty(android.os.BatteryManager.BATTERY_PROPERTY_CAPACITY)
                +" thermal_status="+context.getSystemService(android.os.PowerManager.class).getCurrentThermalStatus());
            Thread.sleep(Math.min(60_000,Math.max(1,(deadline-System.nanoTime())/1_000_000L)));
        }
        shell("input keyevent KEYCODE_WAKEUP");
        activity=(MainActivity)instrumentation.startActivitySync(new Intent(context,MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        waitFor(()->resumed()!=null,5_000);activity=resumed();
        waitFor(()->session.state.equals("recording")||session.finished,65_000);
        assertFalse(session.error,session.finished);stop(session);
    }

}
