package org.ecghome.recorder;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.*;
import android.text.InputType;
import android.widget.*;

public final class MainActivity extends Activity {
    private EditText sensor,ecg,acc;
    private CheckBox diagnostics;
    private TextView status;
    private Button start,stop;
    private final Handler main=new Handler(Looper.getMainLooper());
    private final Runnable refresh=new Runnable(){public void run(){
        RecordingSession s=RecordingService.session;boolean active=s!=null&&!s.finished;
        start.setEnabled(!active);stop.setEnabled(active);sensor.setEnabled(!active);ecg.setEnabled(!active);acc.setEnabled(!active);diagnostics.setEnabled(!active);
        if(s!=null)status.setText(s.state+(s.error==null?"":"\n"+s.error)+(s.folder==null?"":"\n\n"+s.folder.getAbsolutePath()));
        main.postDelayed(this,1000);
    }};
    @Override public void onCreate(Bundle saved){super.onCreate(saved);
        LinearLayout layout=new LinearLayout(this);layout.setOrientation(LinearLayout.VERTICAL);layout.setPadding(32,40,32,32);
        sensor=field(layout,"Sensor serial or Bluetooth address","234130000644",false);
        ecg=field(layout,"ECG Hz","512",true);acc=field(layout,"Acceleration Hz (0 = off)","104",true);
        diagnostics=new CheckBox(this);diagnostics.setText("Diagnostics");layout.addView(diagnostics);
        start=new Button(this);start.setText("Start recording");start.setOnClickListener(v->startRecording());layout.addView(start);
        stop=new Button(this);stop.setText("Stop");stop.setOnClickListener(v->startService(new Intent(this,RecordingService.class).setAction("stop")));layout.addView(stop);
        status=new TextView(this);status.setText("Stopped");status.setTextSize(17);status.setTextIsSelectable(true);layout.addView(status);
        ScrollView scroll=new ScrollView(this);scroll.addView(layout);setContentView(scroll);
    }
    private EditText field(LinearLayout parent,String label,String value,boolean numeric) {
        TextView caption=new TextView(this);caption.setText(label);parent.addView(caption);
        EditText field=new EditText(this);field.setSingleLine(true);field.setText(value);
        if(numeric)field.setInputType(InputType.TYPE_CLASS_NUMBER);parent.addView(field);return field;
    }
    private void startRecording(){
        if(checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN)!=PackageManager.PERMISSION_GRANTED || checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)!=PackageManager.PERMISSION_GRANTED){
            requestPermissions(Build.VERSION.SDK_INT>=33?new String[]{Manifest.permission.BLUETOOTH_SCAN,Manifest.permission.BLUETOOTH_CONNECT,Manifest.permission.POST_NOTIFICATIONS}:
                new String[]{Manifest.permission.BLUETOOTH_SCAN,Manifest.permission.BLUETOOTH_CONNECT},1);return;
        }
        try{
            int e=Integer.parseInt(ecg.getText().toString()),a=Integer.parseInt(acc.getText().toString());
            if(e<=0||e>65535||a<0||a>65535||sensor.getText().toString().trim().isEmpty())throw new IllegalArgumentException("Check sensor and rates");
            startForegroundService(new Intent(this,RecordingService.class).setAction("start").putExtra("sensor",sensor.getText().toString().trim())
                .putExtra("ecg",e).putExtra("acc",a).putExtra("diagnostics",diagnostics.isChecked()));
        }catch(IllegalArgumentException error){status.setText(error.getMessage());}
    }
    @Override public void onRequestPermissionsResult(int code,String[] permissions,int[] results){super.onRequestPermissionsResult(code,permissions,results);
        if(code==1 && results.length>=2 && results[0]==PackageManager.PERMISSION_GRANTED && results[1]==PackageManager.PERMISSION_GRANTED)startRecording();
        else status.setText("Bluetooth permission required");
    }
    @Override public void onResume(){super.onResume();main.post(refresh);}
    @Override public void onPause(){main.removeCallbacks(refresh);super.onPause();}
}
