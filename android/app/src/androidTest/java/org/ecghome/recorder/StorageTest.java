package org.ecghome.recorder;

import android.content.Context;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import org.json.*;
import brainflow.*;
import java.nio.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import org.junit.Test;
import org.junit.runner.RunWith;
import static org.junit.Assert.*;

@RunWith(AndroidJUnit4.class)
public class StorageTest {
    private final Context context=InstrumentationRegistry.getInstrumentation().getTargetContext();
    @Test public void directDescriptorWritesAndSingleJsonClosure()throws Exception {
        RecordingFiles files=new RecordingFiles(context);files.createStreams(104);
        BrainFlowInputParams params=new BrainFlowInputParams();params.other_info="SIMULATED file contract; no peripheral";
        BoardShim board=new BoardShim(1001,params);board.prepare_session();
        try {
            board.config_board("{\"ecg_rate\":512,\"acc_rate\":104}");
            board.add_streamer(files.writer("ecg"),0);board.start_stream(1024);
            for(int batch=0;batch<64;batch++) {
                ByteBuffer input=ByteBuffer.allocate(8+16*19*8).order(ByteOrder.LITTLE_ENDIAN);input.putInt(0).putInt(16);
                for(int offset=0;offset<16;offset++) {
                    double[] row=new double[19];row[0]=batch*16+offset;row[7]=1000+batch*31;row[8]=offset;row[9]=16;
                    row[10]=batch;row[11]=1;row[12]=6;row[13]=1000000000L+batch*31000000L;
                    row[15]=1;row[17]=1e-9;for(double value:row)input.putDouble(value);
                }
                board.config_board_with_bytes(input.array());
            }
            // Public output is visible before closing the actual native writer.
            try(InputStream input=context.getContentResolver().openInputStream(files.dataUris.get("ecg"))){assertTrue(input.read()!=-1);}
            try(FileInputStream input=files.read("ecg")){assertNotNull(RecordedFile.boundary(input.getChannel()));}
            board.stop_stream();
        }finally{board.release_session();}
        files.sync();
        JSONObject report=new JSONObject().put("state","stopped").put("name",files.name).put("provenance","FILE_CONTRACT_TEST");
        files.checkpoint(report,true);assertFalse(files.work.exists());
        String uri=RecordingFiles.preferences(context).getString("last_report",null);
        try(InputStream input=context.getContentResolver().openInputStream(android.net.Uri.parse(uri))){
            assertNotNull(input);assertTrue(uri.endsWith("_session.json"));
        }
        assertEquals(2,files.dataUris.size());
    }
    @Test public void diagnosticsIsEmbeddedInTheSameJson()throws Exception {
        RecordingFiles files=new RecordingFiles(context);files.createStreams(0);
        Files.write(new File(files.work,"debug.jsonl").toPath(),"{\"event\":\"file-contract-check\"}\n".getBytes(StandardCharsets.UTF_8));
        files.checkpoint(new JSONObject().put("state","stopped").put("name",files.name).put("provenance","FILE_CONTRACT_TEST"),true);
        String uri=RecordingFiles.preferences(context).getString("last_report",null);
        try(InputStream input=context.getContentResolver().openInputStream(android.net.Uri.parse(uri));ByteArrayOutputStream bytes=new ByteArrayOutputStream()) {
            byte[] buffer=new byte[4096];int size;while((size=input.read(buffer))!=-1)bytes.write(buffer,0,size);
            JSONObject report=new JSONObject(bytes.toString(StandardCharsets.UTF_8.name()));
            assertEquals("file-contract-check",report.getJSONArray("diagnostics_log").getJSONObject(0).getString("event"));
        }
        assertEquals(1,files.dataUris.size());assertFalse(files.work.exists());
    }
}
