package de.criticallimit.firetvbridge;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

public class BootReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {
        if (context.getSharedPreferences("bridge", 0).contains("secret")) {
            try { SetupReceiver.start(context); }
            catch (RuntimeException ignored) { /* HA falls back if OS blocks start. */ }
        }
    }
}
