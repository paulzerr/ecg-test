package org.ecghome.recorder;

import android.content.Context;
import brainflow.BrainFlowInputParams;
import org.json.JSONObject;
import java.io.File;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicBoolean;

/** One native connection, with sequential recording owners on the service worker. */
final class DeviceConnection {
    final String sensor;
    final int ecgRate,accRate;
    final boolean diagnostics;
    final AtomicBoolean stopping=new AtomicBoolean();
    volatile String state="connecting",error,lastConnectionFailure;
    volatile boolean deviceConnected,finished;
    volatile int connectionAttempts;
    volatile JSONObject status;
    private final Context context;
    private volatile RecordingSession requested;
    private AcquisitionBoard board;
    private File evidence;
    DeviceConnection(Context context,String sensor,int ecgRate,int accRate,boolean diagnostics) {
        this.context=context;this.sensor=sensor;this.ecgRate=ecgRate;this.accRate=accRate;this.diagnostics=diagnostics;
    }
    synchronized RecordingSession requestRecording() {
        if(stopping.get()||finished||!deviceConnected||requested!=null)return null;
        RecordingSession previous=RecordingService.session;
        if(previous!=null&&(!previous.finished||previous.writerOpen))return null;
        RecordingSession next=new RecordingSession(context,sensor,ecgRate,accRate,diagnostics);
        requested=next;RecordingService.session=next;state="starting";return next;
    }
    synchronized void requestDisconnect() {
        stopping.set(true);state="disconnecting";deviceConnected=false;
        if(requested!=null&&!requested.finished)requested.requestStop();
    }
    void run() {
        try {
            evidence=new File(context.getFilesDir(),"connection-work/"+UUID.randomUUID()+"/device-before");
            if(!evidence.mkdirs())throw new java.io.IOException("Cannot create connection evidence folder");
            BrainFlowInputParams params=new BrainFlowInputParams();
            if(sensor.contains(":"))params.mac_address=sensor.toUpperCase(java.util.Locale.ROOT);
            else params.serial_number=sensor.replace("Movesense ","").trim();
            params.other_info=new JSONObject().put("evidence_folder",evidence.getAbsolutePath()).put("stall_seconds",10).toString();
            if(!AcquisitionBoards.injected(context))org.simpleble.android.bridge.ScanCallback.setScanTarget(params.mac_address.isEmpty()?"Movesense "+params.serial_number:null,
                params.mac_address.isEmpty()?null:params.mac_address);
            board=AcquisitionBoards.create(context,params);board.prepare_session();
            board.config_board(new JSONObject().put("ecg_rate",ecgRate).put("acc_rate",accRate).toString());
            if(stopping.get())return;
            board.config_board("connect");
            String previous="";
            while(!stopping.get()) {
                status=new JSONObject(board.config_board("status"));
                if(!status.isNull("error"))throw new java.io.IOException(status.getString("error"));
                state=status.getString("state");
                connectionAttempts=status.getInt("attempt_count");
                for(int i=Math.max(0,connectionAttempts-2);i<connectionAttempts;i++) {
                    JSONObject attempt=new JSONObject(board.config_board("attempt:"+i));
                    if(attempt.has("reason")&&!attempt.getString("reason").equals("Stop requested"))lastConnectionFailure=attempt.getString("reason");
                }
                deviceConnected=state.equals("connected")&&RecordingSession.bluetoothProblem(context)==null;
                String message=state+"; attempt "+connectionAttempts+(lastConnectionFailure==null?"":"; "+lastConnectionFailure);
                if(!message.equals(previous)){TerminalLog.add(message);previous=message;}
                RecordingSession capture=requested;
                if(capture!=null) {
                    // Copy exact pre-connection evidence into this capture's final JSON.
                    capture.connectionEvidence=evidence;
                    capture.run(board);
                    if(capture.writerOpen)throw new java.io.IOException("Previous recording writer could not be closed");
                    synchronized(this){deviceConnected=false;state="checking connection";requested=null;}
                }
                Thread.sleep(100);
            }
        }catch(Exception|LinkageError failure){error=failure.toString();state="failed";TerminalLog.add("Connection failed: "+error);}
        finally {
            deviceConnected=false;
            RecordingSession pending=requested;
            if(pending!=null&&!pending.finished) {
                if(error!=null)pending.error=error;
                pending.requestStop();pending.connectionEvidence=evidence;pending.run(board);
            }
            try{if(board!=null&&board.is_prepared())board.release_session();}
            catch(Exception|LinkageError failure){error=(error==null?"":error+"; ")+"Disconnect failed: "+failure;}
            if(!AcquisitionBoards.injected(context))org.simpleble.android.bridge.ScanCallback.setScanTarget(null,null);
            state=error==null?"disconnected":"failed";finished=true;TerminalLog.add(state+(error==null?"":"; "+error));
        }
    }
}
