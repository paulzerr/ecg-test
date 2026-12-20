package org.ecghome.recorder;

import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import brainflow.*;
import org.json.JSONObject;
import org.junit.Test;
import org.junit.runner.RunWith;
import static org.junit.Assert.*;
import java.io.File;
import java.nio.*;
import java.security.MessageDigest;

@RunWith(AndroidJUnit4.class)
public class NativeBoardTest {
    @Test public void allPackagedNativeDependenciesLoadInSelectedArchitecture()throws Exception {
        String abi=InstrumentationRegistry.getArguments().getString("expected_abi",android.os.Build.SUPPORTED_ABIS[0]);
        String directory=InstrumentationRegistry.getInstrumentation().getTargetContext().getApplicationInfo().nativeLibraryDir;
        assertTrue(directory,directory.endsWith("/"+(abi.equals("arm64-v8a")?"arm64":abi)));
        for(String library:new String[]{"jnidispatch","simpleble-c","BoardController","DataHandler","MLModule"})
            System.loadLibrary(library);
        assertEquals(8,com.sun.jna.Native.POINTER_SIZE);
    }
    @Test public void nativeDriverLoadsAndPreparesWithoutBluetooth()throws Exception {
        File evidence=new File(InstrumentationRegistry.getInstrumentation().getTargetContext().getCacheDir(),"native-evidence-"+System.nanoTime());
        assertTrue(evidence.mkdir());
        BrainFlowInputParams params=new BrainFlowInputParams();params.serial_number="234130000644";
        params.other_info=new JSONObject().put("evidence_folder",evidence.getAbsolutePath()).toString();
        BoardShim board=new BoardShim(1003,params);board.prepare_session();
        try {
            board.config_board("{\"ecg_rate\":512,\"acc_rate\":104}");
            JSONObject status=new JSONObject(board.config_board("status"));
            assertEquals(0,status.getInt("attempt_count"));assertEquals("native_gsp",status.getString("transport"));
            assertEquals(19,BoardShim.get_num_rows(1003));
        }finally{board.release_session();}
        assertEquals(0,evidence.list().length);
    }
    @Test public void simulatedInputsSurviveAndroidBrainFlowWriterExactly()throws Exception {
        File folder=new File(InstrumentationRegistry.getInstrumentation().getTargetContext().getCacheDir(),"simulated-recording-"+System.nanoTime());
        assertTrue(folder.mkdir());
        BrainFlowInputParams params=new BrainFlowInputParams();params.other_info="SIMULATED Android file contract test; no Bluetooth";
        BoardShim board=new BoardShim(1001,params);board.prepare_session();
        MessageDigest[] digests={MessageDigest.getInstance("SHA-256"),MessageDigest.getInstance("SHA-256")};
        try {
            board.config_board("{\"ecg_rate\":512,\"acc_rate\":104}");
            board.add_streamer("file://"+new File(folder,"ecg.tsv").getAbsolutePath()+":w",0);
            board.add_streamer("file://"+new File(folder,"acc.tsv").getAbsolutePath()+":w",1);board.start_stream(4096);
            for(int batch=0;batch<64;batch++)for(int preset=0;preset<2;preset++) {
                int count=preset==0?16:8,axes=preset==0?1:3;
                long mono=1_000_000_000L+batch*80_000_000L,utc=1_700_000_000_000_000_000L+batch*80_000_000L;
                int anchor=1000+batch*80;
                ByteBuffer data=ByteBuffer.allocate(8+count*19*8).order(ByteOrder.LITTLE_ENDIAN);data.putInt(preset).putInt(count);
                ByteBuffer hash=ByteBuffer.allocate(48+count*axes*4).order(ByteOrder.LITTLE_ENDIAN);
                hash.putLong((long)batch*count).putLong(batch).putInt(1).putInt(anchor).putInt(count).putInt(preset+6).putLong(mono).putLong(utc);
                for(int offset=0;offset<count;offset++) {
                    double[] row=new double[19];row[0]=batch*count+offset;row[7]=anchor;row[8]=offset;row[9]=count;
                    row[10]=batch;row[11]=1;row[12]=preset+6;row[13]=mono&0xffffffffL;row[14]=mono>>>32;
                    row[15]=utc&0xffffffffL;row[16]=utc>>>32;row[17]=utc/1e9;
                    for(int axis=0;axis<axes;axis++) {
                        int bits=preset==0?Integer.MIN_VALUE+batch*count+offset:axis==0?0x80000000:axis==1?0x7fc01234:0x3f123456;
                        row[1+axis]=preset==0?(double)bits:Float.intBitsToFloat(bits);row[4+axis]=Integer.toUnsignedLong(bits);hash.putInt(bits);
                    }
                    for(double value:row)data.putDouble(value);
                }
                digests[preset].update(hash.array());board.config_board_with_bytes(data.array());
            }
            board.stop_stream();
            JSONObject status=new JSONObject(board.config_board("status"));
            assertEquals(1024,status.getJSONArray("samples").getLong(0));assertEquals(512,status.getJSONArray("samples").getLong(1));
        }finally{board.release_session();}
        for(int preset=0;preset<2;preset++) {
            StringBuilder hash=new StringBuilder();for(byte b:digests[preset].digest())hash.append(String.format("%02x",b&255));
            assertEquals("PASS",RecordedFile.check(new File(folder,preset==0?"ecg.tsv":"acc.tsv"),preset==0?1:3,
                preset==0?1024:512,64,hash.toString()).get("driver_to_file"));
        }
    }
}
