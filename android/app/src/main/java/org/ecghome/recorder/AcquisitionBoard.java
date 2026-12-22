package org.ecghome.recorder;

/** Narrow acquisition boundary; file ownership and verification stay in the app. */
interface AcquisitionBoard {
    void prepare_session()throws Exception;
    String config_board(String command)throws Exception;
    void add_streamer(String destination,int preset)throws Exception;
    void delete_streamer(String destination,int preset)throws Exception;
    void start_stream(int bufferSize)throws Exception;
    void stop_stream()throws Exception;
    boolean is_prepared()throws Exception;
    void release_session()throws Exception;
    default String provenance(){return "PHYSICAL";}
}
