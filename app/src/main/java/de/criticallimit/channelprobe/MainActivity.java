package de.criticallimit.channelprobe;
import android.app.Activity;
import android.os.Bundle;
import android.database.Cursor;
import android.net.Uri;
import android.content.pm.PackageManager;
import android.widget.*;
import android.util.Log;
import org.json.*;
import java.io.*;
import java.nio.charset.StandardCharsets;

public class MainActivity extends Activity {
    private static final String TAG = "ChannelProbe";
    private TextView output;
    private Button start;
    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL); layout.setPadding(32,32,32,32);
        start = new Button(this); start.setText("Senderzugriff prüfen (nur lesen)"); layout.addView(start);
        ScrollView scroll = new ScrollView(this); output = new TextView(this); output.setTextSize(18); scroll.addView(output); layout.addView(scroll);
        setContentView(layout); start.setOnClickListener(v -> probe()); start.requestFocus(); probe();
    }
    private void probe() {
        start.setEnabled(false); output.setText("Abfrage läuft …");
        new Thread(() -> {
            StringBuilder report = new StringBuilder();
            String permission = "com.amazon.tv.permission.TIF_EXTENSION_ACCESS";
            report.append("Amazon-Berechtigung: ").append(checkSelfPermission(permission)==PackageManager.PERMISSION_GRANTED ? "erteilt" : "nicht erteilt").append('\n');
            JSONObject result = new JSONObject();
            try {
                result.put("permission_granted", checkSelfPermission(permission)==PackageManager.PERMISSION_GRANTED);
                JSONArray probes = new JSONArray(); result.put("probes", probes);
                for (String address : new String[]{"content://com.amazon.tv.livetv.tifextension/channel", "content://android.media.tv/channel"}) {
                    JSONObject item = new JSONObject(); probes.put(item); item.put("uri", address);
                    report.append('\n').append(address).append('\n');
                    try (Cursor cursor = getContentResolver().query(Uri.parse(address), null, null, null, null)) {
                        if (cursor == null) { item.put("error", "null cursor"); report.append("Kein Cursor\n"); continue; }
                        String[] cols = cursor.getColumnNames(); item.put("columns", new JSONArray(java.util.Arrays.asList(cols)));
                        report.append("Spalten: ").append(java.util.Arrays.toString(cols)).append('\n');
                        JSONArray rows = new JSONArray(); item.put("rows", rows);
                        int total = cursor.getCount(); item.put("count", total);
                        report.append("Einträge: ").append(total).append('\n');
                        while (cursor.moveToNext() && rows.length() < 10000) {
                            JSONObject row = new JSONObject();
                            for(int i=0;i<cols.length;i++) {
                                switch(cursor.getType(i)) {
                                    case Cursor.FIELD_TYPE_NULL: row.put(cols[i], JSONObject.NULL); break;
                                    case Cursor.FIELD_TYPE_INTEGER: row.put(cols[i], cursor.getLong(i)); break;
                                    case Cursor.FIELD_TYPE_FLOAT: row.put(cols[i], cursor.getDouble(i)); break;
                                    case Cursor.FIELD_TYPE_STRING: row.put(cols[i], cursor.getString(i)); break;
                                    case Cursor.FIELD_TYPE_BLOB: row.put(cols[i], "[BLOB omitted]"); break;
                                }
                            }
                            rows.put(row);
                        }
                        item.put("truncated", rows.length() < total);
                    } catch(Exception e) { item.put("error", e.toString()); report.append(e).append('\n'); }
                }
                File file = new File(getFilesDir(), "channel-probe.json");
                try (FileOutputStream stream = new FileOutputStream(file)) { stream.write(result.toString(2).getBytes(StandardCharsets.UTF_8)); }
                report.append("\nDiagnosedatei intern gespeichert.");
            } catch(Exception e) { report.append("\nFehler: ").append(e); }
            String text = report.toString(); Log.i(TAG, text); runOnUiThread(() -> { output.setText(text); start.setEnabled(true); });
        }).start();
    }
}
