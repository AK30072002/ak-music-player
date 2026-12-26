package com.ak.musicplayer;

import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.media.MediaScannerConnection;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.provider.MediaStore;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Saves songs into the phone's Music/AK Music Player folder, one at a time, and tells the page when each
 * one is done (window.akSaved(id, ok, path, error)). Songs saved here show up in every music app and in
 * the "On this phone" tab.
 */
final class Saver {

    static final String FOLDER = "AK Music Player";
    private static final ExecutorService QUEUE = Executors.newSingleThreadExecutor();
    private static final AtomicInteger GENERATION = new AtomicInteger();   // bumped by "Stop"
    private static final AtomicInteger PENDING = new AtomicInteger();

    private Saver() {
    }

    static int pending() {
        return PENDING.get();
    }

    /** Stops the song being saved now and the ones waiting. */
    static void cancelAll() {
        GENERATION.incrementAndGet();
    }

    static void save(Context ctx, final String id, final String url, final String name) {
        final Context app = ctx.getApplicationContext();
        final int gen = GENERATION.get();
        PENDING.incrementAndGet();
        QUEUE.execute(new Runnable() {
            @Override
            public void run() {
                try {
                    if (gen != GENERATION.get()) {
                        report(id, false, "", "stopped");
                        return;
                    }
                    String path = download(app, url, clean(name), gen);
                    report(id, true, path, "");
                } catch (Throwable e) {
                    report(id, false, "", gen != GENERATION.get() ? "stopped" : String.valueOf(e.getMessage()));
                } finally {
                    PENDING.decrementAndGet();
                }
            }
        });
    }

    private static void report(String id, boolean ok, String path, String error) {
        MainActivity.runJs("window.akSaved && window.akSaved(" + JSONObject.quote(id) + "," + ok + ","
                + JSONObject.quote(path) + "," + JSONObject.quote(error) + ")");
    }

    private static String download(Context app, String url, String name, int gen) throws IOException {
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        try {
            c.setConnectTimeout(15000);
            c.setReadTimeout(30 * 60 * 1000);       // a long song is downloaded and converted first
            int code = c.getResponseCode();
            if (code >= 400) throw new IOException(errorText(c));
            String mime = c.getContentType();
            if (mime == null || !mime.startsWith("audio/")) mime = mimeFor(name);
            int semi = mime.indexOf(';');
            if (semi > 0) mime = mime.substring(0, semi).trim();
            InputStream in = c.getInputStream();
            try {
                return Build.VERSION.SDK_INT >= 29 ? saveMediaStore(app, in, name, mime, gen) : saveLegacy(app, in, name, gen);
            } finally {
                in.close();
            }
        } finally {
            c.disconnect();
        }
    }

    @SuppressWarnings("deprecation")
    private static String saveMediaStore(Context a, InputStream in, String name, String mime, int gen) throws IOException {
        ContentResolver r = a.getContentResolver();
        ContentValues v = new ContentValues();
        v.put(MediaStore.MediaColumns.DISPLAY_NAME, name);
        v.put(MediaStore.MediaColumns.MIME_TYPE, mime);
        v.put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_MUSIC + "/" + FOLDER);
        v.put(MediaStore.MediaColumns.IS_PENDING, 1);
        Uri uri = r.insert(MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY), v);
        if (uri == null) throw new IOException("couldn't create the file in Music");
        try {
            OutputStream out = r.openOutputStream(uri);
            if (out == null) throw new IOException("couldn't write the file");
            try {
                copy(in, out, gen);
            } finally {
                out.close();
            }
            v.clear();
            v.put(MediaStore.MediaColumns.IS_PENDING, 0);
            r.update(uri, v, null, null);
        } catch (IOException e) {
            r.delete(uri, null, null);
            throw e;
        }
        // where Android put it (it adds " (1)" if the name is taken)
        String path = null, display = name;
        Cursor cur = r.query(uri, new String[]{MediaStore.MediaColumns.DATA, MediaStore.MediaColumns.DISPLAY_NAME}, null, null, null);
        if (cur != null) {
            try {
                if (cur.moveToFirst()) {
                    path = cur.getString(0);
                    if (cur.getString(1) != null) display = cur.getString(1);
                }
            } finally {
                cur.close();
            }
        }
        if (path == null || path.isEmpty()) {
            path = new File(new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC), FOLDER), display)
                    .getAbsolutePath();
        }
        return path;
    }

    @SuppressWarnings("deprecation")
    private static String saveLegacy(Context a, InputStream in, String name, int gen) throws IOException {
        File dir = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MUSIC), FOLDER);
        if (!dir.isDirectory() && !dir.mkdirs()) throw new IOException("can't create " + dir);
        File f = new File(dir, name);
        int dot = name.lastIndexOf('.');
        for (int i = 2; f.exists(); i++) {
            f = new File(dir, dot > 0 ? name.substring(0, dot) + " (" + i + ")" + name.substring(dot) : name + " (" + i + ")");
        }
        OutputStream out = new FileOutputStream(f);
        try {
            copy(in, out, gen);
        } catch (IOException e) {
            out.close();
            //noinspection ResultOfMethodCallIgnored
            f.delete();
            throw e;
        }
        out.close();
        MediaScannerConnection.scanFile(a, new String[]{f.getAbsolutePath()}, null, null);
        return f.getAbsolutePath();
    }

    private static void copy(InputStream in, OutputStream out, int gen) throws IOException {
        byte[] buf = new byte[256 * 1024];
        int n;
        while ((n = in.read(buf)) > 0) {
            if (gen != GENERATION.get()) throw new IOException("stopped");
            out.write(buf, 0, n);
        }
    }

    private static String mimeFor(String name) {
        String n = name.toLowerCase();
        if (n.endsWith(".mp3")) return "audio/mpeg";
        if (n.endsWith(".flac")) return "audio/flac";
        if (n.endsWith(".opus") || n.endsWith(".ogg")) return "audio/ogg";
        if (n.endsWith(".webm")) return "audio/webm";
        return "audio/mp4";
    }

    private static String clean(String name) {
        String s = name == null ? "" : name.replaceAll("[\\\\/:*?\"<>|\\p{Cntrl}]+", " ").trim();
        if (s.length() > 150) s = s.substring(0, 150);
        return s.isEmpty() ? "Song.mp3" : s;
    }

    private static String errorText(HttpURLConnection c) {
        try {
            InputStream es = c.getErrorStream();
            if (es == null) return "error " + c.getResponseCode();
            ByteArrayOutputStream b = new ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            int n;
            while ((n = es.read(buf)) > 0) b.write(buf, 0, n);
            es.close();
            return new JSONObject(b.toString("UTF-8")).optString("detail", "error " + c.getResponseCode());
        } catch (Exception e) {
            return "the song couldn't be prepared";
        }
    }
}
