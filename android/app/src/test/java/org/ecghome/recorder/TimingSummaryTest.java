package org.ecghome.recorder;

import java.io.*;
import java.nio.file.Files;
import java.util.*;
import org.junit.Test;
import static org.junit.Assert.*;

public class TimingSummaryTest {
    private File batches(int count,long[] anchors,long[] milliseconds,long[] generations)throws Exception {
        File file=File.createTempFile("timing-", ".tsv");file.deleteOnExit();StringBuilder text=new StringBuilder();
        for(int batch=0;batch<anchors.length;batch++)for(int offset=0;offset<count;offset++) {
            double[] row=new double[19];row[0]=batch*count+offset;row[7]=anchors[batch];row[8]=offset;row[9]=count;
            row[10]=batch;row[11]=generations[batch];long mono=(milliseconds[batch]+10000)*1000000;
            row[13]=mono&0xffffffffL;row[14]=mono>>>32;
            for(int i=0;i<row.length;i++){if(i>0)text.append('\t');text.append(row[i]);}text.append('\n');
        }
        Files.write(file.toPath(),text.toString().getBytes(java.nio.charset.StandardCharsets.UTF_8));return file;
    }
    @Test public void actualHundredHzDoesNotBecomeFourPercentLoss()throws Exception {
        Map<String,Object> r=TimingSummary.measure(batches(8,new long[]{1000,1080,1160,1240},new long[]{0,80,160,240},new long[]{1,1,1,1}),104);
        assertEquals(100.0,(double)r.get("observed_rate_hz"),1e-9);assertEquals(0,r.get("gap_count"));assertEquals(0L,r.get("missing_samples_estimated_from_gaps"));
    }
    @Test public void ecgMillisecondQuantizationIsNotAGap()throws Exception {
        Map<String,Object> r=TimingSummary.measure(batches(16,new long[]{1000,1031,1063,1094,1125},new long[]{0,31,63,94,125},new long[]{1,1,1,1,1}),512);
        assertEquals(512.0,(double)r.get("observed_rate_hz"),1e-9);assertEquals(0,r.get("gap_count"));
    }
    @Test public void deviceGapHasNumericalEstimateAndLocation()throws Exception {
        Map<String,Object> r=TimingSummary.measure(batches(8,new long[]{1000,1080,1240,1320},new long[]{0,80,240,320},new long[]{1,1,1,1}),104);
        assertEquals(1,r.get("gap_count"));assertEquals(.08,(double)r.get("gap_seconds_estimated"),1e-9);assertEquals(8L,r.get("missing_samples_estimated_from_gaps"));
        assertNull(r.get("upstream_missing_samples_confirmed"));assertEquals("UNKNOWN",r.get("upstream_sample_loss"));
        List<?> gaps=(List<?>)r.get("gaps");Map<?,?> gap=(Map<?,?>)gaps.get(0);assertEquals(15L,gap.get("after_sample_index"));assertEquals(16L,gap.get("before_sample_index"));
    }
    @Test public void reconnectUsesHostTimeEvenWhenSensorClockResets()throws Exception {
        Map<String,Object> r=TimingSummary.measure(batches(8,new long[]{1000,1080,50,130},new long[]{0,80,2160,2240},new long[]{1,1,2,2}),104);
        assertEquals(1,r.get("gap_count"));assertEquals(2.0,(double)r.get("gap_seconds_estimated"),1e-9);assertEquals(200L,r.get("missing_samples_estimated_from_gaps"));
        assertEquals(2.32,(double)r.get("stream_timeline_seconds_estimated"),1e-9);
    }
    @Test public void sensorClockWrapIsNotAGap()throws Exception {
        Map<String,Object> r=TimingSummary.measure(batches(8,new long[]{4294967200L,4294967280L,64,144},new long[]{0,80,160,240},new long[]{1,1,1,1}),104);
        assertEquals(0,r.get("gap_count"));assertEquals(100.0,(double)r.get("observed_rate_hz"),1e-9);
    }
}
