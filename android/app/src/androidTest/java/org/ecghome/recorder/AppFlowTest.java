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

/** Real activity/service flow, deliberately targeting an absent virtual sensor. */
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
        Intent launch=new Intent(instrumentation.getTargetContext(),MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        activity=(MainActivity)instrumentation.startActivitySync(launch);
        ui(()->((EditText)activity.findViewById(R.id.sensor)).setText("00:11:22:33:44:55"));
    }
    @After public void close()throws Exception {
        RecordingSession session=RecordingService.session;
        if(session!=null && !session.finished){session.requestStop();waitFor(()->session.finished,35_000);}
        ui(()->{if(activity!=null)activity.finish();});
    }
    private RecordingSession start(boolean twice)throws Exception {
        RecordingSession before=RecordingService.session;
        ui(()->{activity.findViewById(R.id.start).performClick();if(twice)activity.findViewById(R.id.start).performClick();});
        waitFor(()->RecordingService.session!=null && RecordingService.session!=before,5_000);
        RecordingSession session=RecordingService.session;
        waitFor(()->session.folder!=null && (!session.state.equals("starting") || session.finished),5_000);
        assertFalse("Start failed: "+session.error,session.finished);
        assertNull(session.error);
        return session;
    }
    private void assertServiceClosed(RecordingSession session)throws Exception {
        waitFor(()->session.finished,5_000);
        assertFalse("Writer still open: "+session.error,session.writerOpen);
        assertFalse(String.valueOf(session.error),String.valueOf(session.error).contains("LinkageError"));
        waitFor(()->{
            ActivityManager manager=(ActivityManager)instrumentation.getTargetContext().getSystemService(Context.ACTIVITY_SERVICE);
            for(ActivityManager.RunningServiceInfo service:manager.getRunningServices(50))
                if(service.service.getClassName().equals(RecordingService.class.getName()))return false;
            return true;
        },5_000);
    }
    @Test public void invalidFieldsDoNotStartRecording()throws Exception {
        RecordingSession before=RecordingService.session;
        for(String value:new String[]{"","0","65536"}) {
            ui(()->{
                ((EditText)activity.findViewById(R.id.ecg_rate)).setText(value);
                activity.findViewById(R.id.start).performClick();
                String message=((TextView)activity.findViewById(R.id.status)).getText().toString();
                assertTrue(message,message.contains("rates"));
            });
            assertSame(before,RecordingService.session);
        }
    }
    @Test public void doubleStartRotationAndStopUseOneSession()throws Exception {
        RecordingSession session=start(true);
        ui(()->activity.recreate());
        waitFor(()->resumed()!=null && resumed()!=activity,5_000);
        activity=resumed();
        ui(()->assertEquals("00:11:22:33:44:55",((EditText)activity.findViewById(R.id.sensor)).getText().toString()));
        assertSame(session,RecordingService.session);
        ui(()->activity.findViewById(R.id.stop).performClick());
        assertServiceClosed(session);
    }
    @Test public void backgroundRecordingCanStopFromNotification()throws Exception {
        RecordingSession session=start(false);
        ui(()->activity.moveTaskToBack(true));
        assertFalse(session.finished);
        NotificationManager manager=instrumentation.getTargetContext().getSystemService(NotificationManager.class);
        boolean stopped=false;
        for(android.service.notification.StatusBarNotification entry:manager.getActiveNotifications()) {
            Notification.Action[] actions=entry.getNotification().actions;
            if(actions!=null && actions.length>0){actions[0].actionIntent.send();stopped=true;break;}
        }
        assertTrue("Missing notification Stop action",stopped);
        assertServiceClosed(session);
    }
    @Test public void missingSensorRetriesUntilUserStops()throws Exception {
        RecordingSession session=start(false);
        waitFor(()->{
            java.io.File attempts=new java.io.File(session.folder,"attempts.json");
            try{return new org.json.JSONArray(new String(java.nio.file.Files.readAllBytes(attempts.toPath()),java.nio.charset.StandardCharsets.UTF_8)).length()>=2;}
            catch(java.io.IOException|org.json.JSONException notReady){return session.finished;}
        },30_000);
        assertFalse("Stopped retrying: "+session.error,session.finished);
        assertNull(session.error);
        org.json.JSONArray attempts=new org.json.JSONArray(new String(java.nio.file.Files.readAllBytes(
            new java.io.File(session.folder,"attempts.json").toPath()),java.nio.charset.StandardCharsets.UTF_8));
        assertEquals("Selected Movesense not found",attempts.getJSONObject(0).getString("reason"));
        ui(()->activity.findViewById(R.id.stop).performClick());
        assertServiceClosed(session);
    }
}
