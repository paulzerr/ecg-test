package org.ecghome.recorder;
import android.app.*;
import android.content.Intent;
import android.Manifest;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.os.*;
import java.util.concurrent.*;
public final class RecordingService extends Service {
    static volatile RecordingSession session;
    static volatile DeviceConnection connection;
    static volatile long recordingRequestsHandled;
    private final ExecutorService worker=Executors.newSingleThreadExecutor();
    private final Handler main=new Handler(Looper.getMainLooper());
    private PowerManager.WakeLock wake;
    @Override public int onStartCommand(Intent intent,int flags,int startId) {
        if(intent==null)return START_NOT_STICKY;
        String action=intent.getAction();DeviceConnection current=connection;
        if("stop".equals(action)) {
            if(session!=null&&!session.finished)session.requestStop();
            // A repeated Stop never disconnects a retained idle connection.
            else if(current==null||current.finished){stopForeground(STOP_FOREGROUND_REMOVE);stopSelf();}
            return START_NOT_STICKY;
        }
        if("disconnect".equals(action)) {
            if(current!=null&&!current.finished)current.requestDisconnect();
            return START_NOT_STICKY;
        }
        if("record".equals(action)) {
            if(current==null||current.requestRecording()==null)
                TerminalLog.add("Recording not started: connection is not ready or another writer is active");
            recordingRequestsHandled++;
            return START_NOT_STICKY;
        }
        if(!"connect".equals(action))return START_NOT_STICKY;
        if(current!=null&&!current.finished)return START_NOT_STICKY;
        if(session!=null&&(!session.finished||session.writerOpen))return START_NOT_STICKY;
        getSystemService(NotificationManager.class).createNotificationChannel(new NotificationChannel("recording","Recording",NotificationManager.IMPORTANCE_LOW));
        startForeground(1,notification("Connecting"),ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE);
        wake=getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK,"ecghome:recording");
        wake.setReferenceCounted(false);wake.acquire(600_000);
        current=new DeviceConnection(this,intent.getStringExtra("sensor"),intent.getIntExtra("ecg",512),intent.getIntExtra("acc",104),intent.getBooleanExtra("diagnostics",false));
        connection=current;
        DeviceConnection owned=current;PowerManager.WakeLock currentWake=wake;
        worker.execute(()->{try{owned.run();}finally{main.post(()->{
            if(currentWake.isHeld())currentWake.release();
            if(connection==owned){stopForeground(STOP_FOREGROUND_REMOVE);stopSelf();}
        });}});
        main.post(new Runnable(){
            int ticks=0;
            @Override public void run(){
                if(owned.finished)return;
                if(++ticks%300==0)currentWake.acquire(600_000);
                RecordingSession capture=session;
                String state=capture!=null&&!capture.finished?capture.state:owned.state;
                if(Build.VERSION.SDK_INT<33 || checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)==PackageManager.PERMISSION_GRANTED)
                    getSystemService(NotificationManager.class).notify(1,notification(state));
                main.postDelayed(this,1000);
            }
        });
        return START_NOT_STICKY;
    }
    private Notification notification(String state) {
        PendingIntent open=PendingIntent.getActivity(this,0,new Intent(this,MainActivity.class),PendingIntent.FLAG_IMMUTABLE);
        boolean recording=session!=null&&!session.finished;
        PendingIntent stop=PendingIntent.getService(this,recording?1:2,new Intent(this,RecordingService.class).setAction(recording?"stop":"disconnect"),PendingIntent.FLAG_IMMUTABLE);
        String label=recording?(session.hasRecorded?"Stop recording":"Cancel"):connection!=null&&connection.deviceConnected?"Disconnect":"Cancel connection";
        return new Notification.Builder(this,"recording").setSmallIcon(android.R.drawable.ic_media_play)
            .setContentTitle("Movesense recorder").setContentText(state).setOngoing(true).setContentIntent(open)
            .addAction(new Notification.Action.Builder(null,label,stop).build()).build();
    }
    @Override public void onDestroy(){if(connection!=null&&!connection.finished)connection.requestDisconnect();worker.shutdown();super.onDestroy();}
    @Override public IBinder onBind(Intent intent){return null;}
}
