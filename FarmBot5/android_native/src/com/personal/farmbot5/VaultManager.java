package com.personal.farmbot5;

import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.provider.MediaStore;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLDecoder;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

/**
 * Permanent on-device storage manager for files & folders copied from the PC.
 * Everything stays saved locally in FarmBotVault/active until moved to FarmBotVault/bin
 * and permanently removed via Delete Forever or Clear Bin.
 */
public class VaultManager {

    public static class VaultItem {
        public final String name;
        public final File file;
        public final boolean isDir;
        public final long sizeBytes;
        public final long modifiedMs;
        public final String pcPath;
        public final boolean inBin;
        public final int childCount;

        public VaultItem(String name, File file, boolean isDir, long sizeBytes,
                         long modifiedMs, String pcPath, boolean inBin, int childCount) {
            this.name = name;
            this.file = file;
            this.isDir = isDir;
            this.sizeBytes = sizeBytes;
            this.modifiedMs = modifiedMs;
            this.pcPath = pcPath;
            this.inBin = inBin;
            this.childCount = childCount;
        }
    }

    public static class PcItem {
        public final String name;
        public final String path;
        public final boolean isDir;
        public final long sizeBytes;

        public PcItem(String name, String path, boolean isDir, long sizeBytes) {
            this.name = name;
            this.path = path;
            this.isDir = isDir;
            this.sizeBytes = sizeBytes;
        }
    }

    public interface ProgressListener {
        void onProgress(String status, long bytesDone, long bytesTotal);
    }

    public static File getVaultRoot(Context ctx) {
        File base = ctx.getExternalFilesDir(null);
        if (base == null) base = ctx.getFilesDir();
        File root = new File(base, "FarmBotVault");
        if (!root.exists()) root.mkdirs();
        return root;
    }

    public static File getActiveDir(Context ctx) {
        File d = new File(getVaultRoot(ctx), "active");
        if (!d.exists()) d.mkdirs();
        return d;
    }

    public static File getBinDir(Context ctx) {
        File d = new File(getVaultRoot(ctx), "bin");
        if (!d.exists()) d.mkdirs();
        return d;
    }

    public static File getStagingDir(Context ctx) {
        File d = new File(getVaultRoot(ctx), "staging");
        if (!d.exists()) d.mkdirs();
        return d;
    }

    private static File getMetaFile(Context ctx) {
        return new File(getVaultRoot(ctx), "vault_meta.json");
    }

    private static synchronized JSONObject readMeta(Context ctx) {
        File mf = getMetaFile(ctx);
        if (!mf.isFile()) return new JSONObject();
        try (FileInputStream fis = new FileInputStream(mf)) {
            ByteArrayOutputStream baos = new ByteArrayOutputStream();
            byte[] buf = new byte[4096];
            int n;
            while ((n = fis.read(buf)) != -1) baos.write(buf, 0, n);
            return new JSONObject(baos.toString("UTF-8"));
        } catch (Exception e) {
            return new JSONObject();
        }
    }

    private static synchronized void writeMeta(Context ctx, JSONObject meta) {
        File mf = getMetaFile(ctx);
        try (FileOutputStream fos = new FileOutputStream(mf)) {
            fos.write(meta.toString().getBytes(StandardCharsets.UTF_8));
        } catch (Exception ignored) {}
    }

    private static void savePcOrigin(Context ctx, String localName, String pcPath) {
        JSONObject meta = readMeta(ctx);
        try {
            JSONObject origins = meta.optJSONObject("origins");
            if (origins == null) {
                origins = new JSONObject();
                meta.put("origins", origins);
            }
            origins.put(localName, pcPath == null ? "" : pcPath);
            writeMeta(ctx, meta);
        } catch (Exception ignored) {}
    }

    private static String getPcOrigin(JSONObject meta, String localName) {
        JSONObject origins = meta.optJSONObject("origins");
        return origins != null ? origins.optString(localName, "") : "";
    }

    public static long computeSize(File f) {
        if (f == null || !f.exists()) return 0L;
        if (f.isFile()) return f.length();
        long sum = 0L;
        File[] kids = f.listFiles();
        if (kids != null) {
            for (File k : kids) sum += computeSize(k);
        }
        return sum;
    }

    public static int countFiles(File dir) {
        if (dir == null || !dir.isDirectory()) return 0;
        int c = 0;
        File[] kids = dir.listFiles();
        if (kids != null) {
            for (File k : kids) {
                if (k.isDirectory()) c += countFiles(k);
                else c++;
            }
        }
        return c;
    }

    public static List<VaultItem> listDir(Context ctx, File dir, boolean inBin) {
        List<VaultItem> out = new ArrayList<>();
        if (dir == null || !dir.isDirectory()) return out;
        JSONObject meta = readMeta(ctx);
        File[] kids = dir.listFiles();
        if (kids == null) return out;
        for (File f : kids) {
            boolean isDir = f.isDirectory();
            long sz = computeSize(f);
            int cnt = isDir ? countFiles(f) : 0;
            out.add(new VaultItem(
                f.getName(), f, isDir, sz, f.lastModified(),
                getPcOrigin(meta, f.getName()), inBin, cnt
            ));
        }
        Collections.sort(out, (a, b) -> {
            if (a.isDir != b.isDir) return a.isDir ? -1 : 1;
            return Long.compare(b.modifiedMs, a.modifiedMs);
        });
        return out;
    }

    public static List<VaultItem> listActive(Context ctx) {
        return listDir(ctx, getActiveDir(ctx), false);
    }

    public static List<VaultItem> listBin(Context ctx) {
        return listDir(ctx, getBinDir(ctx), true);
    }

    private static File uniqueTarget(File parentDir, String rawName, boolean isDir) {
        String clean = sanitizeName(rawName);
        File cand = new File(parentDir, clean);
        if (!cand.exists()) return cand;
        String base = clean;
        String ext = "";
        if (!isDir) {
            int dot = clean.lastIndexOf('.');
            if (dot > 0) {
                base = clean.substring(0, dot);
                ext = clean.substring(dot);
            }
        }
        for (int i = 2; i < 1000; i++) {
            File alt = new File(parentDir, base + " (" + i + ")" + ext);
            if (!alt.exists()) return alt;
        }
        return new File(parentDir, base + "_" + System.currentTimeMillis() + ext);
    }

    private static String sanitizeName(String raw) {
        if (raw == null || raw.trim().isEmpty()) return "item_" + System.currentTimeMillis();
        String s = raw.trim().replace('\\', '_').replace('/', '_')
            .replace(':', '_').replace('*', '_').replace('?', '_')
            .replace('"', '_').replace('<', '_').replace('>', '_').replace('|', '_');
        if (s.equals(".") || s.equals("..")) s = "item_" + System.currentTimeMillis();
        return s;
    }

    public static boolean moveToBin(Context ctx, File item) {
        if (item == null || !item.exists()) return false;
        String relParent = "";
        try {
            File activeRoot = getActiveDir(ctx).getCanonicalFile();
            File parent = item.getCanonicalFile().getParentFile();
            if (parent != null) {
                String aPath = activeRoot.getPath();
                String pPath = parent.getPath();
                if (pPath.startsWith(aPath + File.separator)) {
                    relParent = pPath.substring(aPath.length() + 1);
                }
            }
        } catch (Exception ignored) {}
        File dst = uniqueTarget(getBinDir(ctx), item.getName(), item.isDirectory());
        if (!moveRecursive(item, dst)) return false;
        if (!relParent.isEmpty()) {
            JSONObject meta = readMeta(ctx);
            try {
                JSONObject bp = meta.optJSONObject("bin_parents");
                if (bp == null) {
                    bp = new JSONObject();
                    meta.put("bin_parents", bp);
                }
                bp.put(dst.getName(), relParent);
                writeMeta(ctx, meta);
            } catch (Exception ignored) {}
        }
        return true;
    }

    public static boolean restoreFromBin(Context ctx, File item) {
        if (item == null || !item.exists()) return false;
        File activeRoot = getActiveDir(ctx);
        File targetParent = activeRoot;
        JSONObject meta = readMeta(ctx);
        JSONObject bp = meta.optJSONObject("bin_parents");
        String savedRel = (bp != null) ? bp.optString(item.getName(), "") : "";
        if (savedRel != null && !savedRel.isEmpty()) {
            try {
                File candParent = new File(activeRoot, savedRel).getCanonicalFile();
                String aCanon = activeRoot.getCanonicalPath();
                String cCanon = candParent.getPath();
                if (cCanon.equals(aCanon) || cCanon.startsWith(aCanon + File.separator)) {
                    if (!candParent.exists()) candParent.mkdirs();
                    if (candParent.isDirectory()) targetParent = candParent;
                }
            } catch (Exception ignored) {}
        }
        File dst = uniqueTarget(targetParent, item.getName(), item.isDirectory());
        if (!moveRecursive(item, dst)) return false;
        if (bp != null && bp.has(item.getName())) {
            bp.remove(item.getName());
            writeMeta(ctx, meta);
        }
        return true;
    }

    public static boolean deleteForever(File item) {
        if (item == null || !item.exists()) return false;
        if (item.isDirectory()) {
            File[] kids = item.listFiles();
            if (kids != null) {
                for (File k : kids) deleteForever(k);
            }
        }
        return item.delete();
    }

    public static int clearBin(Context ctx) {
        File bin = getBinDir(ctx);
        File[] kids = bin.listFiles();
        if (kids == null) return 0;
        int n = 0;
        for (File k : kids) {
            if (deleteForever(k)) n++;
        }
        return n;
    }

    private static boolean moveRecursive(File src, File dst) {
        if (src.renameTo(dst)) return true;
        try {
            copyRecursive(src, dst);
            if (!deleteForever(src)) {
                deleteForever(dst);
                return false;
            }
            return true;
        } catch (IOException e) {
            deleteForever(dst);
            return false;
        }
    }

    private static void copyRecursive(File src, File dst) throws IOException {
        if (src.isDirectory()) {
            if (!dst.exists() && !dst.mkdirs()) throw new IOException("mkdir failed");
            File[] kids = src.listFiles();
            if (kids != null) {
                for (File k : kids) copyRecursive(k, new File(dst, k.getName()));
            }
        } else {
            try (InputStream in = new FileInputStream(src);
                 OutputStream out = new FileOutputStream(dst)) {
                byte[] buf = new byte[65536];
                int n;
                while ((n = in.read(buf)) != -1) out.write(buf, 0, n);
            }
        }
    }

    public static boolean exportToPublicDownloads(Context ctx, File file) throws IOException {
        if (file == null || !file.isFile()) return false;
        String mime = VaultFileProvider.guessMime(file.getName());
        if (Build.VERSION.SDK_INT >= 29) {
            ContentValues cv = new ContentValues();
            cv.put(MediaStore.Downloads.DISPLAY_NAME, file.getName());
            cv.put(MediaStore.Downloads.MIME_TYPE, mime);
            cv.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/FarmBotVault");
            ContentResolver cr = ctx.getContentResolver();
            Uri uri = cr.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, cv);
            if (uri == null) return false;
            try (InputStream in = new FileInputStream(file);
                 OutputStream out = cr.openOutputStream(uri)) {
                if (out == null) return false;
                byte[] buf = new byte[65536];
                int n;
                while ((n = in.read(buf)) != -1) out.write(buf, 0, n);
                return true;
            }
        } else {
            File dl = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "FarmBotVault");
            if (!dl.exists() && !dl.mkdirs()) {
                throw new IOException("Cannot create Downloads/FarmBotVault (storage permission required)");
            }
            File dst = uniqueTarget(dl, file.getName(), false);
            copyRecursive(file, dst);
            return true;
        }
    }

    /** Query PC for currently selected file(s)/folder(s) in Windows File Explorer or Clipboard. */
    public static List<PcItem> fetchPcSelection(Context ctx) throws Exception {
        JSONObject j = FarmBotApi.getJson(ctx, "/api/pc/selection");
        List<PcItem> items = new ArrayList<>();
        if (j == null) return items;
        JSONArray arr = j.optJSONArray("items");
        if (arr == null) return items;
        for (int i = 0; i < arr.length(); i++) {
            JSONObject o = arr.optJSONObject(i);
            if (o == null) continue;
            items.add(new PcItem(
                o.optString("name", "item"),
                o.optString("path", ""),
                o.optBoolean("is_dir", false),
                o.optLong("size", 0L)
            ));
        }
        return items;
    }

    /** Download a file or folder from PC permanently into FarmBotVault/active. */
    public static File copyFromPc(Context ctx, String pcPath, String fallbackName,
                                  ProgressListener listener) throws Exception {
        String base = FarmBotApi.getCleanBaseUrl(ctx);
        String cookie = FarmBotApi.getCookie(ctx);
        if (base.isEmpty() || !cookie.contains("fb_session=")) {
            throw new IOException("Not paired with PC");
        }
        String urlStr = base + "/api/pc/download?path=" + URLEncoder.encode(pcPath, "UTF-8");
        HttpURLConnection conn = (HttpURLConnection) new URL(urlStr).openConnection();
        conn.setRequestMethod("GET");
        conn.setConnectTimeout(15000);
        conn.setReadTimeout(120000);
        conn.setRequestProperty("Cookie", cookie);

        int code = conn.getResponseCode();
        if (code != 200) {
            String errBody = "";
            try (InputStream es = conn.getErrorStream()) {
                if (es != null) {
                    ByteArrayOutputStream baos = new ByteArrayOutputStream();
                    byte[] b = new byte[2048];
                    int r;
                    while ((r = es.read(b)) != -1) baos.write(b, 0, r);
                    errBody = baos.toString("UTF-8");
                }
            } catch (Exception ignored) {}
            conn.disconnect();
            throw new IOException("PC download failed (" + code + "): " + errBody);
        }

        String kind = conn.getHeaderField("X-FarmBot-Kind");
        if (kind == null || kind.isEmpty()) kind = "file";
        String utf8Name = conn.getHeaderField("X-FarmBot-Name-Utf8");
        String dispName = (utf8Name != null && !utf8Name.isEmpty())
            ? URLDecoder.decode(utf8Name, "UTF-8")
            : (fallbackName != null && !fallbackName.isEmpty() ? fallbackName : "downloaded");
        long totalLen = conn.getContentLengthLong();

        File activeDir = getActiveDir(ctx);
        File stagingDir = getStagingDir(ctx);
        boolean isFolder = "folder".equalsIgnoreCase(kind);
        File tmpFile = new File(stagingDir, "dl_" + System.currentTimeMillis() + (isFolder ? ".zip" : ".part"));

        try (InputStream in = new BufferedInputStream(conn.getInputStream(), 65536);
             OutputStream out = new BufferedOutputStream(new FileOutputStream(tmpFile), 65536)) {
            byte[] buf = new byte[65536];
            long done = 0L;
            long lastNotify = 0L;
            int n;
            while ((n = in.read(buf)) != -1) {
                out.write(buf, 0, n);
                done += n;
                long now = System.currentTimeMillis();
                if (listener != null && (now - lastNotify > 150L || (totalLen > 0 && done >= totalLen))) {
                    lastNotify = now;
                    listener.onProgress("Downloading " + dispName, done, totalLen);
                }
            }
            out.flush();
        } catch (Exception e) {
            tmpFile.delete();
            throw e;
        } finally {
            conn.disconnect();
        }

        if (!isFolder) {
            File finalFile = uniqueTarget(activeDir, dispName, false);
            if (!moveRecursive(tmpFile, finalFile)) {
                tmpFile.delete();
                throw new IOException("Failed to finalize file in vault");
            }
            savePcOrigin(ctx, finalFile.getName(), pcPath);
            if (listener != null) listener.onProgress("Saved " + finalFile.getName(), finalFile.length(), finalFile.length());
            return finalFile;
        } else {
            File targetFolder = uniqueTarget(activeDir, dispName, true);
            if (!targetFolder.mkdirs()) {
                tmpFile.delete();
                throw new IOException("Failed to create folder in vault");
            }
            if (listener != null) listener.onProgress("Extracting folder " + dispName + "...", totalLen, totalLen);
            try {
                unzipSafely(tmpFile, targetFolder);
            } catch (Exception e) {
                deleteForever(targetFolder);
                throw e;
            } finally {
                tmpFile.delete();
            }
            savePcOrigin(ctx, targetFolder.getName(), pcPath);
            if (listener != null) listener.onProgress("Saved folder " + targetFolder.getName(), computeSize(targetFolder), computeSize(targetFolder));
            return targetFolder;
        }
    }

    private static void unzipSafely(File zipFile, File destDir) throws IOException {
        String destCanon = destDir.getCanonicalPath() + File.separator;
        try (ZipInputStream zis = new ZipInputStream(new BufferedInputStream(new FileInputStream(zipFile), 65536))) {
            ZipEntry entry;
            byte[] buf = new byte[65536];
            while ((entry = zis.getNextEntry()) != null) {
                String name = entry.getName();
                if (name == null || name.isEmpty()) continue;
                File out = new File(destDir, name);
                String outCanon = out.getCanonicalPath();
                if (!outCanon.startsWith(destCanon)) {
                    throw new IOException("Blocked unsafe zip path: " + name);
                }
                if (entry.isDirectory()) {
                    out.mkdirs();
                } else {
                    File p = out.getParentFile();
                    if (p != null && !p.exists()) p.mkdirs();
                    try (OutputStream fos = new BufferedOutputStream(new FileOutputStream(out), 65536)) {
                        int n;
                        while ((n = zis.read(buf)) != -1) fos.write(buf, 0, n);
                    }
                }
                zis.closeEntry();
            }
        }
    }

    public static String formatBytes(long bytes) {
        if (bytes < 1024L) return bytes + " B";
        double kb = bytes / 1024.0;
        if (kb < 1024.0) return String.format(Locale.US, "%.1f KB", kb);
        double mb = kb / 1024.0;
        if (mb < 1024.0) return String.format(Locale.US, "%.1f MB", mb);
        return String.format(Locale.US, "%.2f GB", mb / 1024.0);
    }
}
