package org.ecghome.recorder;

import android.app.*;
import android.content.*;
import android.widget.*;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import androidx.test.runner.lifecycle.*;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.BooleanSupplier;
import org.junit.*;
import org.junit.runner.RunWith;
import static org.junit.Assert.*;

/** Real activity/service flow, deliberately targeting a nonexistent address. */
@RunWith(AndroidJUnit4.class)
public class AppFlowTest {
    private final Instrumentation instrumentation=InstrumentationRegistry.getInstrumentation();
    private MainActivity activity;
    private void ui(Runnable action){instrumentation.runOnMainSync(action);}
    private void waitFor(BooleanSupplier condition,long milliseconds)throws Exception {
        long end=System.nanoTime()+milliseconds*1_000_000;
        while(!condition.getAsBoolean() && System.nanoTime()<end)Thread.sleep(50);
        assertTrue("Timed out waiting for app state",condition.getAsBoolean());
    }
    private MainActivity resumed() {
        AtomicReference<MainActivity> found=new AtomicReference<>();
        ui(()->{for(Activity current:ActivityLifecycleMonitorRegistry.getInstance().getActivitiesInStage(Stage.RESUMED))
            if(current instanceof MainActivity)found.set((MainActivity)current);});
        return found.get();
    }
    @Before public void open()throws Exception {
        if(RecordingService.session!=null && !RecordingService.session.finished)throw new AssertionError("Previous recording still active");
        if(RecordingService.connection!=null && !RecordingService.connection.finished)throw new AssertionError("Previous connection still active");
        Intent launch=new Intent(instrumentation.getTargetContext(),MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        activity=(MainActivity)instrumentation.startActivitySync(launch);
        ui(()->((EditText)activity.findViewById(R.id.sensor)).setText("00:11:22:33:44:55"));
    }
    @After public void close()throws Exception {
        RecordingSession session=RecordingService.session;
        if(session!=null && !session.finished){session.requestStop();waitFor(()->session.finished,35_000);}
        DeviceConnection connection=RecordingService.connection;
        if(connection!=null && !connection.finished){connection.requestDisconnect();waitFor(()->connection.finished,35_000);}
        ui(()->{if(activity!=null)activity.finish();});
    }
    private DeviceConnection connect()throws Exception {
        DeviceConnection before=RecordingService.connection;
        ui(()->activity.findViewById(R.id.connect).performClick());
        waitFor(()->RecordingService.connection!=null && RecordingService.connection!=before,5_000);
        DeviceConnection connection=RecordingService.connection;
        waitFor(()->connection.finished || connection.status!=null,5_000);
        assertFalse("Connect failed: "+connection.error,connection.finished);
        assertNull(connection.error);
        Thread.sleep(700);
        ui(()->{
            assertFalse(activity.findViewById(R.id.start).isEnabled());
            assertEquals("Cancel connection",((Button)activity.findViewById(R.id.connect)).getText().toString());
            assertTrue(activity.findViewById(R.id.connect).isEnabled());
        });
        return connection;
    }
    private void assertServiceClosed(DeviceConnection connection)throws Exception {
        waitFor(()->connection.finished,35_000);
        assertFalse(String.valueOf(connection.error),String.valueOf(connection.error).contains("LinkageError"));
        waitFor(()->{
            ActivityManager manager=(ActivityManager)instrumentation.getTargetContext().getSystemService(Context.ACTIVITY_SERVICE);
            for(ActivityManager.RunningServiceInfo service:manager.getRunningServices(50))
                if(service.service.getClassName().equals(RecordingService.class.getName()))return false;
            return true;
        },5_000);
    }
    private java.util.Set<String> publicFiles()throws Exception {
        Context context=instrumentation.getTargetContext();android.net.Uri tree=RecordingFiles.location(context);
        java.util.Set<String> files=new java.util.TreeSet<>();
        if(tree==null)return files;
        android.net.Uri children=android.provider.DocumentsContract.buildChildDocumentsUriUsingTree(tree,
            android.provider.DocumentsContract.getTreeDocumentId(tree));
        try(android.database.Cursor cursor=context.getContentResolver().query(children,
            new String[]{android.provider.DocumentsContract.Document.COLUMN_DOCUMENT_ID},null,null,null)) {
            assertNotNull(cursor);while(cursor.moveToNext())files.add(cursor.getString(0));
        }
        return files;
    }
    @Test public void invalidFieldsDoNotStartRecording()throws Exception {
        RecordingSession before=RecordingService.session;
        for(String value:new String[]{"","0","65536"}) {
            ui(()->{
                ((EditText)activity.findViewById(R.id.ecg_rate)).setText(value);
                activity.findViewById(R.id.connect).performClick();
                String message=((TextView)activity.findViewById(R.id.status)).getText().toString();
                assertTrue(message,message.contains("rates"));
            });
            assertSame(before,RecordingService.session);
        }
    }
    @Test public void connectRotationAndCancelUseOneOwnerWithoutRecording()throws Exception {
        java.util.Set<String> beforeFiles=publicFiles();RecordingSession before=RecordingService.session;
        DeviceConnection connection=connect();
        // A duplicate explicit service request must not replace the connection owner.
        ui(()->activity.startForegroundService(new Intent(activity,RecordingService.class).setAction("connect")
            .putExtra("sensor","00:11:22:33:44:55").putExtra("ecg",512).putExtra("acc",104)));
        ui(()->activity.recreate());
        waitFor(()->resumed()!=null && resumed()!=activity,5_000);activity=resumed();
        ui(()->assertEquals("00:11:22:33:44:55",((EditText)activity.findViewById(R.id.sensor)).getText().toString()));
        assertSame(connection,RecordingService.connection);assertSame(before,RecordingService.session);
        Thread.sleep(700);
        ui(()->activity.findViewById(R.id.connect).performClick());
        assertServiceClosed(connection);Thread.sleep(700);
        assertSame(before,RecordingService.session);assertEquals(beforeFiles,publicFiles());
        ui(()->{
            assertEquals("Connect",((Button)activity.findViewById(R.id.connect)).getText().toString());
            assertFalse(activity.findViewById(R.id.start).isEnabled());
        });
    }
    @Test public void backgroundConnectionCanCancelFromNotification()throws Exception {
        DeviceConnection connection=connect();
        ui(()->activity.moveTaskToBack(true));assertFalse(connection.finished);
        NotificationManager manager=instrumentation.getTargetContext().getSystemService(NotificationManager.class);
        boolean stopped=false;
        for(android.service.notification.StatusBarNotification entry:manager.getActiveNotifications()) {
            Notification.Action[] actions=entry.getNotification().actions;
            if(actions!=null && actions.length>0){actions[0].actionIntent.send();stopped=true;break;}
        }
        assertTrue("Missing notification cancellation action",stopped);assertServiceClosed(connection);
    }
    @Test public void missingSensorRetriesWithoutCreatingRecordingFiles()throws Exception {
        java.util.Set<String> beforeFiles=publicFiles();RecordingSession previous=RecordingService.session;
        DeviceConnection connection=connect();
        waitFor(()->connection.finished || (connection.status!=null && connection.status.optInt("attempt_count")>=2),35_000);
        assertFalse("Stopped retrying: "+connection.error,connection.finished);assertNull(connection.error);
        waitFor(()->"Selected Movesense not found".equals(connection.lastConnectionFailure),5_000);
        waitFor(()->{
            AtomicReference<String> text=new AtomicReference<>();
            ui(()->text.set(((TextView)activity.findViewById(R.id.details)).getText().toString()));
            return text.get().contains("Selected Movesense not found");
        },3_000);
        assertSame(previous,RecordingService.session);assertEquals(beforeFiles,publicFiles());
        ui(()->activity.findViewById(R.id.connect).performClick());assertServiceClosed(connection);
        Thread.sleep(1_000);assertSame(previous,RecordingService.session);assertEquals(beforeFiles,publicFiles());
    }
    @Test public void recordingIsDisabledUntilVerifiedConnection()throws Exception {
        Thread.sleep(700);RecordingSession previous=RecordingService.session;
        ui(()->assertFalse(activity.findViewById(R.id.start).isEnabled()));
        DeviceConnection connection=connect();
        ui(()->assertFalse(activity.findViewById(R.id.start).isEnabled()));
        assertFalse(connection.deviceConnected);assertSame(previous,RecordingService.session);
        long handled=RecordingService.recordingRequestsHandled;
        ui(()->activity.startService(new Intent(activity,RecordingService.class).setAction("record")));
        waitFor(()->RecordingService.recordingRequestsHandled!=handled,5_000);
        assertSame("Rejected recording request created an owner",previous,RecordingService.session);
        assertFalse(connection.deviceConnected);
    }
    @Test public void immediateConnectCancelDoesNotAcquireLate()throws Exception {
        DeviceConnection previous=RecordingService.connection;RecordingSession previousRecording=RecordingService.session;
        java.util.Set<String> beforeFiles=publicFiles();
        ui(()->{activity.findViewById(R.id.connect).performClick();activity.findViewById(R.id.connect).performClick();});
        waitFor(()->RecordingService.connection!=null&&RecordingService.connection!=previous,5_000);
        DeviceConnection connection=RecordingService.connection;assertServiceClosed(connection);
        Thread.sleep(1_000);assertFalse(connection.deviceConnected);assertSame(previousRecording,RecordingService.session);
        assertEquals(beforeFiles,publicFiles());
    }
    @Test public void validationErrorSurvivesRefreshAndRotation()throws Exception {
        ui(()->{((EditText)activity.findViewById(R.id.ecg_rate)).setText("0");activity.findViewById(R.id.connect).performClick();});
        Thread.sleep(1200);
        ui(()->assertTrue(((TextView)activity.findViewById(R.id.status)).getText().toString().contains("rates")));
        ui(()->activity.recreate());waitFor(()->resumed()!=null&&resumed()!=activity,5000);activity=resumed();
        Thread.sleep(1200);
        ui(()->assertTrue(((TextView)activity.findViewById(R.id.status)).getText().toString().contains("rates")));
    }
    @Test public void unfinishedSessionIsVisibleAfterReopen()throws Exception {
        android.content.SharedPreferences values=RecordingFiles.preferences(instrumentation.getTargetContext());
        java.util.Map<String,?> before=values.getAll();RecordingSession previous=RecordingService.session;
        try {
            values.edit().putString("last_state","recording").putString("last_name","interrupted-test").apply();
            RecordingService.session=null;ui(()->activity.recreate());
            waitFor(()->resumed()!=null&&resumed()!=activity,5000);activity=resumed();Thread.sleep(700);
            ui(()->{String text=((TextView)activity.findViewById(R.id.details)).getText().toString();
                assertTrue(text,text.contains("Previous recording was interrupted"));assertTrue(text,text.contains("interrupted-test"));});
        }finally{
            RecordingService.session=previous;android.content.SharedPreferences.Editor restore=values.edit().clear();
            for(java.util.Map.Entry<String,?> value:before.entrySet())restore.putString(value.getKey(),value.getValue().toString());restore.commit();
        }
    }
    @Test public void unclosedWriterBlocksAnotherStart()throws Exception {
        RecordingSession previous=RecordingService.session;
        RecordingSession unclosed=new RecordingSession(instrumentation.getTargetContext(),"unused",512,104,false);
        unclosed.finished=true;unclosed.writerOpen=true;unclosed.state="failed";unclosed.error="Native release failed";
        try {
            RecordingService.session=unclosed;Thread.sleep(1200);
            ui(()->assertFalse(activity.findViewById(R.id.start).isEnabled()));
        }finally{RecordingService.session=previous;}
    }
    @Test public void settingsAreCollapsedAndApplyPersists()throws Exception {
        ui(()->{
            assertEquals(android.view.View.GONE,activity.findViewById(R.id.settings_panel).getVisibility());
            activity.findViewById(R.id.settings).performClick();
            assertEquals(android.view.View.VISIBLE,activity.findViewById(R.id.settings_panel).getVisibility());
            ((CheckBox)activity.findViewById(R.id.diagnostics)).setChecked(true);
            activity.findViewById(R.id.apply_settings).performClick();
            assertEquals(android.view.View.GONE,activity.findViewById(R.id.settings_panel).getVisibility());
        });
        ui(()->activity.recreate());waitFor(()->resumed()!=null&&resumed()!=activity,5000);activity=resumed();
        ui(()->{assertTrue(((CheckBox)activity.findViewById(R.id.diagnostics)).isChecked());
            ((CheckBox)activity.findViewById(R.id.diagnostics)).setChecked(false);activity.findViewById(R.id.apply_settings).performClick();});
    }
    @Test public void folderIsRequiredBeforeAnySessionStarts()throws Exception {
        android.content.SharedPreferences values=RecordingFiles.preferences(instrumentation.getTargetContext());
        String location=values.getString(RecordingFiles.LOCATION,null);assertNotNull(location);
        RecordingSession before=RecordingService.session;
        try {
            values.edit().remove(RecordingFiles.LOCATION).commit();ui(()->activity.recreate());
            waitFor(()->resumed()!=null&&resumed()!=activity,5000);activity=resumed();
            ui(()->{assertEquals(android.view.View.VISIBLE,activity.findViewById(R.id.settings_panel).getVisibility());
                assertFalse(activity.findViewById(R.id.start).isEnabled());
                assertTrue(((TextView)activity.findViewById(R.id.status)).getText().toString().contains("Choose a recording folder"));});
            assertSame(before,RecordingService.session);
        }finally{values.edit().putString(RecordingFiles.LOCATION,location).commit();}
    }
    @Test public void terminalOnlyAppendsAndCanBeHidden()throws Exception {
        java.util.concurrent.atomic.AtomicReference<String> prefix=new java.util.concurrent.atomic.AtomicReference<>();
        ui(()->prefix.set(((TextView)activity.findViewById(R.id.details)).getText().toString()));
        String message="chronology-check-"+System.nanoTime();TerminalLog.add(message);Thread.sleep(700);
        ui(()->{
            String text=((TextView)activity.findViewById(R.id.details)).getText().toString();
            assertTrue(text.startsWith(prefix.get()));assertTrue(text.contains(message));
            Button toggle=activity.findViewById(R.id.toggle_terminal);
            if(toggle.getText().toString().equals("Hide terminal"))toggle.performClick();
            assertEquals(android.view.View.GONE,activity.findViewById(R.id.status_scroll).getVisibility());
            assertEquals("Show terminal",toggle.getText().toString());toggle.performClick();
            assertEquals(android.view.View.VISIBLE,activity.findViewById(R.id.status_scroll).getVisibility());
            assertEquals("Hide terminal",toggle.getText().toString());
        });
    }

}
