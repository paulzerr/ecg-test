package org.ecghome.recorder;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.*;
import android.text.InputType;
import android.widget.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

public final class MainActivity extends Activity {
    private EditText sensor,ecg,acc;
    private CheckBox diagnostics;
    private TextView status;
    private Button start,stop;
    private final Handler main=new Handler(Looper.getMainLooper());
    private final Runnable refresh=new Runnable(){public void run(){
        RecordingSession s=RecordingService.session;boolean active=s!=null&&!s.finished;
        start.setEnabled(!active);stop.setEnabled(active);sensor.setEnabled(!active);ecg.setEnabled(!active);acc.setEnabled(!active);diagnostics.setEnabled(!active);
        if(s!=null)status.setText(s.state+(active?"\nConnection attempt "+s.connectionAttempts:"")+
            (!active || s.lastConnectionFailure==null || s.state.equals("recording")?"":"\nLast connection failure: "+s.lastConnectionFailure)+
            (s.error==null?"":"\n"+s.error)+(s.folder==null?"":"\n\n"+s.folder.getAbsolutePath()));
        main.postDelayed(this,1000);
    }};
    @Override public void onCreate(Bundle saved){super.onCreate(saved);
        LinearLayout layout=new LinearLayout(this);layout.setOrientation(LinearLayout.VERTICAL);layout.setPadding(32,40,32,32);
        sensor=field(layout,R.id.sensor,"Sensor serial or Bluetooth address","234130000644",false);
        ecg=field(layout,R.id.ecg_rate,"ECG Hz","512",true);acc=field(layout,R.id.acc_rate,"Acceleration Hz (0 = off)","104",true);
        diagnostics=new CheckBox(this);diagnostics.setId(R.id.diagnostics);diagnostics.setText("Diagnostics");layout.addView(diagnostics);
        start=new Button(this);start.setId(R.id.start);start.setText("Start recording");start.setOnClickListener(v->startRecording());layout.addView(start);
        stop=new Button(this);stop.setId(R.id.stop);stop.setText("Stop");stop.setOnClickListener(v->startService(new Intent(this,RecordingService.class).setAction("stop")));layout.addView(stop);
        status=new TextView(this);status.setId(R.id.status);status.setText("Stopped");status.setTextSize(17);status.setTextIsSelectable(true);layout.addView(status);
        Button share=new Button(this);share.setId(R.id.share_details);share.setText("Share session details");share.setOnClickListener(v->shareDetails());layout.addView(share);
        ScrollView scroll=new ScrollView(this);scroll.addView(layout);setContentView(scroll);
    }
    private EditText field(LinearLayout parent,int id,String label,String value,boolean numeric) {
        TextView caption=new TextView(this);caption.setText(label);caption.setLabelFor(id);parent.addView(caption);
        EditText field=new EditText(this);field.setId(id);field.setSingleLine(true);field.setText(value);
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
        }catch(NumberFormatException error){status.setText("Enter valid whole-number rates");}
        catch(IllegalArgumentException error){status.setText(error.getMessage());}
    }
    private void shareDetails(){
        RecordingSession current=RecordingService.session;
        File folder=current==null?null:current.folder;
        if(folder==null) {
            File[] folders=new File(getExternalFilesDir(null),"recordings").listFiles();
            if(folders!=null)for(File candidate:folders)
                if(candidate.isDirectory() && candidate.getName().endsWith(".brainflow") &&
                    (folder==null || candidate.lastModified()>folder.lastModified()))folder=candidate;
        }
        if(folder==null){status.setText("No recording session yet");return;}
        try {
            StringBuilder details=new StringBuilder("Movesense session: "+folder.getName()+"\n");
            for(String name:new String[]{"metadata.json","attempts.json","completion.json","assessment.json"}) {
                File file=new File(folder,name);if(!file.exists())continue;
                details.append('\n').append(name).append('\n');
                if(file.length()>65536)details.append("Too large to share as text: ").append(file.getAbsolutePath()).append('\n');
                else details.append(new String(Files.readAllBytes(file.toPath()),StandardCharsets.UTF_8));
            }
            startActivity(Intent.createChooser(new Intent(Intent.ACTION_SEND).setType("text/plain")
                .putExtra(Intent.EXTRA_SUBJECT,"Movesense session details").putExtra(Intent.EXTRA_TEXT,details.toString()),"Share session details"));
        }catch(IOException failure){status.setText("Could not read session details: "+failure.getMessage());}
    }
    @Override public void onRequestPermissionsResult(int code,String[] permissions,int[] results){super.onRequestPermissionsResult(code,permissions,results);
        if(code==1 && results.length>=2 && results[0]==PackageManager.PERMISSION_GRANTED && results[1]==PackageManager.PERMISSION_GRANTED)startRecording();
        else status.setText("Bluetooth permission required");
    }
    @Override public void onResume(){super.onResume();main.post(refresh);}
    @Override public void onPause(){main.removeCallbacks(refresh);super.onPause();}
}
