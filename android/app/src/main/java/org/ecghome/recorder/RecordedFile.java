package org.ecghome.recorder;

import java.io.*;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.channels.FileChannel;
import java.nio.channels.Channels;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.LinkedHashMap;
import java.util.Map;

/** Bounded file checks after BrainFlow has closed its writer. */
public final class RecordedFile {
    private RecordedFile() {}
    static double[] row(String text) throws IOException {
        String[] parts = text.trim().split("\\s+");
        if (parts.length != 19) throw new IOException("Expected 19 columns");
        double[] values = new double[19];
        try {
            for (int i=0;i<19;i++) {
                String value=parts[i];
                values[i]=value.equalsIgnoreCase("nan")||value.equalsIgnoreCase("-nan")?Double.NaN:
                    value.equalsIgnoreCase("inf")?Double.POSITIVE_INFINITY:
                    value.equalsIgnoreCase("-inf")?Double.NEGATIVE_INFINITY:Double.parseDouble(value);
            }
        } catch (NumberFormatException e) { throw new IOException("Invalid number",e); }
        return values;
    }
    private static long integer(double value, long maximum) throws IOException {
        if (!Double.isFinite(value) || value<0 || value>maximum || value!=Math.rint(value))
            throw new IOException("Invalid integer metadata");
        return (long)value;
    }
    private static long u32(double value) throws IOException { return integer(value,0xffffffffL); }
    private static long clock(double[] row,int low) throws IOException {
        return u32(row[low]) | (u32(row[low+1])<<32);
    }
    public static long[] boundary(File file) throws IOException {
        if (!file.exists()) return null;
        try (FileInputStream input=new FileInputStream(file)){return boundary(input.getChannel());}
    }
    static long[] boundary(FileChannel input)throws IOException {
        long length=input.size(),start=Math.max(0,length-16384);
        byte[] tail=new byte[(int)(length-start)];ByteBuffer buffer=ByteBuffer.wrap(tail);
        while(buffer.hasRemaining())if(input.read(buffer,start+buffer.position())<0)throw new EOFException("File shortened during readiness check");
        int end=tail.length-1;
        while (end>=0 && tail[end]!='\n') end--;
        if (end<0) return null;
        int begin=end-1;
        while (begin>=0 && tail[begin]!='\n') begin--;
        if (begin<0 && start>0) return null;
        double[] r=row(new String(tail,begin+1,end-begin-1,StandardCharsets.UTF_8));
        return new long[]{u32(r[11]),clock(r,13),integer(r[0],(1L<<53)-1)};
    }
    public static Map<String,Object> check(File file,int axes,long expectedSamples,long expectedBatches,String expectedHash) throws Exception {
        try(RandomAccessFile input=new RandomAccessFile(file,"rw")) {
            input.getFD().sync();
            Map<String,Object> result=check(input.getChannel(),axes,expectedSamples,expectedBatches,expectedHash);
            result.put("final_file_sync","PASS");return result;
        }
    }
    static Map<String,Object> check(FileChannel channel,int axes,long expectedSamples,long expectedBatches,String expectedHash) throws Exception {
        if (axes!=1 && axes!=3) throw new IllegalArgumentException("Expected ECG or ACC");
        if(channel.size()>0) {
            ByteBuffer tail=ByteBuffer.allocate(1);channel.read(tail,channel.size()-1);
            if(tail.array()[0]!='\n')throw new IOException("Incomplete final row");
        }
        channel.position(0);
        MessageDigest hash=MessageDigest.getInstance("SHA-256");
        long samples=0,batches=0,previousGeneration=0,previousAnchor=0,previousMono=0;
        long longEcgIntervals=0,nonfinite=0,minimum=Long.MAX_VALUE,maximum=Long.MIN_VALUE;
        try (BufferedReader input=new BufferedReader(Channels.newReader(channel,StandardCharsets.UTF_8.newDecoder(),-1))) {
            String line;
            while((line=input.readLine())!=null) {
                double[] first=row(line);
                long index=integer(first[0],(1L<<53)-1),number=integer(first[10],(1L<<53)-1);
                int count=(int)integer(first[9],4096);
                long generation=u32(first[11]),anchor=u32(first[7]),mono=clock(first,13),utc=clock(first,15);
                if(count==0 || generation==0 || index!=samples || number!=batches || generation<previousGeneration)
                    throw new IOException("Batch sequence mismatch");
                ByteBuffer fingerprint=ByteBuffer.allocate(48+count*axes*4).order(ByteOrder.LITTLE_ENDIAN);
                fingerprint.putLong(index).putLong(number).putInt((int)generation).putInt((int)anchor)
                    .putInt(count).putInt((int)integer(first[12],255)).putLong(mono).putLong(utc);
                for(int offset=0;offset<count;offset++) {
                    double[] current=offset==0?first:row(required(input));
                    if(integer(current[0],(1L<<53)-1)!=index+offset || integer(current[8],4096)!=offset)
                        throw new IOException("Sample sequence mismatch");
                    for(int column:new int[]{7,9,10,11,12,13,14,15,16})
                        if(current[column]!=first[column])throw new IOException("Batch metadata changed");
                    for(int axis=0;axis<axes;axis++) {
                        int bits=(int)u32(current[4+axis]);
                        double original=axes==1?(double)bits:Float.intBitsToFloat(bits),saved=current[1+axis];
                        if(Double.isFinite(original)) {
                            if(!Double.isFinite(saved) || Math.abs(original-saved)>0.000000501)
                                throw new IOException("Signal column differs from original bits");
                        } else {
                            nonfinite++;
                            if(!(Double.isNaN(original)&&Double.isNaN(saved)) && original!=saved)
                                throw new IOException("Non-finite signal changed");
                        }
                        fingerprint.putInt(bits);
                    }
                    if(axes==1 && (current[2]!=0 || current[3]!=0 || current[5]!=0 || current[6]!=0))
                        throw new IOException("Unexpected ECG padding");
                    if(!Double.isFinite(current[17]) || Math.abs(current[17]-utc/1e9)>0.0000011)
                        throw new IOException("Host timestamp column changed");
                }
                hash.update(fingerprint.array());samples+=count;batches++;
                if(generation==previousGeneration) {
                    long delta=(anchor-previousAnchor)&0xffffffffL;
                    minimum=Math.min(minimum,delta);maximum=Math.max(maximum,delta);
                    if(axes==1 && delta>34)longEcgIntervals++;
                    if(mono<previousMono || utc<=0)throw new IOException("Invalid host clock");
                }
                previousGeneration=generation;previousAnchor=anchor;previousMono=mono;
            }
        }
        StringBuilder digest=new StringBuilder();for(byte b:hash.digest())digest.append(String.format("%02x",b&255));
        if(samples!=expectedSamples || batches!=expectedBatches || !digest.toString().equals(expectedHash))
            throw new IOException("Source-to-file count/hash mismatch");
        Map<String,Object> result=new LinkedHashMap<>();
        result.put("samples",samples);result.put("batches",batches);result.put("sha256",digest.toString());
        result.put("driver_to_file","PASS");result.put("upstream_sample_loss","UNKNOWN");
        result.put("device_interval_ms_min",minimum==Long.MAX_VALUE?null:minimum);
        result.put("device_interval_ms_max",maximum==Long.MIN_VALUE?null:maximum);
        result.put("ecg_intervals_over_34ms",axes==1?longEcgIntervals:null);result.put("nonfinite_values",nonfinite);
        return result;
    }
    private static String required(BufferedReader input)throws IOException {
        String line=input.readLine();if(line==null)throw new IOException("Incomplete final batch");return line;
    }
}
