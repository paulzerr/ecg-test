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
    private final ExecutorService worker=Executors.newSingleThreadExecutor();
    private final Handler main=new Handler(Looper.getMainLooper());
    private PowerManager.WakeLock wake;
    @Override public int onStartCommand(Intent intent,int flags,int startId) {
        if(intent==null)return START_NOT_STICKY;
        if("stop".equals(intent.getAction())) {
            if(session!=null && !session.finished)session.requestStop();
            else {stopForeground(STOP_FOREGROUND_REMOVE);stopSelf();}
            return START_NOT_STICKY;
        }
        if(session!=null && !session.finished)return START_NOT_STICKY;
        if(session!=null && session.writerOpen){stopSelf();return START_NOT_STICKY;}
        getSystemService(NotificationManager.class).createNotificationChannel(new NotificationChannel("recording","Recording",NotificationManager.IMPORTANCE_LOW));
        startForeground(1,notification("Starting"),ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE);
        wake=getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK,"ecghome:recording");
        wake.setReferenceCounted(false);wake.acquire(600_000);
        session=new RecordingSession(this,intent.getStringExtra("sensor"),intent.getIntExtra("ecg",512),intent.getIntExtra("acc",104),intent.getBooleanExtra("diagnostics",false));
        RecordingSession current=session;PowerManager.WakeLock currentWake=wake;
        worker.execute(()->{try{current.run();}finally{main.post(()->{
            if(currentWake.isHeld())currentWake.release();
            if(session==current){stopForeground(STOP_FOREGROUND_REMOVE);stopSelf();}
        });}});
        main.post(new Runnable(){
            int ticks=0;
            @Override public void run(){
                if(current.finished)return;
                if(++ticks%300==0)wake.acquire(600_000);
                if(Build.VERSION.SDK_INT<33 || checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)==PackageManager.PERMISSION_GRANTED)
                    getSystemService(NotificationManager.class).notify(1,notification(current.state));
                main.postDelayed(this,1000);
            }
        });
        return START_NOT_STICKY;
    }
    private Notification notification(String state) {
        PendingIntent open=PendingIntent.getActivity(this,0,new Intent(this,MainActivity.class),PendingIntent.FLAG_IMMUTABLE);
        PendingIntent stop=PendingIntent.getService(this,1,new Intent(this,RecordingService.class).setAction("stop"),PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this,"recording").setSmallIcon(android.R.drawable.ic_media_play)
            .setContentTitle("Movesense recorder").setContentText(state).setOngoing(true).setContentIntent(open)
            .addAction(new Notification.Action.Builder(null,"Stop",stop).build()).build();
    }
    @Override public void onDestroy(){if(session!=null && !session.finished)session.requestStop();worker.shutdown();super.onDestroy();}
    @Override public IBinder onBind(Intent intent){return null;}
}
