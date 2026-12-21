package org.ecghome.recorder;

import java.text.SimpleDateFormat;
import java.util.*;

/** Process-wide chronological events; the UI only appends unseen lines. */
final class TerminalLog {
    private static final ArrayList<String> lines=new ArrayList<>();
    private static final Map<String,String> states=new HashMap<>();
    static synchronized void add(String message) {
        lines.add(String.format(Locale.ROOT,"%04d %s %s\n",lines.size()+1,
            new SimpleDateFormat("HH:mm:ss",Locale.ROOT).format(new Date()),message));
    }
    static synchronized void changed(String key,String message) {
        if(!message.equals(states.put(key,message)))add(message);
    }
    static synchronized String[] since(int index){return lines.subList(index,lines.size()).toArray(new String[0]);}
}
