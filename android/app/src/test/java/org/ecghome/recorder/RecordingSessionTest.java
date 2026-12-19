package org.ecghome.recorder;

import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.nio.file.Files;
import java.util.concurrent.*;
import org.junit.Test;
import static org.junit.Assert.*;

public class RecordingSessionTest {
    @Test public void stopDoesNotWaitForMetadataPersistence() throws Exception {
        RecordingSession session=new RecordingSession(null,"fixture",512,104,false);
        session.folder=Files.createTempDirectory("recording-stop").toFile();
        CountDownLatch writing=new CountDownLatch(1),release=new CountDownLatch(1);
        ExecutorService workers=Executors.newFixedThreadPool(2);
        Method write=RecordingSession.class.getDeclaredMethod("write",String.class,Object.class);
        write.setAccessible(true);
        Future<?> pending=workers.submit(()->{
            try {
                write.invoke(session,"metadata.json",new Object(){
                    @Override public String toString(){
                        writing.countDown();
                        try{release.await();}catch(InterruptedException interrupted){throw new RuntimeException(interrupted);}
                        return "{}";
                    }
                });
            }catch(Exception failure){throw new RuntimeException(failure);}
        });
        try {
            assertTrue(writing.await(2,TimeUnit.SECONDS));
            workers.submit(session::requestStop).get(1,TimeUnit.SECONDS);
            assertTrue(session.stopping.get());
            assertEquals("stopping",session.state);
        }finally {
            release.countDown();pending.get(2,TimeUnit.SECONDS);workers.shutdownNow();
            Field field=RecordingSession.class.getDeclaredField("deadlines");field.setAccessible(true);
            ((ScheduledExecutorService)field.get(session)).shutdownNow();
            Files.deleteIfExists(session.folder.toPath().resolve("metadata.json"));
            Files.delete(session.folder.toPath());
        }
    }
}
