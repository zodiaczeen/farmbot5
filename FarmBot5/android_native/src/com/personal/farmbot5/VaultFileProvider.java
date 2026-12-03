package com.personal.farmbot5;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.ParcelFileDescriptor;
import android.provider.OpenableColumns;
import android.webkit.MimeTypeMap;

import java.io.File;
import java.io.FileNotFoundException;
import java.io.IOException;
import java.util.Locale;

/**
 * Zero-dependency ContentProvider to open & share files stored in the permanent FarmBotVault
 * with external Android apps (PDF viewer, Gallery, Video player, WhatsApp, etc.).
 */
public class VaultFileProvider extends ContentProvider {
    public static final String AUTHORITY = "com.personal.farmbot5.vaultprovider";

    public static Uri getUriForFile(Context ctx, File file) throws IOException {
        File root = VaultManager.getVaultRoot(ctx).getCanonicalFile();
        File target = file.getCanonicalFile();
        String rootPath = root.getPath();
        String targetPath = target.getPath();
        if (!targetPath.startsWith(rootPath + File.separator)) {
            throw new SecurityException("File outside FarmBotVault");
        }
        String rel = targetPath.substring(rootPath.length() + 1).replace(File.separatorChar, '/');
        Uri.Builder b = new Uri.Builder().scheme("content").authority(AUTHORITY);
        for (String seg : rel.split("/")) {
            if (!seg.isEmpty()) b.appendPath(seg);
        }
        return b.build();
    }

    private File resolveFile(Uri uri) throws FileNotFoundException {
        Context ctx = getContext();
        if (ctx == null) throw new FileNotFoundException("No context");
        try {
            File root = VaultManager.getVaultRoot(ctx).getCanonicalFile();
            String path = uri.getPath();
            if (path == null || path.isEmpty()) throw new FileNotFoundException("Empty path");
            while (path.startsWith("/")) path = path.substring(1);
            File target = new File(root, path).getCanonicalFile();
            if (!target.getPath().startsWith(root.getPath() + File.separator) || !target.isFile()) {
                throw new FileNotFoundException("Invalid vault file");
            }
            return target;
        } catch (FileNotFoundException e) {
            throw e;
        } catch (IOException e) {
            throw new FileNotFoundException(e.getMessage());
        }
    }

    public static String guessMime(String name) {
        if (name == null) return "application/octet-stream";
        int dot = name.lastIndexOf('.');
        if (dot >= 0 && dot < name.length() - 1) {
            String ext = name.substring(dot + 1).toLowerCase(Locale.US);
            String mime = MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext);
            if (mime != null && !mime.isEmpty()) return mime;
            if ("apk".equals(ext)) return "application/vnd.android.package-archive";
            if ("mkv".equals(ext)) return "video/x-matroska";
            if ("json".equals(ext)) return "application/json";
            if ("md".equals(ext) || "log".equals(ext) || "py".equals(ext)) return "text/plain";
        }
        return "application/octet-stream";
    }

    @Override
    public boolean onCreate() {
        return true;
    }

    @Override
    public Cursor query(Uri uri, String[] projection, String selection, String[] selectionArgs, String sortOrder) {
        try {
            File f = resolveFile(uri);
            String[] cols = (projection != null && projection.length > 0)
                ? projection
                : new String[]{OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE};
            MatrixCursor mc = new MatrixCursor(cols, 1);
            Object[] row = new Object[cols.length];
            for (int i = 0; i < cols.length; i++) {
                if (OpenableColumns.DISPLAY_NAME.equals(cols[i])) {
                    row[i] = f.getName();
                } else if (OpenableColumns.SIZE.equals(cols[i])) {
                    row[i] = f.length();
                }
            }
            mc.addRow(row);
            return mc;
        } catch (Exception e) {
            return new MatrixCursor(new String[]{OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE}, 0);
        }
    }

    @Override
    public String getType(Uri uri) {
        try {
            return guessMime(resolveFile(uri).getName());
        } catch (Exception e) {
            return "application/octet-stream";
        }
    }

    @Override
    public ParcelFileDescriptor openFile(Uri uri, String mode) throws FileNotFoundException {
        File f = resolveFile(uri);
        return ParcelFileDescriptor.open(f, ParcelFileDescriptor.MODE_READ_ONLY);
    }

    @Override
    public Uri insert(Uri uri, ContentValues values) {
        throw new UnsupportedOperationException("Read-only");
    }

    @Override
    public int delete(Uri uri, String selection, String[] selectionArgs) {
        throw new UnsupportedOperationException("Read-only");
    }

    @Override
    public int update(Uri uri, ContentValues values, String selection, String[] selectionArgs) {
        throw new UnsupportedOperationException("Read-only");
    }
}
