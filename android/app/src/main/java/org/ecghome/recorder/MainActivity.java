package org.ecghome.recorder;

import android.Manifest;
import android.app.Activity;
import android.bluetooth.*;
import android.bluetooth.le.*;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.provider.Settings;
import android.os.*;
import android.text.InputType;
import android.view.View;
import android.widget.*;
import java.util.*;

public final class MainActivity extends Activity {
    private EditText sensor,ecg,acc;
    private CheckBox diagnostics;
    private TextView status,details,device,lamp;
    private Button start,settings,permissions;
    private LinearLayout settingsPanel;
    private ScrollView settingsScroll,terminal;
    private String validationError,previousOutcome="Stopped",lastDiscovery="Waiting to scan";
    private BluetoothLeScanner scanner;
    private long lastSeen,scanRetryAt;
    private String scanTarget="";
    private boolean startPending;
    private RecordingSession launchingAfter;
    private int lampColor=-1;
    private final Handler main=new Handler(Looper.getMainLooper());
    private final ScanCallback discovery=new ScanCallback(){
        @Override public void onScanResult(int type,ScanResult result){main.post(()->{lastSeen=SystemClock.elapsedRealtime();lastDiscovery="Device found: "+result.getDevice().getAddress()+"  RSSI "+result.getRssi()+" dBm";});}
        @Override public void onScanFailed(int code){main.post(()->{lastDiscovery="Bluetooth discovery failed: "+code;stopDiscovery();scanRetryAt=SystemClock.elapsedRealtime()+30000;});}
    };
    private final Runnable refresh=new Runnable(){public void run(){
        RecordingSession s=RecordingService.session;boolean active=s!=null&&!s.finished;
        if(startPending&&s!=launchingAfter)startPending=false;
        boolean canStop=active&&s.hasRecorded&&!s.stopping.get();
        setText(start,active?(canStop?"Stop":s.stopping.get()?"Stopping":"Starting recording"):startPending?"Starting recording":"Start recording");
        start.setEnabled(canStop||(!active&&!startPending&&(s==null||!s.writerOpen)));
        settings.setEnabled(!active&&!startPending);
        String problem=RecordingSession.bluetoothProblem(MainActivity.this);
        updateDiscovery(active||startPending,problem);
        boolean found=problem==null&&(active?s.deviceConnected:lastSeen>0&&SystemClock.elapsedRealtime()-lastSeen<15000);
        int color=found?Color.rgb(39,155,91):Color.rgb(158,164,168);
        if(color!=lampColor){GradientDrawable light=new GradientDrawable();light.setShape(GradientDrawable.OVAL);light.setColor(color);lamp.setBackground(light);lamp.setContentDescription(found?"Device found":"Device not found");lampColor=color;}
        String selected=active?s.sensor:sensor.getText().toString().trim();
        String e=active?Integer.toString(s.ecgRate):ecg.getText().toString(),a=active?Integer.toString(s.accRate):acc.getText().toString();
        setText(device,"Movesense · "+selected+"\nECG "+e+" Hz · ACC "+(a.equals("0")?"off":a+" Hz"));
        String current=validationError!=null&&!active?validationError:s!=null?s.state:previousOutcome.split("\n")[0];
        if(!active&&validationError==null&&problem!=null)current=problem;
        setText(status,current+"  ·  "+(s==null?"00:00:00":s.timer()));
        permissions.setVisibility(!active&&(checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN)!=PackageManager.PERMISSION_GRANTED||
            checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)!=PackageManager.PERMISSION_GRANTED)?View.VISIBLE:View.GONE);
        String text="BLUETOOTH  "+(problem==null?"on":problem)+"\nDISCOVERY  "+(active?"managed by recorder":lastDiscovery)+"\n"+
            "DEVICE     Movesense "+selected+"\nREQUESTED  ECG "+e+" Hz / ACC "+a+" Hz\n"+
            "MODE       "+((active?s.diagnostics:diagnostics.isChecked())?"diagnostics":"normal")+"\n\n"+(s==null?previousOutcome:s.details());
        if(!details.getText().toString().equals(text))details.setText(text);
        main.postDelayed(this,500);
    }};
    @Override public void onCreate(Bundle saved){super.onCreate(saved);
        LinearLayout layout=new LinearLayout(this);layout.setOrientation(LinearLayout.VERTICAL);layout.setPadding(dp(20),dp(24),dp(20),dp(16));layout.setBackgroundColor(Color.rgb(250,250,248));
        LinearLayout header=new LinearLayout(this);header.setGravity(android.view.Gravity.CENTER_VERTICAL);layout.addView(header);
        lamp=new TextView(this);lamp.setId(R.id.device_lamp);header.addView(lamp,new LinearLayout.LayoutParams(dp(14),dp(14)));
        device=new TextView(this);device.setTextSize(13);device.setPadding(dp(12),0,dp(8),0);header.addView(device,new LinearLayout.LayoutParams(0,dp(48),1));
        settings=new Button(this);settings.setId(R.id.settings);settings.setText("Settings");settings.setOnClickListener(v->{showSettings(settingsPanel.getVisibility()!=View.VISIBLE);});header.addView(settings);
        settingsPanel=new LinearLayout(this);settingsPanel.setId(R.id.settings_panel);settingsPanel.setOrientation(LinearLayout.VERTICAL);settingsPanel.setVisibility(View.GONE);settingsScroll=new ScrollView(this);settingsScroll.setVisibility(View.GONE);settingsScroll.addView(settingsPanel);layout.addView(settingsScroll,new LinearLayout.LayoutParams(-1,0,1));
        sensor=field(settingsPanel,R.id.sensor,"Sensor serial or Bluetooth address","234130000644",false);
        ecg=field(settingsPanel,R.id.ecg_rate,"ECG Hz","512",true);acc=field(settingsPanel,R.id.acc_rate,"Acceleration Hz (0 = off)","104",true);
        diagnostics=new CheckBox(this);diagnostics.setId(R.id.diagnostics);diagnostics.setText("Diagnostics");settingsPanel.addView(diagnostics);
        android.content.SharedPreferences values=getPreferences(MODE_PRIVATE);
        sensor.setText(values.getString("sensor","234130000644"));ecg.setText(values.getString("ecg","512"));acc.setText(values.getString("acc","104"));diagnostics.setChecked(values.getBoolean("diagnostics",false));
        Button apply=new Button(this);apply.setId(R.id.apply_settings);apply.setText("Apply");apply.setOnClickListener(v->{if(saveSettings()){validationError=null;showSettings(false);((android.view.inputmethod.InputMethodManager)getSystemService(INPUT_METHOD_SERVICE)).hideSoftInputFromWindow(sensor.getWindowToken(),0);stopDiscovery();lastSeen=0;scanRetryAt=0;}});settingsPanel.addView(apply);
        start=new Button(this);start.setId(R.id.start);start.setText("Start recording");start.setOnClickListener(v->{RecordingSession s=RecordingService.session;if(s!=null&&!s.finished){startService(new Intent(this,RecordingService.class).setAction("stop"));return;}startRecording();});layout.addView(start);
        status=new TextView(this);status.setId(R.id.status);status.setTextSize(15);status.setPadding(0,dp(8),0,dp(18));layout.addView(status);
        permissions=new Button(this);permissions.setId(R.id.permissions);permissions.setText("Open app permissions");permissions.setOnClickListener(v->startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,Uri.parse("package:"+getPackageName()))));layout.addView(permissions);
        terminal=new ScrollView(this);terminal.setId(R.id.status_scroll);terminal.setFillViewport(true);terminal.setBackgroundColor(Color.rgb(20,25,28));
        details=new TextView(this);details.setId(R.id.details);details.setTypeface(Typeface.MONOSPACE);details.setTextSize(12);details.setTextColor(Color.rgb(191,211,198));details.setPadding(dp(14),dp(14),dp(14),dp(14));details.setTextIsSelectable(true);terminal.addView(details);
        layout.addView(terminal,new LinearLayout.LayoutParams(-1,0,1));setContentView(layout);
        previousOutcome=RecordingSession.previousOutcome(RecordingSession.latestFolder(this));if(saved!=null)validationError=saved.getString("validation_error");
    }
    private static void setText(TextView view,String text){if(!view.getText().toString().equals(text))view.setText(text);}
    private void showSettings(boolean show){settingsPanel.setVisibility(show?View.VISIBLE:View.GONE);settingsScroll.setVisibility(show?View.VISIBLE:View.GONE);terminal.setVisibility(show?View.GONE:View.VISIBLE);}
    private int dp(int value){return Math.round(value*getResources().getDisplayMetrics().density);}
    private EditText field(LinearLayout parent,int id,String label,String value,boolean numeric){
        TextView caption=new TextView(this);caption.setText(label);caption.setLabelFor(id);parent.addView(caption);
        EditText field=new EditText(this);field.setId(id);field.setSingleLine(true);field.setText(value);if(numeric)field.setInputType(InputType.TYPE_CLASS_NUMBER);parent.addView(field);return field;
    }
    private boolean saveSettings(){
        try{
            int e=Integer.parseInt(ecg.getText().toString()),a=Integer.parseInt(acc.getText().toString());
            if(e<=0||e>65535||a<0||a>65535||sensor.getText().toString().trim().isEmpty())throw new IllegalArgumentException("Check sensor and rates");
            getPreferences(MODE_PRIVATE).edit().putString("sensor",sensor.getText().toString().trim()).putString("ecg",Integer.toString(e)).putString("acc",Integer.toString(a)).putBoolean("diagnostics",diagnostics.isChecked()).apply();return true;
        }catch(NumberFormatException error){showError("Enter valid whole-number rates");}catch(IllegalArgumentException error){showError(error.getMessage());}return false;
    }
    private void startRecording(){
        validationError=null;if(!saveSettings())return;
        if(checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN)!=PackageManager.PERMISSION_GRANTED||checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)!=PackageManager.PERMISSION_GRANTED){
            requestPermissions(Build.VERSION.SDK_INT>=33?new String[]{Manifest.permission.BLUETOOTH_SCAN,Manifest.permission.BLUETOOTH_CONNECT,Manifest.permission.POST_NOTIFICATIONS}:new String[]{Manifest.permission.BLUETOOTH_SCAN,Manifest.permission.BLUETOOTH_CONNECT},1);return;
        }
        String problem=RecordingSession.bluetoothProblem(this);if(problem!=null){showError(problem);return;}
        stopDiscovery();showSettings(false);launchingAfter=RecordingService.session;startPending=true;start.setEnabled(false);start.setText("Starting recording");
        startForegroundService(new Intent(this,RecordingService.class).setAction("start").putExtra("sensor",sensor.getText().toString().trim()).putExtra("ecg",Integer.parseInt(ecg.getText().toString())).putExtra("acc",Integer.parseInt(acc.getText().toString())).putExtra("diagnostics",diagnostics.isChecked()));
    }
    private void updateDiscovery(boolean active,String problem){
        if(active||problem!=null){stopDiscovery();if(problem!=null){lastSeen=0;scanRetryAt=0;lastDiscovery=problem;}return;}
        String target=sensor.getText().toString().trim();if(target.isEmpty())return;
        if(scanner!=null&&!scanTarget.equals(target)){stopDiscovery();lastSeen=0;}
        if(scanner!=null||SystemClock.elapsedRealtime()<scanRetryAt)return;
        BluetoothAdapter adapter=getSystemService(BluetoothManager.class).getAdapter();scanner=adapter.getBluetoothLeScanner();
        if(scanner==null){lastDiscovery="Bluetooth scanner unavailable";return;}
        ScanFilter.Builder filter=new ScanFilter.Builder();
        try{
            if(target.contains(":"))filter.setDeviceAddress(target.toUpperCase(Locale.ROOT));else filter.setDeviceName(target.startsWith("Movesense ")?target:"Movesense "+target);
            scanTarget=target;lastDiscovery="Searching for selected device";scanner.startScan(Collections.singletonList(filter.build()),new ScanSettings.Builder().setScanMode(ScanSettings.SCAN_MODE_LOW_POWER).build(),discovery);
        }catch(IllegalArgumentException|IllegalStateException|SecurityException failure){lastDiscovery="Discovery: "+failure.getMessage();stopDiscovery();scanRetryAt=SystemClock.elapsedRealtime()+30000;}
    }
    private void stopDiscovery(){if(scanner!=null){try{scanner.stopScan(discovery);}catch(IllegalStateException|SecurityException failure){lastDiscovery="Discovery stopped: "+failure.getMessage();}scanner=null;}}
    private void showError(String message){validationError=message;status.setText(message);}
    @Override public void onRequestPermissionsResult(int code,String[] permissions,int[] results){super.onRequestPermissionsResult(code,permissions,results);if(code==1&&results.length>=2&&results[0]==PackageManager.PERMISSION_GRANTED&&results[1]==PackageManager.PERMISSION_GRANTED)startRecording();else showError("Bluetooth permission required");}
    @Override public void onResume(){super.onResume();main.post(refresh);}
    @Override public void onPause(){main.removeCallbacks(refresh);stopDiscovery();super.onPause();}
    @Override public void onSaveInstanceState(Bundle saved){saved.putString("validation_error",validationError);super.onSaveInstanceState(saved);}
}
