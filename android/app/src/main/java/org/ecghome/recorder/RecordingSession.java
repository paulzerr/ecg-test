package org.ecghome.recorder;

import android.content.Context;
import android.Manifest;
import android.bluetooth.*;
import android.content.pm.PackageManager;
import android.os.Process;
import android.os.SystemClock;
import brainflow.BoardShim;
import brainflow.BrainFlowInputParams;
import org.json.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.UUID;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicBoolean;

/** One owner for native acquisition, file readiness and final verification. */
final class RecordingSession {
    private static final String PROCESS_ID=UUID.randomUUID().toString();
    final AtomicBoolean stopping=new AtomicBoolean();
    volatile String state="starting",error=null;
    volatile String lastConnectionFailure=null;
    volatile int connectionAttempts=0;
    volatile File folder;
    volatile boolean writerOpen=false,finished=false;
    private final Context context;
    private final String sensor;
    private final int ecgRate,accRate;
    private final boolean diagnostics;
    private final ScheduledExecutorService deadlines=Executors.newSingleThreadScheduledExecutor();
    private final Object persistenceLock=new Object();
    private ScheduledFuture<?> deadline;
    private BoardShim board;
    private JSONObject status;
    private boolean started=false,everRecorded=false;
    private final JSONArray segments=new JSONArray(),attempts=new JSONArray();
    RecordingSession(Context context,String sensor,int ecgRate,int accRate,boolean diagnostics) {
        this.context=context;this.sensor=sensor;this.ecgRate=ecgRate;this.accRate=accRate;this.diagnostics=diagnostics;
    }
    static String bluetoothProblem(Context context) {
        if(context.checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN)!=PackageManager.PERMISSION_GRANTED ||
            context.checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)!=PackageManager.PERMISSION_GRANTED)
            return "Bluetooth permission required";
        BluetoothManager manager=context.getSystemService(BluetoothManager.class);
        BluetoothAdapter adapter=manager==null?null:manager.getAdapter();
        if(adapter==null)return "This device does not support Bluetooth";
        return adapter.isEnabled()?null:"Bluetooth is off. Turn it on to continue.";
    }
    static File latestFolder(Context context) {
        File storage=context.getExternalFilesDir(null);
        if(storage==null)return null;
        File latest=null;File[] folders=new File(storage,"recordings").listFiles();
        if(folders!=null)for(File candidate:folders)
            if(candidate.isDirectory()&&candidate.getName().endsWith(".brainflow")&&
                (latest==null||candidate.getName().compareTo(latest.getName())>0))latest=candidate;
        return latest;
    }
    static String previousOutcome(File folder) {
        if(folder==null)return "Stopped";
        File completion=new File(folder,"completion.json");
        String text;
        try {
            if(!completion.exists())text="Previous recording was interrupted. Files retained.";
            else {
                JSONObject result=new JSONObject(new String(Files.readAllBytes(completion.toPath()),StandardCharsets.UTF_8));
                text="Previous session: "+result.getString("state");
                if(!result.isNull("error"))text+="\n"+result.getString("error");
                if(!result.optBoolean("writer_closed")||!new File(folder,"assessment.json").exists())
                    text+="\nRecording was not fully verified.";
            }
        }catch(IOException|JSONException failure){text="Could not read previous session: "+failure.getMessage();}
        return text+"\n\n"+folder.getAbsolutePath();
    }
    synchronized void requestStop() {
        if(stopping.get())return;
        state="stopping";
        deadline=deadlines.schedule(()->{
            if(finished)return;
            error="Stop deadline exceeded; files not declared closed";state="failed";
            try {
                if(folder!=null)write("stop-timeout.json",new JSONObject().put("error",error)
                    .put("writer_closed",false).put("monotonic_ns",System.nanoTime()));
            }catch(Exception failure){error+="; could not save timeout: "+failure;}
        },30,TimeUnit.SECONDS);
        stopping.set(true);
    }
    void run() {
        try {
            if(ecgRate<=0 || accRate<0 || sensor==null || sensor.isEmpty())throw new IllegalArgumentException("Select sensor and rates");
            File storage=context.getExternalFilesDir(null);
            if(storage==null)throw new IOException("Recording storage is unavailable");
            File root=new File(storage,"recordings");
            folder=new File(root,System.currentTimeMillis()+"_"+UUID.randomUUID()+".brainflow");
            if(!folder.mkdirs())throw new IOException("Could not create session folder");
            File evidence=new File(folder,"device-before");if(!evidence.mkdir())throw new IOException("Could not create evidence folder");
            JSONObject streams=new JSONObject().put("ecg",stream(ecgRate,"int32le","ADC counts",1));
            if(accRate>0)streams.put("acc",stream(accRate,"float32le","m/s^2",3));
            JSONObject host=new JSONObject().put("process_id",PROCESS_ID).put("pid",Process.myPid())
                .put("boot_id",bootIdentity()).put("created_utc_ms",System.currentTimeMillis())
                .put("created_monotonic_ns",System.nanoTime()).put("created_elapsed_realtime_ns",SystemClock.elapsedRealtimeNanos());
            JSONObject metadata=new JSONObject().put("format","movesense-brainflow-1").put("sensor_family","movesense")
                .put("provenance","PHYSICAL").put("session_id",UUID.randomUUID()).put("requested_sensor",sensor)
                .put("host",host).put("streams",streams).put("brainflow","5.24.0")
                .put("driver_build",new JSONObject(asset("driver-build.json")))
                .put("acquisition","native C++ GSP").put("device_timestamp_anchor","first sample")
                .put("batch_index","host assigned, not a sensor packet counter")
                .put("timestamp_channel","host batch receipt UTC; original device anchor retained separately")
                .put("periodic_fsync",false);
            write("metadata.json",metadata);
            BrainFlowInputParams params=new BrainFlowInputParams();
            if(sensor.contains(":"))params.mac_address=sensor.trim().toUpperCase(java.util.Locale.ROOT);else params.serial_number=sensor.replace("Movesense ","").trim();
            params.other_info=new JSONObject().put("evidence_folder",evidence.getAbsolutePath())
                .put("diagnostics_path",diagnostics?new File(folder,"debug.jsonl").getAbsolutePath():"")
                .put("stall_seconds",10).toString();
            org.simpleble.android.bridge.ScanCallback.setScanTarget(params.mac_address.isEmpty()?"Movesense "+params.serial_number:null,
                params.mac_address.isEmpty()?null:params.mac_address);
            board=new BoardShim(1003,params);board.prepare_session();writerOpen=true;
            board.config_board(new JSONObject().put("ecg_rate",ecgRate).put("acc_rate",accRate).toString());
            board.add_streamer("file://"+new File(folder,"ecg.tsv").getAbsolutePath()+":w",0);
            if(accRate>0)board.add_streamer("file://"+new File(folder,"acc.tsv").getAbsolutePath()+":w",1);
            if(stopping.get())return;
            board.start_stream(Math.max(1024,Math.max(ecgRate,accRate)*30));started=true;writerOpen=true;
            long generation=0,stalledSince=0;String history="";
            while(!stopping.get()) {
                status=new JSONObject(board.config_board("status"));
                if(!status.isNull("error"))throw new IOException(status.getString("error"));
                long currentGeneration=status.getLong("generation"),now=System.nanoTime();
                if(currentGeneration!=generation){generation=currentGeneration;stalledSince=0;}
                updateHistory("segment",segments);updateHistory("attempt",attempts);
                String next=segments.toString()+attempts.toString();
                if(!next.equals(history)){writeHistory();history=next;}
                String nativeState=status.getString("state");
                String problem=bluetoothProblem(context);
                if(nativeState.equals("recording")) {
                    boolean fresh=problem==null&&fresh("ecg",generation)&&(accRate==0||fresh("acc",generation));
                    JSONObject arrival=status.getJSONObject("last_arrival_ns");
                    boolean inputFresh=now-arrival.getLong("ecg")<10_000_000_000L &&
                        (accRate==0||now-arrival.getLong("acc")<10_000_000_000L);
                    stalledSince=inputFresh && !fresh?(stalledSince==0?now:stalledSince):0;
                    if(stalledSince!=0 && now-stalledSince>10_000_000_000L)throw new IOException("Input continues but files stopped progressing");
                    state=problem!=null?problem:fresh?"recording":"starting";everRecorded|=fresh;
                }else {
                    state=problem==null?nativeState:problem;
                    if(nativeState.equals("stopped"))throw new IOException("Acquisition stopped unexpectedly");
                }
                Thread.sleep(200);
            }
        }catch(Exception|LinkageError failure){error=failure.toString();}
        finally {
            if(deadline==null)requestStop();
            try {
                if(board!=null) {
                    if(started)board.stop_stream();
                    if(board.is_prepared()) {
                        status=new JSONObject(board.config_board("status"));
                        updateHistory("segment",segments);updateHistory("attempt",attempts);
                    }
                }
            }catch(Exception|LinkageError failure){error=(error==null?"":error+"; ")+"Native stop failed: "+failure;}
            finally {
                if(board!=null)try{
                    if(board.is_prepared())board.release_session();
                    board=null;writerOpen=false;
                    org.simpleble.android.bridge.ScanCallback.setScanTarget(null,null);
                }catch(Exception|LinkageError failure){error=(error==null?"":error+"; ")+"Native release failed: "+failure;}
            }
            if(deadline!=null)deadline.cancel(false);
            deadlines.shutdown();
            try {
                if(!everRecorded && error==null)error="Stopped before fresh output from all streams"+
                    (lastConnectionFailure==null?"":". Last connection failure: "+lastConnectionFailure);
                if(status!=null && !status.isNull("error") && (error==null || !error.contains(status.getString("error"))))
                    error=(error==null?"":error+"; ")+status.getString("error");
                state=error==null?"stopped":"failed";
                JSONObject completion=new JSONObject().put("state",state).put("error",error==null?JSONObject.NULL:error)
                    .put("ever_recorded",everRecorded).put("writer_closed",!writerOpen);
                if(status!=null) {
                    JSONObject source=status.getJSONObject("source"),forwarded=new JSONObject();
                    forwarded.put("ecg",status.getJSONArray("samples").getLong(0));
                    if(accRate>0)forwarded.put("acc",status.getJSONArray("samples").getLong(1));
                    completion.put("native",status).put("accepted",source.getJSONObject("accepted"))
                        .put("received",source.getJSONObject("received")).put("rejected",source.getJSONObject("rejected"))
                        .put("forwarded",forwarded).put("generation",status.getLong("generation"))
                        .put("queued_batches",status.getLong("queued_batches")).put("diagnostics",status.getJSONObject("diagnostics"));
                }
                if(folder!=null) {
                    writeHistory();write("completion.json",completion);
                    if(!writerOpen && status!=null)verify();
                }
            }catch(Exception failure){error=(error==null?"":error+"; ")+"Final verification/persistence failed: "+failure;state="failed";
                try{if(folder!=null){
                    File original=new File(folder,"completion.json");
                    JSONObject completion=original.exists()?new JSONObject(new String(Files.readAllBytes(original.toPath()),StandardCharsets.UTF_8)):new JSONObject();
                    write("completion.json",completion.put("state","failed").put("error",error).put("writer_closed",!writerOpen));
                    write("assessment.json",new JSONObject().put("driver_to_file","FAIL").put("completion","failed")
                        .put("error",error).put("upstream_sample_loss","UNKNOWN"));
                }}catch(Exception persistenceFailure){android.util.Log.e("Movesense",error,persistenceFailure);}}
            finished=true;
        }
    }
    private void verify() throws Exception {
        JSONObject source=status.getJSONObject("source"),accepted=source.getJSONObject("accepted"),results=new JSONObject();
        JSONArray nativeSamples=status.getJSONArray("samples"),nativeBatches=status.getJSONArray("batches");
        boolean anyData=false;
        for(String key:accRate>0?new String[]{"ecg","acc"}:new String[]{"ecg"}) {
            int preset=key.equals("ecg")?0:1;JSONObject expected=accepted.getJSONObject(key);
            long samples=expected.getLong("samples"),batches=expected.getLong("batches");
            if(nativeSamples.getLong(preset)!=samples || nativeBatches.getLong(preset)!=batches ||
                source.getJSONObject("received").getLong(key)!=samples || source.getJSONObject("rejected").getLong(key)!=0)
                throw new IOException("Independent counters disagree for "+key+": received="+
                    source.getJSONObject("received").getLong(key)+", accepted="+samples+", written="+
                    nativeSamples.getLong(preset)+", rejected="+source.getJSONObject("rejected").getLong(key));
            anyData|=samples>0;
            results.put(key,new JSONObject(RecordedFile.check(new File(folder,key+".tsv"),preset==0?1:3,
                samples,batches,expected.getString("sha256"))));
        }
        write("assessment.json",new JSONObject().put("driver_to_file",anyData?"PASS":"NO_DATA").put("completion",state)
            .put("streams",results).put("upstream_sample_loss","UNKNOWN").put("final_file_sync","PASS"));
    }
    private boolean fresh(String stream,long generation)throws Exception {
        long[] boundary=RecordedFile.boundary(new File(folder,stream+".tsv"));
        long now=System.nanoTime();
        return boundary!=null && boundary[0]==generation && now-boundary[1]>=0 && now-boundary[1]<10_000_000_000L;
    }
    private void updateHistory(String kind,JSONArray entries)throws Exception {
        int count=status.getInt(kind+"_count");
        for(int i=Math.max(0,entries.length()-1);i<count;i++) {
            JSONObject entry=new JSONObject(board.config_board(kind+":"+i));entries.put(i,entry);
            if(kind.equals("attempt")) {
                String reason=entry.optString("reason","");
                if(!reason.isEmpty() && !reason.equals("Stop requested"))lastConnectionFailure=reason;
            }
        }
        if(kind.equals("attempt"))connectionAttempts=count;
    }
    private void writeHistory()throws Exception {write("segments.json",segments);write("attempts.json",attempts);}
    private void write(String name,Object value)throws IOException {
        synchronized(persistenceLock) {
        File destination=new File(folder,name),temporary=new File(folder,name+".partial");
        try(FileOutputStream file=new FileOutputStream(temporary)) {file.write((value.toString()+"\n").getBytes(StandardCharsets.UTF_8));file.getFD().sync();}
        if(!temporary.renameTo(destination))throw new IOException("Could not save "+name);
        }
    }
    private static JSONObject stream(int rate,String encoding,String units,int axes)throws JSONException {
        return new JSONObject().put("rate",rate).put("encoding",encoding).put("units",units).put("axes",axes);
    }
    private static Object bootIdentity() {
        try{return new String(Files.readAllBytes(new File("/proc/sys/kernel/random/boot_id").toPath()),StandardCharsets.UTF_8).trim();}
        catch(IOException denied){return JSONObject.NULL;}
    }
    private String asset(String name)throws IOException {
        try(InputStream input=context.getAssets().open(name);ByteArrayOutputStream output=new ByteArrayOutputStream()){
            byte[] buffer=new byte[4096];int length;
            while((length=input.read(buffer))!=-1)output.write(buffer,0,length);
            return output.toString(StandardCharsets.UTF_8.name());
        }
    }
}
