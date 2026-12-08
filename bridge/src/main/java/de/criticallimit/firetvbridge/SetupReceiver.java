package de.criticallimit.firetvbridge;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Build;

public class SetupReceiver extends BroadcastReceiver {
    static void start(Context context) {
        Intent service = new Intent(context, BridgeService.class);
        if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(service);
        else context.startService(service);
    }
    @Override public void onReceive(Context context, Intent intent) {
        if ("de.criticallimit.firetvbridge.DISABLE".equals(intent.getAction())) {
            context.getSharedPreferences("bridge", 0).edit().clear().commit();
            context.stopService(new Intent(context, BridgeService.class));
            setResultCode(1);
            return;
        }
        if (!"de.criticallimit.firetvbridge.CONFIGURE".equals(intent.getAction())) return;
        String secret = intent.getStringExtra("secret");
        if (secret == null || !secret.matches("[0-9a-f]{64}")) return;
        context.getSharedPreferences("bridge", 0).edit().putString("secret", secret).commit();
        start(context);
        setResultCode(1);
    }
}
