package org.ecghome.recorder;

import android.content.Context;
import android.content.pm.ApplicationInfo;
import brainflow.BoardShim;
import brainflow.BrainFlowInputParams;

/** Production always uses native GSP. Instrumentation may replace only intake. */
final class AcquisitionBoards {
    interface Factory {AcquisitionBoard create(BrainFlowInputParams params)throws Exception;}
    // Package-private, no Intent/configuration/UI switch. Replay implementations
    // live exclusively in the instrumentation APK, never in the recorder APK.
    static volatile Factory testFactory;
    static boolean injected(Context context) {
        if(testFactory==null)return false;
        if((context.getApplicationInfo().flags&ApplicationInfo.FLAG_DEBUGGABLE)==0)
            throw new IllegalStateException("Acquisition injection requires a debuggable app");
        return true;
    }
    static AcquisitionBoard create(Context context,BrainFlowInputParams params)throws Exception {
        Factory factory=testFactory;
        if(factory!=null) {
            injected(context);
            AcquisitionBoard board=factory.create(params);
            if(!"SIMULATED".equals(board.provenance()))throw new IllegalStateException("Test acquisition must identify simulated data");
            return board;
        }
        return new Native(new BoardShim(1003,params));
    }
    private static final class Native implements AcquisitionBoard {
        private final BoardShim board;
        Native(BoardShim board){this.board=board;}
        public void prepare_session()throws Exception{board.prepare_session();}
        public String config_board(String command)throws Exception{return board.config_board(command);}
        public void add_streamer(String destination,int preset)throws Exception{board.add_streamer(destination,preset);}
        public void delete_streamer(String destination,int preset)throws Exception{board.delete_streamer(destination,preset);}
        public void start_stream(int bufferSize)throws Exception{board.start_stream(bufferSize);}
        public void stop_stream()throws Exception{board.stop_stream();}
        public boolean is_prepared()throws Exception{return board.is_prepared();}
        public void release_session()throws Exception{board.release_session();}
    }
}
