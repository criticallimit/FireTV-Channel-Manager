package de.criticallimit.firetvbridge;

import android.app.Service;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.IBinder;
import android.util.Base64;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.security.*;
import java.util.concurrent.*;
import java.util.regex.Pattern;
import javax.crypto.Cipher;
import javax.crypto.Mac;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;

public class BridgeService extends Service {
    private static final int PORT = 18746;
    private static final SecureRandom RANDOM = new SecureRandom();
    private static final Pattern TUNER = Pattern.compile("^\\s*\\d{9,}(?:\\.\\d+)?\\s+\\d+\\s+\\d+\\s+[VDIWEF]\\s+tvsdk_HbbTvTisSession\\s*:\\s*onChannelChanged\\s+.+$");
    private static final Pattern LIFE = Pattern.compile("^\\s*\\d{9,}(?:\\.\\d+)?\\s+\\d+\\s+\\d+\\s+[VDIWEF]\\s+(power_screen_state|power_screen_broadcast_done|wm_resume_activity|wm_pause_activity|am_resume_activity|am_pause_activity)\\s*:.+$");
    private volatile boolean running;
    private volatile ServerSocket server;
    private volatile Socket client;
    private volatile Process logcat;
    private Thread worker;
    @Override public IBinder onBind(Intent intent) { return null; }
    @Override public int onStartCommand(Intent intent, int flags, int id) {
        Notification.Builder notification;
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationManager nm = getSystemService(NotificationManager.class);
            nm.createNotificationChannel(new NotificationChannel("bridge", "Smart TV Bridge", NotificationManager.IMPORTANCE_LOW));
            notification = new Notification.Builder(this, "bridge");
        } else notification = new Notification.Builder(this);
        startForeground(1, notification.setContentTitle("Smart TV Bridge").setContentText("Lokaler TV-Ereignisdienst").setSmallIcon(android.R.drawable.stat_notify_sync_noanim).build());
        if (!running) {
            running = true;
            worker = new Thread(this::serve, "TV bridge");
            worker.start();
        } else {
            // New pairing invalidates any existing authenticated session.
            close(client);
        }
        return START_STICKY;
    }
    private static void close(Closeable c) { if(c != null) try { c.close(); } catch(IOException ignored) {} }
    @Override public void onDestroy() {
        running = false;
        close(client);
        close(server);
        Process p = logcat;
        if(p != null) p.destroy();
        if(worker != null) worker.interrupt();
        super.onDestroy();
    }
    private static byte[] hex(String s) {
        byte[] out = new byte[s.length()/2];
        for(int i=0;i<out.length;i++) out[i]=(byte)Integer.parseInt(s.substring(2*i,2*i+2),16);
        return out;
    }
    private static byte[] mac(byte[] secret, byte[] challenge) throws Exception {
        Mac mac=Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec(secret,"HmacSHA256"));
        return mac.doFinal(challenge);
    }
    private static String b64(byte[] b) { return Base64.encodeToString(b, Base64.NO_WRAP); }
    private static void frame(BufferedWriter out, byte[] key, byte[] challenge, String line) throws Exception {
        byte[] iv=new byte[12]; RANDOM.nextBytes(iv);
        Cipher cipher=Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE,new SecretKeySpec(key,"AES"),new GCMParameterSpec(128,iv));
        cipher.updateAAD(challenge);
        byte[] data=cipher.doFinal(line.getBytes(StandardCharsets.UTF_8));
        byte[] combined=new byte[iv.length+data.length];
        System.arraycopy(iv,0,combined,0,iv.length);
        System.arraycopy(data,0,combined,iv.length,data.length);
        out.write(b64(combined)); out.newLine(); out.flush();
    }
    private void serve() {
        try (ServerSocket listener=new ServerSocket()) {
            server=listener;
            listener.setReuseAddress(true);
            listener.bind(new InetSocketAddress(PORT), 2);
            while(running) {
                try(Socket socket=listener.accept()) {
                    client=socket;
                    session(socket);
                } catch(Exception ignored) { /* reconnect; never log secrets or TV data */ }
                finally { client=null; }
            }
        } catch(IOException ignored) {
        } finally { running=false; server=null; stopSelf(); }
    }
    private void session(Socket socket) throws Exception {
        String secret=getSharedPreferences("bridge",0).getString("secret","");
        if(!secret.matches("[0-9a-f]{64}")) return;
        byte[] key=hex(secret), challenge=new byte[32]; RANDOM.nextBytes(challenge);
        socket.setSoTimeout(5000);
        BufferedReader in=new BufferedReader(new InputStreamReader(socket.getInputStream(),StandardCharsets.US_ASCII));
        BufferedWriter out=new BufferedWriter(new OutputStreamWriter(socket.getOutputStream(),StandardCharsets.US_ASCII));
        out.write("FCMB1 "+b64(challenge)); out.newLine(); out.flush();
        char[] response=new char[44]; int offset=0;
        while(offset<response.length) { int n=in.read(response,offset,response.length-offset); if(n<0)return; offset+=n; }
        if(in.read()!='\n') return;
        byte[] answer=Base64.decode(new String(response),Base64.NO_WRAP);
        if(!MessageDigest.isEqual(answer,mac(key,challenge))) return;
        if(checkSelfPermission("android.permission.READ_LOGS")!=PackageManager.PERMISSION_GRANTED) {
            frame(out,key,challenge,"FCM_NO_READ_LOGS"); return;
        }
        ArrayBlockingQueue<String> queue=new ArrayBlockingQueue<>(128);
        Process process=new ProcessBuilder("logcat","-b","main","-b","system","-b","events","-v","epoch",
                "tvsdk_HbbTvTisSession:I","power_screen_state:I","power_screen_broadcast_done:I",
                "wm_resume_activity:I","wm_pause_activity:I","am_resume_activity:I","am_pause_activity:I","*:S")
                .redirectErrorStream(true).start();
        logcat=process;
        Thread reader=new Thread(()->{
            try(BufferedReader logs=new BufferedReader(new InputStreamReader(process.getInputStream(),StandardCharsets.UTF_8))) {
                String line;
                while((line=logs.readLine())!=null) {
                    if(line.length()>4096)continue;
                    if(TUNER.matcher(line).matches() || (LIFE.matcher(line).matches()
                        && (line.contains("power_screen_") || line.contains("com.amazon.tv.livetv")))) {
                        if(!queue.offer(line)) { close(socket); break; }
                    }
                }
            } catch(IOException ignored) {}
            finally { close(socket); }
        },"TV event reader");
        reader.start();
        try {
            frame(out,key,challenge,"FCM_STREAM_READY");
            while(running && !socket.isClosed()) {
                String line=queue.poll(20,TimeUnit.SECONDS);
                frame(out,key,challenge,line==null?"FCM_STREAM_HEARTBEAT":line);
            }
        } finally {
            process.destroy(); logcat=null; reader.interrupt(); close(socket);
        }
    }
}
