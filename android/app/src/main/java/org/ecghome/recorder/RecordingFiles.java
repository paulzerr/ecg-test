package org.ecghome.recorder;

import android.content.*;
import android.database.Cursor;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import android.provider.DocumentsContract;
import android.system.Os;
import android.system.OsConstants;
import org.json.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.text.SimpleDateFormat;
import java.util.*;
import java.util.concurrent.ThreadLocalRandom;

/** SAF files are opened once; BrainFlow writes directly through their descriptors. */
final class RecordingFiles {
    static final String LOCATION="recording_tree";
    final Context context;
    final File work;
    final String name;
    final Uri tree;
    private Uri reportUri;
    final Map<String,Uri> dataUris=new LinkedHashMap<>();
    private final Map<String,ParcelFileDescriptor> descriptors=new LinkedHashMap<>();
    static SharedPreferences preferences(Context c){return c.getSharedPreferences("recording_location",Context.MODE_PRIVATE);}
    static Uri location(Context c){String value=preferences(c).getString(LOCATION,null);return value==null?null:Uri.parse(value);}
    static String label(Uri tree){return tree==null?"Choose recording folder":DocumentsContract.getTreeDocumentId(tree).replace("primary:","Internal storage/");}
    static void select(Context c,Intent result)throws Exception {
        Uri tree=result.getData();if(tree==null)throw new IOException("No recording folder selected");
        int required=Intent.FLAG_GRANT_READ_URI_PERMISSION|Intent.FLAG_GRANT_WRITE_URI_PERMISSION;
        if((result.getFlags()&required)!=required)throw new IOException("Recording folder needs read and write access");
        c.getContentResolver().takePersistableUriPermission(tree,Intent.FLAG_GRANT_READ_URI_PERMISSION|Intent.FLAG_GRANT_WRITE_URI_PERMISSION);
        validate(c,tree);
        preferences(c).edit().putString(LOCATION,tree.toString()).apply();
    }
    static void validate(Context c,Uri tree)throws IOException {
        if(tree==null)throw new IOException("Choose a recording folder in Settings");
        boolean granted=false;
        for(UriPermission permission:c.getContentResolver().getPersistedUriPermissions())
            if(permission.getUri().equals(tree)&&permission.isReadPermission()&&permission.isWritePermission())granted=true;
        if(!granted)throw new IOException("Recording folder access was lost. Choose it again in Settings.");
        Uri document=DocumentsContract.buildDocumentUriUsingTree(tree,DocumentsContract.getTreeDocumentId(tree));
        try(Cursor cursor=c.getContentResolver().query(document,new String[]{DocumentsContract.Document.COLUMN_FLAGS},null,null,null)) {
            if(cursor==null||!cursor.moveToFirst()||(cursor.getLong(0)&DocumentsContract.Document.FLAG_DIR_SUPPORTS_CREATE)==0)
                throw new IOException("Recording folder is unavailable or read-only");
        }catch(SecurityException failure){throw new IOException("Recording folder access was lost. Choose it again in Settings.",failure);}
    }
    RecordingFiles(Context context)throws Exception {
        this.context=context;tree=location(context);validate(context,tree);
        HashSet<String> names=new HashSet<>();
        Uri children=DocumentsContract.buildChildDocumentsUriUsingTree(tree,DocumentsContract.getTreeDocumentId(tree));
        try(Cursor cursor=context.getContentResolver().query(children,new String[]{DocumentsContract.Document.COLUMN_DISPLAY_NAME},null,null,null)) {
            if(cursor==null)throw new IOException("Cannot list recording folder");
            while(cursor.moveToNext())names.add(cursor.getString(0));
        }
        String date=new SimpleDateFormat("yyyyMMdd_HHmmss",Locale.ROOT).format(new Date()),candidate=null;
        for(int i=0;i<1000;i++) {
            String base="movesense_hr2_"+date+"_"+String.format(Locale.ROOT,"%03d",ThreadLocalRandom.current().nextInt(1000));
            boolean exists=false;for(String item:names)if(item.startsWith(base+"_"))exists=true;
            if(!exists){candidate=base;break;}
        }
        if(candidate==null)throw new IOException("Recording names exhausted for "+date);
        name=candidate;work=new File(context.getFilesDir(),"recording-work/"+name);
        if(!work.mkdirs())throw new IOException("Cannot create recording journal");
        reportUri=create(name+"_session.partial.json","application/json");
        preferences(context).edit().putString("last_name",name).putString("last_report",reportUri.toString())
            .putString("last_state","recording").putString("last_error","").apply();
    }
    void createStreams(int accRate)throws Exception {
        createStream("ecg");if(accRate>0)createStream("acc");
    }
    private Uri create(String name,String mime)throws IOException {
        Uri parent=DocumentsContract.buildDocumentUriUsingTree(tree,DocumentsContract.getTreeDocumentId(tree));
        Uri document=DocumentsContract.createDocument(context.getContentResolver(),parent,mime,name);
        if(document==null)throw new IOException("Cannot create "+name);
        try(Cursor cursor=context.getContentResolver().query(document,new String[]{DocumentsContract.Document.COLUMN_DISPLAY_NAME},null,null,null)) {
            if(cursor==null||!cursor.moveToFirst()||!name.equals(cursor.getString(0)))
                throw new IOException("Recording filename changed unexpectedly: "+name);
        }
        return document;
    }
    private void createStream(String stream)throws Exception {
        Uri uri=create(name+"_"+stream+".tsv","text/tab-separated-values");dataUris.put(stream,uri);
        ParcelFileDescriptor descriptor=context.getContentResolver().openFileDescriptor(uri,"rw");
        if(descriptor==null)throw new IOException("Cannot open "+stream+" recording");descriptors.put(stream,descriptor);
        Os.lseek(descriptor.getFileDescriptor(),0,OsConstants.SEEK_SET);
    }
    FileInputStream read(String stream)throws IOException {
        ParcelFileDescriptor descriptor=context.getContentResolver().openFileDescriptor(dataUris.get(stream),"r");
        if(descriptor==null)throw new IOException("Cannot read "+stream+" recording");
        return new ParcelFileDescriptor.AutoCloseInputStream(descriptor);
    }
    void sync()throws IOException {for(ParcelFileDescriptor descriptor:descriptors.values())descriptor.getFileDescriptor().sync();}
    String writer(String stream){return "file:///proc/self/fd/"+descriptors.get(stream).getFd()+":w";}
    JSONObject uris()throws JSONException {
        JSONObject result=new JSONObject();for(Map.Entry<String,Uri> item:dataUris.entrySet())result.put(item.getKey(),item.getValue().toString());
        return result;
    }
    void checkpoint(JSONObject report,boolean complete)throws Exception {
        ParcelFileDescriptor descriptor=context.getContentResolver().openFileDescriptor(reportUri,"rwt");
        if(descriptor==null)throw new IOException("Cannot write session JSON");
        try(ParcelFileDescriptor.AutoCloseOutputStream stream=new ParcelFileDescriptor.AutoCloseOutputStream(descriptor);
            BufferedWriter output=new BufferedWriter(new OutputStreamWriter(stream,StandardCharsets.UTF_8))) {
            String core=report.toString();output.write(core,0,core.length()-1);
            output.write(",\"device_before\":[");
            File[] snapshots=new File(work,"device-before").listFiles();
            boolean comma=false;
            if(snapshots!=null){Arrays.sort(snapshots,Comparator.comparingLong(File::lastModified).thenComparing(File::getName));
                for(File file:snapshots){
                    if(!file.getName().endsWith(".json"))continue;
                    if(comma)output.write(',');comma=true;
                    output.write(new JSONObject().put("name",file.getName()).put("state",new JSONObject(
                        new String(Files.readAllBytes(file.toPath()),StandardCharsets.UTF_8))).toString());
                }}
            output.write(']');
            File debug=new File(work,"debug.jsonl");
            if(complete&&debug.exists()) {
                output.write(",\"diagnostics_log\":[");comma=false;
                try(BufferedReader input=Files.newBufferedReader(debug.toPath(),StandardCharsets.UTF_8)) {
                    String line;while((line=input.readLine())!=null){if(comma)output.write(',');comma=true;output.write(new JSONObject(line).toString());}
                }
                output.write(']');
            }
            output.write("}\n");output.flush();stream.getFD().sync();
        }
        if(complete) {
            closeData();
            Uri renamed=DocumentsContract.renameDocument(context.getContentResolver(),reportUri,name+"_session.json");
            if(renamed==null)throw new IOException("Cannot finalize session JSON");reportUri=renamed;
            preferences(context).edit().putString("last_report",reportUri.toString()).putString("last_state",report.getString("state"))
                .putString("last_error",report.isNull("error")?"":report.getString("error")).apply();
            deleteWork(work);
        }
    }
    void closeData()throws IOException {
        IOException error=null;for(ParcelFileDescriptor descriptor:descriptors.values())try{descriptor.close();}catch(IOException failure){error=failure;}
        descriptors.clear();if(error!=null)throw error;
    }
    private static void deleteWork(File path)throws IOException {
        // Delete our links themselves, never their recording targets.
        if(!Files.isSymbolicLink(path.toPath())&&path.isDirectory()) {
            File[] children=path.listFiles();if(children==null)throw new IOException("Cannot list recording journal");
            for(File child:children)deleteWork(child);
        }
        if(!path.delete())throw new IOException("Cannot remove finalized recording journal: "+path);
    }
    static String previousOutcome(Context context) {
        SharedPreferences values=preferences(context);String name=values.getString("last_name",null);
        if(name==null)return RecordingSession.previousOutcome(RecordingSession.latestFolder(context));
        String state=values.getString("last_state","recording"),error=values.getString("last_error","");
        return (state.equals("recording")?"Previous recording was interrupted. Files retained.":"Previous session: "+state)+
            (error.isEmpty()?"":"\n"+error)+"\n"+name+"\n"+values.getString("last_report","");
    }
}
