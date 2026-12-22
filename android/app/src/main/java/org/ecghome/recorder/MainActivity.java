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
import android.provider.DocumentsContract;
import android.os.*;
import android.text.InputType;
import android.view.View;
import android.widget.*;
import java.util.*;

public final class MainActivity extends Activity {
    private EditText sensor,ecg,acc;
    private CheckBox diagnostics;
    private TextView status,details,device,lamp;
    private Button connect,start,settings,permissions,location,toggleTerminal;
    private int terminalCursor;
    private boolean terminalVisible;
    private LinearLayout settingsPanel;
    private ScrollView settingsScroll,terminal;
    private String validationError,previousOutcome="Stopped",lastDiscovery="Waiting to scan";
    private BluetoothLeScanner scanner;
    private long lastSeen,scanRetryAt;
    private String scanTarget="";
    private boolean startPending;
    private long recordingRequest;
    private RecordingSession launchingAfter;
    private DeviceConnection connectingAfter;
    private boolean connectPending;
    private int lampColor=-1;
    private final Handler main=new Handler(Looper.getMainLooper());
    private final ScanCallback discovery=new ScanCallback(){
        @Override public void onScanResult(int type,ScanResult result){main.post(()->{lastSeen=SystemClock.elapsedRealtime();lastDiscovery="Device found: "+result.getDevice().getAddress()+"  RSSI "+result.getRssi()+" dBm";});}
        @Override public void onScanFailed(int code){main.post(()->{lastDiscovery="Bluetooth discovery failed: "+code;stopDiscovery();scanRetryAt=SystemClock.elapsedRealtime()+30000;});}
    };
    private final Runnable refresh=new Runnable(){public void run(){
        RecordingSession s=RecordingService.session;boolean active=s!=null&&!s.finished;
        DeviceConnection c=RecordingService.connection;boolean linking=c!=null&&!c.finished;
        if(startPending&&(s!=launchingAfter||RecordingService.recordingRequestsHandled!=recordingRequest))startPending=false;
        if(connectPending&&c!=connectingAfter)connectPending=false;
        if(startPending&&!linking)startPending=false;
        boolean ready=linking&&c.deviceConnected&&!c.stopping.get()&&!active;
        setText(start,active?(s.stopping.get()?"Stopping":s.hasRecorded?"Stop recording":"Cancel"):startPending?"Cancel":"Start recording");
        start.setEnabled((active&&!s.stopping.get())||startPending||(ready&&(s==null||!s.writerOpen)));
        setText(connect,linking?(c.stopping.get()?"Disconnecting":active||startPending?(active&&s.hasRecorded&&!s.deviceConnected?"Reconnecting":"Connected"):ready?"Disconnect":"Cancel connection"):connectPending?"Cancel connection":"Connect");
        connect.setEnabled(!active&&!startPending&&(!linking||!c.stopping.get())&&(s==null||!s.writerOpen));
        settings.setEnabled(!linking&&!connectPending&&!startPending&&!active);
        String problem=RecordingSession.bluetoothProblem(MainActivity.this);
        TerminalLog.changed("bluetooth",problem==null?"Bluetooth on":problem);
        updateDiscovery(linking||connectPending||startPending,problem);
        boolean found=problem==null&&(active?s.deviceConnected:linking?c.deviceConnected:lastSeen>0&&SystemClock.elapsedRealtime()-lastSeen<15000);
        int color=found?Color.rgb(39,155,91):Color.rgb(158,164,168);
        if(color!=lampColor){GradientDrawable light=new GradientDrawable();light.setShape(GradientDrawable.OVAL);light.setColor(color);lamp.setBackground(light);lamp.setContentDescription(found?"Device found":"Device not found");lampColor=color;}
        String selected=linking?c.sensor:sensor.getText().toString().trim();
        String e=linking?Integer.toString(c.ecgRate):ecg.getText().toString(),a=linking?Integer.toString(c.accRate):acc.getText().toString();
        setText(device,"Movesense · "+selected+"\nECG "+e+" Hz · ACC "+(a.equals("0")?"off":a+" Hz"));
        if(!linking&&found)TerminalLog.changed("device","Found Movesense "+selected);
        String current=validationError!=null&&!active?validationError:active?s.state:linking?c.state:s!=null?s.state:previousOutcome.split("\n")[0];
        if(!active&&validationError==null) {
            if(RecordingFiles.location(MainActivity.this)==null)current="Choose a recording folder in Settings";
            else if(problem!=null)current=problem;
        }
        setText(status,current+"  ·  "+(s==null?"00:00:00":s.timer()));
        permissions.setVisibility(!linking&&(checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN)!=PackageManager.PERMISSION_GRANTED||
            checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)!=PackageManager.PERMISSION_GRANTED)?View.VISIBLE:View.GONE);
        String[] messages=TerminalLog.since(terminalCursor);
        boolean atBottom=terminal.getScrollY()+terminal.getHeight()>=details.getHeight()-dp(20);
        for(String message:messages){details.append(message);terminalCursor++;}
        if(messages.length>0&&atBottom&&terminalVisible)terminal.post(()->terminal.fullScroll(View.FOCUS_DOWN));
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
        location=new Button(this);location.setId(R.id.recording_location);location.setText(RecordingFiles.label(RecordingFiles.location(this)));
        location.setOnClickListener(v->chooseLocation());settingsPanel.addView(location);
        diagnostics=new CheckBox(this);diagnostics.setId(R.id.diagnostics);diagnostics.setText("Diagnostics");settingsPanel.addView(diagnostics);
        android.content.SharedPreferences values=getPreferences(MODE_PRIVATE);
        sensor.setText(values.getString("sensor","234130000644"));ecg.setText(values.getString("ecg","512"));acc.setText(values.getString("acc","104"));diagnostics.setChecked(values.getBoolean("diagnostics",false));terminalVisible=values.getBoolean("terminal_visible",false);
        Button apply=new Button(this);apply.setId(R.id.apply_settings);apply.setText("Apply");apply.setOnClickListener(v->{if(saveSettings()){validationError=null;showSettings(false);((android.view.inputmethod.InputMethodManager)getSystemService(INPUT_METHOD_SERVICE)).hideSoftInputFromWindow(sensor.getWindowToken(),0);stopDiscovery();lastSeen=0;scanRetryAt=0;}});settingsPanel.addView(apply);
        connect=new Button(this);connect.setId(R.id.connect);connect.setText("Connect");connect.setOnClickListener(v->{
            DeviceConnection c=RecordingService.connection;
            if(connectPending||(c!=null&&!c.finished)){connectPending=false;startService(new Intent(this,RecordingService.class).setAction("disconnect"));return;}
            connectDevice();
        });layout.addView(connect);
        start=new Button(this);start.setId(R.id.start);start.setText("Start recording");start.setEnabled(false);start.setOnClickListener(v->{
            RecordingSession s=RecordingService.session;
            if(startPending||(s!=null&&!s.finished)){startService(new Intent(this,RecordingService.class).setAction("stop"));return;}
            startRecording();
        });layout.addView(start);
        status=new TextView(this);status.setId(R.id.status);status.setTextSize(15);status.setPadding(0,dp(8),0,dp(18));layout.addView(status);
        permissions=new Button(this);permissions.setId(R.id.permissions);permissions.setText("Open app permissions");permissions.setOnClickListener(v->startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,Uri.parse("package:"+getPackageName()))));layout.addView(permissions);
        toggleTerminal=new Button(this);toggleTerminal.setId(R.id.toggle_terminal);toggleTerminal.setText(terminalVisible?"Hide terminal":"Show terminal");
        toggleTerminal.setOnClickListener(v->{terminalVisible=!terminalVisible;getPreferences(MODE_PRIVATE).edit().putBoolean("terminal_visible",terminalVisible).apply();
            toggleTerminal.setText(terminalVisible?"Hide terminal":"Show terminal");terminal.setVisibility(terminalVisible?View.VISIBLE:View.GONE);});layout.addView(toggleTerminal);
        terminal=new ScrollView(this);terminal.setId(R.id.status_scroll);terminal.setFillViewport(true);terminal.setBackgroundColor(Color.rgb(20,25,28));
        details=new TextView(this);details.setId(R.id.details);details.setTypeface(Typeface.MONOSPACE);details.setTextSize(12);details.setTextColor(Color.rgb(191,211,198));details.setPadding(dp(14),dp(14),dp(14),dp(14));details.setTextIsSelectable(true);terminal.addView(details);
        layout.addView(terminal,new LinearLayout.LayoutParams(-1,0,1));setContentView(layout);
        previousOutcome=RecordingFiles.previousOutcome(this);if(saved!=null)validationError=saved.getString("validation_error");
        if((RecordingService.session==null||RecordingService.session.finished)&&!previousOutcome.equals("Stopped"))TerminalLog.changed("previous",previousOutcome.split("\n")[0]+"; "+RecordingFiles.preferences(this).getString("last_name",""));
        if(RecordingFiles.location(this)==null){showSettings(true);validationError="Choose a recording folder in Settings";}
        else showSettings(false);
    }
    private static void setText(TextView view,String text){if(!view.getText().toString().equals(text))view.setText(text);}
    private void showSettings(boolean show){settingsPanel.setVisibility(show?View.VISIBLE:View.GONE);settingsScroll.setVisibility(show?View.VISIBLE:View.GONE);
        toggleTerminal.setVisibility(show?View.GONE:View.VISIBLE);terminal.setVisibility(!show&&terminalVisible?View.VISIBLE:View.GONE);}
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
    private void connectDevice(){
        validationError=null;if(!saveSettings())return;
        if(checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN)!=PackageManager.PERMISSION_GRANTED||checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)!=PackageManager.PERMISSION_GRANTED){
            requestPermissions(Build.VERSION.SDK_INT>=33?new String[]{Manifest.permission.BLUETOOTH_SCAN,Manifest.permission.BLUETOOTH_CONNECT,Manifest.permission.POST_NOTIFICATIONS}:new String[]{Manifest.permission.BLUETOOTH_SCAN,Manifest.permission.BLUETOOTH_CONNECT},1);return;
        }
        String problem=RecordingSession.bluetoothProblem(this);if(problem!=null){showError(problem);return;}
        stopDiscovery();showSettings(false);connectingAfter=RecordingService.connection;connectPending=true;
        connect.setText("Cancel connection");start.setEnabled(false);settings.setEnabled(false);
        startForegroundService(new Intent(this,RecordingService.class).setAction("connect").putExtra("sensor",sensor.getText().toString().trim()).putExtra("ecg",Integer.parseInt(ecg.getText().toString())).putExtra("acc",Integer.parseInt(acc.getText().toString())).putExtra("diagnostics",diagnostics.isChecked()));
    }
    private void startRecording(){
        validationError=null;
        DeviceConnection c=RecordingService.connection;
        if(c==null||c.finished||!c.deviceConnected||c.stopping.get())return;
        try{RecordingFiles.validate(this,RecordingFiles.location(this));}catch(Exception failure){showSettings(true);showError(failure.getMessage());return;}
        showSettings(false);launchingAfter=RecordingService.session;recordingRequest=RecordingService.recordingRequestsHandled;startPending=true;
        start.setText("Cancel");start.setEnabled(true);connect.setEnabled(false);
        startService(new Intent(this,RecordingService.class).setAction("record"));
    }
    private void updateDiscovery(boolean active,String problem){
        if(AcquisitionBoards.injected(this)){stopDiscovery();return;}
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
    private void chooseLocation(){
        Intent picker=new Intent(Intent.ACTION_OPEN_DOCUMENT_TREE).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION|
            Intent.FLAG_GRANT_WRITE_URI_PERMISSION|Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION|Intent.FLAG_GRANT_PREFIX_URI_PERMISSION);
        Uri selected=RecordingFiles.location(this);
        picker.putExtra(DocumentsContract.EXTRA_INITIAL_URI,selected==null?
            DocumentsContract.buildDocumentUri("com.android.externalstorage.documents","primary:Download/recordings"):selected);
        startActivityForResult(picker,2);
    }
    @Override public void onActivityResult(int request,int result,Intent data){super.onActivityResult(request,result,data);
        if(request==2&&result==RESULT_OK&&data!=null)try{
            RecordingFiles.select(this,data);validationError=null;location.setText(RecordingFiles.label(RecordingFiles.location(this)));
            TerminalLog.add("Folder: "+RecordingFiles.label(RecordingFiles.location(this)));
        }catch(Exception failure){showError("Cannot use recording folder: "+failure.getMessage());}
    }
    private void showError(String message){validationError=message;status.setText(message);TerminalLog.changed("validation",message);}
    @Override public void onRequestPermissionsResult(int code,String[] permissions,int[] results){super.onRequestPermissionsResult(code,permissions,results);if(code==1&&results.length>=2&&results[0]==PackageManager.PERMISSION_GRANTED&&results[1]==PackageManager.PERMISSION_GRANTED)connectDevice();else showError("Bluetooth permission required");}
    @Override public void onResume(){super.onResume();main.post(refresh);}
    @Override public void onPause(){main.removeCallbacks(refresh);stopDiscovery();super.onPause();}
    @Override public void onSaveInstanceState(Bundle saved){saved.putString("validation_error",validationError);super.onSaveInstanceState(saved);}
}
