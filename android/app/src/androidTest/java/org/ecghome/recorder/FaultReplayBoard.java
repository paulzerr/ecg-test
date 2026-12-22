package org.ecghome.recorder;

import brainflow.*;
import org.json.*;
import java.io.*;
import java.nio.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.security.MessageDigest;
import java.util.*;

/** Test APK only. Replaces acquisition, while the actual native writer stays real. */
final class FaultReplayBoard implements AcquisitionBoard {
    final String scenario;
    private final BoardShim writer;
    private final long[] accepted={0,0},batches={0,0},arrival={0,0};
    private MessageDigest[] digests;
    private final JSONArray segments=new JSONArray(),attempts=new JSONArray(),expectedBatches=new JSONArray();
    private final List<JSONObject> captures=new ArrayList<>();
    private final Map<Integer,String> streamers=new HashMap<>();
    private volatile boolean active,prepared;
    private volatile String state="prepared",error;
    private volatile Thread producer;
    private volatile long faultArmedAt;
    private boolean acc=true,diagnosticsRequested,triggered;
    private int generation=1,fenced,rejectedMalformed;
    private long opened,startMono;
    private String diagnosticPath="";
    private Exception asynchronousFailure;

    FaultReplayBoard(BrainFlowInputParams params,String scenario)throws Exception {
        this.scenario=scenario;
        BrainFlowInputParams nativeParams=new BrainFlowInputParams();
        nativeParams.other_info="SIMULATED Android fault qualification; no radio";
        writer=new BoardShim(1001,nativeParams);
        digests=new MessageDigest[]{MessageDigest.getInstance("SHA-256"),MessageDigest.getInstance("SHA-256")};
    }
    @Override public String provenance(){return "SIMULATED";}
    void armFaults(){faultArmedAt=System.nanoTime();}
    @Override public void prepare_session()throws Exception {writer.prepare_session();prepared=true;}
    @Override public boolean is_prepared(){return prepared;}
    @Override public synchronized String config_board(String command)throws Exception {
        if(command.equals("connect")){state="connected";opened=System.nanoTime();return "connecting";}
        if(command.startsWith("segment:"))return segments.getJSONObject(Integer.parseInt(command.substring(8))).toString();
        if(command.startsWith("attempt:"))return attempts.getJSONObject(Integer.parseInt(command.substring(8))).toString();
        if(command.startsWith("recording_context:")) {
            JSONObject context=new JSONObject(command.substring("recording_context:".length()));
            diagnosticPath=context.optString("diagnostics_path","");diagnosticsRequested=!diagnosticPath.isEmpty();return "context set";
        }
        if(command.equals("status"))return status().toString();
        JSONObject options=new JSONObject(command);acc=options.getInt("acc_rate")>0;
        writer.config_board(new JSONObject().put("ecg_rate",options.getInt("ecg_rate")).put("acc_rate",Math.max(1,options.getInt("acc_rate"))).toString());
        return "configured";
    }
    @Override public synchronized void add_streamer(String path,int preset)throws Exception {writer.add_streamer(path,preset);streamers.put(preset,path);}
    @Override public synchronized void delete_streamer(String path,int preset)throws Exception {
        writer.delete_streamer(path,preset);streamers.remove(preset);
        if(scenario.equals("file_corruption")&&preset==0&&accepted[0]>0) {
            android.content.Context context=androidx.test.platform.app.InstrumentationRegistry.getInstrumentation().getTargetContext();
            try(android.os.ParcelFileDescriptor saved=context.getContentResolver().openFileDescriptor(
                    RecordingService.session.files.dataUris.get("ecg"),"rw")) {
                if(saved==null)throw new IOException("Cannot open test recording for deliberate corruption");
                android.system.Os.pwrite(saved.getFileDescriptor(),new byte[]{'9'},0,1,0L);
                saved.getFileDescriptor().sync();
            }
        }
    }
    @Override public void start_stream(int size)throws Exception {
        synchronized(this) {
            if(active)throw new IllegalStateException("A second producer was started");
            Arrays.fill(accepted,0);Arrays.fill(batches,0);Arrays.fill(arrival,0);
            digests=new MessageDigest[]{MessageDigest.getInstance("SHA-256"),MessageDigest.getInstance("SHA-256")};
            while(segments.length()>0)segments.remove(0);while(attempts.length()>0)attempts.remove(0);while(expectedBatches.length()>0)expectedBatches.remove(0);
            error=null;asynchronousFailure=null;generation=1;triggered=false;fenced=0;rejectedMalformed=0;
            faultArmedAt=0;startMono=System.nanoTime();writer.start_stream(size);active=true;state="recording";segmentStart();
        }
        producer=new Thread(()->{
            try{produce();}catch(Exception failure){synchronized(this){asynchronousFailure=failure;error=failure.toString();}}
        },"test-only-signal-replay");producer.start();
    }
    @Override public void stop_stream()throws Exception {
        active=false;Thread current=producer;if(current!=null)current.join(5000);
        if(current!=null&&current.isAlive())throw new IOException("Simulated producer did not stop");
        synchronized(this) {
            segmentEnd("Stop requested");writer.stop_stream();state="connected";
            captures.add(expected());
        }
    }
    @Override public void release_session()throws Exception {
        if(active)stop_stream();writer.release_session();prepared=false;state="disconnected";
    }
    private JSONObject identity()throws Exception {return new JSONObject().put("family","movesense").put("model","SIMULATED waveform")
        .put("serial","QA-SIMULATED").put("app","Test acquisition adapter").put("app_version","1").put("firmware","SIMULATED");}
    private synchronized void segmentStart()throws Exception {
        JSONObject count=new JSONObject().put("ecg",accepted[0]);if(acc)count.put("acc",accepted[1]);
        segments.put(new JSONObject().put("generation",generation).put("started_monotonic_ns",System.nanoTime())
            .put("started_utc_ns",System.currentTimeMillis()*1_000_000L).put("identity",identity())
            .put("sensor_boot_id",JSONObject.NULL).put("sample_start",count));
    }
    private synchronized void segmentEnd(String reason)throws Exception {
        if(segments.length()==0)return;
        JSONObject segment=segments.getJSONObject(segments.length()-1);
        if(segment.has("ended_monotonic_ns"))return;
        JSONObject count=new JSONObject().put("ecg",accepted[0]);if(acc)count.put("acc",accepted[1]);
        segment.put("ended_monotonic_ns",System.nanoTime()).put("sample_end",count).put("reason",reason);
    }
    private synchronized JSONObject status()throws Exception {
        JSONObject nativeStatus=new JSONObject(writer.config_board("status"));
        JSONObject received=new JSONObject(),rejected=new JSONObject(),sourceAccepted=new JSONObject(),last=new JSONObject();
        for(int p=0;p<(acc?2:1);p++) {
            String key=p==0?"ecg":"acc";
            received.put(key,accepted[p]);rejected.put(key,0);last.put(key,arrival[p]);
            sourceAccepted.put(key,new JSONObject().put("samples",accepted[p]).put("batches",batches[p]).put("sha256",hex(((MessageDigest)digests[p].clone()).digest())));
        }
        JSONObject diag=new JSONObject().put("requested",diagnosticsRequested).put("complete",!scenario.equals("diagnostics_fail"))
            .put("finished",!active).put("omitted_records",scenario.equals("diagnostics_fail")?1:0)
            .put("unwritten_records",scenario.equals("diagnostics_fail")?1:0).put("written_records",0).put("bytes",0)
            .put("pending_bytes",0).put("error",scenario.equals("diagnostics_fail")?"Injected optional diagnostic sink failure":JSONObject.NULL);
        return new JSONObject().put("contract",1).put("state",state).put("error",error==null?JSONObject.NULL:error)
            .put("transport","simulated_android_adapter").put("managed_connection",true).put("identity",identity())
            .put("generation",generation).put("samples",nativeStatus.getJSONArray("samples")).put("batches",nativeStatus.getJSONArray("batches"))
            .put("generations",nativeStatus.getJSONArray("generations")).put("streaming",active).put("queued_batches",0)
            .put("segment_count",segments.length()).put("attempt_count",attempts.length()).put("last_arrival_ns",last)
            .put("diagnostics",diag).put("source",new JSONObject().put("accepted",sourceAccepted).put("received",received).put("rejected",rejected)
                .put("fenced_notifications",fenced).put("rejected_malformed_test_batches",rejectedMalformed).put("high_water_batches",1));
    }
    synchronized JSONObject expected()throws Exception {
        return new JSONObject().put("provenance","SIMULATED").put("scenario",scenario)
            .put("source",new JSONObject(status().getJSONObject("source").toString()))
            .put("native_samples",new JSONArray(status().getJSONArray("samples").toString()))
            .put("batches",new JSONArray(expectedBatches.toString())).put("generation",generation)
            .put("segments",new JSONArray(segments.toString())).put("injected_event",triggered);
    }
    synchronized JSONObject lastCapture()throws Exception {
        if(captures.isEmpty())return expected();
        return new JSONObject(captures.get(captures.size()-1).toString());
    }
    private void produce()throws Exception {
        long[] next={startMono,startMono},sampleClock={0,0};long[] periods={31_250_000L,80_000_000L};
        long reconnectUntil=0,burstUntil=0;
        while(active) {
            long now=System.nanoTime();long elapsed=now-startMono;
            if(!triggered&&faultArmedAt!=0&&now-faultArmedAt>=300_000_000L&&!scenario.equals("normal")&&!scenario.equals("missing_acc")&&!scenario.equals("delayed_start")) {
                synchronized(this) {
                    triggered=true;
                    if(scenario.equals("disconnect")) {
                        segmentEnd("Injected radio interruption");state="reconnecting";reconnectUntil=now+400_000_000L;
                        attempts.put(new JSONObject().put("reason","Injected radio interruption").put("started_monotonic_ns",now));
                    } else if(scenario.equals("gap")) {
                        sampleClock[0]+=32;sampleClock[1]+=16;next[0]+=62_500_000L;next[1]+=160_000_000L;
                    } else if(scenario.equals("reset")) {
                        segmentEnd("Injected device reboot");generation++;sampleClock[0]=sampleClock[1]=0;segmentStart();
                    } else if(scenario.equals("malformed")) {
                        try{writer.config_board_with_bytes(new byte[]{1,2,3});throw new AssertionError("Native writer accepted a malformed batch");}
                        catch(BrainFlowError expected){rejectedMalformed++;}
                        error="Injected malformed batch rejected before admission";state="failed";return;
                    } else if(scenario.equals("duplicate")) {
                        // Deliberately replay an old exact frame into the real native checker.
                        JSONObject old=expectedBatches.getJSONObject(0);
                        try{writer.config_board_with_bytes(packetFrom(old));throw new AssertionError("Native writer accepted duplicate sequence");}
                        catch(BrainFlowError expected){rejectedMalformed++;}
                    } else if(scenario.equals("late_callback")) {
                        // The acquisition boundary fences an old-generation callback before writer admission.
                        fenced++;
                    } else if(scenario.equals("counter_mismatch")) {
                        accepted[0]+=16;batches[0]++;error="Injected source-to-writer omission";state="failed";return;
                    } else if(scenario.equals("burst")) {
                        burstUntil=now+300_000_000L;
                    }
                }
            }
            if(reconnectUntil!=0) {
                if(now<reconnectUntil){Thread.sleep(2);continue;}
                synchronized(this){generation++;state="recording";segmentStart();}
                reconnectUntil=0;next[0]=next[1]=now;
            }
            if(scenario.equals("delayed_start")&&elapsed<5_000_000_000L){Thread.sleep(2);continue;}
            if(burstUntil!=0&&now<burstUntil){Thread.sleep(2);continue;}
            for(int p=0;p<(acc?2:1);p++) {
                if(p==1&&scenario.equals("missing_acc"))continue;
                int caught=0;
                while(active&&now>=next[p]&&caught++<16) {
                    long anchor=Math.round(sampleClock[p]*(p==0?1000.0/512:10.0))+1000;
                    if(scenario.equals("wrap"))anchor+=0xffffff00L-1000;
                    long utc=System.currentTimeMillis()*1_000_000L;
                    if(scenario.equals("utc_step")&&triggered)utc+=2_000_000_000L;
                    emit(p,anchor&0xffffffffL,System.nanoTime(),utc);
                    sampleClock[p]+=p==0?16:8;next[p]+=periods[p];
                }
            }
            Thread.sleep(2);
        }
    }
    private synchronized void emit(int preset,long anchor,long mono,long utc)throws Exception {
        if(!active)return;
        int count=preset==0?16:8,axes=preset==0?1:3;
        ByteBuffer raw=ByteBuffer.allocate(count*axes*4).order(ByteOrder.LITTLE_ENDIAN);
        for(int offset=0;offset<count;offset++)for(int axis=0;axis<axes;axis++) {
            double t=(accepted[preset]+offset)/(preset==0?512.0:100.0);
            int bits;
            if(preset==0) {
                double phase=t-Math.floor(t);double qrs=1200*Math.exp(-Math.pow((phase-.2)/.018,2));
                bits=(int)Math.round(qrs-250*Math.exp(-Math.pow((phase-.23)/.025,2))+80*Math.sin(2*Math.PI*t));
            }else bits=Float.floatToRawIntBits((float)((axis==2?9.80665:0)+.7*Math.sin(2*Math.PI*.8*t+axis)));
            raw.putInt(bits);
        }
        JSONObject batch=new JSONObject().put("stream",preset==0?"ecg":"acc").put("preset",preset)
            .put("index",accepted[preset]).put("number",batches[preset]).put("count",count).put("generation",generation)
            .put("reference",preset+6).put("anchor",anchor).put("mono",mono).put("utc",utc).put("raw_hex",hex(raw.array()));
        writer.config_board_with_bytes(packetFrom(batch));
        ByteBuffer fingerprint=ByteBuffer.allocate(48+raw.capacity()).order(ByteOrder.LITTLE_ENDIAN);
        fingerprint.putLong(accepted[preset]).putLong(batches[preset]).putInt(generation).putInt((int)anchor)
            .putInt(count).putInt(preset+6).putLong(mono).putLong(utc).put(raw.array());
        digests[preset].update(fingerprint.array());accepted[preset]+=count;batches[preset]++;arrival[preset]=mono;expectedBatches.put(batch);
    }
    private byte[] packetFrom(JSONObject batch)throws Exception {
        int p=batch.getInt("preset"),count=batch.getInt("count"),axes=p==0?1:3;
        long mono=batch.getLong("mono"),utc=batch.getLong("utc");
        ByteBuffer raw=ByteBuffer.wrap(unhex(batch.getString("raw_hex"))).order(ByteOrder.LITTLE_ENDIAN);
        ByteBuffer frame=ByteBuffer.allocate(8+count*19*8).order(ByteOrder.LITTLE_ENDIAN);frame.putInt(p).putInt(count);
        for(int offset=0;offset<count;offset++) {
            double[] row=new double[19];row[0]=batch.getLong("index")+offset;row[7]=batch.getLong("anchor");row[8]=offset;row[9]=count;
            row[10]=batch.getLong("number");row[11]=batch.getInt("generation");row[12]=batch.getInt("reference");
            row[13]=mono&0xffffffffL;row[14]=mono>>>32;row[15]=utc&0xffffffffL;row[16]=utc>>>32;row[17]=utc/1e9;
            for(int axis=0;axis<axes;axis++){int bits=raw.getInt();row[1+axis]=p==0?(double)bits:Float.intBitsToFloat(bits);row[4+axis]=Integer.toUnsignedLong(bits);}
            for(double value:row)frame.putDouble(value);
        }
        return frame.array();
    }
    static String hex(byte[] bytes){StringBuilder text=new StringBuilder();for(byte b:bytes)text.append(String.format(Locale.ROOT,"%02x",b&255));return text.toString();}
    private static byte[] unhex(String text){byte[] data=new byte[text.length()/2];for(int i=0;i<data.length;i++)data[i]=(byte)Integer.parseInt(text.substring(2*i,2*i+2),16);return data;}
}
