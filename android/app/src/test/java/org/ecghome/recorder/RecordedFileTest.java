package org.ecghome.recorder;

import org.junit.Test;
import static org.junit.Assert.*;
import java.io.*;
import java.nio.*;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;

public class RecordedFileTest {
    private static void write(File file,String text)throws IOException {
        try(FileOutputStream output=new FileOutputStream(file)){output.write(text.getBytes(StandardCharsets.UTF_8));}
    }
    private File fixture(String suffix) throws Exception {
        File file=File.createTempFile("recorded",suffix);file.deleteOnExit();return file;
    }
    private String rows(int axes) {
        StringBuilder text=new StringBuilder();
        for(int batch=0;batch<2;batch++) for(int offset=0;offset<2;offset++) {
            long mono=1000000000L+batch*4000000L,utc=1700000000000000000L+batch*4000000L;
            double[] row=new double[19];row[0]=batch*2+offset;row[7]=1000+batch*4;
            row[8]=offset;row[9]=2;row[10]=batch;row[11]=1;row[12]=6;
            row[13]=mono&0xffffffffL;row[14]=mono>>>32;row[15]=utc&0xffffffffL;row[16]=utc>>>32;row[17]=utc/1e9;
            for(int axis=0;axis<axes;axis++) {
                int bits=axes==1?value(batch,offset):axis==0?0x80000000:axis==1?0x7fc01234:Float.floatToIntBits(1.25f);
                row[1+axis]=axes==1?(double)bits:Float.intBitsToFloat(bits);row[4+axis]=Integer.toUnsignedLong(bits);
            }
            for(int i=0;i<19;i++){if(i>0)text.append('\t');text.append(row[i]);}text.append('\n');
        }
        return text.toString();
    }
    private String expected(int axes)throws Exception {
        MessageDigest hash=MessageDigest.getInstance("SHA-256");
        for(int batch=0;batch<2;batch++) {
            ByteBuffer bytes=ByteBuffer.allocate(48+2*axes*4).order(ByteOrder.LITTLE_ENDIAN);
            bytes.putLong(batch*2L).putLong(batch).putInt(1).putInt(1000+batch*4).putInt(2).putInt(6)
                .putLong(1000000000L+batch*4000000L).putLong(1700000000000000000L+batch*4000000L);
            for(int offset=0;offset<2;offset++)for(int axis=0;axis<axes;axis++)
                bytes.putInt(axes==1?value(batch,offset):axis==0?0x80000000:axis==1?0x7fc01234:Float.floatToIntBits(1.25f));
            hash.update(bytes.array());
        }
        StringBuilder result=new StringBuilder();for(byte b:hash.digest())result.append(String.format("%02x",b&255));return result.toString();
    }
    @Test public void exactEcgAndHostClocks()throws Exception {
        File file=fixture(".tsv");write(file,rows(1));
        assertEquals(4L,RecordedFile.check(file,1,4,2,expected(1)).get("samples"));
        assertArrayEquals(new long[]{1,1004000000L,3},RecordedFile.boundary(file));
    }
    @Test public void accelerationKeepsNanPayloadAndSignedZero()throws Exception {
        File file=fixture(".tsv");write(file,rows(3));
        assertEquals(4L,RecordedFile.check(file,3,4,2,expected(3)).get("nonfinite_values"));
    }
    @Test public void truncatedRowAndBatchAreRejected()throws Exception {
        for(String text:new String[]{rows(1).stripTrailing(),rows(1).substring(0,rows(1).lastIndexOf('\n',rows(1).length()-2)+1)}) {
            File file=fixture(".tsv");write(file,text);
            assertThrows(IOException.class,()->RecordedFile.check(file,1,4,2,expected(1)));
        }
    }
    @Test public void changedMetadataAndSignalAreRejected()throws Exception {
        for(String text:new String[]{rows(1).replaceFirst("1000.0","1001.0"),rows(1).replaceFirst(java.util.regex.Pattern.quote("-2.147483648E9"),"-3.0")}) {
            File file=fixture(".tsv");write(file,text);
            assertThrows(IOException.class,()->RecordedFile.check(file,1,4,2,expected(1)));
        }
    }
    @Test public void missingTailBatchIsRejectedByIndependentTotals()throws Exception {
        File file=fixture(".tsv");write(file,rows(1));
        assertThrows(IOException.class,()->RecordedFile.check(file,1,6,3,expected(1)));
    }
    @Test public void readinessIgnoresIncompleteLastLine()throws Exception {
        File file=fixture(".tsv");write(file,rows(1)+"partial");
        assertArrayEquals(new long[]{1,1004000000L,3},RecordedFile.boundary(file));
    }
    private static int value(int batch,int offset){return new int[]{Integer.MIN_VALUE,Integer.MAX_VALUE,-1,0}[batch*2+offset];}
}
