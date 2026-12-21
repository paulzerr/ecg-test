package org.ecghome.recorder;

import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.*;

/** Post-recording estimates. No sensor packet counter exists to prove upstream loss. */
final class TimingSummary {
    private static final class Batch {
        final long index,generation,anchor,mono;
        final int count;
        Batch(double[] row){index=(long)row[0];generation=(long)row[11];anchor=(long)row[7];count=(int)row[9];mono=((long)row[14]<<32)|(long)row[13];}
    }
    private static Batch next(BufferedReader input)throws IOException {
        String line=input.readLine();if(line==null)return null;
        Batch batch=new Batch(RecordedFile.row(line));
        for(int i=1;i<batch.count;i++)if(input.readLine()==null)throw new IOException("Incomplete batch during timing analysis");
        return batch;
    }
    interface Input {InputStream open()throws IOException;}
    static Map<String,Object> measure(File file,int requestedRate)throws Exception {return measure(()->new FileInputStream(file),requestedRate);}
    static Map<String,Object> measure(Input source,int requestedRate)throws Exception {
        double deltaSum=0;long periodSamples=0;
        try(BufferedReader input=new BufferedReader(new InputStreamReader(source.open(),StandardCharsets.UTF_8))) {
            Batch previous=null,current;
            while((current=next(input))!=null) {
                if(previous!=null&&previous.generation==current.generation) {
                    long delta=(current.anchor-previous.anchor)&0xffffffffL;
                    double expected=previous.count*1000.0/requestedRate;
                    if(delta>0&&Math.abs(delta-expected)<=Math.max(2,expected*.20)){deltaSum+=delta;periodSamples+=previous.count;}
                }
                previous=current;
            }
        }
        double period=periodSamples>0?deltaSum/periodSamples:1000.0/requestedRate;
        List<Map<String,Object>> gaps=new ArrayList<>();
        long firstMono=0,lastMono=0,samples=0,irregularities=0,uncertain=0;int lastCount=0;
        double totalGapMs=0,longestMs=0;long missingEstimate=0;
        try(BufferedReader input=new BufferedReader(new InputStreamReader(source.open(),StandardCharsets.UTF_8))) {
            Batch previous=null,current;
            while((current=next(input))!=null) {
                if(firstMono==0)firstMono=current.mono;
                lastMono=current.mono;lastCount=current.count;samples+=current.count;
                if(previous!=null) {
                    double hostDelta=(current.mono-previous.mono)/1e6;
                    boolean reconnect=current.generation!=previous.generation;
                    double delta=reconnect?hostDelta:(current.anchor-previous.anchor)&0xffffffffL;
                    double expected=previous.count*period,excess=delta-expected;
                    boolean clockUncertain=hostDelta<0||(!reconnect&&(delta==0||Math.abs(delta-hostDelta)>Math.max(500,Math.abs(hostDelta)*.02)));
                    if(clockUncertain)uncertain++;
                    if(!reconnect&&Math.abs(excess)>Math.max(2,expected*.20))irregularities++;
                    if(excess>Math.max(2,expected*.20)&&!clockUncertain) {
                        long estimate=Math.max(0,Math.round(excess/period));
                        Map<String,Object> gap=new LinkedHashMap<>();
                        gap.put("after_sample_index",previous.index+previous.count-1);gap.put("before_sample_index",current.index);
                        gap.put("previous_generation",previous.generation);gap.put("next_generation",current.generation);
                        gap.put("previous_device_ms",previous.anchor);gap.put("next_device_ms",current.anchor);
                        gap.put("previous_receipt_monotonic_ns",previous.mono);gap.put("next_receipt_monotonic_ns",current.mono);
                        gap.put("kind",reconnect?"reconnect_unobserved_interval":"device_timing_gap_candidate");
                        gap.put("duration_basis",reconnect?"host_receipt_estimate":"device_batch_anchor_estimate");
                        gap.put("duration_seconds_estimated",excess/1000);gap.put("missing_samples_estimated",estimate);
                        gaps.add(gap);totalGapMs+=excess;longestMs=Math.max(longestMs,excess);missingEstimate+=estimate;
                    }
                }
                previous=current;
            }
        }
        double span=samples==0?0:(lastMono-firstMono)/1e9+lastCount*period/1000;
        Map<String,Object> result=new LinkedHashMap<>();
        result.put("requested_rate_hz",requestedRate);result.put("observed_rate_hz",periodSamples==0?null:1000/period);
        result.put("observed_rate_basis","sum of within-segment intervals near requested rate; excludes gap candidates");
        result.put("samples_recorded",samples);result.put("first_receipt_monotonic_ns",firstMono==0?null:firstMono);
        result.put("last_receipt_monotonic_ns",lastMono==0?null:lastMono);result.put("last_batch_duration_seconds_estimated",lastCount*period/1000);
        result.put("stream_timeline_seconds_estimated",span);result.put("gap_count",gaps.size());result.put("gaps",gaps);
        result.put("gap_seconds_estimated",totalGapMs/1000);result.put("longest_gap_seconds_estimated",longestMs/1000);
        result.put("missing_samples_estimated_from_gaps",missingEstimate);result.put("upstream_missing_samples_confirmed",null);
        result.put("upstream_sample_loss","UNKNOWN");result.put("timestamp_irregularities",irregularities);
        result.put("clock_or_delivery_uncertainties",uncertain);
        result.put("gap_detection_rule","positive excess > max(2 ms, 20% of previous batch duration); estimates, not proof of missing samples");
        result.put("small_losses_may_be_unobservable",true);result.put("startup_samples_discarded",0);
        return result;
    }
}
