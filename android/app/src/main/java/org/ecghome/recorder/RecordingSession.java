package org.ecghome.recorder;

import android.content.Context;
import android.Manifest;
import android.bluetooth.*;
import android.content.pm.PackageManager;
import android.os.Process;
import android.os.SystemClock;
import brainflow.BrainFlowInputParams;
import org.json.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.UUID;
import java.util.Locale;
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
    File connectionEvidence;
    volatile RecordingFiles files;
    volatile JSONObject report;
    private JSONObject metadata;
    volatile boolean writerOpen=false,finished=false;
    private final Context context;
    final String sensor;
    final int ecgRate,accRate;
    final boolean diagnostics;
    private final ScheduledExecutorService deadlines=Executors.newSingleThreadScheduledExecutor();
    private final Object persistenceLock=new Object();
    private ScheduledFuture<?> deadline;
    private AcquisitionBoard board;
    private volatile JSONObject status;
    volatile boolean deviceConnected=false,hasRecorded=false;
    private volatile long recordingSince=0,endedAt=0;
    private String previousEvent="",previousIdentity="";
    private boolean started=false,everRecorded=false,ecgWriter=false,accWriter=false;
    private AcquisitionBoard connectedBoard;
    private final JSONArray segments=new JSONArray(),attempts=new JSONArray();
    RecordingSession(Context context,String sensor,int ecgRate,int accRate,boolean diagnostics) {
        this.context=context;this.sensor=sensor;this.ecgRate=ecgRate;this.accRate=accRate;this.diagnostics=diagnostics;
    }
    static String bluetoothProblem(Context context) {
        if(AcquisitionBoards.injected(context))return null;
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
                (latest==null||candidate.lastModified()>latest.lastModified()))latest=candidate;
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
                text+="\nWRITER     "+(result.optBoolean("writer_closed")?"closed":"not confirmed closed");
                JSONObject nativeStatus=result.optJSONObject("native");
                if(nativeStatus!=null)text+="\nIDENTITY   "+nativeStatus.optJSONObject("identity")+
                    "\nSAMPLES    "+nativeStatus.optJSONArray("samples")+" [ECG, ACC]"+
                    "\nBATCHES    "+nativeStatus.optJSONArray("batches")+"\nATTEMPTS   "+nativeStatus.optInt("attempt_count");
                File assessment=new File(folder,"assessment.json");
                if(assessment.exists())text+="\nVERIFIED   "+new JSONObject(new String(Files.readAllBytes(assessment.toPath()),StandardCharsets.UTF_8)).optString("driver_to_file");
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
    void run(AcquisitionBoard connected) { connectedBoard=connected;run(); }
    void run() {
        try {
            if(ecgRate<=0 || accRate<0 || sensor==null || sensor.isEmpty())throw new IllegalArgumentException("Select sensor and rates");
            files=new RecordingFiles(context);folder=files.work;files.createStreams(accRate);
            event("Files: "+RecordingFiles.label(files.tree)+"/"+files.name+(accRate>0?"_{ecg,acc}.tsv + _session.json":"_ecg.tsv + _session.json"));
            File evidence=new File(folder,"device-before");if(!evidence.mkdir())throw new IOException("Could not create evidence folder");
            JSONObject streams=new JSONObject().put("ecg",stream(ecgRate,"int32le","ADC counts",1));
            if(accRate>0)streams.put("acc",stream(accRate,"float32le","m/s^2",3));
            JSONObject host=new JSONObject().put("process_id",PROCESS_ID).put("pid",Process.myPid())
                .put("boot_id",bootIdentity()).put("created_utc_ms",System.currentTimeMillis())
                .put("created_monotonic_ns",System.nanoTime()).put("created_elapsed_realtime_ns",SystemClock.elapsedRealtimeNanos());
            metadata=new JSONObject().put("format","movesense-brainflow-1").put("sensor_family","movesense")
                .put("provenance",AcquisitionBoards.injected(context)?"SIMULATED":"PHYSICAL").put("session_id",UUID.randomUUID()).put("requested_sensor",sensor)
                .put("host",host).put("streams",streams).put("brainflow","5.24.0")
                .put("driver_build",new JSONObject(asset("driver-build.json")))
                .put("acquisition",AcquisitionBoards.injected(context)?"instrumentation replay through native checked board and file writer":"native C++ GSP")
                .put("device_timestamp_anchor","first sample")
                .put("batch_index","host assigned, not a sensor packet counter")
                .put("timestamp_channel","host batch receipt UTC; original device anchor retained separately")
                .put("periodic_fsync",false).put("local_timezone",java.util.TimeZone.getDefault().getID())
                .put("files",files.uris()).put("columns",new JSONArray(new String[]{"sample_index","value_x","value_y","value_z",
                    "raw_x","raw_y","raw_z","device_ms","batch_offset","batch_count","batch_index","generation","gsp_reference",
                    "monotonic_low32","monotonic_high32","utc_low32","utc_high32","receipt_unix_seconds","marker"}))
                .put("startup_samples_discarded",0).put("diagnostics_requested",diagnostics);
            write("metadata.json",metadata);checkpoint(false);
            if(stopping.get())return;
            BrainFlowInputParams params=new BrainFlowInputParams();
            if(sensor.contains(":"))params.mac_address=sensor.trim().toUpperCase(java.util.Locale.ROOT);else params.serial_number=sensor.replace("Movesense ","").trim();
            params.other_info=new JSONObject().put("evidence_folder",evidence.getAbsolutePath())
                .put("diagnostics_path",diagnostics?new File(folder,"debug.jsonl").getAbsolutePath():"")
                .put("stall_seconds",10).toString();
            if(!AcquisitionBoards.injected(context))org.simpleble.android.bridge.ScanCallback.setScanTarget(params.mac_address.isEmpty()?"Movesense "+params.serial_number:null,
                params.mac_address.isEmpty()?null:params.mac_address);
            if(connectedBoard==null) {
                board=AcquisitionBoards.create(context,params);board.prepare_session();
                board.config_board(new JSONObject().put("ecg_rate",ecgRate).put("acc_rate",accRate).toString());
            }else {
                board=connectedBoard;
                board.config_board("recording_context:"+new JSONObject().put("evidence_folder",connectionEvidence.getAbsolutePath())
                    .put("diagnostics_path",diagnostics?new File(folder,"debug.jsonl").getAbsolutePath():""));
            }
            if(stopping.get())return;
            board.add_streamer(files.writer("ecg"),0);ecgWriter=true;writerOpen=true;
            if(accRate>0){board.add_streamer(files.writer("acc"),1);accWriter=true;}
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
                deviceConnected=(nativeState.equals("recording")||nativeState.equals("starting"))&&status.optJSONObject("identity")!=null&&!status.optJSONObject("identity").optString("serial","").isEmpty();
                JSONObject identity=status.optJSONObject("identity");
                if(identity!=null&&!identity.optString("serial","").isEmpty()) {
                    String info="Device: "+identity.optString("model")+" / "+identity.optString("serial")+
                        "; "+identity.optString("app")+" "+identity.optString("app_version")+"; BLE GSP";
                    if(!info.equals(previousIdentity)){event(info);previousIdentity=info;}
                }
                String problem=bluetoothProblem(context);
                if(nativeState.equals("recording")) {
                    boolean fresh=problem==null&&fresh("ecg",generation)&&(accRate==0||fresh("acc",generation));
                    JSONObject arrival=status.getJSONObject("last_arrival_ns");
                    boolean inputFresh=now-arrival.getLong("ecg")<10_000_000_000L &&
                        (accRate==0||now-arrival.getLong("acc")<10_000_000_000L);
                    stalledSince=inputFresh && !fresh?(stalledSince==0?now:stalledSince):0;
                    if(stalledSince!=0 && now-stalledSince>10_000_000_000L)throw new IOException("Input continues but files stopped progressing");
                    synchronized(this) {
                        if(stopping.get())break;
                        state=problem!=null?problem:fresh?"recording":"starting";everRecorded|=fresh;
                        if(fresh&&!hasRecorded){recordingSince=SystemClock.elapsedRealtimeNanos();hasRecorded=true;}
                    }
                }else {
                    synchronized(this){if(stopping.get())break;state=problem==null?(nativeState.equals("connected")?"starting":nativeState):problem;}
                    if(nativeState.equals("stopped"))throw new IOException("Acquisition stopped unexpectedly");
                }
                String change=state.equals("recording")?"Recording ECG "+ecgRate+" / ACC "+accRate+" Hz; segment "+status.optLong("generation"):
                    state+"; attempt "+connectionAttempts;
                if(!change.equals(previousEvent)){event(change);previousEvent=change;}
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
                    if(connectedBoard==null) {
                        if(board.is_prepared())board.release_session();
                        if(!AcquisitionBoards.injected(context))org.simpleble.android.bridge.ScanCallback.setScanTarget(null,null);
                    }else {
                        if(ecgWriter){board.delete_streamer(files.writer("ecg"),0);ecgWriter=false;}
                        if(accWriter){board.delete_streamer(files.writer("acc"),1);accWriter=false;}
                    }
                    board=null;writerOpen=false;
                }catch(Exception|LinkageError failure){error=(error==null?"":error+"; ")+"Native release failed: "+failure;}
            }
            if(deadline!=null)deadline.cancel(false);
            deadlines.shutdown();
            try {
                if(!started)status=null;
                if(status!=null && !status.isNull("error") && (error==null || !error.contains(status.getString("error"))))
                    error=(error==null?"":error+"; ")+status.getString("error");
                state=error==null?(everRecorded?"stopped":"cancelled"):"failed";
                JSONObject completion=new JSONObject().put("state",state).put("error",error==null?JSONObject.NULL:error)
                    .put("ever_recorded",everRecorded).put("writer_closed",!writerOpen)
                    .put("acquisition_started",started)
                    .put("data_arrived",started&&status!=null&&(status.getJSONObject("source").getJSONObject("received").optLong("ecg")>0||status.getJSONObject("source").getJSONObject("received").optLong("acc")>0));
                if(status!=null) {
                    JSONObject source=status.getJSONObject("source"),forwarded=new JSONObject();
                    forwarded.put("ecg",status.getJSONArray("samples").getLong(0));
                    if(accRate>0)forwarded.put("acc",status.getJSONArray("samples").getLong(1));
                    completion.put("native",status).put("accepted",source.getJSONObject("accepted"))
                        .put("received",source.getJSONObject("received")).put("rejected",source.getJSONObject("rejected"))
                        .put("forwarded",forwarded).put("generation",status.getLong("generation"))
                        .put("queued_batches",status.getLong("queued_batches")).put("diagnostics",status.getJSONObject("diagnostics"));
                }
                if(!started) {
                    JSONObject accepted=new JSONObject(),zero=new JSONObject();
                    for(String key:accRate>0?new String[]{"ecg","acc"}:new String[]{"ecg"}) {
                        accepted.put(key,new JSONObject().put("samples",0).put("batches",0)
                            .put("sha256","e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"));
                        zero.put(key,0);
                    }
                    completion.put("accepted",accepted).put("received",zero).put("forwarded",zero).put("rejected",zero);
                }
                if(folder!=null) {
                    writeHistory();write("completion.json",completion);
                    if(!writerOpen && status!=null)verify();
                    else if(!writerOpen&&files!=null) {
                        files.sync();
                        write("assessment.json",new JSONObject().put("driver_to_file","NO_DATA")
                            .put("completion",state).put("upstream_sample_loss","UNKNOWN"));
                    }
                }
            }catch(Exception failure){error=(error==null?"":error+"; ")+"Final verification/persistence failed: "+failure;state="failed";
                try{if(folder!=null){
                    File original=new File(folder,"completion.json");
                    JSONObject completion=original.exists()?new JSONObject(new String(Files.readAllBytes(original.toPath()),StandardCharsets.UTF_8)):new JSONObject();
                    write("completion.json",completion.put("state","failed").put("error",error).put("writer_closed",!writerOpen));
                    write("assessment.json",new JSONObject().put("driver_to_file","FAIL").put("completion","failed")
                        .put("error",error).put("upstream_sample_loss","UNKNOWN"));
                }}catch(Exception persistenceFailure){android.util.Log.e("Movesense",error,persistenceFailure);}}
            try {if(files!=null)checkpoint(!writerOpen);}
            catch(Exception failure){error=(error==null?"":error+"; ")+"Session JSON failed: "+failure;state="failed";
                android.util.Log.e("Movesense",error,failure);}
            deviceConnected=false;endedAt=SystemClock.elapsedRealtimeNanos();event(state+(error==null?(everRecorded?"; file verification PASS":"; recording startup cancelled"):"; "+error));finished=true;
        }
    }
    String timer() {
        long seconds=recordingSince==0?0:((endedAt==0?SystemClock.elapsedRealtimeNanos():endedAt)-recordingSince)/1_000_000_000L;
        return String.format(Locale.ROOT,"%02d:%02d:%02d",seconds/3600,(seconds/60)%60,seconds%60);
    }
    private void event(String message){TerminalLog.add(message);}
    private void checkpoint(boolean complete)throws Exception {
        if(connectionEvidence!=null) {
            File[] snapshots=connectionEvidence.listFiles();
            if(snapshots==null)throw new IOException("Cannot read connection evidence");
            File destination=new File(folder,"device-before");
            for(File snapshot:snapshots)if(snapshot.getName().endsWith(".json")) {
                File target=new File(destination,snapshot.getName());
                if(!target.exists())Files.copy(snapshot.toPath(),target.toPath());
            }
        }
        JSONObject result=new JSONObject().put("format","ecg-home-session-1").put("name",files.name)
            .put("state",complete?state:"recording").put("error",error==null?JSONObject.NULL:error)
            .put("metadata",metadata).put("attempts",attempts).put("segments",segments);
        for(String key:new String[]{"completion","assessment","stop-timeout"}) {
            File file=new File(folder,key+".json");
            if(file.exists())result.put(key.replace('-','_'),new JSONObject(new String(Files.readAllBytes(file.toPath()),StandardCharsets.UTF_8)));
        }
        files.checkpoint(result,complete);report=result;
    }
    private void verify() throws Exception {
        JSONObject source=status.getJSONObject("source"),accepted=source.getJSONObject("accepted"),results=new JSONObject();
        JSONArray nativeSamples=status.getJSONArray("samples"),nativeBatches=status.getJSONArray("batches");
        boolean anyData=false;files.sync();
        for(String key:accRate>0?new String[]{"ecg","acc"}:new String[]{"ecg"}) {
            int preset=key.equals("ecg")?0:1;JSONObject expected=accepted.getJSONObject(key);
            long samples=expected.getLong("samples"),batches=expected.getLong("batches");
            if(nativeSamples.getLong(preset)!=samples || nativeBatches.getLong(preset)!=batches ||
                source.getJSONObject("received").getLong(key)!=samples || source.getJSONObject("rejected").getLong(key)!=0)
                throw new IOException("Independent counters disagree for "+key+": received="+
                    source.getJSONObject("received").getLong(key)+", accepted="+samples+", written="+
                    nativeSamples.getLong(preset)+", rejected="+source.getJSONObject("rejected").getLong(key));
            anyData|=samples>0;
            JSONObject checked;
            try(FileInputStream input=files.read(key)) {
                checked=new JSONObject(RecordedFile.check(input.getChannel(),preset==0?1:3,samples,batches,expected.getString("sha256")));
            }
            checked.put("final_file_sync","PASS");
            checked.put("quality",new JSONObject(TimingSummary.measure(()->files.read(key),preset==0?ecgRate:accRate)));
            checked.put("sdk_missing_samples",0);results.put(key,checked);
            JSONObject quality=checked.getJSONObject("quality");
            event(key.toUpperCase(Locale.ROOT)+": "+samples+" samples / "+batches+" batches; "+
                (quality.isNull("observed_rate_hz")?"rate unknown":String.format(Locale.ROOT,"%.3f Hz",quality.getDouble("observed_rate_hz")))+
                "; gap candidates "+quality.getInt("gap_count")+" / "+String.format(Locale.ROOT,"%.3f s",quality.getDouble("gap_seconds_estimated"))+
                "; counts/hash PASS");
        }
        double first=Double.POSITIVE_INFINITY,last=0;
        for(String key:accRate>0?new String[]{"ecg","acc"}:new String[]{"ecg"}) {
            JSONObject quality=results.getJSONObject(key).getJSONObject("quality");
            if(quality.getLong("samples_recorded")==0)continue;
            first=Math.min(first,quality.getLong("first_receipt_monotonic_ns")/1e9);
            last=Math.max(last,quality.getLong("last_receipt_monotonic_ns")/1e9+quality.getDouble("last_batch_duration_seconds_estimated"));
        }
        double span=Double.isFinite(first)?last-first:0;
        for(String key:accRate>0?new String[]{"ecg","acc"}:new String[]{"ecg"}) {
            JSONObject quality=results.getJSONObject(key).getJSONObject("quality");
            quality.put("gap_percent_of_recording_estimated",span==0?JSONObject.NULL:100*quality.getDouble("gap_seconds_estimated")/span);
        }
        write("assessment.json",new JSONObject().put("recording_timeline_seconds_estimated",span)
            .put("timeline_basis","first to last batch receipt; last batch duration added; reconnect downtime included; startup waiting excluded")
            .put("driver_to_file",anyData?"PASS":"NO_DATA").put("completion",state)
            .put("streams",results).put("upstream_sample_loss","UNKNOWN").put("final_file_sync","PASS"));
    }
    private boolean fresh(String stream,long generation)throws Exception {
        long[] boundary;try(FileInputStream input=files.read(stream)){boundary=RecordedFile.boundary(input.getChannel());}
        long now=System.nanoTime();
        return boundary!=null && boundary[0]==generation && now-boundary[1]>=0 && now-boundary[1]<10_000_000_000L;
    }
    private void updateHistory(String kind,JSONArray entries)throws Exception {
        int count=status.getInt(kind+"_count");
        for(int i=Math.max(0,entries.length()-1);i<count;i++) {
            JSONObject entry=new JSONObject(board.config_board(kind+":"+i));entries.put(i,entry);
            if(kind.equals("attempt")) {
                String reason=entry.optString("reason","");
                if(!reason.isEmpty() && !reason.equals("Stop requested")&&!reason.equals(lastConnectionFailure)) {
                    lastConnectionFailure=reason;event("Attempt "+(i+1)+": "+reason);
                }
            }
        }
        if(kind.equals("attempt"))connectionAttempts=count;
    }
    private void writeHistory()throws Exception {write("segments.json",segments);write("attempts.json",attempts);
        if(files!=null&&!stopping.get())checkpoint(false);}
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
