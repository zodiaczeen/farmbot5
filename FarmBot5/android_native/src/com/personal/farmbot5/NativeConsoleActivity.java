package com.personal.farmbot5;

import android.app.Activity;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.graphics.Color;
import android.graphics.Rect;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioTrack;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.text.Editable;
import android.text.InputType;
import android.text.TextWatcher;
import android.util.Base64;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.HapticFeedbackConstants;
import android.view.InputDevice;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.VelocityTracker;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;

import org.json.JSONObject;
import org.json.JSONArray;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URLEncoder;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.Locale;

import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

/**
 * Pure native Android hardware-accelerated 60 FPS Live Console (MediaCodec + SurfaceView).
 * Bypasses WebView canvas overhead completely for <30ms latency and full 60 FPS 1080p decode.
 */
public class NativeConsoleActivity extends Activity implements SurfaceHolder.Callback {
    public static final String EXTRA_TARGET = "target";
    public static final String EXTRA_QUALITY = "quality";
    public static final String EXTRA_FPS = "fps";
    public static final String EXTRA_GAMING_MODE = "gaming_mode";
    public static final String EXTRA_GAMING_SEAT = "gaming_seat";

    private SurfaceView surfaceView;
    private volatile Surface activeSurface;
    private TextView hudBadge;
    private Button quickFps, quickAudio, quickPad, quickQuality, quickRoute;
    private LinearLayout hudBar;
    private ScrollView hudScrollWrap;
    private View leftEdgeHandle;
    private Button hudToggleBtn, hudPinBtnRef;
    private boolean hudHidden = false;
    private boolean hudPinned = false; // false = Auto-Hide (swipe Left->Right or tap edge tab to reveal for 4s), true = Permanent
    private Runnable hudAutoHideRunnable;
    private boolean leftEdgePullActive = false;
    private float leftEdgeStartX = 0f;
    private float leftEdgeStartY = 0f;
    private float sidebarSwipeStartX = 0f;

    private String currentTarget = "emu:emulator-5554";
    private String currentQuality = "1080u";
    private String preferredCodec = "hevc";
    private volatile String activeCodec = "h264";
    private int currentFps = 60;
    private int videoWidth = 1920;
    private int videoHeight = 1080;
    private volatile boolean copyingToPhone = false;
    private Button copyBtnRef;
    private Button vaultBtnRef, ld1BtnRef, ld2BtnRef, pc1BtnRef, pc2BtnRef, vmBtnRef, moveM2BtnRef, penModeBtnRef, psToggleBtnRef, zoomResetBtn, kbToggleBtnRef, appsBtnRef, audioBtnRef, fitModeBtnRef, touchModeBtnRef, vpadBtnRef, seatsBtnRef;

    private static boolean isPcOrVmTarget(String t) {
        return t != null && (t.startsWith("monitor:") || "vm:gaming".equals(t));
    }
    private LinearLayout psStrip, kbBar, vkbRowsBox, kbInputRow;
    private FrameLayout virtualPadOverlay;
    private boolean gamingMode = false;
    private boolean gamingTouchOverride = false;
    private boolean vpadBeforeTouchOverride = false;
    private volatile long lastLanDiscoverAttemptMs = 0L;
    private volatile int gamingSeat = 0;
    private volatile boolean isAdminUser = true;
    private volatile boolean allowGamingBuddy = true;
    private boolean virtualPadVisible = false;
    private EditText kbInput;
    private boolean vkbBuiltInMode = true; // true = full on-screen PC QWERTY Virtual Keyboard; false = Gboard bar
    private boolean vkbShift = false;
    private boolean vkbCaps = false;
    private boolean vkbFn = false;
    private boolean vkbCtrl = false;
    private boolean vkbAlt = false;
    private boolean vkbWin = false;
    private boolean gboardLiveMode = true; // true = stream every Gboard tap live; false = compose/swipe/voice & Send
    private Button kbModeBtnRef, kbSendBtnRef, vkbSwitchImeBtnRef, vkbFnBtnRef;
    private int displayFitMode = 1; // 0=Fit (16:9), 1=Near-Full, 2=Full Screen
    private String audioRouteMode = "both"; // "both", "phone", "pc", "mute"
    private boolean singleFingerScrollMode = true;
    private boolean directTouchMode = true;
    private volatile boolean hostTouchscreen;
    private JSONArray directContacts;
    private long lastDirectTouchMoveMs = 0L;
    private static final class OutboundFrame {
        final int opcode;
        byte[] payload;
        final String moveKey; // non-null ONLY for coalescable touch moves with exact contact IDs
        OutboundFrame(int opcode, byte[] payload, String moveKey) {
            this.opcode = opcode;
            this.payload = payload;
            this.moveKey = moveKey;
        }
    }
    private final Object outboundLock = new Object();
    private final java.util.ArrayDeque<OutboundFrame> outboundQueue = new java.util.ArrayDeque<>();
    private boolean outboundDraining = false;
    private TextView diagOverlayView;
    private boolean diagOverlayVisible = false;
    private long diagStartMs = 0L;
    private volatile long diagFrames = 0L;
    private volatile long diagLastFrameNs = 0L;
    private volatile double diagIntervalSumMs = 0.0;
    private volatile double diagIntervalMaxMs = 0.0;
    private volatile double diagJitterSumMs = 0.0;
    private volatile int diagFreezes = 0;
    private volatile int diagLastFps = 0;
    private volatile String diagBackend = "";
    private volatile String streamSessionId = "";
    private LinearLayout quickShortcutsRow;
    private volatile double diagInputRttSumMs = 0.0;
    private volatile int diagInputRttCount = 0;
    private volatile double diagInputRttMaxMs = 0.0;
    private volatile double diagLastInputRttMs = 0.0;
    private volatile long lastAckAtMs = 0L;
    private volatile int diagInputRttDiscarded = 0;
    private volatile double diagInputRttDiscardedMaxMs = 0.0;
    private volatile int diagInputPingsSent = 0;
    private volatile int diagInputPongsRecv = 0;
    private volatile int diagAnomaliesTotal = 0;
    private volatile int diagAnomaliesOmitted = 0;
    private volatile int diagCoalescedMoves = 0;
    private volatile int diagQueueOverflows = 0;
    private volatile int diagDecoderTimeouts = 0;
    private volatile int diagFramesSkipped = 0;
    private volatile long diagRecoveryStartMs = 0L;
    private volatile int diagRecoveryCount = 0;
    private volatile double diagRecoveryMaxMs = 0.0;
    private volatile long diagRenderFrames = 0L;
    private volatile long diagRenderLastVsyncNs = 0L;
    private volatile double diagRenderIntervalSumMs = 0.0;
    private volatile double diagRenderIntervalMaxMs = 0.0;
    private volatile long diagLastPktArrivalNs = 0L;
    private volatile double secPktMaxGapMs = 0.0;
    private volatile double secDecMaxGapMs = 0.0;
    private volatile double secRenderMaxGapMs = 0.0;
    private volatile int secSkipped = 0;
    private volatile int secFreezes = 0;
    private final java.util.List<JSONObject> diagTimeline =
        java.util.Collections.synchronizedList(new java.util.ArrayList<>());
    private final java.util.concurrent.atomic.AtomicBoolean diagReleasedSinceVsync =
        new java.util.concurrent.atomic.AtomicBoolean(false);
    private volatile Socket controlSocket;
    private volatile OutputStream controlOut;
    private final Object controlSendLock = new Object();
    private volatile int controlGen = 0;
    private volatile UdpP2pClient p2pClient;
    private volatile boolean p2pActive = false;
    private volatile String p2pPeerDesc = "";
    private volatile String p2pTransportLabel = "udp-p2p";
    private volatile String currentRouteMode = "auto";
    private boolean userPickedQuality = false;
    private Button fpsBtnRef;
    private Button endGameBtnRef;
    private boolean userToggledVpadManually = false;
    private android.hardware.input.InputManager.InputDeviceListener inputDeviceListener;
    private final java.util.List<String> diagAnomalies = java.util.Collections.synchronizedList(new java.util.ArrayList<>());
    private final Runnable diagPingTask = new Runnable() {
        @Override public void run() {
            if (!running) return;
            try {
                JSONObject p = new JSONObject();
                p.put("type", "room_ping");
                p.put("t", System.nanoTime() / 1_000_000.0);
                diagInputPingsSent++;
                sendJson(p);
            } catch (Exception ignored) {}
            uiHandler.postDelayed(this, 2000L);
        }
    };
    private static final class QueuedAu {
        final byte[] data;
        final long arrivalNs;
        final int transportGen;
        QueuedAu(byte[] d, long ns, int tGen) { this.data = d; this.arrivalNs = ns; this.transportGen = tGen; }
    }
    private final Object transportHandoverLock = new Object();
    private volatile int activeTransportGen = 0;
    private volatile boolean activeTransportIsUdp = false;
    private volatile int diagLateFrames = 0;
    private volatile int secLateFrames = 0;
    private volatile double secJitterSumMs = 0.0;
    private volatile int secJitterCount = 0;
    private volatile double secQueueAgeSumMs = 0.0;
    private volatile int secQueueAgeCount = 0;
    private volatile String diagRunId = "";
    private volatile String diagAttemptId = "";
    private volatile int diagChunkSeq = 0;
    private volatile int diagSecFramesCounter = 0;
    private volatile long diagLastChunkFlushMs = 0L;
    private static final double[] HIST_EDGES_MS = new double[]{
        0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0,
        6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0,
        16.0, 17.0, 18.0, 19.0, 20.0, 22.0, 25.0,
        27.0, 29.0, 31.0, 33.0, 35.0, 37.0, 39.0, 41.0, 43.0, 45.0,
        47.0, 49.0, 51.0, 55.0, 60.0, 65.0,
        70.0, 75.0, 80.0, 85.0, 90.0, 95.0, 100.0, 110.0, 120.0, 130.0, 140.0, 150.0,
        175.0, 200.0, 225.0, 250.0, 300.0, 350.0, 400.0, 450.0, 500.0,
        600.0, 700.0, 800.0, 900.0, 1000.0, 1200.0, 1400.0, 1600.0, 1800.0, 2000.0,
        2500.0, 3000.0, 4000.0, 5000.0, 7500.0, 10000.0
    };
    private static final class BoundedHist {
        final int[] counts = new int[HIST_EDGES_MS.length + 1];
        long count = 0L;
        double sum = 0.0;
        double min = Double.MAX_VALUE;
        double max = 0.0;
        synchronized void reset() {
            java.util.Arrays.fill(counts, 0);
            count = 0L; sum = 0.0; min = Double.MAX_VALUE; max = 0.0;
        }
        synchronized void observe(double v) {
            if (Double.isNaN(v) || Double.isInfinite(v) || v < 0.0) return;
            int lo = 0, hi = HIST_EDGES_MS.length;
            while (lo < hi) {
                int mid = (lo + hi) >>> 1;
                if (v <= HIST_EDGES_MS[mid]) hi = mid; else lo = mid + 1;
            }
            counts[lo]++;
            count++;
            sum += v;
            if (v < min) min = v;
            if (v > max) max = v;
        }
        synchronized double mean() { return count > 0 ? (sum / count) : 0.0; }
        synchronized double percentile(double pct) {
            if (count <= 0) return 0.0;
            double rank = (Math.max(0.0, Math.min(100.0, pct)) / 100.0) * count;
            long cum = 0L;
            for (int i = 0; i < counts.length; i++) {
                int c = counts[i];
                if (c <= 0) continue;
                long prev = cum;
                cum += c;
                if (cum >= rank) {
                    double loE = (i == 0) ? Math.min(min, 0.0) : HIST_EDGES_MS[i - 1];
                    double hiE = (i < HIST_EDGES_MS.length) ? Math.min(HIST_EDGES_MS[i], max) : max;
                    double frac = (rank - prev) / Math.max(1, c);
                    return loE + (hiE - loE) * frac;
                }
            }
            return max;
        }
        synchronized JSONObject toSummaryJson() {
            JSONObject o = new JSONObject();
            try {
                o.put("count", count);
                if (count > 0) {
                    o.put("mean_ms", Math.round(mean() * 100.0) / 100.0);
                    o.put("p50_ms", Math.round(percentile(50.0) * 100.0) / 100.0);
                    o.put("p95_ms", Math.round(percentile(95.0) * 100.0) / 100.0);
                    o.put("p99_ms", Math.round(percentile(99.0) * 100.0) / 100.0);
                    o.put("max_ms", Math.round(max * 100.0) / 100.0);
                }
                o.put("precision", "Bounded histogram: 0.5ms <=5ms, 1ms <=25ms, 2-5ms <=150ms, 25-100ms <=2000ms, +Inf");
            } catch (Exception ignored) {}
            return o;
        }
    }
    private final BoundedHist diagQueueAgeHist = new BoundedHist();
    private final BoundedHist diagFrameIntHist = new BoundedHist();
    private final BoundedHist diagRenderIntHist = new BoundedHist();
    private final java.util.List<JSONObject> diagChunkPending =
        java.util.Collections.synchronizedList(new java.util.ArrayList<>());
    private final Runnable diagSecSamplerTask = new Runnable() {
        @Override public void run() {
            if (!running) return;
            long now = System.currentTimeMillis();
            int fCnt = diagSecFramesCounter;
            diagSecFramesCounter = 0;
            diagLastFps = fCnt;
            try {
                JSONObject tlEntry = new JSONObject();
                double elSec = diagStartMs > 0 ? ((now - diagStartMs) / 1000.0) : 0.0;
                tlEntry.put("t", Math.round(elSec * 10.0) / 10.0);
                tlEntry.put("fps", fCnt);
                tlEntry.put("pkt_max_ms", Math.round(secPktMaxGapMs * 10.0) / 10.0);
                tlEntry.put("dec_max_ms", Math.round(secDecMaxGapMs * 10.0) / 10.0);
                tlEntry.put("ren_max_ms", Math.round(secRenderMaxGapMs * 10.0) / 10.0);
                tlEntry.put("skip", secSkipped);
                tlEntry.put("frz", secFreezes);
                if (fCnt == 0) tlEntry.put("zero_frame_window", true);
                synchronized (diagTimeline) {
                    diagTimeline.add(tlEntry);
                    if (diagTimeline.size() > 1800) diagTimeline.remove(0);
                }
                diagChunkPending.add(tlEntry);
            } catch (Exception ignored) {}
            secPktMaxGapMs = 0.0;
            secDecMaxGapMs = 0.0;
            secRenderMaxGapMs = 0.0;
            secSkipped = 0;
            secFreezes = 0;
            int lateWin = secLateFrames;
            secLateFrames = 0;
            double jitWin = secJitterCount > 0 ? (secJitterSumMs / secJitterCount) : 0.0;
            secJitterSumMs = 0.0;
            secJitterCount = 0;
            double qAgeWin = secQueueAgeCount > 0 ? (secQueueAgeSumMs / secQueueAgeCount) : 0.0;
            secQueueAgeSumMs = 0.0;
            secQueueAgeCount = 0;
            // v7 Receiver-Driven Congestion Control: send compact 1 Hz feedback to Host/VM ABR + Adaptive FEC!
            try {
                UdpP2pClient p2pRef = p2pClient;
                int rxFrames = fCnt;
                int lostFrames = 0;
                int fecRec = 0;
                if (p2pRef != null && p2pRef.isActive()) {
                    int[] fbStats = p2pRef.drainFeedbackCounters();
                    rxFrames = fbStats[0];
                    lostFrames = fbStats[1];
                    fecRec = fbStats[2];
                }
                int denom = rxFrames + lostFrames;
                double lossPct = denom > 0 ? (100.0 * lostFrames / denom) : 0.0;
                // Use live recent RTT sample (not diluted session cumulative average!) so ABR detects sudden spikes immediately
                double rttCur = diagLastInputRttMs > 0.0 ? diagLastInputRttMs
                    : (diagInputRttCount > 0 ? (diagInputRttSumMs / diagInputRttCount) : 0.0);
                JSONObject rxFb = new JSONObject();
                rxFb.put("type", "rx_feedback");
                rxFb.put("loss_pct", Math.round(lossPct * 100.0) / 100.0);
                rxFb.put("fec_rec", fecRec);
                rxFb.put("jitter_ms", Math.round(jitWin * 100.0) / 100.0);
                rxFb.put("q_age_ms", Math.round(qAgeWin * 100.0) / 100.0);
                rxFb.put("ren_fps", fCnt);
                rxFb.put("rtt_fresh", lastAckAtMs > 0L && android.os.SystemClock.elapsedRealtime() - lastAckAtMs < 5000L);
                rxFb.put("late", lateWin);
                rxFb.put("rtt_ms", Math.round(rttCur * 10.0) / 10.0);
                rxFb.put("transport", p2pActive ? p2pTransportLabel : (activeStreamIsLan ? "ws-lan" : "ws-cloudflare"));
                sendJson(rxFb);
            } catch (Exception ignored) {}
            updateDiagOverlayUi();
            // Flush compact telemetry chunks continuously every 15s (survives >10min runs & disconnects)
            if (diagChunkPending.size() >= 15 && (now - diagLastChunkFlushMs) >= 14000L) {
                diagLastChunkFlushMs = now;
                flushTelemetryChunkAsync();
            }
            uiHandler.postDelayed(this, 1000L);
        }
    };
    private volatile boolean diagHasFrameRenderedCb = false;
    private volatile long diagLastHwRenderNs = 0L;
    private volatile int diagRenderStallsGe500 = 0;
    private volatile double diagQueueAgeMaxMs = 0.0;
    private volatile double diagQueueAgeSumMs = 0.0;
    private volatile long diagQueueAgeCount = 0L;
    private volatile double diagDisplayRefreshHz = 60.0;
    private volatile double diagClockOffsetMs = 0.0;
    private volatile double diagClockBestRttMs = 99999.0;
    private volatile long diagClockSyncSamples = 0L;
    private volatile long lastVsyncNs = 0L;
    private volatile long vsyncPeriodNs = 16_666_667L;
    private volatile boolean vsyncTrackerActive = false;
    private final android.view.Choreographer.FrameCallback vsyncFrameCb = new android.view.Choreographer.FrameCallback() {
        @Override
        public void doFrame(long frameTimeNanos) {
            long prev = lastVsyncNs;
            lastVsyncNs = frameTimeNanos;
            if (prev > 0L) {
                long dt = frameTimeNanos - prev;
                if (dt >= 6_000_000L && dt <= 35_000_000L) {
                    vsyncPeriodNs = (vsyncPeriodNs * 7L + dt) / 8L;
                }
            }
            if (diagReleasedSinceVsync.getAndSet(false) && !diagHasFrameRenderedCb) {
                long prevR = diagRenderLastVsyncNs;
                if (prevR > 0L) {
                    double rdt = (frameTimeNanos - prevR) / 1_000_000.0;
                    if (rdt > 0.0) {
                        diagRenderFrames++;
                        diagRenderIntervalSumMs += rdt;
                        if (rdt > diagRenderIntervalMaxMs) diagRenderIntervalMaxMs = rdt;
                        if (rdt > secRenderMaxGapMs) secRenderMaxGapMs = rdt;
                    }
                }
                diagRenderLastVsyncNs = frameTimeNanos;
            }
            if (vsyncTrackerActive) {
                android.view.Choreographer.getInstance().postFrameCallback(this);
            }
        }
    };
    private final Runnable touchHeartbeat = new Runnable() {
        @Override public void run() {
            if (directContacts == null) return;
            sendTouchFrame("move", directContacts);
            uiHandler.postDelayed(this, 3000);
        }
    };
    private float singleScrollAccumY = 0f;
    private float singleScrollAccumX = 0f;
    private float singlePrevY = 0f;
    private float singlePrevX = 0f;
    private boolean singleScrolling = false;
    private VelocityTracker scrollVelocity;
    private float flingVelY = 0f;
    private float flingVelX = 0f;
    private float flingNx = 0.5f, flingNy = 0.5f;
    private boolean flingActive = false;
    private Runnable flingRunnable;
    private long lastSmoothScrollMs = 0L;
    private volatile boolean audioEnabled = true;
    private volatile boolean audioRunning = false;
    private volatile int audioGen = 0;
    private volatile Socket audioSocket;
    // Gamepad (Cosmic Byte Stellaris / XInput Bluetooth & USB-C) state
    private int gpButtons = 0;
    private boolean gpHatActive = false;
    private float gpLx = 0f, gpLy = 0f, gpRx = 0f, gpRy = 0f, gpLt = 0f, gpRt = 0f;
    private long lastGpSendMs = 0L;
    private boolean penOnlyMode = false;
    private boolean psStripVisible = false;
    private boolean altHeld = false;
    private Button altModBtn;
    private long lastStylusEventMs = 0L;
    private long lastHoverSendMs = 0L;
    private int multiFingerMaxCount = 0;
    private long multiFingerDownMs = 0L;
    // Mobile touchscreen gestures: pinch-zoom, 2-finger pan/scroll, double-tap
    private float viewScale = 1.0f;
    private float viewPanX = 0f;
    private float viewPanY = 0f;
    private boolean multiGestureActive = false;
    private boolean multiMoved = false;
    private boolean pinching = false;
    private float prevPinchSpan = 0f;
    private float prevMidX = 0f;
    private float prevMidY = 0f;
    private float scrollAccumY = 0f;
    private long lastTapMs = 0L;
    private float lastTapX = -1000f;
    private float lastTapY = -1000f;
    private volatile boolean allowPcControl = true;
    private volatile boolean allowBotControl = true;
    private volatile boolean allowFiles = true;
    private volatile java.util.List<String> lanCandidateUrls = new java.util.ArrayList<>();
    private volatile String resolvedLanBase = "";
    private volatile long resolvedLanCheckedMs = 0L;
    private final java.util.concurrent.ConcurrentHashMap<String, Long> badLanUntilMs =
        new java.util.concurrent.ConcurrentHashMap<>();
    private volatile boolean activeStreamIsLan = false;
    private final java.util.concurrent.ExecutorService sendExecutor = java.util.concurrent.Executors.newSingleThreadExecutor();

    private volatile boolean running = false;
    private volatile int sessionGen = 0;
    private volatile Socket activeSocket;
    private volatile OutputStream activeOut;
    private android.net.wifi.WifiManager.WifiLock lowLatencyWifiLock;
    private final Object sendLock = new Object();
    private final SecureRandom rng = new SecureRandom();
    private final Handler uiHandler = new Handler(Looper.getMainLooper());

    // Touch gesture tracking
    private float downX, downY;
    private boolean dragging = false;
    private boolean longPressTriggered = false;
    private float lastLongPressNx = 0.5f;
    private float lastLongPressNy = 0.5f;
    private boolean kbSuppressWatch = false;
    private long lastMoveSendMs = 0L;
    private Runnable longPressRunnable;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        preferredCodec = hasHevcDecoder() ? "hevc" : "h264";
        if (getIntent() != null) {
            String t = getIntent().getStringExtra(EXTRA_TARGET);
            String q = getIntent().getStringExtra(EXTRA_QUALITY);
            int f = getIntent().getIntExtra(EXTRA_FPS, 60);
            if (t != null && !t.isEmpty()) currentTarget = t;
            if (q != null && !q.isEmpty()) {
                currentQuality = q;
            }
            if (f >= 15 && f <= 90) currentFps = f;
            gamingMode = getIntent().getBooleanExtra(EXTRA_GAMING_MODE, false);
            gamingSeat = getIntent().getIntExtra(EXTRA_GAMING_SEAT, 0);
        }

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);

        surfaceView = new SurfaceView(this);
        FrameLayout.LayoutParams svLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT, Gravity.CENTER);
        surfaceView.getHolder().addCallback(this);
        surfaceView.setOnTouchListener(this::handleSurfaceTouch);
        surfaceView.setOnHoverListener(this::handleSurfaceHover);
        root.addView(surfaceView, svLp);

        buildVirtualGamepadOverlay(root);
        if (!getSharedPreferences("farmbot5_prefs", MODE_PRIVATE).getBoolean("phone_sound", true)) {
            audioRouteMode = "pc";
            audioEnabled = false;
        }
        buildHudOverlay(root);
        buildDiagOverlay(root);
        buildPhotoshopStrip(root);
        buildKeyboardBar(root);
        setContentView(root);
        enterImmersive();
        loadSessionPermissions();
        if (gamingMode) {
            announceGamingControllerReady();
            registerGamepadHotplugListener();
        }
    }

    private int dp(int v) {
        return (int) TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics());
    }

    private GradientDrawable pillBg(int fill, int stroke, int radDp) {
        GradientDrawable gd = new GradientDrawable();
        gd.setColor(fill);
        if (stroke != 0) gd.setStroke(dp(1), stroke);
        gd.setCornerRadius(dp(radDp));
        return gd;
    }

    private Button hudBtn(String text, int fill) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setTextColor(Color.parseColor("#F7F3FF"));
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        b.setTypeface(Typeface.DEFAULT_BOLD);
        b.setMinHeight(0);
        b.setMinimumHeight(dp(32));
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setPadding(dp(8), dp(6), dp(8), dp(6));
        b.setBackground(pillBg(fill, Color.parseColor("#333D54"), 10));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.topMargin = dp(5);
        b.setLayoutParams(lp);
        return b;
    }

    private LinearLayout hudPairRow(Button leftBtn, Button rightBtn) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        LinearLayout.LayoutParams rlp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        rlp.topMargin = dp(5);
        row.setLayoutParams(rlp);
        LinearLayout.LayoutParams l1 = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        l1.rightMargin = dp(3);
        leftBtn.setLayoutParams(l1);
        LinearLayout.LayoutParams l2 = new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        l2.leftMargin = dp(3);
        rightBtn.setLayoutParams(l2);
        row.addView(leftBtn);
        row.addView(rightBtn);
        return row;
    }

    private void buildQuickBar(FrameLayout root, Button quality) {
        LinearLayout bar = new LinearLayout(this);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setBackground(pillBg(Color.parseColor("#D8101521"), Color.parseColor("#4C4567"), 20));
        bar.setElevation(dp(14));
        bar.setPadding(dp(3), dp(3), dp(3), dp(3));
        quickFps = hudBtn("— FPS", Color.parseColor("#30294B"));
        quickFps.setTextColor(Color.parseColor("#83EDCA"));
        quickFps.setContentDescription("Show or hide gaming controls");
        quickAudio = hudBtn("Audio · " + audioRouteMode, Color.parseColor("#242D40"));
        quickPad = hudBtn("Pad", Color.parseColor("#242D40"));
        quickQuality = hudBtn(quality.getText().toString(), Color.parseColor("#242D40"));
        currentRouteMode = getSharedPreferences("farmbot5_prefs", MODE_PRIVATE).getString("route_mode", "auto");
        quickRoute = hudBtn(routeModeShortLabel(currentRouteMode), Color.parseColor("#242D40"));
        quickAudio.setOnClickListener(v -> audioBtnRef.performClick());
        quickPad.setOnClickListener(v -> vpadBtnRef.performClick());
        quickQuality.setOnClickListener(v -> quality.performClick());
        quickRoute.setOnClickListener(v -> openRoutePickerDialog());
        Button[] options = {quickAudio, quickPad, quickQuality, quickRoute};
        bar.addView(quickFps, new LinearLayout.LayoutParams(-2, dp(36)));
        for (Button b : options) {
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-2, dp(36));
            lp.leftMargin = dp(4);
            bar.addView(b, lp);
            b.setVisibility(View.GONE);
        }
        quickFps.setOnClickListener(v -> {
            boolean expand = quickAudio.getVisibility() != View.VISIBLE;
            for (Button b : options) b.setVisibility(expand ? View.VISIBLE : View.GONE);
        });
        FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(-2, -2, Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        lp.topMargin = dp(6);
        root.addView(bar, lp);
    }

    private static String routeModeShortLabel(String mode) {
        if ("lan".equals(mode)) return "Route · LAN";
        if ("wan_direct".equals(mode)) return "Route · WAN";
        if ("azure".equals(mode)) return "Route · Azure";
        if ("cloudflare".equals(mode)) return "Route · CF WS";
        return "Route · Auto";
    }

    private static String transportHudTag(String transport, String fallbackLink) {
        if ("udp-lan".equals(transport)) return "LAN · UDP";
        if ("udp-direct-wan".equals(transport)) return "WAN · DIRECT UDP";
        if ("udp-azure-turn".equals(transport)) return "WAN · AZURE UDP";
        if ("udp-cf-turn".equals(transport)) return "WAN · CF TURN";
        if ("ws-lan".equals(transport)) return "LAN · WS";
        if ("ws-cloudflare".equals(transport)) return "WAN · CF WS";
        return fallbackLink;
    }

    private void openRoutePickerDialog() {
        final String[] labels = new String[]{
            "🟢 Auto — Recommended (best working route)",
            "🏠 Direct LAN (force Wi-Fi / hotspot)",
            "⚡ Direct WAN (prefer internet P2P)",
            "☁️ Azure UDP (force Hyderabad relay)",
            "🌐 Cloudflare (force WebSocket fallback)"
        };
        final String[] keys = new String[]{"auto", "lan", "wan_direct", "azure", "cloudflare"};
        int checked = 0;
        for (int i = 0; i < keys.length; i++) {
            if (keys[i].equals(currentRouteMode)) { checked = i; break; }
        }
        new android.app.AlertDialog.Builder(this)
            .setTitle("Network & Routing")
            .setSingleChoiceItems(labels, checked, (dlg, which) -> {
                String chosen = keys[which];
                currentRouteMode = chosen;
                getSharedPreferences("farmbot5_prefs", MODE_PRIVATE).edit().putString("route_mode", chosen).apply();
                if (quickRoute != null) quickRoute.setText(routeModeShortLabel(chosen));
                new Thread(() -> {
                    try {
                        JSONObject body = new JSONObject();
                        body.put("route_mode", chosen);
                        FarmBotApi.postJson(NativeConsoleActivity.this, "/api/network/route", body);
                    } catch (Exception ignored) {}
                }).start();
                dlg.dismiss();
                restartStream();
            })
            .setNegativeButton("Cancel", null)
            .show();
    }

    private void buildHudOverlay(FrameLayout root) {
        hudBar = new LinearLayout(this);
        hudBar.setOrientation(LinearLayout.VERTICAL);
        hudBar.setBackground(pillBg(Color.parseColor("#EC101521"), Color.parseColor("#3A435C"), 16));
        hudBar.setPadding(dp(8), dp(10), dp(8), dp(12));

        hudBadge = new TextView(this);
        hudBadge.setText("Connecting...");
        hudBadge.setTextColor(Color.parseColor("#69E0B6"));
        hudBadge.setTextSize(TypedValue.COMPLEX_UNIT_SP, 10);
        hudBadge.setTypeface(Typeface.DEFAULT_BOLD);
        hudBadge.setGravity(Gravity.CENTER);
        hudBadge.setPadding(dp(2), dp(2), dp(2), dp(4));
        hudBar.addView(hudBadge);

        ld1BtnRef = hudBtn("LD1", Color.parseColor("#1D2536"));
        ld1BtnRef.setOnClickListener(v -> switchStream("emu:emulator-5554", currentQuality));
        ld2BtnRef = hudBtn("LD2", Color.parseColor("#1D2536"));
        ld2BtnRef.setOnClickListener(v -> switchStream("emu:emulator-5556", currentQuality));
        LinearLayout ldRow = hudPairRow(ld1BtnRef, ld2BtnRef);
        if (gamingMode) ldRow.setVisibility(View.GONE);
        hudBar.addView(ldRow);

        pc1BtnRef = hudBtn("PC1", Color.parseColor("#1D2536"));
        pc1BtnRef.setOnClickListener(v -> switchStream("monitor:0", currentQuality));
        pc2BtnRef = hudBtn("PC2", Color.parseColor("#1D2536"));
        pc2BtnRef.setOnClickListener(v -> switchStream("monitor:1", currentQuality));
        hudBar.addView(hudPairRow(pc1BtnRef, pc2BtnRef));

        vmBtnRef = hudBtn("🖥 Gaming VM", Color.parseColor("#30294B"));
        vmBtnRef.setOnClickListener(v -> switchStream("vm:gaming", currentQuality));
        hudBar.addView(vmBtnRef);

        Button bQual = hudBtn(qualityLabel(currentQuality), Color.parseColor("#242D40"));
        bQual.setOnClickListener(v -> {
            userPickedQuality = true;
            String nextQ = "1080u".equals(currentQuality) ? "1080"
                : ("1080".equals(currentQuality) ? "900"
                : ("900".equals(currentQuality) ? "720" : "1080u"));
            bQual.setText(qualityLabel(nextQ));
            if (quickQuality != null) quickQuality.setText(qualityLabel(nextQ));
            switchStream(currentTarget, nextQ);
        });
        fpsBtnRef = hudBtn(currentFps + "Hz", Color.parseColor("#242D40"));
        fpsBtnRef.setOnClickListener(v -> {
            currentFps = (currentFps >= 90) ? 60 : 90;
            fpsBtnRef.setText(currentFps + "Hz");
            switchStream(currentTarget, currentQuality);
        });
        hudBar.addView(hudPairRow(bQual, fpsBtnRef));
        fitModeBtnRef = hudBtn("Near", Color.parseColor("#242D40"));
        fitModeBtnRef.setOnClickListener(v -> {
            displayFitMode = (displayFitMode + 1) % 3;
            String lbl = displayFitMode == 0 ? "Fit" : (displayFitMode == 1 ? "Near" : "Full");
            fitModeBtnRef.setText(lbl);
            updateSurfaceAspect(videoWidth, videoHeight);
            Toast.makeText(this,
                displayFitMode == 0 ? "Display: Exact 16:9 Fit"
                    : (displayFitMode == 1 ? "Display: Near Full Screen" : "Display: Full Screen Edge-to-Edge"),
                Toast.LENGTH_SHORT).show();
        });
        hudBar.addView(fitModeBtnRef);

        touchModeBtnRef = hudBtn(gamingMode ? "👆 Touch: OFF" : "Scroll", Color.parseColor("#1D3B4D"));
        touchModeBtnRef.setOnClickListener(v -> {
            cancelDirectTouch();
            if (gamingMode) {
                gamingTouchOverride = !gamingTouchOverride;
                if (gamingTouchOverride) {
                    vpadBeforeTouchOverride = virtualPadVisible;
                    if (virtualPadVisible) setVirtualPadVisible(false);
                    touchModeBtnRef.setText("👆 Touch: ON");
                    touchModeBtnRef.setBackground(pillBg(Color.parseColor("#059669"), Color.parseColor("#69E0B6"), 8));
                    Toast.makeText(this, "Touchscreen ON — tap screen to close Windows popups, then turn OFF for gamepad", Toast.LENGTH_SHORT).show();
                } else {
                    touchModeBtnRef.setText("👆 Touch: OFF");
                    touchModeBtnRef.setBackground(pillBg(Color.parseColor("#1D3B4D"), Color.parseColor("#333D54"), 8));
                    if (vpadBeforeTouchOverride) setVirtualPadVisible(true);
                    Toast.makeText(this, "Touchscreen OFF — gamepad locked", Toast.LENGTH_SHORT).show();
                }
                return;
            }
            if (hostTouchscreen && directTouchMode) {
                directTouchMode = false;
                singleFingerScrollMode = true;
            } else if (singleFingerScrollMode) {
                singleFingerScrollMode = false;
            } else {
                directTouchMode = hostTouchscreen;
                singleFingerScrollMode = true;
            }
            boolean direct = directTouchMode && hostTouchscreen;
            touchModeBtnRef.setText(direct ? "Touch" : (singleFingerScrollMode ? "Scroll" : "Drag"));
            touchModeBtnRef.setBackground(pillBg(
                Color.parseColor(direct ? "#059669" : (singleFingerScrollMode ? "#0E7490" : "#6D28D9")),
                Color.parseColor("#4C3B6E"), 8));
            Toast.makeText(this,
                direct ? "Windows Touchscreen (tap, scroll, hold, pinch-zoom)" : singleFingerScrollMode
                    ? "1-Finger Scroll Mode (YouTube / Chrome)"
                    : "1-Finger Drag Mode (move windows / select text)",
                Toast.LENGTH_SHORT).show();
        });
        hudBar.addView(touchModeBtnRef);

        kbToggleBtnRef = hudBtn("⌨ Keyboard", Color.parseColor("#251D38"));
        kbToggleBtnRef.setOnClickListener(v -> toggleKeyboardBar());
        hudBar.addView(kbToggleBtnRef);

        audioBtnRef = hudBtn("🔊 Both", Color.parseColor("#1D4E4A"));
        audioBtnRef.setOnClickListener(v -> {
            if ("both".equals(audioRouteMode)) audioRouteMode = "phone";
            else if ("phone".equals(audioRouteMode)) audioRouteMode = "pc";
            else if ("pc".equals(audioRouteMode)) audioRouteMode = "mute";
            else audioRouteMode = "both";

            String aLbl = "both".equals(audioRouteMode) ? "🔊 Both"
                : ("phone".equals(audioRouteMode) ? "📱 Phone"
                : ("pc".equals(audioRouteMode) ? "💻 PC" : "🔇 Mute"));
            int aCol = "mute".equals(audioRouteMode) ? Color.parseColor("#3B1F2E")
                : ("pc".equals(audioRouteMode) ? Color.parseColor("#251D38") : Color.parseColor("#1D4E4A"));
            audioBtnRef.setText(aLbl);
            if (quickAudio != null) quickAudio.setText("Audio · " + audioRouteMode);
            audioBtnRef.setBackground(pillBg(aCol, Color.parseColor("#4C3B6E"), 8));
            audioEnabled = "both".equals(audioRouteMode) || "phone".equals(audioRouteMode);
            if (audioEnabled) restartAudio();
            else stopAudio();
            try {
                JSONObject j = new JSONObject();
                j.put("type", "audio_route");
                j.put("mode", audioRouteMode);
                sendJson(j);
            } catch (Exception ignored) {}
            Toast.makeText(this, "Audio Output: " + aLbl, Toast.LENGTH_SHORT).show();
        });
        if (!audioEnabled) audioBtnRef.setText("PC");
        hudBar.addView(audioBtnRef);

        currentRouteMode = getSharedPreferences("farmbot5_prefs", MODE_PRIVATE).getString("route_mode", "auto");
        quickRoute = hudBtn(routeModeShortLabel(currentRouteMode), Color.parseColor("#242D40"));
        quickRoute.setOnClickListener(v -> openRoutePickerDialog());
        hudBar.addView(quickRoute);

        copyBtnRef = hudBtn("Copy→Phone", Color.parseColor("#1D4E4A"));
        copyBtnRef.setOnClickListener(v -> triggerCopyFromPc());
        Button pastePcBtn = hudBtn("Paste→PC", Color.parseColor("#1E3A5F"));
        pastePcBtn.setOnClickListener(v -> triggerPastePhoneToPc());
        LinearLayout clipboardRow = hudPairRow(copyBtnRef, pastePcBtn);
        if (gamingMode) clipboardRow.setVisibility(View.GONE);
        hudBar.addView(clipboardRow);

        Button shortcutsToggle = hudBtn("Shortcuts ▾", Color.parseColor("#242D40"));
        if (gamingMode) shortcutsToggle.setVisibility(View.GONE);
        quickShortcutsRow = new LinearLayout(this);
        quickShortcutsRow.setOrientation(LinearLayout.VERTICAL);
        quickShortcutsRow.setVisibility(View.GONE);
        Button scAltTab = hudBtn("Alt+Tab", Color.parseColor("#171E2C"));
        scAltTab.setOnClickListener(v -> sendHotkey("alt", "tab"));
        Button scWinD = hudBtn("Win+D", Color.parseColor("#171E2C"));
        scWinD.setOnClickListener(v -> sendHotkey("win", "d"));
        quickShortcutsRow.addView(hudPairRow(scAltTab, scWinD));
        Button scTask = hudBtn("TaskMgr", Color.parseColor("#171E2C"));
        scTask.setOnClickListener(v -> sendHotkey("ctrl", "shift", "esc"));
        Button scSnip = hudBtn("Snip", Color.parseColor("#171E2C"));
        scSnip.setOnClickListener(v -> sendHotkey("win", "shift", "s"));
        quickShortcutsRow.addView(hudPairRow(scTask, scSnip));
        Button scVolDn = hudBtn("Vol -", Color.parseColor("#171E2C"));
        scVolDn.setOnClickListener(v -> sendKey("volumedown"));
        Button scVolUp = hudBtn("Vol +", Color.parseColor("#171E2C"));
        scVolUp.setOnClickListener(v -> sendKey("volumeup"));
        quickShortcutsRow.addView(hudPairRow(scVolDn, scVolUp));
        shortcutsToggle.setOnClickListener(v -> {
            boolean show = quickShortcutsRow.getVisibility() != View.VISIBLE;
            quickShortcutsRow.setVisibility(show ? View.VISIBLE : View.GONE);
            shortcutsToggle.setText(show ? "Shortcuts ▴" : "Shortcuts ▾");
        });
        hudBar.addView(shortcutsToggle);
        hudBar.addView(quickShortcutsRow);

        vaultBtnRef = hudBtn("Vault", Color.parseColor("#242D40"));
        if (gamingMode) vaultBtnRef.setVisibility(View.GONE);
        vaultBtnRef.setOnClickListener(v -> openPhoneVault("vault"));
        hudBar.addView(vaultBtnRef);

        Button statsBtn = hudBtn("Stats", Color.parseColor("#1E293B"));
        statsBtn.setOnClickListener(v -> {
            diagOverlayVisible = !diagOverlayVisible;
            statsBtn.setBackground(pillBg(
                Color.parseColor(diagOverlayVisible ? "#0E7490" : "#1E293B"),
                Color.parseColor("#4C3B6E"), 8));
            updateDiagOverlayUi();
        });
        moveM2BtnRef = hudBtn("monitor:0".equals(currentTarget) ? "Game→M1" : "Game→M2", Color.parseColor("#1D4E4A"));
        moveM2BtnRef.setVisibility(gamingMode ? View.VISIBLE : View.GONE);
        moveM2BtnRef.setOnClickListener(v -> {
            final String destMon = currentTarget.startsWith("monitor:") ? currentTarget : "monitor:1";
            final String destLbl = "monitor:0".equals(destMon) ? "Monitor 1" : "Monitor 2";
            new Thread(() -> {
                try {
                    JSONObject body = new JSONObject();
                    body.put("monitor", destMon);
                    JSONObject r = FarmBotApi.postJson(NativeConsoleActivity.this, "/api/gaming/move-to-monitor", body);
                    boolean ok = r != null && r.optBoolean("ok", false);
                    String serverMsg = r != null ? r.optString("message", r.optString("error", "")) : "";
                    final String toastTxt = !serverMsg.isEmpty()
                        ? serverMsg
                        : (ok ? ("Game moved to " + destLbl + "!") : ("Could not move game to " + destLbl + " — check Borderless mode"));
                    uiHandler.post(() -> Toast.makeText(NativeConsoleActivity.this, toastTxt, Toast.LENGTH_SHORT).show());
                } catch (Exception ex) {
                    uiHandler.post(() -> Toast.makeText(
                        NativeConsoleActivity.this,
                        "Move failed: " + (ex.getMessage() != null ? ex.getMessage() : "connection error"),
                        Toast.LENGTH_SHORT
                    ).show());
                }
            }, "FarmBot6-MoveM2").start();
        });
        hudBar.addView(hudPairRow(statsBtn, moveM2BtnRef));
        updateMonitorButtonsUi();

        endGameBtnRef = hudBtn("End Game", Color.parseColor("#4A2130"));
        endGameBtnRef.setTextColor(Color.parseColor("#FF8895"));
        endGameBtnRef.setVisibility(gamingMode ? View.VISIBLE : View.GONE);
        endGameBtnRef.setOnClickListener(v -> showEndGameDialog());
        hudBar.addView(endGameBtnRef);

        penModeBtnRef = hudBtn("Pen:Auto", Color.parseColor("#242D40"));
        penModeBtnRef.setOnClickListener(v -> {
            cancelDirectTouch();
            penOnlyMode = !penOnlyMode;
            penModeBtnRef.setText(penOnlyMode ? "Pen:ONLY" : "Pen:Auto");
            penModeBtnRef.setBackground(pillBg(
                Color.parseColor(penOnlyMode ? "#6E56CF" : "#242D40"),
                Color.parseColor("#333D54"), 10));
            Toast.makeText(this,
                penOnlyMode ? "Palm Rejection: Pen Only" : "Touch + S Pen Auto Mode",
                Toast.LENGTH_SHORT).show();
        });
        psToggleBtnRef = hudBtn("PS", Color.parseColor("#242D40"));
        psToggleBtnRef.setOnClickListener(v -> {
            psStripVisible = !psStripVisible;
            if (psStrip != null) psStrip.setVisibility(psStripVisible ? View.VISIBLE : View.GONE);
            psToggleBtnRef.setBackground(pillBg(
                Color.parseColor(psStripVisible ? "#0E7490" : "#242D40"),
                Color.parseColor("#333D54"), 10));
        });
        LinearLayout penPsRow = hudPairRow(penModeBtnRef, psToggleBtnRef);
        if (gamingMode) penPsRow.setVisibility(View.GONE);
        hudBar.addView(penPsRow);

        zoomResetBtn = hudBtn("1.0×", Color.parseColor("#0E7490"));
        zoomResetBtn.setVisibility(View.GONE);
        zoomResetBtn.setOnClickListener(v -> resetViewportZoom());
        hudBar.addView(zoomResetBtn);

        vpadBtnRef = hudBtn("🎮 Pad", Color.parseColor("#242D40"));
        vpadBtnRef.setOnClickListener(v -> toggleVirtualGamepad());
        vpadBtnRef.setOnLongClickListener(v -> { togglePadEditMode(); return true; });
        seatsBtnRef = hudBtn("Seats", Color.parseColor("#30294B"));
        seatsBtnRef.setVisibility(gamingMode ? View.VISIBLE : View.GONE);
        seatsBtnRef.setOnClickListener(v -> showSeatHotSwapDialog());
        hudBar.addView(hudPairRow(vpadBtnRef, seatsBtnRef));

        Button bEditPad = hudBtn("⚙ Layout", Color.parseColor("#242D40"));
        bEditPad.setOnClickListener(v -> togglePadEditMode());
        Button bMarkStutter = hudBtn("⚑ Stutter", Color.parseColor("#36232D"));
        bMarkStutter.setOnClickListener(v -> triggerStutterBookmark());
        hudBar.addView(hudPairRow(bEditPad, bMarkStutter));

        Button bBack = hudBtn("Back", Color.parseColor("#242D40"));
        bBack.setOnClickListener(v -> sendKey("back"));
        Button bHome = hudBtn("Home", Color.parseColor("#242D40"));
        bHome.setOnClickListener(v -> sendKey(isPcOrVmTarget(currentTarget) ? "home_nav" : "home"));
        LinearLayout navKeyRow = hudPairRow(bBack, bHome);
        if (gamingMode) navKeyRow.setVisibility(View.GONE);
        hudBar.addView(navKeyRow);

        appsBtnRef = hudBtn("Apps", Color.parseColor("#242D40"));
        if (gamingMode) appsBtnRef.setVisibility(View.GONE);
        appsBtnRef.setOnClickListener(v -> sendKey("recents"));
        hudPinBtnRef = hudBtn("Auto", Color.parseColor("#242D40"));
        hudPinBtnRef.setOnClickListener(v -> {
            hudPinned = !hudPinned;
            hudPinBtnRef.setText(hudPinned ? "Pinned" : "Auto");
            hudPinBtnRef.setBackground(pillBg(
                Color.parseColor(hudPinned ? "#30294B" : "#242D40"),
                Color.parseColor("#333D54"), 10));
            if (hudPinned) {
                cancelHudAutoHide();
                showHudBar(false);
                Toast.makeText(this, "Left Sidebar: Permanent (Pinned)", Toast.LENGTH_SHORT).show();
            } else {
                scheduleHudAutoHide(3000L);
                Toast.makeText(this, "Left Sidebar: Auto-Hide (swipe Left→Right from edge)", Toast.LENGTH_SHORT).show();
            }
        });
        hudBar.addView(hudPairRow(appsBtnRef, hudPinBtnRef));

        Button bClean = hudBtn("🧹 Clean", Color.parseColor("#242D40"));
        if (gamingMode) bClean.setVisibility(View.GONE);
        bClean.setOnClickListener(v -> triggerPcCleanup());
        Button bExit = hudBtn(gamingMode ? "Leave" : "Exit", Color.parseColor("#6E56CF"));
        bExit.setOnClickListener(v -> {
            if (gamingMode) {
                showGamingLeaveDialog();
            } else {
                finish();
            }
        });
        hudBar.addView(hudPairRow(bClean, bExit));

        hudScrollWrap = new ScrollView(this);
        hudScrollWrap.setVerticalScrollBarEnabled(false);
        hudScrollWrap.addView(hudBar);
        // Touch refreshes auto-hide timer; swipe Right->Left closes sidebar immediately
        hudScrollWrap.setOnTouchListener((v, ev) -> {
            if (!hudPinned) scheduleHudAutoHide(4200L);
            int act = ev.getActionMasked();
            if (act == MotionEvent.ACTION_DOWN) {
                sidebarSwipeStartX = ev.getRawX();
            } else if (act == MotionEvent.ACTION_MOVE && !hudPinned && (sidebarSwipeStartX - ev.getRawX()) > dp(36)) {
                hideHudBarNow();
                return true;
            }
            return false;
        });

        FrameLayout.LayoutParams barLp = new FrameLayout.LayoutParams(
            dp(146), ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.START | Gravity.CENTER_VERTICAL);
        barLp.leftMargin = dp(6);
        barLp.topMargin = dp(8);
        barLp.bottomMargin = dp(8);
        if (Build.VERSION.SDK_INT >= 21) hudScrollWrap.setElevation(dp(24));
        root.addView(hudScrollWrap, barLp);

        // Sleek translucent left-edge grab tab (TAP or DRAG RIGHT to open Left Sidebar — works in ALL fit modes!)
        TextView handle = new TextView(this);
        handle.setText("›");
        handle.setTextColor(Color.parseColor("#EEF7F3FF"));
        handle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 20);
        handle.setTypeface(Typeface.DEFAULT_BOLD);
        handle.setGravity(Gravity.CENTER);
        handle.setBackground(pillBg(Color.parseColor("#88140F21"), Color.parseColor("#AA7544D5"), 14));
        handle.setVisibility(View.GONE);
        if (Build.VERSION.SDK_INT >= 21) handle.setElevation(dp(12));
        final float[] hDownX = new float[]{0f};
        handle.setOnTouchListener((v, ev) -> {
            int act = ev.getActionMasked();
            if (act == MotionEvent.ACTION_DOWN) {
                hDownX[0] = ev.getRawX();
                return true;
            } else if (act == MotionEvent.ACTION_MOVE) {
                if ((ev.getRawX() - hDownX[0]) > dp(12)) {
                    showHudBar(true);
                    return true;
                }
            } else if (act == MotionEvent.ACTION_UP) {
                showHudBar(true);
                return true;
            }
            return true;
        });
        leftEdgeHandle = handle;
        FrameLayout.LayoutParams hlp = new FrameLayout.LayoutParams(
            dp(30), dp(86), Gravity.START | Gravity.CENTER_VERTICAL);
        hlp.leftMargin = dp(4);
        root.addView(leftEdgeHandle, hlp);
        // Clean full-screen gameplay: no permanent top-center FPS bar; all controls live inside the collapsible left-edge drawer.

        // Exclude strictly <= 160dp vertical strip on left edge (Android 10+ caps exclusion at 200dp total!)
        if (Build.VERSION.SDK_INT >= 29) {
            root.post(() -> {
                try {
                    int h = root.getHeight();
                    if (h > 0) {
                        int cy = h / 2;
                        int half = Math.min(dp(80), h / 3);
                        java.util.List<Rect> rects = new java.util.ArrayList<>();
                        rects.add(new Rect(0, Math.max(0, cy - half), dp(64), Math.min(h, cy + half)));
                        root.setSystemGestureExclusionRects(rects);
                    }
                } catch (Exception ignored) {}
            });
        }

        hudAutoHideRunnable = () -> {
            if (!hudPinned && hudScrollWrap != null) {
                hideHudBarNow();
            }
        };
        // Show briefly on entry, then auto-disappear to the left for clean fullscreen video
        scheduleHudAutoHide(3500L);
    }

    private void hideHudBarNow() {
        if (hudScrollWrap == null) return;
        cancelHudAutoHide();
        hudHidden = true;
        hudScrollWrap.animate().cancel();
        hudScrollWrap.animate().alpha(0f).translationX(-dp(160)).setDuration(170)
            .withEndAction(() -> {
                if (hudHidden && hudScrollWrap != null) hudScrollWrap.setVisibility(View.GONE);
                if (hudHidden && leftEdgeHandle != null) leftEdgeHandle.setVisibility(View.VISIBLE);
            }).start();
    }

    private void cancelHudAutoHide() {
        if (hudAutoHideRunnable != null) uiHandler.removeCallbacks(hudAutoHideRunnable);
    }

    private void scheduleHudAutoHide(long delayMs) {
        cancelHudAutoHide();
        if (!hudPinned && hudAutoHideRunnable != null) {
            uiHandler.postDelayed(hudAutoHideRunnable, delayMs);
        }
    }

    private void showHudBar(boolean autoHideAfter) {
        if (hudScrollWrap == null) return;
        hudHidden = false;
        if (leftEdgeHandle != null) leftEdgeHandle.setVisibility(View.GONE);
        hudScrollWrap.animate().cancel();
        hudScrollWrap.setVisibility(View.VISIBLE);
        hudScrollWrap.bringToFront();
        hudScrollWrap.setAlpha(0f);
        hudScrollWrap.setTranslationX(-dp(140));
        hudScrollWrap.animate().alpha(1f).translationX(0f).setDuration(160).start();
        if (autoHideAfter && !hudPinned) {
            scheduleHudAutoHide(4200L);
        } else {
            cancelHudAutoHide();
        }
    }

    @Override
    public boolean dispatchTouchEvent(MotionEvent ev) {
        // Intercept Left->Right edge swipe across left 96dp (avoids Android System Back at x=0..25px!)
        if (hudHidden && ev != null && ev.getPointerCount() == 1) {
            int act = ev.getActionMasked();
            if (act == MotionEvent.ACTION_DOWN) {
                if (ev.getRawX() < dp(96)) {
                    leftEdgePullActive = true;
                    leftEdgeStartX = ev.getRawX();
                    leftEdgeStartY = ev.getRawY();
                } else {
                    leftEdgePullActive = false;
                }
            } else if (act == MotionEvent.ACTION_MOVE && leftEdgePullActive) {
                float dx = ev.getRawX() - leftEdgeStartX;
                float dy = Math.abs(ev.getRawY() - leftEdgeStartY);
                if (dx > dp(22) && dx > dy * 1.1f) {
                    cancelDirectTouch();
                    leftEdgePullActive = false;
                    showHudBar(true);
                    return true;
                }
            } else if (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_CANCEL) {
                leftEdgePullActive = false;
            }
        }
        return super.dispatchTouchEvent(ev);
    }

    private void triggerPcCleanup() {
        Toast.makeText(this, "Cleaning stale Cloudflare tunnels & encoders...", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            try {
                JSONObject res = FarmBotApi.postJson(NativeConsoleActivity.this, "/api/system/cleanup", new JSONObject());
                int cf = res.optInt("killed_cloudflared", 0);
                int ff = res.optInt("killed_ffmpeg", 0);
                int st = res.optInt("closed_streams", 0);
                uiHandler.post(() -> Toast.makeText(NativeConsoleActivity.this,
                    "Cleaned: " + cf + " stale Cloudflare · " + ff + " ffmpeg · " + st + " bg streams",
                    Toast.LENGTH_LONG).show());
            } catch (Exception e) {
                uiHandler.post(() -> Toast.makeText(NativeConsoleActivity.this, "Cleanup error: " + e.getMessage(), Toast.LENGTH_SHORT).show());
            }
        }, "FarmBot6-Cleanup").start();
    }

    private Button psBtn(String label, int fill) {
        Button b = hudBtn(label, fill);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.topMargin = dp(4);
        b.setLayoutParams(lp);
        return b;
    }

    private void buildPhotoshopStrip(FrameLayout root) {
        psStrip = new LinearLayout(this);
        psStrip.setOrientation(LinearLayout.VERTICAL);
        psStrip.setBackground(pillBg(Color.parseColor("#CC140F21"), Color.parseColor("#4C3B6E"), 12));
        psStrip.setPadding(dp(6), dp(6), dp(6), dp(6));
        psStrip.setVisibility(View.GONE);

        Button bUndo = psBtn("Undo", Color.parseColor("#251D38"));
        bUndo.setOnClickListener(v -> sendHotkey("ctrl", "z"));
        psStrip.addView(bUndo);

        Button bRedo = psBtn("Redo", Color.parseColor("#251D38"));
        bRedo.setOnClickListener(v -> sendHotkey("ctrl", "shift", "z"));
        psStrip.addView(bRedo);

        Button bSm = psBtn("Size -", Color.parseColor("#251D38"));
        bSm.setOnClickListener(v -> sendKey("["));
        psStrip.addView(bSm); 

        Button bLg = psBtn("Size +", Color.parseColor("#251D38"));
        bLg.setOnClickListener(v -> sendKey("]"));
        psStrip.addView(bLg);

        Button bBrush = psBtn("Brush", Color.parseColor("#2D2246"));
        bBrush.setOnClickListener(v -> sendKey("b"));
        psStrip.addView(bBrush);

        Button bErase = psBtn("Eraser", Color.parseColor("#2D2246"));
        bErase.setOnClickListener(v -> sendKey("e"));
        psStrip.addView(bErase);

        Button bZi = psBtn("Zoom +", Color.parseColor("#251D38"));
        bZi.setOnClickListener(v -> sendHotkey("ctrl", "="));
        psStrip.addView(bZi);

        Button bZo = psBtn("Zoom -", Color.parseColor("#251D38"));
        bZo.setOnClickListener(v -> sendHotkey("ctrl", "-"));
        psStrip.addView(bZo);

        Button bFit = psBtn("Fit", Color.parseColor("#251D38"));
        bFit.setOnClickListener(v -> sendHotkey("ctrl", "0"));
        psStrip.addView(bFit);

        altModBtn = psBtn("Alt", Color.parseColor("#251D38"));
        altModBtn.setOnClickListener(v -> {
            altHeld = !altHeld;
            sendMod("alt", altHeld);
            altModBtn.setBackground(pillBg(
                Color.parseColor(altHeld ? "#0E7490" : "#251D38"),
                Color.parseColor("#4C3B6E"), 8));
        });
        psStrip.addView(altModBtn);

        FrameLayout.LayoutParams slp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.END | Gravity.CENTER_VERTICAL);
        slp.rightMargin = dp(8);
        root.addView(psStrip, slp);
    }

    private void buildKeyboardBar(FrameLayout root) {
        // Full On-Screen PC Virtual Keyboard (QWERTY + Fn/F1-F12 + Ctrl/Alt/Win/Shift + Arrows)
        // with 1-tap switch to native Google Keyboard (Gboard) live/box typing!
        kbBar = new LinearLayout(this);
        kbBar.setOrientation(LinearLayout.VERTICAL);
        kbBar.setBackground(pillBg(Color.parseColor("#EA120D1E"), Color.parseColor("#6D44D5"), 12));
        kbBar.setPadding(dp(6), dp(5), dp(6), dp(6));
        kbBar.setVisibility(View.GONE);
        kbBar.setClickable(true);
        if (Build.VERSION.SDK_INT >= 21) kbBar.setElevation(dp(20));

        // Top Utility Strip: Esc, Tab, Fn, Ins, Del, Home, End, PgUp, PgDn, Gboard/PC switch, Close
        LinearLayout topStrip = new LinearLayout(this);
        topStrip.setOrientation(LinearLayout.HORIZONTAL);
        topStrip.setGravity(Gravity.CENTER_VERTICAL);

        String[][] topKeys = new String[][]{
            {"Esc", "key:esc"},
            {"Tab", "key:tab"},
            {"Ins", "key:insert"},
            {"Del", "key:delete"},
            {"Home", "key:home"},
            {"End", "key:end"},
            {"PgUp", "key:pageup"},
            {"PgDn", "key:pagedown"},
        };
        for (int i = 0; i < topKeys.length; i++) {
            if (i == 2) {
                vkbFnBtnRef = makeVkbKey("Fn", Color.parseColor("#2D2246"), 0.95f);
                vkbFnBtnRef.setOnClickListener(v -> {
                    v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                    vkbFn = !vkbFn;
                    rebuildVkbRows();
                });
                topStrip.addView(vkbFnBtnRef);
            }
            Button b = makeVkbKey(topKeys[i][0], Color.parseColor("#241B38"), 0.95f);
            final String keyName = topKeys[i][1].substring(4);
            b.setOnClickListener(v -> {
                v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                dispatchVkbKey(keyName, keyName, false);
            });
            topStrip.addView(b);
        }

        vkbSwitchImeBtnRef = makeVkbKey("Gboard", Color.parseColor("#0E7490"), 1.35f);
        vkbSwitchImeBtnRef.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            vkbBuiltInMode = !vkbBuiltInMode;
            applyKeyboardPanelMode();
        });
        topStrip.addView(vkbSwitchImeBtnRef);

        Button bCloseKb = makeVkbKey("✕", Color.parseColor("#7F1D1D"), 0.95f);
        bCloseKb.setOnClickListener(v -> hideKeyboardBar());
        topStrip.addView(bCloseKb);

        kbBar.addView(topStrip, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // Built-in 5-row PC Virtual Keyboard container
        vkbRowsBox = new LinearLayout(this);
        vkbRowsBox.setOrientation(LinearLayout.VERTICAL);
        LinearLayout.LayoutParams vkbLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        vkbLp.topMargin = dp(3);
        kbBar.addView(vkbRowsBox, vkbLp);

        // Native Google Keyboard (Gboard) row (shown when user switches to Gboard mode)
        kbInputRow = new LinearLayout(this);
        kbInputRow.setOrientation(LinearLayout.HORIZONTAL);
        kbInputRow.setGravity(Gravity.CENTER_VERTICAL);
        LinearLayout.LayoutParams irLp = new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        irLp.topMargin = dp(4);
        kbBar.addView(kbInputRow, irLp);

        kbModeBtnRef = makeVkbKey("Live", Color.parseColor("#0E7490"), 0f);
        LinearLayout.LayoutParams mlp = new LinearLayout.LayoutParams(dp(58), dp(36));
        mlp.rightMargin = dp(6);
        kbModeBtnRef.setLayoutParams(mlp);
        kbModeBtnRef.setOnClickListener(v -> {
            gboardLiveMode = !gboardLiveMode;
            applyGboardInputMode();
        });
        kbInputRow.addView(kbModeBtnRef);

        kbInput = new EditText(this);
        kbInput.setHint("Type with Google Keyboard (live to PC)...");
        kbInput.setHintTextColor(Color.parseColor("#A699BA"));
        kbInput.setTextColor(Color.WHITE);
        kbInput.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        kbInput.setSingleLine(true);
        kbInput.setImeOptions(EditorInfo.IME_ACTION_SEND
            | EditorInfo.IME_FLAG_NO_EXTRACT_UI
            | EditorInfo.IME_FLAG_NO_FULLSCREEN);
        kbInput.setBackground(pillBg(Color.parseColor("#241B38"), Color.parseColor("#4C3B6E"), 8));
        kbInput.setPadding(dp(10), dp(6), dp(10), dp(6));
        kbInput.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
            @Override public void onTextChanged(CharSequence s, int start, int before, int count) {}
            @Override
            public void afterTextChanged(Editable s) {
                if (kbSuppressWatch || !gboardLiveMode || vkbBuiltInMode) return;
                String cur = s.toString();
                if (cur.isEmpty()) {
                    sendKey("backspace");
                    resetKbSentinel();
                } else if (cur.length() > 1) {
                    String added = cur.startsWith("\u200B") ? cur.substring(1) : cur;
                    if (!added.isEmpty()) sendVkbText(added);
                    resetKbSentinel();
                }
            }
        });
        kbInput.setOnEditorActionListener((v, actionId, event) -> {
            if (!gboardLiveMode) {
                flushBoxTextToPc(true);
            } else {
                sendKey("enter");
            }
            return true;
        });
        kbInputRow.addView(kbInput, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        kbSendBtnRef = makeVkbKey("Send ↵", Color.parseColor("#7544D5"), 0f);
        LinearLayout.LayoutParams slp = new LinearLayout.LayoutParams(dp(74), dp(36));
        slp.leftMargin = dp(6);
        kbSendBtnRef.setLayoutParams(slp);
        kbSendBtnRef.setOnClickListener(v -> {
            if (!gboardLiveMode) flushBoxTextToPc(true);
            else sendKey("enter");
        });
        kbInputRow.addView(kbSendBtnRef);

        applyGboardInputMode();
        rebuildVkbRows();

        FrameLayout.LayoutParams klp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM);
        klp.leftMargin = dp(6);
        klp.rightMargin = dp(6);
        klp.bottomMargin = dp(4);
        root.addView(kbBar, klp);
    }

    private void rebuildVkbRows() {
        if (vkbRowsBox == null) return;
        vkbRowsBox.removeAllViews();

        final int kNormal = Color.parseColor("#241B38");
        final int kAction = Color.parseColor("#2D2246");
        final int kActive = Color.parseColor("#0E7490");
        final int kAccent = Color.parseColor("#5B35B0");
        final boolean upperLetters = vkbShift ^ vkbCaps;

        if (vkbFnBtnRef != null) {
            vkbFnBtnRef.setBackground(pillBg(vkbFn ? kActive : kAction, Color.parseColor("#4C3B6E"), 7));
        }

        // Row 1: Numbers/Symbols OR F1-F12 + Backspace
        LinearLayout r1 = new LinearLayout(this);
        r1.setOrientation(LinearLayout.HORIZONTAL);
        if (vkbFn) {
            for (int f = 1; f <= 12; f++) {
                final String fk = "f" + f;
                Button b = makeVkbKey("F" + f, Color.parseColor("#1E293B"), 1f);
                b.setOnClickListener(v -> {
                    v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                    dispatchVkbKey(fk, fk, false);
                });
                r1.addView(b);
            }
            Button bPrt = makeVkbKey("Prt", kAction, 1.05f);
            bPrt.setOnClickListener(v -> {
                v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                dispatchVkbKey("printscreen", "printscreen", false);
            });
            r1.addView(bPrt);
        } else {
            String[] r1Base = new String[]{"`","1","2","3","4","5","6","7","8","9","0","-","="};
            String[] r1Shft = new String[]{"~","!","@","#","$","%","^","&","*","(",")","_","+"};
            for (int i = 0; i < r1Base.length; i++) {
                final String base = r1Base[i];
                final String shft = r1Shft[i];
                Button b = makeVkbKey(vkbShift ? shft : base, kNormal, 1f);
                b.setOnClickListener(v -> {
                    v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                    dispatchVkbKey(base, shft, false);
                });
                r1.addView(b);
            }
        }
        Button bBksp = makeVkbKey("⌫", kAction, 1.55f);
        bBksp.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            dispatchVkbKey("backspace", "backspace", false);
        });
        r1.addView(bBksp);
        vkbRowsBox.addView(r1, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // Row 2: Q W E R T Y U I O P [ ] \
        LinearLayout r2 = new LinearLayout(this);
        r2.setOrientation(LinearLayout.HORIZONTAL);
        String[] r2Letters = new String[]{"q","w","e","r","t","y","u","i","o","p"};
        for (String ch : r2Letters) {
            final String lower = ch;
            final String upper = ch.toUpperCase(Locale.US);
            Button b = makeVkbKey(upperLetters ? upper : lower, kNormal, 1f);
            b.setOnClickListener(v -> {
                v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                dispatchVkbKey(lower, upper, true);
            });
            r2.addView(b);
        }
        String[][] r2Punct = new String[][]{{"[","{"},{"]","}"},{"\\","|"}};
        for (String[] p : r2Punct) {
            final String base = p[0], shft = p[1];
            Button b = makeVkbKey(vkbShift ? shft : base, kNormal, 1f);
            b.setOnClickListener(v -> {
                v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                dispatchVkbKey(base, shft, false);
            });
            r2.addView(b);
        }
        vkbRowsBox.addView(r2, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // Row 3: Caps A S D F G H J K L ; ' Enter
        LinearLayout r3 = new LinearLayout(this);
        r3.setOrientation(LinearLayout.HORIZONTAL);
        Button bCaps = makeVkbKey("Caps", vkbCaps ? kActive : kAction, 1.45f);
        bCaps.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            vkbCaps = !vkbCaps;
            rebuildVkbRows();
        });
        r3.addView(bCaps);
        String[] r3Letters = new String[]{"a","s","d","f","g","h","j","k","l"};
        for (String ch : r3Letters) {
            final String lower = ch;
            final String upper = ch.toUpperCase(Locale.US);
            Button b = makeVkbKey(upperLetters ? upper : lower, kNormal, 1f);
            b.setOnClickListener(v -> {
                v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                dispatchVkbKey(lower, upper, true);
            });
            r3.addView(b);
        }
        String[][] r3Punct = new String[][]{{";",":"},{"'","\""}};
        for (String[] p : r3Punct) {
            final String base = p[0], shft = p[1];
            Button b = makeVkbKey(vkbShift ? shft : base, kNormal, 1f);
            b.setOnClickListener(v -> {
                v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                dispatchVkbKey(base, shft, false);
            });
            r3.addView(b);
        }
        Button bEnter = makeVkbKey("Enter ↵", kAccent, 1.75f);
        bEnter.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            dispatchVkbKey("enter", "enter", false);
        });
        r3.addView(bEnter);
        vkbRowsBox.addView(r3, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // Row 4: Shift Z X C V B N M , . / Up Shift
        LinearLayout r4 = new LinearLayout(this);
        r4.setOrientation(LinearLayout.HORIZONTAL);
        Button bShL = makeVkbKey("⇧", vkbShift ? kActive : kAction, 1.6f);
        bShL.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            vkbShift = !vkbShift;
            rebuildVkbRows();
        });
        r4.addView(bShL);
        String[] r4Letters = new String[]{"z","x","c","v","b","n","m"};
        for (String ch : r4Letters) {
            final String lower = ch;
            final String upper = ch.toUpperCase(Locale.US);
            Button b = makeVkbKey(upperLetters ? upper : lower, kNormal, 1f);
            b.setOnClickListener(v -> {
                v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                dispatchVkbKey(lower, upper, true);
            });
            r4.addView(b);
        }
        String[][] r4Punct = new String[][]{{",","<"},{".",">"},{"/","?"}};
        for (String[] p : r4Punct) {
            final String base = p[0], shft = p[1];
            Button b = makeVkbKey(vkbShift ? shft : base, kNormal, 1f);
            b.setOnClickListener(v -> {
                v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
                dispatchVkbKey(base, shft, false);
            });
            r4.addView(b);
        }
        Button bUp = makeVkbKey("↑", kAction, 1.05f);
        bUp.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            dispatchVkbKey("up", "up", false);
        });
        r4.addView(bUp);
        Button bShR = makeVkbKey("⇧", vkbShift ? kActive : kAction, 1.35f);
        bShR.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            vkbShift = !vkbShift;
            rebuildVkbRows();
        });
        r4.addView(bShR);
        vkbRowsBox.addView(r4, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        // Row 5: Ctrl Win Alt [ Space ] Left Down Right
        LinearLayout r5 = new LinearLayout(this);
        r5.setOrientation(LinearLayout.HORIZONTAL);
        Button bCtrl = makeVkbKey("Ctrl", vkbCtrl ? kActive : kAction, 1.35f);
        bCtrl.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            vkbCtrl = !vkbCtrl;
            rebuildVkbRows();
        });
        r5.addView(bCtrl);

        Button bWin = makeVkbKey("Win", vkbWin ? kActive : kAction, 1.2f);
        bWin.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            if (vkbWin) {
                vkbWin = false;
                sendKey("win");
            } else {
                vkbWin = true;
            }
            rebuildVkbRows();
        });
        r5.addView(bWin);

        Button bAlt = makeVkbKey("Alt", vkbAlt ? kActive : kAction, 1.2f);
        bAlt.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            vkbAlt = !vkbAlt;
            rebuildVkbRows();
        });
        r5.addView(bAlt);

        Button bSpace = makeVkbKey("Space", kNormal, 4.9f);
        bSpace.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            dispatchVkbKey("space", "space", false);
        });
        r5.addView(bSpace);

        Button bLeft = makeVkbKey("←", kAction, 1.05f);
        bLeft.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            dispatchVkbKey("left", "left", false);
        });
        r5.addView(bLeft);

        Button bDown = makeVkbKey("↓", kAction, 1.05f);
        bDown.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            dispatchVkbKey("down", "down", false);
        });
        r5.addView(bDown);

        Button bRight = makeVkbKey("→", kAction, 1.05f);
        bRight.setOnClickListener(v -> {
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP);
            dispatchVkbKey("right", "right", false);
        });
        r5.addView(bRight);

        vkbRowsBox.addView(r5, new LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
    }

    private void dispatchVkbKey(String baseKey, String shiftedKey, boolean isLetter) {
        boolean hasComboMod = vkbCtrl || vkbAlt || vkbWin;
        boolean shiftComboForNamed = vkbShift && baseKey.length() > 1;
        if (hasComboMod || shiftComboForNamed) {
            java.util.List<String> combo = new java.util.ArrayList<>();
            if (vkbCtrl) combo.add("ctrl");
            if (vkbAlt) combo.add("alt");
            if (vkbWin) combo.add("win");
            if (vkbShift) combo.add("shift");
            combo.add(baseKey);
            sendHotkey(combo.toArray(new String[0]));
            vkbCtrl = false;
            vkbAlt = false;
            vkbWin = false;
            vkbShift = false;
            rebuildVkbRows();
            return;
        }
        boolean useUpper = isLetter ? (vkbShift ^ vkbCaps) : vkbShift;
        String outKey = useUpper ? shiftedKey : baseKey;
        sendKey(outKey);
        if (vkbShift) {
            vkbShift = false;
            rebuildVkbRows();
        }
    }

    private void applyKeyboardPanelMode() {
        if (vkbRowsBox != null) vkbRowsBox.setVisibility(vkbBuiltInMode ? View.VISIBLE : View.GONE);
        if (kbInputRow != null) kbInputRow.setVisibility(vkbBuiltInMode ? View.GONE : View.VISIBLE);
        if (vkbSwitchImeBtnRef != null) {
            vkbSwitchImeBtnRef.setText(vkbBuiltInMode ? "Gboard" : "⌨ PC KB");
            vkbSwitchImeBtnRef.setBackground(pillBg(
                Color.parseColor(vkbBuiltInMode ? "#0E7490" : "#6D28D9"),
                Color.parseColor("#4C3B6E"), 7));
        }
        InputMethodManager imm = (InputMethodManager) getSystemService(INPUT_METHOD_SERVICE);
        if (vkbBuiltInMode) {
            if (imm != null && kbInput != null) imm.hideSoftInputFromWindow(kbInput.getWindowToken(), 0);
            rebuildVkbRows();
            enterImmersive();
        } else if (kbInput != null) {
            if (gboardLiveMode) resetKbSentinel();
            kbInput.requestFocus();
            kbInput.postDelayed(() -> {
                InputMethodManager im = (InputMethodManager) getSystemService(INPUT_METHOD_SERVICE);
                if (im != null && !vkbBuiltInMode && kbBar != null && kbBar.getVisibility() == View.VISIBLE) {
                    im.showSoftInput(kbInput, InputMethodManager.SHOW_FORCED);
                }
            }, 60);
        }
    }

    private void updateKbToggleButtonUi(boolean visible) {
        if (kbToggleBtnRef == null) return;
        kbToggleBtnRef.setBackground(pillBg(
            Color.parseColor(visible ? "#0E7490" : "#251D38"),
            Color.parseColor("#4C3B6E"), 8));
    }

    private void applyGboardInputMode() {
        if (kbInput == null) return;
        if (gboardLiveMode) {
            kbInput.setInputType(InputType.TYPE_CLASS_TEXT
                | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
                | InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD);
            kbInput.setHint("Type with Google Keyboard (live to PC)...");
            if (kbModeBtnRef != null) kbModeBtnRef.setText("Live");
            if (kbSendBtnRef != null) kbSendBtnRef.setText("Enter ↵");
            resetKbSentinel();
        } else {
            kbInput.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
            kbInput.setHint("Swipe / voice type with Gboard, then tap Send...");
            if (kbModeBtnRef != null) kbModeBtnRef.setText("Box");
            if (kbSendBtnRef != null) kbSendBtnRef.setText("Send ↵");
            kbSuppressWatch = true;
            try { kbInput.setText(""); } finally { kbSuppressWatch = false; }
        }
    }

    private void resetKbSentinel() {
        if (kbInput == null) return;
        kbSuppressWatch = true;
        try {
            kbInput.setText("\u200B");
            kbInput.setSelection(1);
        } finally {
            kbSuppressWatch = false;
        }
    }

    private void flushBoxTextToPc(boolean pressEnter) {
        if (kbInput == null) return;
        String txt = kbInput.getText().toString().replace("\u200B", "");
        if (!txt.isEmpty()) {
            sendVkbText(txt);
            kbSuppressWatch = true;
            try { kbInput.setText(""); } finally { kbSuppressWatch = false; }
        }
        if (pressEnter) sendKey("enter");
    }

    private Button makeVkbKey(String label, int fillColor, float weight) {
        Button b = new Button(this);
        b.setText(label);
        b.setAllCaps(false);
        b.setTextColor(Color.parseColor("#F7F3FF"));
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        b.setTypeface(Typeface.DEFAULT_BOLD);
        b.setMinHeight(0);
        b.setMinimumHeight(dp(30));
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setPadding(dp(1), dp(3), dp(1), dp(3));
        b.setBackground(pillBg(fillColor, Color.parseColor("#4C3B6E"), 7));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(0, dp(32), weight);
        lp.setMargins(dp(1), dp(2), dp(1), dp(2));
        b.setLayoutParams(lp);
        return b;
    }

    private void sendVkbText(String txt) {
        if (txt == null || txt.isEmpty()) return;
        try {
            JSONObject j = new JSONObject();
            j.put("type", "text");
            j.put("text", txt);
            sendJson(j);
        } catch (Exception ignored) {}
    }

    private void showKeyboardBar() {
        if (kbBar == null) return;
        if (!hudPinned && !hudHidden) hideHudBarNow();
        kbBar.setVisibility(View.VISIBLE);
        kbBar.bringToFront();
        updateKbToggleButtonUi(true);
        applyKeyboardPanelMode();
    }

    private void toggleKeyboardBar() {
        if (kbBar == null) return;
        if (kbBar.getVisibility() == View.VISIBLE) {
            hideKeyboardBar();
        } else {
            showKeyboardBar();
        }
    }

    private void hideKeyboardBar() {
        vkbShift = false;
        vkbCtrl = false;
        vkbAlt = false;
        vkbWin = false;
        if (kbBar != null) kbBar.setVisibility(View.GONE);
        updateKbToggleButtonUi(false);
        InputMethodManager imm = (InputMethodManager) getSystemService(INPUT_METHOD_SERVICE);
        if (imm != null && kbInput != null) imm.hideSoftInputFromWindow(kbInput.getWindowToken(), 0);
        enterImmersive();
    }

    private void applyViewportTransform() {
        if (surfaceView == null) return;
        viewScale = Math.max(1.0f, Math.min(4.0f, viewScale));
        float maxPanX = surfaceView.getWidth() * (viewScale - 1.0f) * 0.5f;
        float maxPanY = surfaceView.getHeight() * (viewScale - 1.0f) * 0.5f;
        viewPanX = Math.max(-maxPanX, Math.min(maxPanX, viewPanX));
        viewPanY = Math.max(-maxPanY, Math.min(maxPanY, viewPanY));
        surfaceView.setScaleX(viewScale);
        surfaceView.setScaleY(viewScale);
        surfaceView.setTranslationX(viewPanX);
        surfaceView.setTranslationY(viewPanY);
        if (zoomResetBtn != null) {
            if (viewScale > 1.05f) {
                zoomResetBtn.setText(String.format(Locale.US, "%.1f×", viewScale));
                zoomResetBtn.setVisibility(View.VISIBLE);
            } else {
                zoomResetBtn.setVisibility(View.GONE);
            }
        }
    }

    private void resetViewportZoom() {
        viewScale = 1.0f;
        viewPanX = 0f;
        viewPanY = 0f;
        applyViewportTransform();
    }

    private void sendScroll(int amount, float nx, float ny) {
        if (!isPcOrVmTarget(currentTarget) || !allowPcControl) return;
        try {
            JSONObject j = new JSONObject();
            j.put("type", "scroll");
            j.put("amount", Math.max(-12, Math.min(12, amount)));
            j.put("x", nx);
            j.put("y", ny);
            sendJson(j);
        } catch (Exception ignored) {}
    }

    private void sendSmoothScroll(int dyUnits, int dxUnits, float nx, float ny) {
        if (!isPcOrVmTarget(currentTarget) || !allowPcControl) return;
        if (dyUnits == 0 && dxUnits == 0) return;
        try {
            JSONObject j = new JSONObject();
            j.put("type", "smooth_scroll");
            j.put("dy", Math.max(-960, Math.min(960, dyUnits)));
            j.put("dx", Math.max(-960, Math.min(960, dxUnits)));
            j.put("x", nx);
            j.put("y", ny);
            sendJson(j);
        } catch (Exception ignored) {}
    }

    private void stopScrollFling() {
        flingActive = false;
        flingVelY = 0f;
        flingVelX = 0f;
        if (flingRunnable != null) uiHandler.removeCallbacks(flingRunnable);
    }

    private void startScrollFling(float velYPerSec, float velXPerSec, float nx, float ny) {
        stopScrollFling();
        // Convert px/sec into smooth Windows precision wheel units per 16ms frame
        float scale = 1.0f / Math.max(1f, getResources().getDisplayMetrics().density);
        flingVelY = velYPerSec * scale * 0.032f;
        flingVelX = velXPerSec * scale * 0.028f;
        if (Math.abs(flingVelY) < 8f && Math.abs(flingVelX) < 8f) return;
        flingNx = nx;
        flingNy = ny;
        flingActive = true;
        flingRunnable = new Runnable() {
            @Override
            public void run() {
                if (!flingActive || !running) return;
                int dy = Math.round(flingVelY);
                int dx = Math.round(-flingVelX); // Natural horizontal swipe direction
                if (Math.abs(dy) >= 4 || Math.abs(dx) >= 4) {
                    sendSmoothScroll(dy, dx, flingNx, flingNy);
                }
                // Realistic Android OverScroller friction decay (~60 Hz)
                flingVelY *= 0.91f;
                flingVelX *= 0.90f;
                if (Math.abs(flingVelY) < 5f && Math.abs(flingVelX) < 5f) {
                    flingActive = false;
                    return;
                }
                uiHandler.postDelayed(this, 16L);
            }
        };
        uiHandler.postDelayed(flingRunnable, 16L);
    }

    private void loadSessionPermissions() {
        new Thread(() -> {
            try {
                JSONObject j = FarmBotApi.getJson(NativeConsoleActivity.this, "/api/session");
                boolean supportsTouch = j.optBoolean("desktop_touchscreen", false);
                uiHandler.post(() -> {
                    hostTouchscreen = supportsTouch;
                    if (touchModeBtnRef != null && directTouchMode && supportsTouch) {
                        touchModeBtnRef.setText("Touch");
                        touchModeBtnRef.setBackground(pillBg(
                            Color.parseColor("#059669"), Color.parseColor("#4C3B6E"), 8));
                    }
                });
                String role = j.optString("role", "control");
                JSONObject p = j.optJSONObject("perms");
                boolean isAdmin = "control".equals(role) || (p != null && p.optBoolean("admin", false));
                isAdminUser = isAdmin;
                allowPcControl = isAdmin || (p != null && p.optBoolean("pc_control", false));
                allowBotControl = isAdmin || (p != null && p.optBoolean("bot_control", false));
                allowFiles = isAdmin || (p != null && p.optBoolean("files", false));
                allowGamingBuddy = isAdmin || (p != null && p.optBoolean("gaming_buddy", false));
                JSONObject gr = j.optJSONObject("gaming_room");
                if (gr != null && gr.optBoolean("active", false)) {
                    int s = gr.optInt("my_seat", gamingSeat);
                    if (s >= 0) gamingSeat = s;
                }
                java.util.List<String> lans = new java.util.ArrayList<>();
                org.json.JSONArray arr = j.optJSONArray("lan_urls");
                if (arr != null) {
                    for (int i = 0; i < arr.length(); i++) {
                        String u = arr.optString(i, "").trim();
                        if (!u.isEmpty() && !lans.contains(u)) lans.add(u);
                    }
                }
                String singleLan = j.optString("lan_url", "").trim();
                if (!singleLan.isEmpty() && !lans.contains(singleLan)) lans.add(singleLan);
                if (!lans.isEmpty()) {
                    lanCandidateUrls = lans;
                    resolvedLanCheckedMs = 0L;
                    // If stream already started over WAN Cloudflare while /api/session loaded,
                    // probe direct LAN immediately and upgrade seamlessly to <3ms local Wi-Fi!
                    String primary = FarmBotApi.getCleanBaseUrl(NativeConsoleActivity.this);
                    if (!activeStreamIsLan && !isPrivateLanUrl(primary)) {
                        String fast = resolveFastStreamBase(primary);
                        if (isPrivateLanUrl(fast)) {
                            uiHandler.post(() -> {
                                if (running && activeSurface != null && !activeStreamIsLan) {
                                    restartStream();
                                }
                            });
                        }
                    }
                }
                uiHandler.post(() -> {
                    if (ld1BtnRef != null) ld1BtnRef.setVisibility(allowBotControl && !gamingMode ? View.VISIBLE : View.GONE);
                    if (ld2BtnRef != null) ld2BtnRef.setVisibility(allowBotControl && !gamingMode ? View.VISIBLE : View.GONE);
                    if (copyBtnRef != null) copyBtnRef.setVisibility(allowFiles && !gamingMode ? View.VISIBLE : View.GONE);
                    if (vaultBtnRef != null) vaultBtnRef.setVisibility(allowFiles && !gamingMode ? View.VISIBLE : View.GONE);
                    if (penModeBtnRef != null) penModeBtnRef.setVisibility(allowPcControl && !gamingMode ? View.VISIBLE : View.GONE);
                    if (psToggleBtnRef != null) psToggleBtnRef.setVisibility(allowPcControl && !gamingMode ? View.VISIBLE : View.GONE);
                    if (touchModeBtnRef != null) touchModeBtnRef.setVisibility((allowPcControl || (gamingMode && isAdminUser)) ? View.VISIBLE : View.GONE);
                    if (kbToggleBtnRef != null) kbToggleBtnRef.setVisibility((allowPcControl || allowBotControl || gamingMode) ? View.VISIBLE : View.GONE);
                    if (seatsBtnRef != null) seatsBtnRef.setVisibility(gamingMode && isAdminUser ? View.VISIBLE : View.GONE);
                    if (endGameBtnRef != null) endGameBtnRef.setVisibility(gamingMode && isAdminUser ? View.VISIBLE : View.GONE);
                    if (!allowBotControl && currentTarget.startsWith("emu:")) {
                        switchStream("monitor:0", currentQuality);
                    }
                });
            } catch (Exception ignored) {}
        }, "FarmBot6-SessionPerms").start();
    }

    private static String qualityLabel(String q) {
        if ("1080u".equals(q)) return "Ultra";
        if ("1080".equals(q)) return "1080p";
        if ("900".equals(q)) return "900p";
        return q + "p";
    }

    private static boolean hasHevcDecoder() {
        try {
            MediaCodecList list = new MediaCodecList(MediaCodecList.REGULAR_CODECS);
            for (MediaCodecInfo info : list.getCodecInfos()) {
                if (info.isEncoder()) continue;
                for (String t : info.getSupportedTypes()) {
                    if ("video/hevc".equalsIgnoreCase(t)) return true;
                }
            }
        } catch (Exception ignored) {}
        return false;
    }

    private void openPhoneVault(String tab) {
        Intent i = new Intent(this, PhoneVaultActivity.class);
        i.putExtra(PhoneVaultActivity.EXTRA_TAB, tab);
        startActivity(i);
    }

    private void triggerCopyFromPc() {
        if (copyingToPhone) {
            Toast.makeText(this, "Copy already in progress...", Toast.LENGTH_SHORT).show();
            return;
        }
        copyingToPhone = true;
        if (copyBtnRef != null) copyBtnRef.setText("Checking...");
        new Thread(() -> {
            try {
                java.util.List<VaultManager.PcItem> items = VaultManager.fetchPcSelection(NativeConsoleActivity.this);
                if (items.isEmpty()) {
                    uiHandler.post(() -> {
                        copyingToPhone = false;
                        if (copyBtnRef != null) copyBtnRef.setText("Copy→Phone");
                        Toast.makeText(NativeConsoleActivity.this,
                            "No folder/file selected in Explorer — opening PC Browser", Toast.LENGTH_SHORT).show();
                        openPhoneVault("pc");
                    });
                    return;
                }
                for (int idx = 0; idx < items.size(); idx++) {
                    VaultManager.PcItem it = items.get(idx);
                    final int num = idx + 1;
                    final int tot = items.size();
                    VaultManager.copyFromPc(NativeConsoleActivity.this, it.path, it.name, (st, done, total) -> {
                        final String lbl = (total > 0)
                            ? ("Copy " + num + "/" + tot + " (" + Math.min(100L, (done * 100L) / total) + "%)")
                            : ("Copying " + num + "/" + tot + "...");
                        uiHandler.post(() -> {
                            if (copyBtnRef != null) copyBtnRef.setText(lbl);
                        });
                    });
                }
                final String firstName = items.get(0).name;
                final int count = items.size();
                uiHandler.post(() -> {
                    copyingToPhone = false;
                    if (copyBtnRef != null) copyBtnRef.setText("Copy→Phone");
                    String msg = count == 1
                        ? ("Saved permanently to Vault: " + firstName)
                        : ("Saved " + count + " items permanently to Vault!");
                    Toast.makeText(NativeConsoleActivity.this, msg, Toast.LENGTH_LONG).show();
                });
            } catch (Exception e) {
                uiHandler.post(() -> {
                    copyingToPhone = false;
                    if (copyBtnRef != null) copyBtnRef.setText("Copy→Phone");
                    Toast.makeText(NativeConsoleActivity.this, "Copy error: " + e.getMessage(), Toast.LENGTH_LONG).show();
                });
            }
        }, "FarmBot6-HudCopy").start();
    }

    private void updateMonitorButtonsUi() {
        int activeFill = Color.parseColor("#0E7490");
        int idleFill = Color.parseColor("#251D38");
        int stroke = Color.parseColor("#4C3B6E");
        if (pc1BtnRef != null) pc1BtnRef.setBackground(pillBg("monitor:0".equals(currentTarget) ? activeFill : idleFill, stroke, 8));
        if (pc2BtnRef != null) pc2BtnRef.setBackground(pillBg("monitor:1".equals(currentTarget) ? activeFill : idleFill, stroke, 8));
        if (vmBtnRef != null) vmBtnRef.setBackground(pillBg("vm:gaming".equals(currentTarget) ? Color.parseColor("#6D28D9") : idleFill, stroke, 8));
        if (ld1BtnRef != null) ld1BtnRef.setBackground(pillBg("emu:emulator-5554".equals(currentTarget) ? activeFill : idleFill, stroke, 8));
        if (ld2BtnRef != null) ld2BtnRef.setBackground(pillBg("emu:emulator-5556".equals(currentTarget) ? activeFill : idleFill, stroke, 8));
        if (moveM2BtnRef != null) moveM2BtnRef.setText("monitor:0".equals(currentTarget) ? "Game→M1" : "Game→M2");
    }

    private void switchStream(String target, String quality) {
        // Export the outgoing session report BEFORE mutating currentTarget/currentQuality so it matches the host timeline!
        stopStream();
        boolean targetChanged = !target.equals(currentTarget);
        currentTarget = target;
        currentQuality = quality;
        updateMonitorButtonsUi();
        String nice = "vm:gaming".equals(target) ? "Gaming VM"
            : ("monitor:0".equals(target) ? "PC1"
            : ("monitor:1".equals(target) ? "PC2" : target));
        if (quickFps != null) quickFps.setText("— FPS");
        hudBadge.setText("Switching to " + nice + "...");
        hudBadge.setTextColor(Color.parseColor("#A78BFA"));
        if (targetChanged) {
            Toast.makeText(this, "Switching to " + nice + "...", Toast.LENGTH_SHORT).show();
        }
        restartStream();
    }

    private void enterImmersive() {
        getWindow().getDecorView().setSystemUiVisibility(
            View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                | View.SYSTEM_UI_FLAG_FULLSCREEN
                | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
        );
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) enterImmersive();
    }

    private void updateSurfaceAspect(int w, int h) {
        if (w <= 0 || h <= 0) return;
        videoWidth = w;
        videoHeight = h;
        uiHandler.post(() -> {
            View parent = (View) surfaceView.getParent();
            if (parent == null || parent.getWidth() <= 0 || parent.getHeight() <= 0) return;
            float pw = parent.getWidth();
            float ph = parent.getHeight();
            float targetRatio = (float) w / (float) h;
            float parentRatio = pw / ph;
            int fitW, fitH;
            if (parentRatio > targetRatio) {
                fitH = (int) ph;
                fitW = Math.round(ph * targetRatio);
            } else {
                fitW = (int) pw;
                fitH = Math.round(pw / targetRatio);
            }
            int outW, outH;
            if (displayFitMode == 0) {
                // Exact 16:9 Fit
                outW = fitW;
                outH = fitH;
            } else if (displayFitMode == 1) {
                // Near Full Screen: fills ~55% of side bars cleanly with minimal edge crop
                outW = Math.round(fitW + (pw - fitW) * 0.55f);
                outH = Math.round(fitH + (ph - fitH) * 0.55f);
            } else {
                // Full Screen edge-to-edge (fills 100% of phone OLED!)
                outW = (int) pw;
                outH = (int) ph;
            }
            ViewGroup.LayoutParams cur = surfaceView.getLayoutParams();
            if (cur != null && cur.width == outW && cur.height == outH) return;
            FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(outW, outH, Gravity.CENTER);
            surfaceView.setLayoutParams(lp);
        });
    }

    @Override
    public void surfaceCreated(SurfaceHolder holder) {
        activeSurface = holder.getSurface();
        updateSurfaceAspect(1920, 1080);
        restartStream();
    }

    @Override
    public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
        activeSurface = holder.getSurface();
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        activeSurface = null;
        stopStream();
    }

    private void startVsyncTracker() {
        vsyncTrackerActive = true;
        uiHandler.post(() -> {
            if (!vsyncTrackerActive) return;
            try {
                android.view.Choreographer ch = android.view.Choreographer.getInstance();
                ch.removeFrameCallback(vsyncFrameCb);
                ch.postFrameCallback(vsyncFrameCb);
            } catch (Exception ignored) {}
            try {
                // Request exact 60.00 Hz display refresh rate so 90Hz/120Hz OLED panels avoid 3:2 pulldown judder!
                WindowManager.LayoutParams lp = getWindow().getAttributes();
                float wantedHz = (float) Math.max(30, Math.min(90, currentFps));
                if (lp.preferredRefreshRate != wantedHz) {
                    lp.preferredRefreshRate = wantedHz;
                    getWindow().setAttributes(lp);
                }
            } catch (Exception ignored) {}
        });
    }

    private void stopVsyncTracker() {
        vsyncTrackerActive = false;
        uiHandler.post(() -> {
            try {
                android.view.Choreographer.getInstance().removeFrameCallback(vsyncFrameCb);
            } catch (Exception ignored) {}
        });
    }

    private long snapToNextVsync(long desiredNs, long nowNs) {
        long base = lastVsyncNs;
        long period = vsyncPeriodNs;
        if (base <= 0L || period < 6_000_000L || period > 35_000_000L) {
            return Math.max(desiredNs, nowNs + 1_500_000L);
        }
        long floor = Math.max(desiredNs, nowNs + 1_500_000L);
        if (floor <= base) return base;
        long steps = (floor - base + period - 1L) / period;
        return base + steps * period;
    }

    private void buildDiagOverlay(FrameLayout root) {
        diagOverlayView = new TextView(this);
        diagOverlayView.setTextColor(Color.parseColor("#E2E8F0"));
        diagOverlayView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f);
        diagOverlayView.setTypeface(Typeface.MONOSPACE);
        diagOverlayView.setPadding(dp(8), dp(5), dp(8), dp(5));
        diagOverlayView.setBackground(pillBg(Color.argb(210, 12, 14, 24), Color.parseColor("#6D28D9"), 8));
        diagOverlayView.setVisibility(View.GONE);
        FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.TOP | Gravity.END);
        lp.topMargin = dp(8);
        lp.rightMargin = dp(10);
        root.addView(diagOverlayView, lp);
    }

    private void resetSessionDiag() {
        diagStartMs = System.currentTimeMillis();
        diagFrames = 0L;
        diagLastFrameNs = 0L;
        diagIntervalSumMs = 0.0;
        diagIntervalMaxMs = 0.0;
        diagJitterSumMs = 0.0;
        diagFreezes = 0;
        diagLastFps = 0;
        diagBackend = "";
        streamSessionId = "";
        diagInputRttSumMs = 0.0;
        diagInputRttCount = 0;
        diagInputRttMaxMs = 0.0;
        diagLastInputRttMs = 0.0;
        lastAckAtMs = 0L;
        diagInputRttDiscarded = 0;
        diagInputRttDiscardedMaxMs = 0.0;
        diagInputPingsSent = 0;
        diagInputPongsRecv = 0;
        diagAnomaliesTotal = 0;
        diagAnomaliesOmitted = 0;
        diagCoalescedMoves = 0;
        diagQueueOverflows = 0;
        diagDecoderTimeouts = 0;
        diagFramesSkipped = 0;
        diagRecoveryStartMs = 0L;
        diagRecoveryCount = 0;
        diagRecoveryMaxMs = 0.0;
        diagRenderFrames = 0L;
        diagRenderLastVsyncNs = 0L;
        diagRenderIntervalSumMs = 0.0;
        diagRenderIntervalMaxMs = 0.0;
        diagRenderStallsGe500 = 0;
        diagLateFrames = 0;
        secLateFrames = 0;
        secJitterSumMs = 0.0;
        secJitterCount = 0;
        secQueueAgeSumMs = 0.0;
        secQueueAgeCount = 0;
        activeTransportIsUdp = false;
        activeTransportGen++;
        diagHasFrameRenderedCb = false;
        diagLastHwRenderNs = 0L;
        diagQueueAgeMaxMs = 0.0;
        diagQueueAgeSumMs = 0.0;
        diagQueueAgeCount = 0L;
        diagQueueAgeHist.reset();
        diagFrameIntHist.reset();
        diagRenderIntHist.reset();
        diagSecFramesCounter = 0;
        diagChunkSeq = 0;
        diagLastChunkFlushMs = System.currentTimeMillis();
        diagChunkPending.clear();
        byte[] rb = new byte[6];
        rng.nextBytes(rb);
        StringBuilder rsb = new StringBuilder("run_");
        for (byte b : rb) rsb.append(String.format(Locale.US, "%02x", b & 0xFF));
        diagRunId = rsb.toString();
        diagAttemptId = "att_" + String.format(Locale.US, "%04x", rng.nextInt(0x10000));
        diagClockOffsetMs = 0.0;
        diagClockBestRttMs = 99999.0;
        diagClockSyncSamples = 0L;
        diagLastPktArrivalNs = 0L;
        secPktMaxGapMs = 0.0;
        secDecMaxGapMs = 0.0;
        secRenderMaxGapMs = 0.0;
        secSkipped = 0;
        secFreezes = 0;
        diagTimeline.clear();
        diagReleasedSinceVsync.set(false);
        diagAnomalies.clear();
    }

    private void requestHostKeyframe() {
        try {
            JSONObject kf = new JSONObject();
            kf.put("type", "req_kf");
            sendJson(kf);
        } catch (Exception ignored) {}
    }

    private static double extractAnomalySeverityMs(String entry) {
        if (entry == null) return 0.0;
        try {
            int msIdx = entry.lastIndexOf("ms");
            if (msIdx > 0) {
                int s = msIdx - 1;
                while (s >= 0 && (Character.isDigit(entry.charAt(s)) || entry.charAt(s) == '.')) s--;
                String num = entry.substring(s + 1, msIdx);
                if (!num.isEmpty()) return Double.parseDouble(num);
            }
        } catch (Exception ignored) {}
        return 0.0;
    }

    private void recordDiagAnomaly(String msg) {
        if (msg == null || msg.isEmpty()) return;
        double sec = diagStartMs > 0 ? ((System.currentTimeMillis() - diagStartMs) / 1000.0) : 0.0;
        String formatted = String.format(Locale.US, "[+%.1fs] %s", sec, msg);
        synchronized (diagAnomalies) {
            diagAnomaliesTotal++;
            if (diagAnomalies.size() < 30) {
                diagAnomalies.add(formatted);
            } else {
                // Keep the most severe freezes instead of dropping everything after the first N events
                diagAnomaliesOmitted++;
                double newSev = extractAnomalySeverityMs(formatted);
                int worstIdx = -1;
                double minSev = newSev;
                for (int i = 0; i < diagAnomalies.size(); i++) {
                    double curSev = extractAnomalySeverityMs(diagAnomalies.get(i));
                    if (curSev < minSev) {
                        minSev = curSev;
                        worstIdx = i;
                    }
                }
                if (worstIdx >= 0) {
                    diagAnomalies.remove(worstIdx);
                    diagAnomalies.add(formatted);
                }
            }
        }
    }

    private void updateDiagOverlayUi() {
        if (diagOverlayView == null) return;
        if (!diagOverlayVisible) {
            diagOverlayView.setVisibility(View.GONE);
            return;
        }
        long fc = diagFrames;
        double avgInt = fc > 0 ? (diagIntervalSumMs / fc) : 0.0;
        double jit = fc > 0 ? (diagJitterSumMs / fc) : 0.0;
        double rtt = diagInputRttCount > 0 ? (diagInputRttSumMs / diagInputRttCount) : 0.0;
        String link = p2pActive ? "⚡ P2P UDP" : (activeStreamIsLan ? "LAN" : "WAN");
        String txt = String.format(Locale.US,
            "%s · %s · %dx%d\n%d/%d FPS · Int %.1fms (max %.0fms)\nJitter %.1fms · Freezes %d · Input %.1fms",
            link, diagBackend.isEmpty() ? activeCodec.toUpperCase(Locale.US) : diagBackend,
            videoWidth, videoHeight, diagLastFps, currentFps, avgInt, diagIntervalMaxMs, jit, diagFreezes, rtt);
        diagOverlayView.setText(txt);
        diagOverlayView.setVisibility(View.VISIBLE);
    }

    private JSONObject buildSessionReportJson() {
        JSONObject root = new JSONObject();
        try {
            long start = diagStartMs > 0 ? diagStartMs : System.currentTimeMillis();
            double durSec = Math.max(0.1, (System.currentTimeMillis() - start) / 1000.0);
            int iw = "720".equals(currentQuality) ? 1280 : ("900".equals(currentQuality) ? 1600 : ("360".equals(currentQuality) ? 640 : 1920));
            int ih = "720".equals(currentQuality) ? 720 : ("900".equals(currentQuality) ? 900 : ("360".equals(currentQuality) ? 360 : 1080));
            String tMode = (directTouchMode && hostTouchscreen) ? "windows-touch"
                : (singleFingerScrollMode ? "scroll" : "drag");
            long fc = diagFrames;
            double avgFps = fc / durSec;
            double avgInt = fc > 0 ? (diagIntervalSumMs / fc) : 0.0;
            double jit = fc > 0 ? (diagJitterSumMs / fc) : 0.0;
            double rttAvg = diagInputRttCount > 0 ? (diagInputRttSumMs / diagInputRttCount) : 0.0;

            root.put("schema_version", 3);
            root.put("run_id", diagRunId);
            root.put("attempt_id", diagAttemptId);
            root.put("session_id", (streamSessionId != null && !streamSessionId.isEmpty()) ? streamSessionId : diagRunId);
            root.put("sampling_mode", "1s_independent_timer");
            root.put("source", "android");
            root.put("device_name", Build.MANUFACTURER + " " + Build.MODEL);
            root.put("duration_sec", Math.round(durSec * 10.0) / 10.0);
            root.put("outcome", fc == 0 ? "failed" : "completed");

            JSONObject intended = new JSONObject();
            intended.put("target", currentTarget);
            if ("vm:gaming".equals(currentTarget)) intended.put("guest_target", "monitor:0");
            intended.put("quality", currentQuality);
            intended.put("width", iw);
            intended.put("height", ih);
            intended.put("fps", currentFps);
            intended.put("codec", preferredCodec);
            intended.put("touch_mode", tMode);
            root.put("intended", intended);

            JSONObject actual = new JSONObject();
            String resolvedTransport = p2pActive ? p2pTransportLabel : (activeStreamIsLan ? "ws-lan" : "ws-cloudflare");
            actual.put("transport", resolvedTransport);
            actual.put("route_mode", currentRouteMode);
            UdpP2pClient p2pSnap = p2pClient;
            if (p2pSnap != null) {
                JSONObject rtts = p2pSnap.getCandidateRttsJson();
                if (rtts.length() > 0) actual.put("route_candidates_ms", rtts);
            }
            actual.put("link", activeStreamIsLan ? "lan" : "wan");
            actual.put("width", videoWidth);
            actual.put("height", videoHeight);
            actual.put("fps_avg", Math.round(avgFps * 10.0) / 10.0);
            actual.put("fps_last", diagLastFps);
            actual.put("codec", activeCodec);
            actual.put("backend", diagBackend);
            actual.put("frames", fc);
            actual.put("frame_interval_avg_ms", Math.round(avgInt * 100.0) / 100.0);
            actual.put("frame_interval_max_ms", Math.round(diagIntervalMaxMs * 10.0) / 10.0);
            actual.put("jitter_avg_ms", Math.round(jit * 100.0) / 100.0);
            actual.put("freezes", diagFreezes);
            double renderAvg = diagRenderFrames > 0 ? (diagRenderIntervalSumMs / diagRenderFrames) : 0.0;
            actual.put("render_interval_avg_ms", Math.round(renderAvg * 100.0) / 100.0);
            actual.put("render_interval_max_ms", Math.round(diagRenderIntervalMaxMs * 10.0) / 10.0);
            actual.put("render_stalls_ge_500ms", diagRenderStallsGe500);
            actual.put("late_frames", diagLateFrames);
            actual.put("timing_source", diagHasFrameRenderedCb ? "mediacodec_on_frame_rendered" : "legacy_release_vsync_proxy");
            actual.put("display_refresh_hz", Math.round(diagDisplayRefreshHz * 10.0) / 10.0);
            double qAgeAvg = diagQueueAgeCount > 0 ? (diagQueueAgeSumMs / diagQueueAgeCount) : 0.0;
            actual.put("queue_age_mean_ms", Math.round(qAgeAvg * 100.0) / 100.0);
            actual.put("queue_age_samples", diagQueueAgeCount);
            actual.put("queue_age_p95_ms", Math.round(diagQueueAgeHist.percentile(95.0) * 100.0) / 100.0);
            actual.put("queue_age_max_ms", Math.round(diagQueueAgeMaxMs * 100.0) / 100.0);
            JSONObject histsObj = new JSONObject();
            histsObj.put("queue_age", diagQueueAgeHist.toSummaryJson());
            histsObj.put("frame_interval", diagFrameIntHist.toSummaryJson());
            histsObj.put("render_interval", diagRenderIntHist.toSummaryJson());
            root.put("histograms", histsObj);
            if (diagClockSyncSamples > 0L && diagClockBestRttMs < 5000.0) {
                JSONObject cs = new JSONObject();
                double uncMs = Math.max(0.5, diagClockBestRttMs * 0.5);
                cs.put("offset_ms", Math.round(diagClockOffsetMs * 100.0) / 100.0);
                cs.put("rtt_ms", Math.round(diagClockBestRttMs * 100.0) / 100.0);
                cs.put("uncertainty_ms", Math.round(uncMs * 100.0) / 100.0);
                cs.put("clock_basis", "monotonic_uptime_delta");
                cs.put("samples", diagClockSyncSamples);
                root.put("clock_sync", cs);
            }
            actual.put("queue_overflows", diagQueueOverflows);
            actual.put("decoder_timeouts", diagDecoderTimeouts);
            actual.put("frames_skipped", diagFramesSkipped);
            actual.put("recovery_count", diagRecoveryCount);
            actual.put("recovery_max_ms", Math.round(diagRecoveryMaxMs * 10.0) / 10.0);
            actual.put("input_ack_avg_ms", Math.round(rttAvg * 10.0) / 10.0);
            actual.put("input_ack_max_ms", Math.round(diagInputRttMaxMs * 10.0) / 10.0);
            actual.put("input_ack_discarded", diagInputRttDiscarded);
            actual.put("input_ack_discarded_max_ms", Math.round(diagInputRttDiscardedMaxMs * 10.0) / 10.0);
            actual.put("input_pings_sent", diagInputPingsSent);
            actual.put("input_pongs_received", diagInputPongsRecv);
            actual.put("coalesced_moves", diagCoalescedMoves);
            root.put("actual", actual);

            JSONArray tlArr = new JSONArray();
            synchronized (diagTimeline) {
                for (JSONObject item : diagTimeline) tlArr.put(item);
            }
            root.put("client_timeline", tlArr);

            JSONArray anom = new JSONArray();
            synchronized (diagAnomalies) {
                for (String s : diagAnomalies) anom.put(s);
            }
            root.put("anomalies", anom);
            root.put("anomalies_total", diagAnomaliesTotal);
            root.put("anomalies_omitted", diagAnomaliesOmitted);
        } catch (Exception ignored) {}
        return root;
    }

    private void flushTelemetryChunkAsync() {
        final java.util.List<JSONObject> batch;
        synchronized (diagChunkPending) {
            if (diagChunkPending.isEmpty()) return;
            batch = new java.util.ArrayList<>(diagChunkPending);
            diagChunkPending.clear();
        }
        final int seq = ++diagChunkSeq;
        final String rid = !diagRunId.isEmpty() ? diagRunId : (streamSessionId != null ? streamSessionId : "");
        final String att = diagAttemptId;
        final String tgt = currentTarget;
        new Thread(() -> {
            try {
                JSONObject body = new JSONObject();
                body.put("run_id", rid);
                body.put("source", "android");
                body.put("attempt_id", att);
                body.put("seq", seq);
                JSONObject data = new JSONObject();
                data.put("target", tgt);
                JSONArray arr = new JSONArray();
                for (JSONObject item : batch) arr.put(item);
                data.put("client_timeline", arr);
                body.put("data", data);
                FarmBotApi.postJson(NativeConsoleActivity.this, "/api/session-reports/chunk", body);
            } catch (Exception ignored) {}
        }, "FarmBot6-ChunkFlush").start();
    }

    private java.io.File getPendingReportsDir() {
        java.io.File d = new java.io.File(getFilesDir(), "pending_reports");
        if (!d.exists()) d.mkdirs();
        return d;
    }

    private void retryPendingReportsAsync() {
        new Thread(() -> {
            java.io.File[] files = getPendingReportsDir().listFiles();
            if (files == null || files.length == 0) return;
            for (java.io.File f : files) {
                if (!f.isFile() || !f.getName().endsWith(".json")) continue;
                try {
                    byte[] raw = new byte[(int) Math.min(f.length(), 1024 * 1024)];
                    try (java.io.FileInputStream fis = new java.io.FileInputStream(f)) {
                        int n = fis.read(raw);
                        if (n <= 0) continue;
                        JSONObject payload = new JSONObject(new String(raw, 0, n, StandardCharsets.UTF_8));
                        JSONObject res = FarmBotApi.postJson(NativeConsoleActivity.this, "/api/session-report", payload);
                        if (res != null && res.optBoolean("ok", false)) {
                            f.delete();
                        }
                    }
                } catch (Exception ignored) {}
            }
        }, "FarmBot6-PendingReportRetry").start();
    }

    private void exportSessionReport(boolean copyAndToast) {
        if (diagStartMs <= 0L) return;
        double durSec = (System.currentTimeMillis() - diagStartMs) / 1000.0;
        // Retain failed/0-frame/anomaly attempts even under 3 seconds; skip only healthy <3s peeks!
        if (!copyAndToast && durSec < 3.0 && diagFrames > 0L && diagFreezes == 0 && diagAnomaliesTotal == 0) return;
        final JSONObject payload = buildSessionReportJson();
        final String runTag = !diagRunId.isEmpty() ? diagRunId : String.valueOf(System.currentTimeMillis());
        new Thread(() -> {
            // Persist locally BEFORE POST; delete only after durable server storage ack!
            java.io.File pendingFile = new java.io.File(getPendingReportsDir(), "rep_" + runTag + ".json");
            try (java.io.FileOutputStream fos = new java.io.FileOutputStream(pendingFile)) {
                fos.write(payload.toString().getBytes(StandardCharsets.UTF_8));
                fos.flush();
            } catch (Exception ignored) {}

            String reportText = "";
            String savedFile = "";
            String uploadStatus = "pending";
            long[] backoffs = new long[]{0L, 1200L, 3000L};
            for (int attempt = 0; attempt < backoffs.length; attempt++) {
                if (backoffs[attempt] > 0L) {
                    try { Thread.sleep(backoffs[attempt]); } catch (InterruptedException ignored) { break; }
                }
                try {
                    JSONObject res = FarmBotApi.postJson(NativeConsoleActivity.this, "/api/session-report", payload);
                    if (res != null && res.optBoolean("ok", false)) {
                        reportText = res.optString("text", "");
                        savedFile = res.optString("file", "");
                        uploadStatus = res.optString("upload_status", "saved");
                        pendingFile.delete();
                        break;
                    } else {
                        uploadStatus = "failed";
                    }
                } catch (Exception e) {
                    uploadStatus = "pending";
                }
            }
            if (reportText.isEmpty()) {
                reportText = payload.toString();
            }
            if (copyAndToast) {
                final String finalTxt = reportText;
                final String finalFile = savedFile;
                final String finalStatus = uploadStatus;
                uiHandler.post(() -> {
                    try {
                        android.content.ClipboardManager cm =
                            (android.content.ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
                        if (cm != null) {
                            cm.setPrimaryClip(android.content.ClipData.newPlainText("FarmBot5 Session Report", finalTxt));
                        }
                    } catch (Exception ignored) {}
                    String toastMsg = !finalFile.isEmpty()
                        ? ("Report " + finalStatus + " (" + finalFile + ") & copied!")
                        : ("Report " + finalStatus + " (saved locally for retry) & copied!");
                    Toast.makeText(NativeConsoleActivity.this, toastMsg, Toast.LENGTH_LONG).show();
                });
            }
        }, "FarmBot6-SessionReport").start();
    }

    private void triggerPastePhoneToPc() {
        try {
            android.content.ClipboardManager cm = (android.content.ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
            if (cm == null || !cm.hasPrimaryClip() || cm.getPrimaryClip() == null || cm.getPrimaryClip().getItemCount() == 0) {
                Toast.makeText(this, "Phone clipboard is empty", Toast.LENGTH_SHORT).show();
                return;
            }
            CharSequence cs = cm.getPrimaryClip().getItemAt(0).coerceToText(this);
            String txt = cs != null ? cs.toString() : "";
            if (txt.isEmpty()) {
                Toast.makeText(this, "Phone clipboard has no text", Toast.LENGTH_SHORT).show();
                return;
            }
            JSONObject j = new JSONObject();
            j.put("type", "paste_text");
            j.put("text", txt);
            j.put("paste", true);
            sendJson(j);
            Toast.makeText(this, "Pasted " + txt.length() + " chars to PC!", Toast.LENGTH_SHORT).show();
        } catch (Exception e) {
            Toast.makeText(this, "Paste failed: " + e.getMessage(), Toast.LENGTH_SHORT).show();
        }
    }

    private void acquireLowLatencyWifiLock() {
        try {
            if (lowLatencyWifiLock == null) {
                android.net.wifi.WifiManager wm =
                    (android.net.wifi.WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
                if (wm != null) {
                    int mode = (Build.VERSION.SDK_INT >= 29)
                        ? android.net.wifi.WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                        : android.net.wifi.WifiManager.WIFI_MODE_FULL_HIGH_PERF;
                    lowLatencyWifiLock = wm.createWifiLock(mode, "FarmBot6:LowLatencyStream");
                    lowLatencyWifiLock.setReferenceCounted(false);
                }
            }
            if (lowLatencyWifiLock != null && !lowLatencyWifiLock.isHeld()) {
                lowLatencyWifiLock.acquire();
            }
        } catch (Exception ignored) {}
    }

    private void releaseLowLatencyWifiLock() {
        try {
            if (lowLatencyWifiLock != null && lowLatencyWifiLock.isHeld()) {
                lowLatencyWifiLock.release();
            }
        } catch (Exception ignored) {}
    }

    private void stopStream() {
        releaseLowLatencyWifiLock();
        cancelDirectTouch();
        if (altHeld) {
            altHeld = false;
            try {
                JSONObject j = new JSONObject();
                j.put("type", "mod");
                j.put("key", "alt");
                j.put("down", false);
                byte[] b = j.toString().getBytes(StandardCharsets.UTF_8);
                // Flush synchronously before socket close so Alt never sticks on Windows!
                new Thread(() -> writeWsFrameNow(0x1, b)).start();
                try { Thread.sleep(25); } catch (InterruptedException ignored) {}
            } catch (Exception ignored) {}
        }
        stopVsyncTracker();
        uiHandler.removeCallbacks(diagPingTask);
        uiHandler.removeCallbacks(diagSecSamplerTask);
        if (running && diagStartMs > 0L) {
            exportSessionReport(false);
        }
        running = false;
        sessionGen++;
        stopP2pClient();
        stopControlChannel();
        Socket s = activeSocket;
        activeSocket = null;
        activeOut = null;
        synchronized (outboundLock) {
            outboundQueue.clear();
        }
        if (s != null) {
            try { s.close(); } catch (Exception ignored) {}
        }
    }

    private void resetTransportToWebSocket() {
        synchronized (transportHandoverLock) {
            activeTransportGen++;
            activeTransportIsUdp = false;
            p2pActive = false;
            p2pPeerDesc = "";
        }
    }

    private void stopP2pClient() {
        resetTransportToWebSocket();
        UdpP2pClient c = p2pClient;
        p2pClient = null;
        if (c != null) {
            try { c.close(); } catch (Exception ignored) {}
        }
    }

    private void stopControlChannel() {
        controlGen++;
        Socket cs = controlSocket;
        controlSocket = null;
        controlOut = null;
        if (cs != null) {
            try { cs.close(); } catch (Exception ignored) {}
        }
    }

    private void startControlChannel() {
        stopControlChannel();
        final int myCGen = ++controlGen;
        new Thread(() -> runControlStreamLoop(myCGen), "FarmBot6-ControlWS").start();
    }

    private void runControlStreamLoop(int myCGen) {
        String primaryBase = FarmBotApi.getCleanBaseUrl(this);
        String cookie = FarmBotApi.getCookie(this);
        if (primaryBase.isEmpty() || !cookie.contains("fb_session=")) return;
        while (running && myCGen == controlGen) {
            Socket csock = null;
            String ctrlBase = "";
            try {
                String base = resolveFastStreamBase(primaryBase);
                ctrlBase = base;
                Uri u = Uri.parse(base);
                boolean tls = "https".equalsIgnoreCase(u.getScheme());
                String host = u.getHost();
                int port = u.getPort();
                if (port <= 0) port = tls ? 443 : 80;
                String wsPath = "/ws/stream?mode=control&target=" + URLEncoder.encode(currentTarget, "UTF-8")
                    + (gamingMode ? "&gaming=1" : "");
                if (tls) {
                    SSLSocketFactory sf = (SSLSocketFactory) SSLSocketFactory.getDefault();
                    Socket transport = new Socket();
                    transport.connect(new InetSocketAddress(host, port), 8000);
                    csock = transport;
                    SSLSocket ss = (SSLSocket) sf.createSocket(transport, host, port, true);
                    javax.net.ssl.SSLParameters params = ss.getSSLParameters();
                    params.setEndpointIdentificationAlgorithm("HTTPS");
                    ss.setSSLParameters(params);
                    ss.setTcpNoDelay(true);
                    ss.setSoTimeout(25000);
                    ss.startHandshake();
                    csock = ss;
                } else {
                    csock = new Socket();
                    csock.connect(new InetSocketAddress(host, port), 8000);
                    csock.setTcpNoDelay(true);
                    csock.setSoTimeout(25000);
                }
                controlSocket = csock;
                OutputStream cout = csock.getOutputStream();
                BufferedInputStream cin = new BufferedInputStream(csock.getInputStream(), 16384);

                byte[] keyBytes = new byte[16];
                rng.nextBytes(keyBytes);
                String wsKey = Base64.encodeToString(keyBytes, Base64.NO_WRAP);
                String hostHeader = (port == 80 || port == 443) ? host : (host + ":" + port);
                String req = "GET " + wsPath + " HTTP/1.1\r\n"
                    + "Host: " + hostHeader + "\r\n"
                    + "Upgrade: websocket\r\n"
                    + "Connection: Upgrade\r\n"
                    + "Sec-WebSocket-Key: " + wsKey + "\r\n"
                    + "Sec-WebSocket-Version: 13\r\n"
                    + "Origin: " + base + "\r\n"
                    + "Cookie: " + cookie + "\r\n\r\n";
                cout.write(req.getBytes(StandardCharsets.US_ASCII));
                cout.flush();
                String statusLine = readAsciiLine(cin);
                if (statusLine == null || !statusLine.contains("101")) throw new IOException("Control WS failed");
                while (true) {
                    String hdr = readAsciiLine(cin);
                    if (hdr == null || hdr.isEmpty()) break;
                }
                controlOut = cout;
                while (running && myCGen == controlGen) {
                    WsFrame frame = readWsFrame(cin);
                    if (frame == null || frame.opcode == 0x8) break;
                    if (frame.opcode == 0x9) {
                        writeWsFrameTo(cout, controlSendLock, 0xA, frame.data != null ? frame.data : new byte[0]);
                        continue;
                    }
                    if (frame.opcode == 0x1 && frame.data != null) {
                        try {
                            JSONObject j = new JSONObject(new String(frame.data, StandardCharsets.UTF_8));
                            handleControlMessageJson(j);
                        } catch (Exception ignored) {}
                    }
                }
            } catch (Exception ignored) {
                if (isPrivateLanUrl(ctrlBase)) {
                    markLanEndpointBad(ctrlBase);
                }
            } finally {
                if (controlSocket == csock) {
                    controlSocket = null;
                    controlOut = null;
                }
                if (csock != null) { try { csock.close(); } catch (Exception ignored) {} }
            }
            if (running && myCGen == controlGen) {
                try { Thread.sleep(600); } catch (InterruptedException ignored) {}
            }
        }
    }

    private void handleControlMessageJson(JSONObject j) {
        if (j == null) return;
        String t = j.optString("type", "");
        if ("room_pong".equals(t)) {
            double sentMs = j.optDouble("t", 0.0);
            if (sentMs > 0.0) {
                double t3Ms = System.nanoTime() / 1_000_000.0;
                double rtt = Math.max(0.0, t3Ms - sentMs);
                diagInputPongsRecv++;
                if (rtt < 5000.0) {
                    diagLastInputRttMs = rtt;
                    lastAckAtMs = android.os.SystemClock.elapsedRealtime();
                    diagInputRttSumMs += rtt;
                    diagInputRttCount += 1;
                    if (rtt > diagInputRttMaxMs) diagInputRttMaxMs = rtt;
                    // R2: 4-timestamp NTP clock offset & uncertainty estimate with sub-ms precision!
                    double t1Ms = j.optDouble("t1", 0.0);
                    double t2Ms = j.optDouble("t2", 0.0);
                    if (t1Ms > 0.0 && t2Ms > 0.0) {
                        double ntpRtt = Math.max(0.0, (t3Ms - sentMs) - (t2Ms - t1Ms));
                        double ntpOff = ((t1Ms - sentMs) + (t2Ms - t3Ms)) * 0.5;
                        diagClockSyncSamples++;
                        if (ntpRtt <= diagClockBestRttMs) {
                            diagClockBestRttMs = ntpRtt;
                            diagClockOffsetMs = ntpOff;
                        }
                    }
                } else {
                    diagInputRttDiscarded++;
                    if (rtt > diagInputRttDiscardedMaxMs) diagInputRttDiscardedMaxMs = rtt;
                }
            }
        } else if ("rumble".equals(t)) {
            triggerPhoneRumble(j.optInt("large", 0), j.optInt("small", 0));
        } else if ("open_keyboard".equals(t)) {
            if (!gamingMode) uiHandler.post(() -> showKeyboardBar());
        } else if ("gaming_room_update".equals(t) || "gaming_room_start".equals(t)) {
            if (j.optJSONObject("room") != null) loadSessionPermissions();
        } else if ("gaming_room_ended".equals(t) && gamingMode && !isAdminUser) {
            uiHandler.post(() -> {
                Toast.makeText(NativeConsoleActivity.this, "Host ended the Gaming Room", Toast.LENGTH_LONG).show();
                finish();
            });
        }
    }

    private void restartStream() {
        stopStream();
        if (activeSurface == null) return;
        acquireLowLatencyWifiLock();
        resetSessionDiag();
        retryPendingReportsAsync();
        startVsyncTracker();
        uiHandler.postDelayed(diagPingTask, 1500L);
        uiHandler.postDelayed(diagSecSamplerTask, 1000L);
        final int myGen = ++sessionGen;
        running = true;
        startControlChannel();
        new Thread(() -> runNativeStreamLoop(myGen), "FarmBot6-NativeH264").start();
        if (audioEnabled && isPcOrVmTarget(currentTarget)) {
            restartAudio();
        } else {
            stopAudio();
        }
    }

    private void stopAudio() {
        audioRunning = false;
        audioGen++;
        Socket s = audioSocket;
        audioSocket = null;
        if (s != null) {
            try { s.close(); } catch (Exception ignored) {}
        }
    }

    private void restartAudio() {
        stopAudio();
        if (!audioEnabled || !isPcOrVmTarget(currentTarget)) return;
        final int myAGen = ++audioGen;
        audioRunning = true;
        new Thread(() -> runAudioStreamLoop(myAGen), "FarmBot6-Audio").start();
    }

    private static boolean isPrivateLanUrl(String url) {
        if (url == null || url.isEmpty()) return false;
        try {
            String h = Uri.parse(url).getHost();
            if (h == null) return false;
            return h.startsWith("192.168.") || h.startsWith("10.")
                || h.matches("^172\\.(1[6-9]|2[0-9]|3[01])\\..*")
                || "127.0.0.1".equals(h);
        } catch (Exception ignored) {
            return false;
        }
    }

    private void markLanEndpointBad(String base) {
        if (base != null && !base.isEmpty() && isPrivateLanUrl(base)) {
            badLanUntilMs.put(base, System.currentTimeMillis() + 60_000L);
        }
        resolvedLanBase = "";
        resolvedLanCheckedMs = 0L;
        activeStreamIsLan = false;
        FarmBotApi.setActiveLanBase("");
    }

    private String resolveFastStreamBase(String primaryBase) {
        if (primaryBase == null || primaryBase.isEmpty()) return "";
        long now = System.currentTimeMillis();
        if (isPrivateLanUrl(primaryBase)) {
            Long primBadUntil = badLanUntilMs.get(primaryBase);
            if (primBadUntil == null || now >= primBadUntil) {
                return primaryBase;
            }
            // Old LAN IP died (Wi-Fi/hotspot switched!): rediscover new LAN IP in 1ms, else fall back to live Cloudflare URL!
            String discovered = FarmBotApi.discoverLanHost(this);
            if (discovered != null && !discovered.isEmpty()) {
                Long dBad = badLanUntilMs.get(discovered);
                if (dBad == null || now >= dBad) {
                    resolvedLanBase = discovered;
                    resolvedLanCheckedMs = System.currentTimeMillis();
                    FarmBotApi.setActiveLanBase(discovered);
                    return discovered;
                }
            }
            String wanFresh = FarmBotApi.resolveLatestUrl(this);
            if (wanFresh != null && !wanFresh.isEmpty() && !wanFresh.equalsIgnoreCase(primaryBase)) {
                resolvedLanBase = "";
                resolvedLanCheckedMs = System.currentTimeMillis();
                return wanFresh;
            }
            return primaryBase;
        }
        String cached = resolvedLanBase;
        if (!cached.isEmpty() && (now - resolvedLanCheckedMs) < 25000L) {
            Long badUntil = badLanUntilMs.get(cached);
            if (badUntil == null || now >= badUntil) {
                return cached;
            }
            resolvedLanBase = "";
        }
        java.util.List<String> cands = lanCandidateUrls;
        if (cands != null && !cands.isEmpty()) {
            for (String cand : cands) {
                if (cand == null || cand.isEmpty()) continue;
                Long badUntil = badLanUntilMs.get(cand);
                if (badUntil != null && now < badUntil) continue;
                try {
                    Uri cu = Uri.parse(cand);
                    String ch = cu.getHost();
                    int cp = cu.getPort();
                    if (ch == null || ch.isEmpty()) continue;
                    if (cp <= 0) cp = 8765;
                    try (Socket probe = new Socket()) {
                        probe.connect(new InetSocketAddress(ch, cp), 500);
                    }
                    // Strictly verify FarmBot host identity (zero cookies sent!) before ever using this LAN IP
                    if (!FarmBotApi.verifySamePcHost(this, cand)) {
                        badLanUntilMs.put(cand, System.currentTimeMillis() + 60_000L);
                        continue;
                    }
                    resolvedLanBase = cand;
                    resolvedLanCheckedMs = System.currentTimeMillis();
                    FarmBotApi.setActiveLanBase(cand);
                    return cand;
                } catch (Exception ignored) {}
            }
        }
        if ((now - lastLanDiscoverAttemptMs) >= 12_000L) {
            lastLanDiscoverAttemptMs = now;
            String discovered = FarmBotApi.discoverLanHost(this);
            if (discovered != null && !discovered.isEmpty()) {
                Long dBad = badLanUntilMs.get(discovered);
                if (dBad == null || now >= dBad) {
                    resolvedLanBase = discovered;
                    resolvedLanCheckedMs = System.currentTimeMillis();
                    FarmBotApi.setActiveLanBase(discovered);
                    return discovered;
                }
            }
        }
        resolvedLanBase = "";
        resolvedLanCheckedMs = System.currentTimeMillis();
        return primaryBase;
    }

    private void runAudioStreamLoop(int myAGen) {
        String primaryBase = FarmBotApi.getCleanBaseUrl(this);
        String cookie = FarmBotApi.getCookie(this);
        if (primaryBase.isEmpty() || !cookie.contains("fb_session=")) return;

        while (audioRunning && myAGen == audioGen && audioEnabled) {
            Socket sock = null;
            MediaCodec acodec = null;
            AudioTrack track = null;
            Thread drain = null;
            final java.util.concurrent.atomic.AtomicBoolean alive = new java.util.concurrent.atomic.AtomicBoolean(true);
            String audioBase = "";
            try {
                String base = resolveFastStreamBase(primaryBase);
                audioBase = base;
                final boolean audioIsLan = isPrivateLanUrl(base);
                Uri u = Uri.parse(base);
                boolean tls = "https".equalsIgnoreCase(u.getScheme());
                String host = u.getHost();
                int port = u.getPort();
                if (port <= 0) port = tls ? 443 : 80;
                if (tls) {
                    SSLSocketFactory sf = (SSLSocketFactory) SSLSocketFactory.getDefault();
                    Socket transport = new Socket();
                    transport.connect(new InetSocketAddress(host, port), 8000);
                    sock = transport;
                    SSLSocket ss = (SSLSocket) sf.createSocket(transport, host, port, true);
                    javax.net.ssl.SSLParameters params = ss.getSSLParameters();
                    params.setEndpointIdentificationAlgorithm("HTTPS");
                    ss.setSSLParameters(params);
                    ss.setTcpNoDelay(true);
                    int audioSoTimeout = "vm:gaming".equals(currentTarget) ? 45000 : 25000;
                    ss.setSoTimeout(audioSoTimeout);
                    ss.startHandshake();
                    sock = ss;
                } else {
                    sock = new Socket();
                    sock.connect(new InetSocketAddress(host, port), 8000);
                    sock.setTcpNoDelay(true);
                    sock.setSoTimeout("vm:gaming".equals(currentTarget) ? 45000 : 25000);
                }
                audioSocket = sock;
                OutputStream out = sock.getOutputStream();
                BufferedInputStream in = new BufferedInputStream(sock.getInputStream(), 32768);

                byte[] keyBytes = new byte[16];
                rng.nextBytes(keyBytes);
                String wsKey = Base64.encodeToString(keyBytes, Base64.NO_WRAP);
                String hostHeader = (port == 80 || port == 443) ? host : (host + ":" + port);
                int reqAudioBitrate = audioIsLan ? 128 : 96;
                String req = "GET /ws/audio?bitrate=" + reqAudioBitrate + "&target=" + Uri.encode(currentTarget) + " HTTP/1.1\r\n"
                    + "Host: " + hostHeader + "\r\n"
                    + "Upgrade: websocket\r\n"
                    + "Connection: Upgrade\r\n"
                    + "Sec-WebSocket-Key: " + wsKey + "\r\n"
                    + "Sec-WebSocket-Version: 13\r\n"
                    + "Origin: " + base + "\r\n"
                    + "Cookie: " + cookie + "\r\n\r\n";
                out.write(req.getBytes(StandardCharsets.US_ASCII));
                out.flush();

                String statusLine = readAsciiLine(in);
                if (statusLine == null || !statusLine.contains("101")) throw new IOException("Audio WS failed");
                while (true) {
                    String hdr = readAsciiLine(in);
                    if (hdr == null || hdr.isEmpty()) break;
                }

                // Configure hardware AAC-LC decoder (48 kHz Stereo ADTS) -> Adaptive LAN/Mobile-Data AudioTrack
                MediaFormat afmt = MediaFormat.createAudioFormat("audio/mp4a-latm", 48000, 2);
                afmt.setInteger(MediaFormat.KEY_IS_ADTS, 1);
                afmt.setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC);
                afmt.setByteBuffer("csd-0", ByteBuffer.wrap(new byte[]{0x11, (byte) 0x90}));
                acodec = MediaCodec.createDecoderByType("audio/mp4a-latm");
                acodec.configure(afmt, null, null, 0);
                acodec.start();

                int minBuf = AudioTrack.getMinBufferSize(48000, AudioFormat.CHANNEL_OUT_STEREO, AudioFormat.ENCODING_PCM_16BIT);
                // LAN: ultra-low-latency 21ms buffer. Mobile data/WAN: 256ms anti-chop jitter cushion!
                int audioBuf = audioIsLan ? Math.max(minBuf, 4096) : Math.max(minBuf * 4, 49152);
                AudioTrack.Builder tb = new AudioTrack.Builder()
                    .setAudioAttributes(new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_GAME)
                        .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                        .build())
                    .setAudioFormat(new AudioFormat.Builder()
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setSampleRate(48000)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_STEREO)
                        .build())
                    .setBufferSizeInBytes(audioBuf)
                    .setTransferMode(AudioTrack.MODE_STREAM);
                if (Build.VERSION.SDK_INT >= 26 && audioIsLan) {
                    tb.setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY);
                }
                track = tb.build();
                if (audioIsLan) {
                    track.play();
                }

                final MediaCodec dec = acodec;
                final AudioTrack trk = track;
                drain = new Thread(() -> {
                    MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                    byte[] pcmTmp = new byte[8192];
                    boolean started = audioIsLan;
                    int prebufFrames = 0;
                    while (alive.get() && audioRunning && myAGen == audioGen) {
                        try {
                            int outIdx = dec.dequeueOutputBuffer(info, 20000);
                            if (outIdx >= 0) {
                                ByteBuffer ob = dec.getOutputBuffer(outIdx);
                                if (ob != null && info.size > 0) {
                                    if (pcmTmp.length < info.size) pcmTmp = new byte[info.size];
                                    ob.position(info.offset);
                                    ob.get(pcmTmp, 0, info.size);
                                    trk.write(pcmTmp, 0, info.size);
                                    if (!started) {
                                        prebufFrames++;
                                        // Prime ~85ms (4 AAC frames) before starting playback on mobile data
                                        if (prebufFrames >= 4) {
                                            trk.play();
                                            started = true;
                                        }
                                    }
                                }
                                dec.releaseOutputBuffer(outIdx, false);
                            }
                        } catch (Exception e) {
                            break;
                        }
                    }
                }, "FarmBot6-AudioOut");
                drain.start();

                long ptsUs = 0L;
                boolean audioServerError = false;
                while (audioRunning && myAGen == audioGen) {
                    WsFrame frame = readWsFrame(in);
                    if (frame == null || frame.opcode == 0x8) break;
                    if (frame.opcode == 0x1 && frame.data != null) {
                        String txt = new String(frame.data, StandardCharsets.UTF_8);
                        if (txt.contains("\"type\":\"error\"") || txt.contains("\"type\": \"error\"")) {
                            audioServerError = true;
                            break;
                        }
                        continue;
                    }
                    if (frame.opcode == 0x9) {
                        // Reply to host/Cloudflare WebSocket Ping with masked Pong (0xA) so audio WS never drops!
                        byte[] pdata = frame.data != null ? frame.data : new byte[0];
                        int plen = Math.min(pdata.length, 125);
                        byte[] mask = new byte[4];
                        rng.nextBytes(mask);
                        byte[] pong = new byte[6 + plen];
                        pong[0] = (byte) 0x8A;
                        pong[1] = (byte) (0x80 | plen);
                        System.arraycopy(mask, 0, pong, 2, 4);
                        for (int i = 0; i < plen; i++) pong[6 + i] = (byte) (pdata[i] ^ mask[i & 3]);
                        out.write(pong);
                        out.flush();
                        continue;
                    }
                    if (frame.opcode == 0x2 && frame.data.length > 7) {
                        int inIdx = acodec.dequeueInputBuffer(30000);
                        if (inIdx >= 0) {
                            ByteBuffer ib = acodec.getInputBuffer(inIdx);
                            if (ib != null) {
                                ib.clear();
                                if (frame.data.length <= ib.capacity()) {
                                    ib.put(frame.data);
                                    acodec.queueInputBuffer(inIdx, 0, frame.data.length, ptsUs, 0);
                                    ptsUs += 21333L; // 1024 samples @ 48 kHz
                                } else {
                                    acodec.queueInputBuffer(inIdx, 0, 0, ptsUs, 0);
                                }
                            }
                        }
                    }
                }
                alive.set(false);
                if (audioServerError) {
                    throw new IOException("Audio server reported error");
                }
            } catch (Exception ignored) {
                alive.set(false);
                if (isPrivateLanUrl(audioBase)) {
                    markLanEndpointBad(audioBase);
                }
            } finally {
                // Stop AudioTrack + MediaCodec BEFORE joining drain so trk.write() unblocks immediately (no race!)
                if (track != null) {
                    try { track.stop(); } catch (Exception ignored) {}
                }
                if (acodec != null) {
                    try { acodec.stop(); } catch (Exception ignored) {}
                }
                if (drain != null) { try { drain.join(350); } catch (Exception ignored) {} }
                if (track != null) {
                    try { track.release(); } catch (Exception ignored) {}
                }
                if (acodec != null) {
                    try { acodec.release(); } catch (Exception ignored) {}
                }
                if (sock != null) { try { sock.close(); } catch (Exception ignored) {} }
                if (audioSocket == sock) audioSocket = null;
            }
            if (audioRunning && myAGen == audioGen) {
                try { Thread.sleep(1200); } catch (InterruptedException ignored) {}
            }
        }
    }

    private void runNativeStreamLoop(int myGen) {
        String primaryBase = FarmBotApi.getCleanBaseUrl(this);
        String cookie = FarmBotApi.getCookie(this);
        if (primaryBase.isEmpty() || !cookie.contains("fb_session=")) {
            uiHandler.post(() -> {
                Toast.makeText(this, "Not paired with PC", Toast.LENGTH_SHORT).show();
                finish();
            });
            return;
        }

        while (running && myGen == sessionGen && activeSurface != null) {
            resetTransportToWebSocket();
            Socket sock = null;
            MediaCodec codec = null;
            Thread feederThread = null;
            Thread drainThread = null;
            android.os.HandlerThread renderCbThread = null;
            final java.util.concurrent.ArrayBlockingQueue<QueuedAu> packetQueue =
                new java.util.concurrent.ArrayBlockingQueue<>(24);
            final java.util.concurrent.atomic.AtomicBoolean decoderAlive = new java.util.concurrent.atomic.AtomicBoolean(true);
            boolean usedLan = false;
            String attemptedBase = "";
            try {
                String livePrimary = FarmBotApi.getCleanBaseUrl(this);
                if (!livePrimary.isEmpty()) primaryBase = livePrimary;
                String base = resolveFastStreamBase(primaryBase);
                attemptedBase = base;
                usedLan = isPrivateLanUrl(base);
                activeStreamIsLan = usedLan;
                // Compute effective quality locally so LAN ALWAYS stays native 1920x1080 (zero resize!)
                // while WAN Gaming automatically uses crisp 900p anti-bufferbloat preset!
                final String effQuality = (gamingMode && !usedLan && !userPickedQuality
                    && "1080".equals(currentQuality))
                    ? "900" : currentQuality;
                Uri u = Uri.parse(base);
                boolean tls = "https".equalsIgnoreCase(u.getScheme());
                String host = u.getHost();
                int port = u.getPort();
                if (port <= 0) port = tls ? 443 : 80;
                String wsPath = "/ws/stream?target=" + URLEncoder.encode(currentTarget, "UTF-8")
                    + "&quality=" + URLEncoder.encode(effQuality, "UTF-8")
                    + "&fps=" + currentFps + "&codec=" + preferredCodec
                    + "&run_id=" + URLEncoder.encode(diagRunId, "UTF-8")
                    + "&attempt_id=" + URLEncoder.encode(diagAttemptId, "UTF-8")
                    + (gamingMode ? "&gaming=1" : "");

                if (tls) {
                    SSLSocketFactory sf = (SSLSocketFactory) SSLSocketFactory.getDefault();
                    Socket transport = new Socket();
                    try { transport.setReceiveBufferSize(512 * 1024); } catch (Exception ignored) {}
                    transport.connect(new InetSocketAddress(host, port), 8000);
                    sock = transport;
                    SSLSocket ss = (SSLSocket) sf.createSocket(transport, host, port, true);
                    sock = ss;
                    javax.net.ssl.SSLParameters params = ss.getSSLParameters();
                    params.setEndpointIdentificationAlgorithm("HTTPS");
                    ss.setSSLParameters(params);
                    int hsTimeout = "vm:gaming".equals(currentTarget) ? 45000 : 15000;
                    ss.setSoTimeout(hsTimeout);
                    ss.setTcpNoDelay(true);
                    ss.startHandshake();
                    sock = ss;
                } else {
                    sock = new Socket();
                    try { sock.setReceiveBufferSize(512 * 1024); } catch (Exception ignored) {}
                    sock.connect(new InetSocketAddress(host, port), usedLan ? 2500 : 8000);
                    sock.setTcpNoDelay(true);
                }
                sock.setSoTimeout("vm:gaming".equals(currentTarget) ? 45000 : 15000);
                activeSocket = sock;

                OutputStream out = sock.getOutputStream();
                activeOut = out;
                BufferedInputStream in = new BufferedInputStream(sock.getInputStream(), 131072);

                // RFC 6455 WebSocket Handshake
                byte[] keyBytes = new byte[16];
                rng.nextBytes(keyBytes);
                String wsKey = Base64.encodeToString(keyBytes, Base64.NO_WRAP);
                String hostHeader = (port == 80 || port == 443) ? host : (host + ":" + port);
                String req = "GET " + wsPath + " HTTP/1.1\r\n"
                    + "Host: " + hostHeader + "\r\n"
                    + "Upgrade: websocket\r\n"
                    + "Connection: Upgrade\r\n"
                    + "Sec-WebSocket-Key: " + wsKey + "\r\n"
                    + "Sec-WebSocket-Version: 13\r\n"
                    + "Origin: " + base + "\r\n"
                    + "Cookie: " + cookie + "\r\n\r\n";
                out.write(req.getBytes(StandardCharsets.US_ASCII));
                out.flush();

                String statusLine = readAsciiLine(in);
                if (statusLine == null || !statusLine.matches("HTTP/1\\.[01] 101(?: .*)?")) {
                    throw new IOException("WS upgrade failed: " + statusLine);
                }
                String acceptHeader = "";
                while (true) {
                    String hdr = readAsciiLine(in);
                    if (hdr == null || hdr.isEmpty()) break;
                    if (hdr.toLowerCase(Locale.US).startsWith("sec-websocket-accept:")) {
                        acceptHeader = hdr.substring(hdr.indexOf(':') + 1).trim();
                    }
                }
                String expectedAccept = Base64.encodeToString(java.security.MessageDigest.getInstance("SHA-1")
                    .digest((wsKey + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").getBytes(StandardCharsets.US_ASCII)), Base64.NO_WRAP);
                if (!expectedAccept.equals(acceptHeader)) throw new IOException("Invalid WebSocket handshake");

                // Re-sync PC audio route (mute / phone-only) right after stream connects
                if (!"both".equals(audioRouteMode)) {
                    try {
                        JSONObject ar = new JSONObject();
                        ar.put("type", "audio_route");
                        ar.put("mode", audioRouteMode);
                        sendJson(ar);
                    } catch (Exception ignored) {}
                }

                // Lazily configure hardware MediaCodec once stream_info tells us exact active codec (HEVC or H.264)
                int initW = "720".equals(effQuality) ? 1280 : ("900".equals(effQuality) ? 1600 : 1920);
                int initH = "720".equals(effQuality) ? 720 : ("900".equals(effQuality) ? 900 : 1080);
                String negotiatedCodec = preferredCodec;
                String negotiatedBackend = "";
                final java.util.concurrent.atomic.AtomicBoolean feederSeenKey =
                    new java.util.concurrent.atomic.AtomicBoolean(false);
                boolean seenKey = false;
                boolean p2pStarted = false;

                while (running && myGen == sessionGen) {
                    WsFrame frame = readWsFrame(in);
                    if (frame == null || frame.opcode == 0x8) break;
                    if (frame.opcode == 0x9) {
                        sendWsFrame(0xA, frame.data); // Pong
                        continue;
                    }
                    if (frame.opcode == 0x1) {
                        try {
                            JSONObject j = new JSONObject(new String(frame.data, StandardCharsets.UTF_8));
                            if ("open_keyboard".equals(j.optString("type"))) {
                                if (!gamingMode) uiHandler.post(() -> showKeyboardBar());
                                continue;
                            }
                            if ("room_pong".equals(j.optString("type"))) {
                                handleControlMessageJson(j);
                                continue;
                            }
                            if ("rumble".equals(j.optString("type"))) {
                                triggerPhoneRumble(j.optInt("large", 0), j.optInt("small", 0));
                                continue;
                            }
                            if ("gaming_room_update".equals(j.optString("type")) || "gaming_room_start".equals(j.optString("type"))) {
                                JSONObject rmObj = j.optJSONObject("room");
                                if (rmObj != null) {
                                    // Refresh our seat from PC session snapshot if swapped live!
                                    loadSessionPermissions();
                                }
                                continue;
                            }
                            if ("gaming_room_ended".equals(j.optString("type")) && gamingMode && !isAdminUser) {
                                uiHandler.post(() -> {
                                    Toast.makeText(NativeConsoleActivity.this, "Host ended the Gaming Room", Toast.LENGTH_LONG).show();
                                    finish();
                                });
                                break;
                            }
                            if ("stream_info".equals(j.optString("type"))) {
                                String cName = j.optString("codec", "h264").toLowerCase(Locale.US);
                                negotiatedCodec = "hevc".equals(cName) ? "hevc" : "h264";
                                negotiatedBackend = j.optString("backend", "").toLowerCase(Locale.US);
                                diagBackend = negotiatedBackend;
                                String sid = j.optString("session_id", "").trim();
                                if (!sid.isEmpty()) streamSessionId = sid;
                                if ("jpeg".equals(cName)) {
                                    throw new IllegalStateException("Video encoding failed; use the browser JPEG view");
                                }
                                int nextW = j.optInt("width", initW);
                                int nextH = j.optInt("height", initH);
                                if (codec != null) {
                                    if (negotiatedCodec.equals(activeCodec) && nextW == initW && nextH == initH) {
                                        // Same codec & dimensions after brief encoder restart -> wait for next keyframe in-place (zero black flash!)
                                        seenKey = false;
                                        feederSeenKey.set(false);
                                        packetQueue.clear();
                                        continue;
                                    }
                                    throw new IllegalStateException("Stream format changed; reconnecting decoder");
                                }
                                initW = nextW;
                                initH = nextH;
                                activeCodec = negotiatedCodec;
                                continue;
                            }
                            String err = j.optString("error", "");
                            if (!err.isEmpty()) {
                                uiHandler.post(() -> {
                                    if (quickFps != null) quickFps.setText("— FPS");
                                    hudBadge.setText("Error: " + err);
                                    hudBadge.setTextColor(Color.parseColor("#F87171"));
                                });
                            }
                        } catch (org.json.JSONException ignored) {}
                        continue;
                    }
                    if (frame.opcode != 0x2 || frame.data.length <= 6) continue;
                    long pktNowNs = System.nanoTime();
                    long prevPktNs = diagLastPktArrivalNs;
                    diagLastPktArrivalNs = pktNowNs;
                    if (prevPktNs > 0L) {
                        double pktDtMs = (pktNowNs - prevPktNs) / 1_000_000.0;
                        if (pktDtMs > secPktMaxGapMs) secPktMaxGapMs = pktDtMs;
                    }
                    boolean isKey = (frame.data[0] == 1);
                    if (!seenKey) {
                        if (!isKey) continue;
                        seenKey = true;
                    }
                    if (codec == null) {
                        String mime = "hevc".equals(negotiatedCodec) ? "video/hevc" : "video/avc";
                        activeCodec = negotiatedCodec;
                        MediaFormat fmt = MediaFormat.createVideoFormat(mime, initW, initH);
                        if (Build.VERSION.SDK_INT >= 30) {
                            fmt.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
                        }
                        if (Build.VERSION.SDK_INT >= 23) {
                            try {
                                fmt.setFloat(MediaFormat.KEY_OPERATING_RATE, 120f);
                                fmt.setInteger(MediaFormat.KEY_PRIORITY, 0); // Realtime hardware decoder priority
                            } catch (Exception ignored) {}
                        }
                        fmt.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 4 * 1024 * 1024);
                        if (activeSurface != null) {
                            try {
                                if (Build.VERSION.SDK_INT >= 31) {
                                    // Android 12+: force exact 60.000 Hz OLED switch (CHANGE_FRAME_RATE_ALWAYS eliminates 90Hz/60Hz pulldown!)
                                    activeSurface.setFrameRate((float) currentFps,
                                        Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE,
                                        Surface.CHANGE_FRAME_RATE_ALWAYS);
                                } else if (Build.VERSION.SDK_INT >= 30) {
                                    activeSurface.setFrameRate((float) currentFps,
                                        Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE);
                                }
                            } catch (Exception ignored) {}
                        }
                        codec = MediaCodec.createDecoderByType(mime);
                        // R8: Measure REAL hardware SurfaceFlinger presentation timestamps via MediaCodec.OnFrameRenderedListener!
                        diagHasFrameRenderedCb = false;
                        diagLastHwRenderNs = 0L;
                        try {
                            android.view.Display disp = (Build.VERSION.SDK_INT >= 30) ? getDisplay() : getWindowManager().getDefaultDisplay();
                            if (disp != null && disp.getRefreshRate() >= 24f) {
                                diagDisplayRefreshHz = disp.getRefreshRate();
                            }
                        } catch (Exception ignored) {}
                        if (Build.VERSION.SDK_INT >= 23) {
                            try {
                                renderCbThread = new android.os.HandlerThread("FarmBot6-RenderCb");
                                renderCbThread.start();
                                android.os.Handler renderCbHandler = new android.os.Handler(renderCbThread.getLooper());
                                codec.setOnFrameRenderedListener((cObj, ptsUs, nanoTime) -> {
                                    diagHasFrameRenderedCb = true;
                                    long prevHw = diagLastHwRenderNs;
                                    diagLastHwRenderNs = nanoTime;
                                    if (prevHw > 0L && nanoTime > prevHw) {
                                        double rdt = (nanoTime - prevHw) / 1_000_000.0;
                                        // v7 Bug 4 fix: NEVER silently drop >=500ms render stalls (record up to 60s!)
                                        if (rdt > 0.0 && rdt < 60_000.0) {
                                            diagRenderFrames++;
                                            diagRenderIntervalSumMs += rdt;
                                            diagRenderIntHist.observe(rdt);
                                            if (rdt > diagRenderIntervalMaxMs) diagRenderIntervalMaxMs = rdt;
                                            if (rdt > secRenderMaxGapMs) secRenderMaxGapMs = rdt;
                                            if (rdt >= 500.0) diagRenderStallsGe500++;
                                        }
                                    }
                                    // End recovery timer on the first REAL rendered hardware frame (R8)!
                                    long recStart = diagRecoveryStartMs;
                                    if (recStart > 0L) {
                                        double recMs = Math.max(0.0, (double) (SystemClock.elapsedRealtime() - recStart));
                                        diagRecoveryStartMs = 0L;
                                        diagRecoveryCount++;
                                        if (recMs > diagRecoveryMaxMs) diagRecoveryMaxMs = recMs;
                                    }
                                }, renderCbHandler);
                            } catch (Exception ignored) {}
                        }
                        codec.configure(fmt, activeSurface, null, 0);
                        codec.start();

                        final MediaCodec dec = codec;
                        final boolean isLanFeed = usedLan;
                        final String encTag = negotiatedBackend.contains("nvenc_d3d11") ? "NVENC-C++"
                            : (negotiatedBackend.contains("nvenc") ? "NVENC"
                            : (negotiatedBackend.contains("qsv") ? "QSV"
                            : ("hevc".equals(negotiatedCodec) ? "HEVC" : "H264")));
                        final String linkTag = usedLan ? "LAN" : "WAN";
                        final int badgeColor = usedLan ? Color.parseColor("#34D399") : Color.parseColor("#6EE7B7");

                        // Stage 2: Dedicated MediaCodec Feeder Thread (keeps network socket 100% drained + R3 frame-age bound!)
                        feederThread = new Thread(() -> {
                            while (decoderAlive.get() && running && myGen == sessionGen) {
                                try {
                                    QueuedAu qau = packetQueue.poll(40, java.util.concurrent.TimeUnit.MILLISECONDS);
                                    if (qau == null || qau.data == null || qau.data.length <= 6) continue;
                                    // Atomic transport generation check: discard stale packets from previous transport!
                                    if (qau.transportGen != activeTransportGen) continue;
                                    byte[] pkt = qau.data;
                                    boolean pKey = (pkt[0] == 1);
                                    // R3: Measure real compressed queue age and discard stale LAN bursts (>65ms) cleanly!
                                    double ageMs = Math.max(0.0, (System.nanoTime() - qau.arrivalNs) / 1_000_000.0);
                                    diagQueueAgeSumMs += ageMs;
                                    diagQueueAgeCount++;
                                    secQueueAgeSumMs += ageMs;
                                    secQueueAgeCount++;
                                    diagQueueAgeHist.observe(ageMs);
                                    if (ageMs > diagQueueAgeMaxMs) diagQueueAgeMaxMs = ageMs;
                                    if (isLanFeed && !pKey && ageMs > 65.0 && packetQueue.size() >= 3) {
                                        packetQueue.clear();
                                        feederSeenKey.set(false);
                                        diagFramesSkipped++;
                                        secSkipped++;
                                        requestHostKeyframe();
                                        continue;
                                    }
                                    if (!feederSeenKey.get()) {
                                        if (!pKey) continue;
                                        feederSeenKey.set(true);
                                    }
                                    long tsMs = ((long) (pkt[1] & 0xFF) << 24)
                                        | ((long) (pkt[2] & 0xFF) << 16)
                                        | ((long) (pkt[3] & 0xFF) << 8)
                                        | ((long) (pkt[4] & 0xFF));
                                    int auLen = pkt.length - 5;
                                    int inIdx = dec.dequeueInputBuffer(40000);
                                    if (inIdx < 0) {
                                        diagDecoderTimeouts++;
                                        if (diagRecoveryStartMs == 0L) {
                                            diagRecoveryStartMs = SystemClock.elapsedRealtime();
                                        }
                                        feederSeenKey.set(false);
                                        requestHostKeyframe();
                                        continue;
                                    }
                                    ByteBuffer buf = dec.getInputBuffer(inIdx);
                                    if (buf != null) {
                                        buf.clear();
                                        if (auLen <= buf.capacity()) {
                                            buf.put(pkt, 5, auLen);
                                            int flags = pKey ? MediaCodec.BUFFER_FLAG_KEY_FRAME : 0;
                                            dec.queueInputBuffer(inIdx, 0, auLen, tsMs * 1000L, flags);
                                        } else {
                                            // P1: Oversize AU -> request fresh IDR immediately instead of stalling silently!
                                            feederSeenKey.set(false);
                                            requestHostKeyframe();
                                            dec.queueInputBuffer(inIdx, 0, 0, tsMs * 1000L, 0);
                                        }
                                    }
                                } catch (InterruptedException ie) {
                                    break;
                                } catch (Exception e) {
                                    // P1: Decoder fault -> tear down socket so outer loop cleanly restarts MediaCodec!
                                    decoderAlive.set(false);
                                    Socket cs = activeSocket;
                                    if (cs != null) { try { cs.close(); } catch (Exception ignored) {} }
                                    break;
                                }
                            }
                        }, "FarmBot6-MediaCodecIn");
                        feederThread.start();

                        // FarmBot v7/v8: Route-aware UDP P2P + XOR-FEC (Auto RTT racing / LAN / Direct WAN / Azure UDP / Cloudflare WS)
                        currentRouteMode = getSharedPreferences("farmbot5_prefs", MODE_PRIVATE).getString("route_mode", "auto");
                        if (quickRoute != null) uiHandler.post(() -> quickRoute.setText(routeModeShortLabel(currentRouteMode)));
                        if (!"cloudflare".equals(currentRouteMode) && !p2pStarted && (currentTarget.startsWith("monitor:") || "vm:gaming".equals(currentTarget))) {
                            p2pStarted = true;
                            stopP2pClient();
                            final OutputStream mainWsOut = out;
                            final UdpP2pClient[] clientRef = new UdpP2pClient[1];
                            UdpP2pClient client = new UdpP2pClient(NativeConsoleActivity.this, new UdpP2pClient.Listener() {
                                @Override
                                public void onP2pConnected(String peerDesc, String infoJson) {
                                    if (!running || myGen != sessionGen) return;
                                    String tLabel = (clientRef[0] != null) ? clientRef[0].getActiveTransportLabel() : "udp-p2p";
                                    // Atomic keyframe-gated handover from WebSocket -> UDP P2P (zero packet interleaving!)
                                    synchronized (transportHandoverLock) {
                                        activeTransportGen++;
                                        activeTransportIsUdp = true;
                                        p2pActive = true;
                                        p2pPeerDesc = peerDesc;
                                        p2pTransportLabel = tLabel;
                                        packetQueue.clear();
                                        feederSeenKey.set(false);
                                    }
                                    recordDiagAnomaly("Transport switch -> " + tLabel + " (" + peerDesc + ")");
                                    try {
                                        JSONObject pa = new JSONObject();
                                        pa.put("type", "p2p_active");
                                        pa.put("active", true);
                                        pa.put("transport", tLabel);
                                        writeWsFrameTo(mainWsOut, sendLock, 0x1, pa.toString().getBytes(StandardCharsets.UTF_8));
                                    } catch (Exception ignored) {}
                                    uiHandler.post(() -> updateDiagOverlayUi());
                                }
                                @Override
                                public void onVideoPacket(byte[] framedAu) {
                                    if (!decoderAlive.get() || framedAu == null || framedAu.length <= 6) return;
                                    int tGen;
                                    synchronized (transportHandoverLock) {
                                        if (!activeTransportIsUdp) return;
                                        tGen = activeTransportGen;
                                    }
                                    // S3: Mirror WebSocket packet gap + overflow telemetry on UDP path!
                                    long pktNowNs = System.nanoTime();
                                    long prevPktNs = diagLastPktArrivalNs;
                                    diagLastPktArrivalNs = pktNowNs;
                                    if (prevPktNs > 0L) {
                                        double pktDtMs = (pktNowNs - prevPktNs) / 1_000_000.0;
                                        if (pktDtMs > secPktMaxGapMs) secPktMaxGapMs = pktDtMs;
                                    }
                                    if (!packetQueue.offer(new QueuedAu(framedAu, pktNowNs, tGen))) {
                                        diagQueueOverflows++;
                                        if (diagRecoveryStartMs == 0L) {
                                            diagRecoveryStartMs = SystemClock.elapsedRealtime();
                                        }
                                        packetQueue.clear();
                                        feederSeenKey.set(false);
                                        requestHostKeyframe();
                                        if (framedAu[0] == 1) packetQueue.offer(new QueuedAu(framedAu, pktNowNs, tGen));
                                    }
                                }
                                @Override
                                public void onControlReply(JSONObject msg) {
                                    handleControlMessageJson(msg);
                                }
                                @Override
                                public void onFallbackToWs(String reason) {
                                    // Atomic keyframe-gated handover from UDP P2P -> WebSocket (zero packet interleaving!)
                                    synchronized (transportHandoverLock) {
                                        activeTransportGen++;
                                        activeTransportIsUdp = false;
                                        p2pActive = false;
                                        p2pPeerDesc = "";
                                        packetQueue.clear();
                                        feederSeenKey.set(false);
                                    }
                                    recordDiagAnomaly("Transport fallback -> WebSocket (" + (reason != null ? reason : "udp") + ")");
                                    if (diagRecoveryStartMs == 0L) {
                                        diagRecoveryStartMs = SystemClock.elapsedRealtime();
                                    }
                                    try {
                                        byte[] b = "{\"type\":\"p2p_active\",\"active\":false}".getBytes(StandardCharsets.UTF_8);
                                        writeWsFrameTo(mainWsOut, sendLock, 0x1, b);
                                    } catch (Exception ignored) {}
                                    requestHostKeyframe();
                                    uiHandler.post(() -> updateDiagOverlayUi());
                                }
                            });
                            clientRef[0] = client;
                            p2pClient = client;
                            client.startAsync(currentTarget, effQuality, currentFps, negotiatedCodec, gamingMode, usedLan, diagRunId, currentRouteMode);
                        }

                        // Stage 3: Hardware SurfaceFlinger VSync Drain Thread:
                        // Anchors every frame to the real OLED Choreographer VSync edge via releaseOutputBuffer(idx, renderTsNs)
                        // for glass-smooth native 60.000 Hz cadence on both Wi-Fi LAN and cellular WAN (zero sleep jitter,
                        // zero Wi-Fi AMPDU double-frame drops, and capped ahead-runway so KEY_LOW_LATENCY never starves!).
                        final boolean isLanLink = usedLan;
                        final long framePeriodNs = 1_000_000_000L / Math.max(15, currentFps);
                        drainThread = new Thread(() -> {
                            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                            int frames = 0;
                            long stamp = System.currentTimeMillis();
                            long lastPresentedNs = 0L;
                            while (decoderAlive.get() && running && myGen == sessionGen) {
                                try {
                                    int outIdx = dec.dequeueOutputBuffer(info, 20000);
                                    if (outIdx >= 0) {
                                        long nowNs = System.nanoTime();
                                        int backlog = packetQueue.size();
                                        // Frame Deadline Scheduler: detect late frames vs explicit per-frame presentation deadline!
                                        long deadlineNs = (lastPresentedNs > 0L) ? (lastPresentedNs + framePeriodNs) : nowNs;
                                        boolean isFrameLate = (lastPresentedNs > 0L && nowNs > (deadlineNs + 4_000_000L));
                                        if (isFrameLate) {
                                            diagLateFrames++;
                                            secLateFrames++;
                                        }
                                        if (isLanLink) {
                                            // FarmBot v7 Frame Deadline + Adaptive VSync Scheduler on LAN:
                                            // - If late, multiple decoded frames waiting, or backlog >= 2 -> flush immediately to newest!
                                            // - When on-time & smooth -> align releaseOutputBuffer(latest, renderTsNs) to exact VSync deadline!
                                            int latest = outIdx;
                                            int droppedDec = 0;
                                            while (true) {
                                                int nextIdx = dec.dequeueOutputBuffer(info, 0);
                                                if (nextIdx >= 0) {
                                                    dec.releaseOutputBuffer(latest, false);
                                                    diagFramesSkipped++;
                                                    secSkipped++;
                                                    droppedDec++;
                                                    latest = nextIdx;
                                                } else {
                                                    break;
                                                }
                                            }
                                            boolean useVsyncPacing = (!isFrameLate && droppedDec == 0 && backlog <= 1 && lastVsyncNs > 0L
                                                && lastPresentedNs > 0L && (nowNs - lastPresentedNs) <= framePeriodNs * 2L);
                                            if (useVsyncPacing) {
                                                long desiredNs = lastPresentedNs + ((framePeriodNs * 94L) / 100L);
                                                long renderTsNs = snapToNextVsync(desiredNs, nowNs);
                                                long maxAheadNs = nowNs + framePeriodNs;
                                                if (renderTsNs > maxAheadNs) {
                                                    renderTsNs = maxAheadNs;
                                                }
                                                dec.releaseOutputBuffer(latest, renderTsNs);
                                                lastPresentedNs = renderTsNs;
                                            } else {
                                                dec.releaseOutputBuffer(latest, true);
                                                lastPresentedNs = nowNs;
                                            }
                                            frames++;
                                        } else {
                                            // WAN (Cellular 4G/5G): hardware VSync-timed presentation capped to <= 1.0 frame ahead
                                            // (at most 1 future buffer in SurfaceFlinger so low-latency codec pool NEVER starves!).
                                            int dropThresh = gamingMode ? 6 : 10;
                                            int accelThresh = gamingMode ? 2 : 4;
                                            if (backlog >= dropThresh) {
                                                int latest = outIdx;
                                                while (true) {
                                                    int nextIdx = dec.dequeueOutputBuffer(info, 0);
                                                    if (nextIdx >= 0) {
                                                        dec.releaseOutputBuffer(latest, false);
                                                        diagFramesSkipped++;
                                                        secSkipped++;
                                                        latest = nextIdx;
                                                    } else {
                                                        break;
                                                    }
                                                }
                                                dec.releaseOutputBuffer(latest, true);
                                                lastPresentedNs = nowNs;
                                                frames++;
                                            } else {
                                                long stepNs = (backlog >= accelThresh)
                                                    ? ((framePeriodNs * 75L) / 100L)
                                                    : ((framePeriodNs * 92L) / 100L);
                                                long desiredNs = (lastPresentedNs == 0L || (nowNs - lastPresentedNs) > framePeriodNs * 3L)
                                                    ? (nowNs + 2_000_000L)
                                                    : (lastPresentedNs + stepNs);
                                                long renderTsNs = snapToNextVsync(desiredNs, nowNs);
                                                // Strict <= 1.0 frame ahead cap prevents Tensor MFC buffer starvation!
                                                long maxAheadNs = nowNs + framePeriodNs;
                                                if (renderTsNs > maxAheadNs) {
                                                    long trimNs = Math.min(renderTsNs - maxAheadNs, framePeriodNs);
                                                    if (trimNs > 1_000_000L) {
                                                        try {
                                                            Thread.sleep(trimNs / 1_000_000L, (int) (trimNs % 1_000_000L));
                                                        } catch (InterruptedException ignored) {}
                                                    }
                                                    nowNs = System.nanoTime();
                                                    renderTsNs = Math.min(renderTsNs, nowNs + framePeriodNs);
                                                }
                                                dec.releaseOutputBuffer(outIdx, renderTsNs);
                                                lastPresentedNs = renderTsNs;
                                                frames++;
                                            }
                                        }
                                        diagReleasedSinceVsync.set(true);
                                        if (!diagHasFrameRenderedCb) {
                                            long recStart = diagRecoveryStartMs;
                                            if (recStart > 0L) {
                                                double recMs = Math.max(0.0, (double) (SystemClock.elapsedRealtime() - recStart));
                                                diagRecoveryStartMs = 0L;
                                                diagRecoveryCount++;
                                                if (recMs > diagRecoveryMaxMs) diagRecoveryMaxMs = recMs;
                                            }
                                        }
                                        long frameDoneNs = System.nanoTime();
                                        if (diagLastFrameNs > 0L) {
                                            double dtMs = (frameDoneNs - diagLastFrameNs) / 1_000_000.0;
                                            if (dtMs > 0.0) {
                                                diagFrames++;
                                                diagSecFramesCounter++;
                                                diagFrameIntHist.observe(dtMs);
                                                diagIntervalSumMs += dtMs;
                                                if (dtMs > diagIntervalMaxMs) diagIntervalMaxMs = dtMs;
                                                if (dtMs > secDecMaxGapMs) secDecMaxGapMs = dtMs;
                                                double expectedMs = 1000.0 / Math.max(15, currentFps);
                                                double jDev = Math.abs(dtMs - expectedMs);
                                                diagJitterSumMs += jDev;
                                                secJitterSumMs += jDev;
                                                secJitterCount++;
                                                if (dtMs >= 50.0) {
                                                    diagFreezes++;
                                                    secFreezes++;
                                                    if (dtMs >= 120.0) {
                                                        recordDiagAnomaly(String.format(Locale.US, "Frame freeze %.0fms", dtMs));
                                                    }
                                                }
                                            }
                                        }
                                        diagLastFrameNs = frameDoneNs;
                                        long now = System.currentTimeMillis();
                                        if (now - stamp >= 1000L) {
                                            final int fps = Math.round(frames * 1000f / (now - stamp));
                                            final int cw = videoWidth;
                                            final int ch = videoHeight;
                                            final String seatPrefix = gamingMode
                                                ? (gamingSeat > 0 ? ("🎮 P" + gamingSeat + " · ") : "🎮 SPEC · ")
                                                : "";
                                            uiHandler.post(() -> {
                                                boolean fresh = lastAckAtMs > 0L && android.os.SystemClock.elapsedRealtime() - lastAckAtMs < 5000L;
                                                String timing = fresh ? String.format(Locale.US, " · %.0f ms RTT", diagLastInputRttMs) : "";
                                                String activeTag = transportHudTag(
                                                    p2pActive ? p2pTransportLabel : (activeStreamIsLan ? "ws-lan" : "ws-cloudflare"),
                                                    linkTag
                                                );
                                                hudBadge.setText(String.format(Locale.US, "%s%s · %s · %d FPS%s · %dx%d", seatPrefix, activeTag, encTag, fps, timing, cw, ch));
                                                hudBadge.setTextColor(badgeColor);
                                                if (quickFps != null) {
                                                    quickFps.setText(fps + " FPS");
                                                    quickQuality.setText(qualityLabel(effQuality));
                                                }
                                                updateDiagOverlayUi();
                                            });
                                            frames = 0;
                                            stamp = now;
                                        }
                                    } else if (outIdx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                                        MediaFormat outFmt = dec.getOutputFormat();
                                        int rw = outFmt.getInteger(MediaFormat.KEY_WIDTH);
                                        int rh = outFmt.getInteger(MediaFormat.KEY_HEIGHT);
                                        if (outFmt.containsKey("crop-left") && outFmt.containsKey("crop-right")) {
                                            rw = outFmt.getInteger("crop-right") - outFmt.getInteger("crop-left") + 1;
                                        }
                                        if (outFmt.containsKey("crop-top") && outFmt.containsKey("crop-bottom")) {
                                            rh = outFmt.getInteger("crop-bottom") - outFmt.getInteger("crop-top") + 1;
                                        }
                                        updateSurfaceAspect(rw, rh);
                                    }
                                } catch (Exception e) {
                                    // P1: Drain thread decoder fault -> trigger clean reconnect instead of hanging socket!
                                    decoderAlive.set(false);
                                    Socket cs = activeSocket;
                                    if (cs != null) { try { cs.close(); } catch (Exception ignored) {} }
                                    break;
                                }
                            }
                        }, "FarmBot6-MediaCodecOut");
                        drainThread.start();
                    }
                    // Seamless transport isolation: reject in-flight WebSocket video frames once UDP P2P is active!
                    int wsTGen;
                    synchronized (transportHandoverLock) {
                        if (activeTransportIsUdp) continue;
                        wsTGen = activeTransportGen;
                    }
                    long wsArrNs = System.nanoTime();
                    if (!packetQueue.offer(new QueuedAu(frame.data, wsArrNs, wsTGen), 40, java.util.concurrent.TimeUnit.MILLISECONDS)) {
                        diagQueueOverflows++;
                        if (diagRecoveryStartMs == 0L) {
                            diagRecoveryStartMs = SystemClock.elapsedRealtime();
                        }
                        packetQueue.clear();
                        feederSeenKey.set(false);
                        requestHostKeyframe();
                        if (isKey) packetQueue.offer(new QueuedAu(frame.data, wsArrNs, wsTGen));
                    }
                }
                decoderAlive.set(false);
            } catch (Exception e) {
                if (usedLan) {
                    // Put bad LAN endpoint on 60s cooldown so next retry immediately falls back to WAN!
                    markLanEndpointBad(attemptedBase);
                }
                if (running && myGen == sessionGen) {
                    final String em = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
                    uiHandler.post(() -> {
                        if (quickFps != null) quickFps.setText("— FPS");
                        hudBadge.setText("Reconnecting (" + em + ")...");
                        hudBadge.setTextColor(Color.parseColor("#FDE68A"));
                    });
                }
            } finally {
                stopP2pClient();
                decoderAlive.set(false);
                packetQueue.clear();
                if (feederThread != null) {
                    feederThread.interrupt();
                    try { feederThread.join(300); } catch (Exception ignored) {}
                }
                if (drainThread != null) {
                    try { drainThread.join(400); } catch (Exception ignored) {}
                }
                if (renderCbThread != null) {
                    try { renderCbThread.quitSafely(); } catch (Exception ignored) {}
                }
                if (codec != null) {
                    try { codec.stop(); } catch (Exception ignored) {}
                    try { codec.release(); } catch (Exception ignored) {}
                }
                if (sock != null) {
                    try { sock.close(); } catch (Exception ignored) {}
                }
                if (activeSocket == sock) {
                    activeSocket = null;
                    activeOut = null;
                }
            }
            if (running && myGen == sessionGen) {
                try { Thread.sleep(1200); } catch (InterruptedException ignored) {}
            }
        }
    }

    private static class WsFrame {
        final int opcode;
        final byte[] data;
        WsFrame(int opcode, byte[] data) {
            this.opcode = opcode;
            this.data = data;
        }
    }

    private static String readAsciiLine(InputStream in) throws IOException {
        ByteArrayOutputStream baos = new ByteArrayOutputStream();
        int b;
        while ((b = in.read()) != -1) {
            if (b == '\n') break;
            if (b != '\r') baos.write(b);
        }
        if (b == -1 && baos.size() == 0) return null;
        return baos.toString("US-ASCII");
    }

    private static void readFully(InputStream in, byte[] dst, int off, int len) throws IOException {
        int got = 0;
        while (got < len) {
            int n = in.read(dst, off + got, len - got);
            if (n < 0) throw new EOFException("WS closed");
            got += n;
        }
    }

    private static WsFrame readWsFrame(InputStream in) throws IOException {
        ByteArrayOutputStream assembled = null;
        int firstOpcode = -1;
        while (true) {
            int b1 = in.read();
            if (b1 < 0) return null;
            int b2 = in.read();
            if (b2 < 0) return null;
            boolean fin = (b1 & 0x80) != 0;
            int op = b1 & 0x0F;
            boolean masked = (b2 & 0x80) != 0;
            long len = b2 & 0x7F;
            if (len == 126) {
                byte[] ext = new byte[2];
                readFully(in, ext, 0, 2);
                len = ((ext[0] & 0xFF) << 8) | (ext[1] & 0xFF);
            } else if (len == 127) {
                byte[] ext = new byte[8];
                readFully(in, ext, 0, 8);
                len = 0;
                for (int i = 0; i < 8; i++) len = (len << 8) | (ext[i] & 0xFF);
            }
            byte[] mask = null;
            if (masked) {
                mask = new byte[4];
                readFully(in, mask, 0, 4);
            }
            if (len > 4 * 1024 * 1024) throw new IOException("WS frame too large");
            byte[] payload = new byte[(int) len];
            readFully(in, payload, 0, (int) len);
            if (mask != null) {
                for (int i = 0; i < payload.length; i++) payload[i] ^= mask[i & 3];
            }
            if (fin && assembled == null) {
                return new WsFrame(op, payload);
            }
            if (assembled == null) {
                assembled = new ByteArrayOutputStream(payload.length * 2);
                firstOpcode = op;
            }
            assembled.write(payload);
            if (fin) {
                return new WsFrame(firstOpcode, assembled.toByteArray());
            }
        }
    }

    private void writeWsFrameTo(OutputStream out, Object lock, int opcode, byte[] payload) {
        if (out == null || payload == null) return;
        synchronized (lock) {
            try {
                ByteArrayOutputStream f = new ByteArrayOutputStream(payload.length + 14);
                f.write(0x80 | (opcode & 0x0F));
                int len = payload.length;
                if (len < 126) {
                    f.write(0x80 | len);
                } else if (len < 65536) {
                    f.write(0x80 | 126);
                    f.write((len >> 8) & 0xFF);
                    f.write(len & 0xFF);
                } else {
                    f.write(0x80 | 127);
                    for (int i = 7; i >= 0; i--) f.write((int) (((long) len >> (i * 8)) & 0xFF));
                }
                byte[] mask = new byte[4];
                rng.nextBytes(mask);
                f.write(mask);
                for (int i = 0; i < len; i++) {
                    f.write(payload[i] ^ mask[i & 3]);
                }
                out.write(f.toByteArray());
                out.flush();
            } catch (Exception ignored) {
            }
        }
    }

    private void writeWsFrameNow(int opcode, byte[] payload) {
        if (payload == null) return;
        if (opcode == 0x1) {
            String txt = new String(payload, StandardCharsets.UTF_8);
            boolean isVideoControl = txt.contains("\"type\":\"ack\"")
                || txt.contains("\"type\":\"p2p_active\"")
                || txt.contains("\"type\":\"req_kf\"")
                || txt.contains("\"type\":\"switch\"");
            if (!isVideoControl) {
                // 1. Fastest: Direct P2P UDP (0-retransmit unordered gamepad/touch!)
                UdpP2pClient pc = p2pClient;
                if (pc != null && pc.sendControlJson(txt)) return;
                // 2. Fallback: Dedicated /ws/stream?mode=control socket (isolated from video TCP stalls!)
                OutputStream cout = controlOut;
                if (cout != null) {
                    writeWsFrameTo(cout, controlSendLock, 0x1, payload);
                    return;
                }
            }
        }
        writeWsFrameTo(activeOut, sendLock, opcode, payload);
    }

    private void enqueueOutboundFrame(int opcode, byte[] payload, String moveKey) {
        if ((activeOut == null && controlOut == null && p2pClient == null) || payload == null) return;
        boolean startDrain;
        synchronized (outboundLock) {
            if (moveKey != null && !outboundQueue.isEmpty()) {
                OutboundFrame tail = outboundQueue.peekLast();
                // Coalesce ONLY adjacent moves with the exact same active finger IDs;
                // any finger down/up/cancel (moveKey == null) ends the batch and preserves strict order!
                if (tail != null && moveKey.equals(tail.moveKey)) {
                    tail.payload = payload;
                    diagCoalescedMoves++;
                    return;
                }
            }
            outboundQueue.addLast(new OutboundFrame(opcode, payload, moveKey));
            startDrain = !outboundDraining;
            if (startDrain) outboundDraining = true;
        }
        if (startDrain) {
            sendExecutor.execute(this::drainOutboundQueue);
        }
    }

    private void drainOutboundQueue() {
        while (true) {
            OutboundFrame next;
            synchronized (outboundLock) {
                next = outboundQueue.pollFirst();
                if (next == null) {
                    outboundDraining = false;
                    return;
                }
            }
            writeWsFrameNow(next.opcode, next.payload);
        }
    }

    private void sendWsFrame(int opcode, byte[] payload) {
        enqueueOutboundFrame(opcode, payload, null);
    }

    private static String touchMoveKey(JSONArray contacts) {
        if (contacts == null || contacts.length() == 0) return "";
        int n = contacts.length();
        int[] ids = new int[n];
        for (int i = 0; i < n; i++) {
            JSONObject o = contacts.optJSONObject(i);
            ids[i] = o != null ? o.optInt("id", i) : i;
        }
        java.util.Arrays.sort(ids);
        StringBuilder sb = new StringBuilder(n * 3);
        for (int i = 0; i < n; i++) {
            if (i > 0) sb.append(',');
            sb.append(ids[i]);
        }
        return sb.toString();
    }

    private void sendTouchFrame(String phase, JSONArray contacts) {
        try {
            JSONObject msg = new JSONObject();
            msg.put("type", "touch");
            msg.put("phase", phase);
            msg.put("contacts", contacts);
            byte[] bytes = msg.toString().getBytes(StandardCharsets.UTF_8);
            String mKey = "move".equals(phase) ? touchMoveKey(contacts) : null;
            enqueueOutboundFrame(0x1, bytes, mKey);
        } catch (org.json.JSONException ignored) {}
    }

    private void sendJson(JSONObject obj) {
        sendWsFrame(0x1, obj.toString().getBytes(StandardCharsets.UTF_8));
    }

    private void sendKey(String key) {
        try {
            JSONObject j = new JSONObject();
            j.put("type", "key");
            j.put("key", key);
            sendJson(j);
        } catch (Exception ignored) {}
    }

    private void sendHotkey(String... keys) {
        try {
            org.json.JSONArray arr = new org.json.JSONArray();
            for (String k : keys) arr.put(k);
            JSONObject j = new JSONObject();
            j.put("type", "hotkey");
            j.put("keys", arr);
            sendJson(j);
        } catch (Exception ignored) {}
    }

    private void sendMod(String key, boolean down) {
        try {
            JSONObject j = new JSONObject();
            j.put("type", "mod");
            j.put("key", key);
            j.put("down", down);
            sendJson(j);
        } catch (Exception ignored) {}
    }

    private void sendPenEvent(String action, float nx, float ny, MotionEvent ev) {
        if (!isPcOrVmTarget(currentTarget) || !allowPcControl) return;
        try {
            float pressure = Math.max(0f, Math.min(1f, ev.getPressure()));
            float tiltRad = ev.getAxisValue(MotionEvent.AXIS_TILT);
            float orient = ev.getAxisValue(MotionEvent.AXIS_ORIENTATION);
            float tiltDeg = (float) Math.toDegrees(tiltRad);
            int tiltX = Math.max(-90, Math.min(90, Math.round((float) (Math.sin(orient) * tiltDeg))));
            int tiltY = Math.max(-90, Math.min(90, Math.round((float) (-Math.cos(orient) * tiltDeg))));
            int tool = ev.getToolType(0);
            boolean eraser = (tool == MotionEvent.TOOL_TYPE_ERASER);
            boolean barrel = (ev.getButtonState() & MotionEvent.BUTTON_STYLUS_PRIMARY) != 0;

            JSONObject j = new JSONObject();
            j.put("type", "pen");
            j.put("action", action);
            j.put("x", nx);
            j.put("y", ny);
            j.put("pressure", pressure);
            j.put("tiltX", tiltX);
            j.put("tiltY", tiltY);
            j.put("barrel", barrel);
            j.put("eraser", eraser);
            sendJson(j);
        } catch (Exception ignored) {}
    }

    private boolean isStylusEvent(MotionEvent ev) {
        int tt = ev.getToolType(0);
        return tt == MotionEvent.TOOL_TYPE_STYLUS || tt == MotionEvent.TOOL_TYPE_ERASER;
    }

    private boolean handleSurfaceHover(View v, MotionEvent ev) {
        if (!isPcOrVmTarget(currentTarget) || !allowPcControl) return false;
        if (!isStylusEvent(ev)) return false;
        int w = v.getWidth();
        int h = v.getHeight();
        if (w <= 0 || h <= 0) return true;
        lastStylusEventMs = System.currentTimeMillis();
        float nx = Math.max(0f, Math.min(1f, ev.getX() / (float) w));
        float ny = Math.max(0f, Math.min(1f, ev.getY() / (float) h));
        int act = ev.getActionMasked();
        if (act == MotionEvent.ACTION_HOVER_EXIT) {
            sendPenEvent("hover_exit", nx, ny, ev);
            return true;
        }
        long now = System.currentTimeMillis();
        if (act == MotionEvent.ACTION_HOVER_ENTER || now - lastHoverSendMs >= 8L) {
            lastHoverSendMs = now;
            sendPenEvent("hover", nx, ny, ev);
        }
        return true;
    }

    private void cancelDirectTouch() {
        if (directContacts == null) return;
        directContacts = null;
        uiHandler.removeCallbacks(touchHeartbeat);
        sendTouchFrame("cancel", new JSONArray());
    }

    private void forwardTouchContacts(MotionEvent ev, int width, int height) {
        int action = ev.getActionMasked();
        if (action == MotionEvent.ACTION_CANCEL) {
            cancelDirectTouch();
            return;
        }
        boolean start = action == MotionEvent.ACTION_DOWN;
        if (!start && directContacts == null) return;
        boolean lift = action == MotionEvent.ACTION_UP || action == MotionEvent.ACTION_POINTER_UP;
        // Coalesce high-frequency 120-240 Hz digitizer ACTION_MOVE events so swipes stay silky without flooding WS!
        long nowMs = android.os.SystemClock.uptimeMillis();
        if (action == MotionEvent.ACTION_MOVE) {
            long minIntervalMs = activeStreamIsLan ? 12L : 16L;
            if ((nowMs - lastDirectTouchMoveMs) < minIntervalMs) return;
            lastDirectTouchMoveMs = nowMs;
        } else {
            lastDirectTouchMoveMs = nowMs;
        }
        JSONArray points = new JSONArray();
        try {
            for (int i = 0; i < ev.getPointerCount() && i < 10; i++) {
                if (ev.getToolType(i) != MotionEvent.TOOL_TYPE_FINGER) continue;
                JSONObject point = new JSONObject();
                point.put("id", ev.getPointerId(i));
                point.put("x", Math.max(0f, Math.min(1f, ev.getX(i) / width)));
                point.put("y", Math.max(0f, Math.min(1f, ev.getY(i) / height)));
                points.put(point);
            }
            if (lift) {
                sendTouchFrame("move", points);
                int lifted = ev.getPointerId(ev.getActionIndex());
                for (int i = 0; i < points.length(); i++) {
                    if (points.getJSONObject(i).getInt("id") == lifted) {
                        points.remove(i);
                        break;
                    }
                }
            }
        } catch (org.json.JSONException ignored) { return; }
        sendTouchFrame(start ? "start" : (action == MotionEvent.ACTION_MOVE ? "move" : "change"), points);
        directContacts = points.length() == 0 ? null : points;
        if (start || directContacts == null) uiHandler.removeCallbacks(touchHeartbeat);
        if (start && directContacts != null) uiHandler.postDelayed(touchHeartbeat, 3000);
    }

    private boolean handleSurfaceTouch(View v, MotionEvent ev) {
        // Gaming Mode / Gaming Buddy: locked Fullscreen No-Touch unless Admin toggled 👆 Touch: ON in sidebar
        if (gamingMode && !gamingTouchOverride) {
            int act = ev.getActionMasked();
            if (act == MotionEvent.ACTION_DOWN && ev.getRawX() < dp(52)) {
                leftEdgePullActive = true;
                leftEdgeStartX = ev.getRawX();
            } else if (act == MotionEvent.ACTION_MOVE && leftEdgePullActive && (ev.getRawX() - leftEdgeStartX) > dp(22)) {
                leftEdgePullActive = false;
                showHudBar(true);
            } else if (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_CANCEL) {
                leftEdgePullActive = false;
            }
            return true;
        }
        boolean canControl = isPcOrVmTarget(currentTarget) ? allowPcControl : allowBotControl;
        if (!canControl) return true;
        int w = v.getWidth();
        int h = v.getHeight();
        if (w <= 0 || h <= 0) return true;
        float nx = Math.max(0f, Math.min(1f, ev.getX() / (float) w));
        float ny = Math.max(0f, Math.min(1f, ev.getY() / (float) h));

        // 1. Native S Pen / Stylus Path (120 Hz Windows Ink Pressure + Tilt + Barrel + Eraser!)
        if (isStylusEvent(ev) && isPcOrVmTarget(currentTarget)) {
            cancelDirectTouch();
            lastStylusEventMs = System.currentTimeMillis();
            int act = ev.getActionMasked();
            if (act == MotionEvent.ACTION_DOWN) {
                sendPenEvent("down", nx, ny, ev);
            } else if (act == MotionEvent.ACTION_MOVE) {
                long now = System.currentTimeMillis();
                if (now - lastMoveSendMs >= 8L) {
                    lastMoveSendMs = now;
                    sendPenEvent("move", nx, ny, ev);
                }
            } else if (act == MotionEvent.ACTION_UP) {
                sendPenEvent("up", nx, ny, ev);
            } else if (act == MotionEvent.ACTION_CANCEL) {
                sendPenEvent("cancel", nx, ny, ev);
            }
            return true;
        }

        boolean hasFinger = false;
        for (int i = 0; i < ev.getPointerCount(); i++) {
            if (ev.getToolType(i) == MotionEvent.TOOL_TYPE_FINGER) { hasFinger = true; break; }
        }
        if (hostTouchscreen && directTouchMode && isPcOrVmTarget(currentTarget) && hasFinger) {
            if (!penOnlyMode && System.currentTimeMillis() - lastStylusEventMs >= 700L) {
                forwardTouchContacts(ev, w, h);
            } else {
                cancelDirectTouch();
            }
            return true;
        }

        // 2. Multi-Finger Mobile Touchscreen Gestures (Pinch-Zoom, 2-Finger Scroll/Pan, 2-Finger Undo, 3-Finger Redo!)
        int act = ev.getActionMasked();
        if (act == MotionEvent.ACTION_DOWN) {
            multiFingerMaxCount = 1;
            multiFingerDownMs = System.currentTimeMillis();
            multiGestureActive = false;
            multiMoved = false;
            pinching = false;
            scrollAccumY = 0f;
        } else if (act == MotionEvent.ACTION_POINTER_DOWN) {
            multiFingerMaxCount = Math.max(multiFingerMaxCount, ev.getPointerCount());
            multiGestureActive = true;
            if (longPressRunnable != null) uiHandler.removeCallbacks(longPressRunnable);
            if (dragging) {
                // Release single-finger drag cleanly before transitioning to pinch/scroll
                try {
                    JSONObject j = new JSONObject();
                    j.put("type", "pup");
                    j.put("x", nx);
                    j.put("y", ny);
                    j.put("button", "left");
                    sendJson(j);
                } catch (Exception ignored) {}
                dragging = false;
            }
            if (ev.getPointerCount() >= 2) {
                float dx = (ev.getX(0) - ev.getX(1)) * viewScale;
                float dy = (ev.getY(0) - ev.getY(1)) * viewScale;
                prevPinchSpan = (float) Math.hypot(dx, dy);
                prevMidX = ((ev.getX(0) + ev.getX(1)) * 0.5f) * viewScale + viewPanX;
                prevMidY = ((ev.getY(0) + ev.getY(1)) * 0.5f) * viewScale + viewPanY;
                scrollAccumY = 0f;
            }
            return true;
        } else if (multiGestureActive && act == MotionEvent.ACTION_MOVE && ev.getPointerCount() >= 2) {
            float dx = (ev.getX(0) - ev.getX(1)) * viewScale;
            float dy = (ev.getY(0) - ev.getY(1)) * viewScale;
            float span = (float) Math.hypot(dx, dy);
            float midX = ((ev.getX(0) + ev.getX(1)) * 0.5f) * viewScale + viewPanX;
            float midY = ((ev.getY(0) + ev.getY(1)) * 0.5f) * viewScale + viewPanY;
            float dSpan = span - prevPinchSpan;
            float dMidX = midX - prevMidX;
            float dMidY = midY - prevMidY;

            if (!pinching && Math.abs(dSpan) > dp(16)) {
                pinching = true;
                multiMoved = true;
            }
            if (pinching && prevPinchSpan > 10f) {
                float ratio = span / prevPinchSpan;
                viewScale = Math.max(1.0f, Math.min(4.0f, viewScale * ratio));
                viewPanX += dMidX;
                viewPanY += dMidY;
                applyViewportTransform();
                prevPinchSpan = span;
                prevMidX = ((ev.getX(0) + ev.getX(1)) * 0.5f) * viewScale + viewPanX;
                prevMidY = ((ev.getY(0) + ev.getY(1)) * 0.5f) * viewScale + viewPanY;
                return true;
            }
            if (Math.hypot(dMidX, dMidY) > dp(6)) {
                multiMoved = true;
                if (viewScale > 1.08f) {
                    // Zoomed in: 2-finger smooth pan around PC screen
                    viewPanX += dMidX;
                    viewPanY += dMidY;
                    applyViewportTransform();
                    prevMidX = ((ev.getX(0) + ev.getX(1)) * 0.5f) * viewScale + viewPanX;
                    prevMidY = ((ev.getY(0) + ev.getY(1)) * 0.5f) * viewScale + viewPanY;
                } else if (isPcOrVmTarget(currentTarget)) {
                    // Normal 1.0x view: 2-finger natural mobile vertical scroll on PC!
                    scrollAccumY += dMidY;
                    float step = dp(18);
                    if (Math.abs(scrollAccumY) >= step) {
                        int notches = (int) (scrollAccumY / step);
                        scrollAccumY -= notches * step;
                        sendScroll(notches * 2, nx, ny);
                    }
                    prevMidX = midX;
                    prevMidY = midY;
                }
            }
            return true;
        } else if (multiGestureActive && (act == MotionEvent.ACTION_POINTER_UP || act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_CANCEL)) {
            if (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_CANCEL) {
                long dur = System.currentTimeMillis() - multiFingerDownMs;
                int fingers = multiFingerMaxCount;
                boolean moved = multiMoved;
                multiGestureActive = false;
                multiFingerMaxCount = 0;
                pinching = false;
                if (!moved && dur < 380L && isPcOrVmTarget(currentTarget)) {
                    if (fingers == 2) {
                        sendHotkey("ctrl", "z");
                        Toast.makeText(this, "Undo (Ctrl+Z)", Toast.LENGTH_SHORT).show();
                    } else if (fingers >= 3) {
                        sendHotkey("ctrl", "shift", "z");
                        Toast.makeText(this, "Redo (Ctrl+Shift+Z)", Toast.LENGTH_SHORT).show();
                    }
                }
            }
            return true;
        }

        // 3. True Palm Rejection: ignore finger/palm touches while S Pen is active OR in Pen Only mode!
        if (isPcOrVmTarget(currentTarget) && (penOnlyMode || (System.currentTimeMillis() - lastStylusEventMs) < 700L)) {
            return true;
        }

        switch (act) {
            case MotionEvent.ACTION_DOWN:
                // Swipe Left->Right from the left edge reveals the auto-hidden Left Sidebar (zero Android notification conflict!)
                if (ev.getRawX() < dp(52)) {
                    leftEdgePullActive = true;
                    leftEdgeStartX = ev.getRawX();
                } else {
                    leftEdgePullActive = false;
                }
                boolean caughtFling = flingActive;
                stopScrollFling();
                if (scrollVelocity != null) {
                    scrollVelocity.recycle();
                    scrollVelocity = null;
                }
                scrollVelocity = VelocityTracker.obtain();
                scrollVelocity.addMovement(ev);
                downX = ev.getX();
                downY = ev.getY();
                singlePrevY = ev.getY();
                singlePrevX = ev.getX();
                singleScrollAccumY = 0f;
                singleScrollAccumX = 0f;
                singleScrolling = caughtFling; // Tapping during kinetic fling catches/stops it without clicking a video!
                dragging = false;
                longPressTriggered = false;
                if (longPressRunnable != null) uiHandler.removeCallbacks(longPressRunnable);
                if (!caughtFling) {
                    longPressRunnable = () -> {
                        if (!dragging && !singleScrolling && !leftEdgePullActive) {
                            longPressTriggered = true;
                            lastLongPressNx = nx;
                            lastLongPressNy = ny;
                            v.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS);
                            try {
                                JSONObject j = new JSONObject();
                                if (isPcOrVmTarget(currentTarget)) {
                                    // Smart cursor-aware long-press: opens half-screen virtual keyboard on text/I-beam cursors, right-click otherwise!
                                    j.put("type", "long_press");
                                    j.put("x", nx);
                                    j.put("y", ny);
                                } else {
                                    j.put("type", "tap");
                                    j.put("x", nx);
                                    j.put("y", ny);
                                    j.put("button", "right");
                                    j.put("clicks", 1);
                                }
                                sendJson(j);
                            } catch (Exception ignored) {}
                        }
                    };
                    uiHandler.postDelayed(longPressRunnable, 450);
                }
                return true;

            case MotionEvent.ACTION_MOVE:
                if (leftEdgePullActive && (ev.getRawX() - leftEdgeStartX) > dp(22)) {
                    leftEdgePullActive = false;
                    singleScrolling = true; // consume gesture so it doesn't scroll page
                    if (longPressRunnable != null) uiHandler.removeCallbacks(longPressRunnable);
                    showHudBar(true);
                    return true;
                }
                if (scrollVelocity != null) scrollVelocity.addMovement(ev);
                float dist = (float) Math.hypot(ev.getX() - downX, ev.getY() - downY);
                if (isPcOrVmTarget(currentTarget) && singleFingerScrollMode) {
                    // Seamless Phone-YouTube Precision Scroll (sub-notch pixel-smooth + natural direction + kinetic fling!)
                    if (!singleScrolling && dist > dp(8)) {
                        singleScrolling = true;
                        leftEdgePullActive = false;
                        if (longPressRunnable != null) uiHandler.removeCallbacks(longPressRunnable);
                    }
                    if (singleScrolling) {
                        float dyPx = ev.getY() - singlePrevY;
                        float dxPx = ev.getX() - singlePrevX;
                        singlePrevY = ev.getY();
                        singlePrevX = ev.getX();
                        float density = Math.max(1f, getResources().getDisplayMetrics().density);
                        // Scale dp movement directly into sub-notch Windows Precision Wheel units
                        singleScrollAccumY += (dyPx / density) * 2.1f;
                        singleScrollAccumX += (dxPx / density) * 1.8f;
                        long nowS = System.currentTimeMillis();
                        if (nowS - lastSmoothScrollMs >= 14L) {
                            int sendDy = Math.round(singleScrollAccumY);
                            int sendDx = Math.round(-singleScrollAccumX);
                            if (Math.abs(sendDy) >= 4 || Math.abs(sendDx) >= 12) {
                                lastSmoothScrollMs = nowS;
                                singleScrollAccumY -= sendDy;
                                // Lock axis slightly so vertical YouTube scrolling doesn't trigger accidental horizontal wobble
                                int finalDx = Math.abs(sendDx) > Math.abs(sendDy) * 1.6f ? sendDx : 0;
                                if (finalDx != 0) singleScrollAccumX = 0f;
                                sendSmoothScroll(sendDy, finalDx, nx, ny);
                            }
                        }
                    }
                    return true;
                }
                if (!dragging && dist > dp(10)) {
                    dragging = true;
                    if (longPressRunnable != null) uiHandler.removeCallbacks(longPressRunnable);
                    float dnx = Math.max(0f, Math.min(1f, downX / (float) w));
                    float dny = Math.max(0f, Math.min(1f, downY / (float) h));
                    try {
                        JSONObject j = new JSONObject();
                        j.put("type", "pdown");
                        j.put("x", dnx);
                        j.put("y", dny);
                        j.put("button", "left");
                        sendJson(j);
                    } catch (Exception ignored) {}
                }
                if (dragging) {
                    long now = System.currentTimeMillis();
                    if (now - lastMoveSendMs >= 8L) {
                        lastMoveSendMs = now;
                        try {
                            JSONObject j = new JSONObject();
                            j.put("type", "pmove");
                            j.put("x", nx);
                            j.put("y", ny);
                            sendJson(j);
                        } catch (Exception ignored) {}
                    }
                }
                return true;

            case MotionEvent.ACTION_UP:
            case MotionEvent.ACTION_CANCEL:
                if (longPressRunnable != null) uiHandler.removeCallbacks(longPressRunnable);
                leftEdgePullActive = false;
                if (singleScrolling) {
                    if (act == MotionEvent.ACTION_UP && scrollVelocity != null && isPcOrVmTarget(currentTarget) && singleFingerScrollMode) {
                        scrollVelocity.computeCurrentVelocity(1000, 6000f);
                        float vy = scrollVelocity.getYVelocity();
                        float vx = scrollVelocity.getXVelocity();
                        if (Math.abs(vy) > dp(180)) {
                            startScrollFling(vy, Math.abs(vx) > Math.abs(vy) * 1.5f ? vx : 0f, nx, ny);
                        }
                    }
                    if (scrollVelocity != null) {
                        scrollVelocity.recycle();
                        scrollVelocity = null;
                    }
                    singleScrolling = false;
                    return true;
                }
                if (scrollVelocity != null) {
                    scrollVelocity.recycle();
                    scrollVelocity = null;
                }
                if (dragging) {
                    try {
                        JSONObject j = new JSONObject();
                        j.put("type", "pup");
                        j.put("x", nx);
                        j.put("y", ny);
                        j.put("button", "left");
                        sendJson(j);
                    } catch (Exception ignored) {}
                } else if (!longPressTriggered) {
                    long nowTap = System.currentTimeMillis();
                    boolean isDoubleTap = isPcOrVmTarget(currentTarget)
                        && (nowTap - lastTapMs) < 280L
                        && Math.hypot(ev.getX() - lastTapX, ev.getY() - lastTapY) < dp(36);
                    lastTapMs = isDoubleTap ? 0L : nowTap;
                    lastTapX = ev.getX();
                    lastTapY = ev.getY();
                    try {
                        JSONObject j = new JSONObject();
                        j.put("type", "tap");
                        j.put("x", nx);
                        j.put("y", ny);
                        j.put("button", "left");
                        j.put("clicks", isDoubleTap ? 2 : 1);
                        sendJson(j);
                    } catch (Exception ignored) {}
                }
                dragging = false;
                return true;
        }
        return true;
    }

    // ==================== COSMIC BYTE STELLARIS / XINPUT GAMEPAD PASSTHROUGH ====================

    private static boolean isGamepadSource(int src) {
        return (src & InputDevice.SOURCE_GAMEPAD) == InputDevice.SOURCE_GAMEPAD
            || (src & InputDevice.SOURCE_JOYSTICK) == InputDevice.SOURCE_JOYSTICK
            || (src & InputDevice.SOURCE_DPAD) == InputDevice.SOURCE_DPAD;
    }

    private static float deadzone(float v) {
        return Math.abs(v) < 0.07f ? 0f : Math.max(-1f, Math.min(1f, v));
    }

    private static int keyCodeToXInputBit(int keyCode) {
        switch (keyCode) {
            case KeyEvent.KEYCODE_DPAD_UP: return 1 << 0;
            case KeyEvent.KEYCODE_DPAD_DOWN: return 1 << 1;
            case KeyEvent.KEYCODE_DPAD_LEFT: return 1 << 2;
            case KeyEvent.KEYCODE_DPAD_RIGHT: return 1 << 3;
            case KeyEvent.KEYCODE_BUTTON_START: return 1 << 4;
            case KeyEvent.KEYCODE_BUTTON_SELECT: return 1 << 5;
            case KeyEvent.KEYCODE_BUTTON_THUMBL: return 1 << 6;
            case KeyEvent.KEYCODE_BUTTON_THUMBR: return 1 << 7;
            case KeyEvent.KEYCODE_BUTTON_L1: return 1 << 8;
            case KeyEvent.KEYCODE_BUTTON_R1: return 1 << 9;
            case KeyEvent.KEYCODE_BUTTON_MODE: return 1 << 10;
            case KeyEvent.KEYCODE_BUTTON_A: return 1 << 12;
            case KeyEvent.KEYCODE_BUTTON_B: return 1 << 13;
            case KeyEvent.KEYCODE_BUTTON_X: return 1 << 14;
            case KeyEvent.KEYCODE_BUTTON_Y: return 1 << 15;
            default: return 0;
        }
    }

    // C1: Radial stick curve preserves true circular direction and full 1.000 diagonal reach (fixes 0.843 penalty!)
    private static void applyRadialStick(float x, float y, float[] out) {
        final float deadzone = 0.08f;
        double r = Math.hypot(x, y);
        if (r <= deadzone) {
            out[0] = 0f;
            out[1] = 0f;
            return;
        }
        double norm = (Math.min(r, 1.0) - deadzone) / (1.0 - deadzone);
        double mag = Math.pow(norm, 1.35);
        out[0] = (float) (x * mag / r);
        out[1] = (float) (y * mag / r);
    }

    private final int gpEpoch = Math.max(1, (int) ((System.nanoTime() ^ System.currentTimeMillis()) & 0x7FFFFFFFL));
    private int gpSeq = 0;
    private boolean gpFlushScheduled = false;
    private final Runnable gpFlushRunnable = () -> {
        gpFlushScheduled = false;
        sendGamepadState(true);
    };

    // C5: Neutralize all sticks, triggers, and buttons cleanly on hotplug removal, overlay hide, or pause!
    private void resetGamepadNeutral() {
        if (gpFlushScheduled) {
            uiHandler.removeCallbacks(gpFlushRunnable);
            gpFlushScheduled = false;
        }
        boolean wasActive = (gpButtons != 0 || gpLx != 0f || gpLy != 0f || gpRx != 0f || gpRy != 0f || gpLt != 0f || gpRt != 0f);
        gpButtons = 0;
        gpLx = 0f; gpLy = 0f;
        gpRx = 0f; gpRy = 0f;
        gpLt = 0f; gpRt = 0f;
        if (wasActive) {
            sendGamepadState(true);
        }
    }

    private void sendGamepadState(boolean immediate) {
        if (!isPcOrVmTarget(currentTarget) || (!allowPcControl && !allowGamingBuddy)) return;
        long now = System.currentTimeMillis();
        long dt = now - lastGpSendMs;
        if (!immediate && dt < 4L) {
            // Never drop the final stick/trigger state inside the 4ms window: schedule one trailing flush!
            if (!gpFlushScheduled) {
                gpFlushScheduled = true;
                uiHandler.postDelayed(gpFlushRunnable, Math.max(1L, 4L - dt));
            }
            return;
        }
        if (gpFlushScheduled) {
            uiHandler.removeCallbacks(gpFlushRunnable);
            gpFlushScheduled = false;
        }
        lastGpSendMs = now;
        try {
            float[] lOut = new float[2];
            float[] rOut = new float[2];
            applyRadialStick(gpLx, gpLy, lOut);
            applyRadialStick(gpRx, gpRy, rOut);
            JSONObject j = new JSONObject();
            j.put("type", "gamepad");
            j.put("epoch", gpEpoch);
            j.put("seq", ++gpSeq);
            j.put("buttons", gpButtons);
            j.put("lx", lOut[0]);
            j.put("ly", lOut[1]);
            j.put("rx", rOut[0]);
            j.put("ry", rOut[1]);
            j.put("lt", gpLt);
            j.put("rt", gpRt);
            // Coalesce analog-only moves ("gp") so sticks never build lag; button/D-Pad presses always send strictly in order!
            enqueueOutboundFrame(0x1, j.toString().getBytes(StandardCharsets.UTF_8), immediate ? null : "gp");
            if (padTesterVisible && padTesterView != null) {
                final float fLx = lOut[0], fLy = lOut[1], fRx = rOut[0], fRy = rOut[1];
                final float fLt = gpLt, fRt = gpRt;
                final int fBtns = gpButtons;
                uiHandler.post(() -> updatePadTesterText(fLx, fLy, fRx, fRy, fLt, fRt, fBtns));
            }
        } catch (Exception ignored) {}
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        if (isPcOrVmTarget(currentTarget) && (allowPcControl || allowGamingBuddy) && isGamepadSource(event.getSource())) {
            if (gamingMode && virtualPadVisible && !userToggledVpadManually) {
                setVirtualPadVisible(false);
            }
            int kc = event.getKeyCode();
            boolean down = (event.getAction() == KeyEvent.ACTION_DOWN);
            boolean up = (event.getAction() == KeyEvent.ACTION_UP);
            if (!down && !up) return true;
            if (kc == KeyEvent.KEYCODE_BUTTON_L2) {
                gpLt = down ? 1.0f : 0.0f;
                sendGamepadState(true);
                return true;
            }
            if (kc == KeyEvent.KEYCODE_BUTTON_R2) {
                gpRt = down ? 1.0f : 0.0f;
                sendGamepadState(true);
                return true;
            }
            int bit = keyCodeToXInputBit(kc);
            if (bit != 0) {
                if (down) gpButtons |= bit;
                else gpButtons &= ~bit;
                sendGamepadState(true);
                return true;
            }
        }
        return super.dispatchKeyEvent(event);
    }

    @Override
    public boolean dispatchGenericMotionEvent(MotionEvent ev) {
        if (isPcOrVmTarget(currentTarget) && (allowPcControl || allowGamingBuddy)
                && ev.getAction() == MotionEvent.ACTION_MOVE
                && (ev.getSource() & InputDevice.SOURCE_JOYSTICK) == InputDevice.SOURCE_JOYSTICK) {
            if (gamingMode && virtualPadVisible && !userToggledVpadManually) {
                setVirtualPadVisible(false);
            }
            float prevLx = gpLx, prevLy = gpLy, prevRx = gpRx, prevRy = gpRy, prevLt = gpLt, prevRt = gpRt;
            gpLx = deadzone(ev.getAxisValue(MotionEvent.AXIS_X));
            gpLy = deadzone(ev.getAxisValue(MotionEvent.AXIS_Y));
            // C6: Select physical right-stick axis pair by InputDevice capability (never by live zero values!)
            InputDevice dev = ev.getDevice();
            boolean hasZPair = dev != null
                && dev.getMotionRange(MotionEvent.AXIS_Z, ev.getSource()) != null
                && dev.getMotionRange(MotionEvent.AXIS_RZ, ev.getSource()) != null;
            float rx = hasZPair ? ev.getAxisValue(MotionEvent.AXIS_Z) : ev.getAxisValue(MotionEvent.AXIS_RX);
            float ry = hasZPair ? ev.getAxisValue(MotionEvent.AXIS_RZ) : ev.getAxisValue(MotionEvent.AXIS_RY);
            if (!hasZPair && dev != null && dev.getMotionRange(MotionEvent.AXIS_RX, ev.getSource()) == null) {
                rx = ev.getAxisValue(MotionEvent.AXIS_Z);
                ry = ev.getAxisValue(MotionEvent.AXIS_RZ);
            }
            gpRx = deadzone(rx);
            gpRy = deadzone(ry);

            float lt = Math.max(ev.getAxisValue(MotionEvent.AXIS_LTRIGGER), ev.getAxisValue(MotionEvent.AXIS_BRAKE));
            float rt = Math.max(ev.getAxisValue(MotionEvent.AXIS_RTRIGGER), ev.getAxisValue(MotionEvent.AXIS_GAS));
            gpLt = Math.max(0f, Math.min(1f, lt));
            gpRt = Math.max(0f, Math.min(1f, rt));

            float hx = ev.getAxisValue(MotionEvent.AXIS_HAT_X);
            float hy = ev.getAxisValue(MotionEvent.AXIS_HAT_Y);
            // Only overwrite D-Pad bits when the controller actually reports HAT axis motion (don't wipe KeyEvent/virtual D-Pad!)
            int prevDpad = gpButtons & 0x0F;
            boolean hasHat = dev != null && (dev.getMotionRange(MotionEvent.AXIS_HAT_X, ev.getSource()) != null
                    || dev.getMotionRange(MotionEvent.AXIS_HAT_Y, ev.getSource()) != null);
            if (hasHat && (Math.abs(hx) > 0.5f || Math.abs(hy) > 0.5f || gpHatActive)) {
                gpButtons &= ~0x0F; // Clear DPAD bits 0..3
                if (hy < -0.5f) gpButtons |= (1 << 0);
                if (hy > 0.5f) gpButtons |= (1 << 1);
                if (hx < -0.5f) gpButtons |= (1 << 2);
                if (hx > 0.5f) gpButtons |= (1 << 3);
                gpHatActive = (Math.abs(hx) > 0.5f || Math.abs(hy) > 0.5f);
            }
            int nextDpad = gpButtons & 0x0F;

            // Send immediately on D-Pad changes OR when any stick/trigger transitions to neutral (prevents drift!).
            boolean returnedToNeutral =
                (prevLx != 0f && gpLx == 0f) || (prevLy != 0f && gpLy == 0f)
                || (prevRx != 0f && gpRx == 0f) || (prevRy != 0f && gpRy == 0f)
                || (prevLt > 0.02f && gpLt <= 0.02f) || (prevRt > 0.02f && gpRt <= 0.02f);
            sendGamepadState(nextDpad != prevDpad || returnedToNeutral);
            return true;
        }
        return super.dispatchGenericMotionEvent(ev);
    }

    // ==================== GAMING ROOM: VIRTUAL XBOX PAD, RUMBLE & SEAT HOT-SWAP ====================

    private String detectPhysicalGamepadName() {
        try {
            for (int id : InputDevice.getDeviceIds()) {
                InputDevice dev = InputDevice.getDevice(id);
                if (dev == null || dev.isVirtual()) continue;
                int src = dev.getSources();
                if ((src & InputDevice.SOURCE_GAMEPAD) == InputDevice.SOURCE_GAMEPAD
                        || (src & InputDevice.SOURCE_JOYSTICK) == InputDevice.SOURCE_JOYSTICK) {
                    return dev.getName() != null ? dev.getName() : "Bluetooth Gamepad";
                }
            }
        } catch (Exception ignored) {}
        return "";
    }

    private void setVirtualPadVisible(boolean show) {
        if (!show && virtualPadVisible) {
            resetGamepadNeutral();
        }
        virtualPadVisible = show;
        uiHandler.post(() -> {
            if (virtualPadOverlay != null) {
                virtualPadOverlay.setVisibility(virtualPadVisible ? View.VISIBLE : View.GONE);
            }
            if (quickPad != null) quickPad.setText(virtualPadVisible ? "Pad on" : "Pad off");
            if (vpadBtnRef != null) {
                vpadBtnRef.setBackground(pillBg(
                    Color.parseColor(virtualPadVisible ? "#6D28D9" : "#251D38"),
                    Color.parseColor("#4C3B6E"), 8));
            }
        });
    }

    private void registerGamepadHotplugListener() {
        try {
            android.hardware.input.InputManager im =
                (android.hardware.input.InputManager) getSystemService(INPUT_SERVICE);
            if (im == null) return;
            inputDeviceListener = new android.hardware.input.InputManager.InputDeviceListener() {
                private void syncPadVisibility() {
                    if (!gamingMode || userToggledVpadManually) return;
                    String phys = detectPhysicalGamepadName();
                    boolean shouldShow = phys.isEmpty();
                    if (shouldShow != virtualPadVisible) {
                        setVirtualPadVisible(shouldShow);
                        uiHandler.post(() -> Toast.makeText(
                            NativeConsoleActivity.this,
                            shouldShow ? "No controller detected — on-screen pad shown"
                                : ("Controller active (" + phys + ") — overlay hidden"),
                            Toast.LENGTH_SHORT
                        ).show());
                    }
                }
                @Override public void onInputDeviceAdded(int deviceId) { syncPadVisibility(); }
                @Override public void onInputDeviceRemoved(int deviceId) {
                    resetGamepadNeutral();
                    syncPadVisibility();
                }
                @Override public void onInputDeviceChanged(int deviceId) { syncPadVisibility(); }
            };
            im.registerInputDeviceListener(inputDeviceListener, uiHandler);
        } catch (Exception ignored) {}
    }

    private void showGamingLeaveDialog() {
        android.app.AlertDialog.Builder b = new android.app.AlertDialog.Builder(this)
            .setTitle("Leave Game?")
            .setMessage("Leaving closes the phone stream while keeping your game running on PC. Choose End Game to close the game and release resources.")
            .setPositiveButton("Leave Stream", (d, w) -> finish())
            .setNegativeButton("Cancel", null);
        if (isAdminUser) {
            b.setNeutralButton("End Game", (d, w) -> showEndGameDialog());
        }
        b.show();
    }

    private void showEndGameDialog() {
        new android.app.AlertDialog.Builder(this)
            .setTitle("End Game")
            .setMessage("Close the running PC game immediately and restore Monitor 1 + native RTX settings?")
            .setPositiveButton("Close Game Now", (d, w) -> sendCloseActiveGame(false))
            .setNeutralButton("Close Game & Exit", (d, w) -> sendCloseActiveGame(true))
            .setNegativeButton("Cancel", null)
            .show();
    }

    private void sendCloseActiveGame(final boolean exitFullscreen) {
        Toast.makeText(this, "Closing game & restoring Monitor 1...", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            try {
                JSONObject body = new JSONObject();
                body.put("end_session", exitFullscreen);
                FarmBotApi.postJson(NativeConsoleActivity.this, "/api/gaming/close-game", body);
                uiHandler.post(() -> {
                    Toast.makeText(NativeConsoleActivity.this,
                        "Game closed & Monitor 1 restored!", Toast.LENGTH_SHORT).show();
                    if (exitFullscreen) finish();
                });
            } catch (Exception e) {
                uiHandler.post(() -> Toast.makeText(NativeConsoleActivity.this,
                    "End game error: " + e.getMessage(), Toast.LENGTH_SHORT).show());
            }
        }, "FarmBot6-CloseGame").start();
    }

    private void announceGamingControllerReady() {
        final String phys = detectPhysicalGamepadName();
        // Strictly hide on-screen overlay when phone has a physical controller; ONLY show on phones without one!
        setVirtualPadVisible(phys.isEmpty());
        new Thread(() -> {
            try {
                JSONObject body = new JSONObject();
                body.put("controller_type", phys.isEmpty() ? "touch_pad" : "physical");
                body.put("controller_name", phys.isEmpty() ? "On-Screen Xbox Pad" : phys);
                body.put("ready", true);
                FarmBotApi.postJson(NativeConsoleActivity.this, "/api/gaming/ready", body);
            } catch (Exception ignored) {}
        }, "FarmBot6-GameReady").start();
    }

    private void toggleVirtualGamepad() {
        userToggledVpadManually = true;
        setVirtualPadVisible(!virtualPadVisible);
    }

    private void triggerPhoneRumble(int largeMotor, int smallMotor) {
        int strength = Math.max(largeMotor, smallMotor);
        if (strength <= 12) return;
        try {
            android.os.Vibrator vib = (android.os.Vibrator) getSystemService(VIBRATOR_SERVICE);
            if (vib == null || !vib.hasVibrator()) return;
            long durMs = largeMotor > 120 ? 110L : 55L;
            int amp = Math.max(20, Math.min(255, strength));
            if (Build.VERSION.SDK_INT >= 26) {
                vib.vibrate(android.os.VibrationEffect.createOneShot(durMs, amp));
            } else {
                vib.vibrate(durMs);
            }
        } catch (Exception ignored) {}
    }

    private void showSeatHotSwapDialog() {
        new Thread(() -> {
            try {
                JSONObject rm = FarmBotApi.getJson(NativeConsoleActivity.this, "/api/gaming/room");
                org.json.JSONArray players = rm.optJSONArray("players");
                if (players == null || players.length() == 0) {
                    uiHandler.post(() -> Toast.makeText(NativeConsoleActivity.this, "No players in Gaming Room", Toast.LENGTH_SHORT).show());
                    return;
                }
                final String[] labels = new String[players.length()];
                final String[] devIds = new String[players.length()];
                final int[] curSeats = new int[players.length()];
                for (int i = 0; i < players.length(); i++) {
                    JSONObject p = players.optJSONObject(i);
                    devIds[i] = p.optString("id", "");
                    curSeats[i] = p.optInt("seat", 0);
                    String sTag = curSeats[i] > 0 ? ("P" + curSeats[i]) : "Spectator";
                    labels[i] = sTag + " · " + p.optString("name", "Player");
                }
                uiHandler.post(() -> new android.app.AlertDialog.Builder(NativeConsoleActivity.this)
                    .setTitle("Hot-Swap Xbox Controller Seat")
                    .setItems(labels, (d, which) -> {
                        final String targetDev = devIds[which];
                        final String[] seatChoices = new String[]{"Xbox P1", "Xbox P2", "Xbox P3", "Xbox P4", "Spectator (Watch)"};
                        final int[] seatVals = new int[]{1, 2, 3, 4, 0};
                        new android.app.AlertDialog.Builder(NativeConsoleActivity.this)
                            .setTitle("Assign " + labels[which])
                            .setItems(seatChoices, (d2, sw) -> new Thread(() -> {
                                try {
                                    JSONObject body = new JSONObject();
                                    body.put("device_id", targetDev);
                                    body.put("seat", seatVals[sw]);
                                    FarmBotApi.postJson(NativeConsoleActivity.this, "/api/gaming/assign-seat", body);
                                    loadSessionPermissions();
                                    uiHandler.post(() -> Toast.makeText(NativeConsoleActivity.this, "Swapped to " + seatChoices[sw], Toast.LENGTH_SHORT).show());
                                } catch (Exception e) {
                                    uiHandler.post(() -> Toast.makeText(NativeConsoleActivity.this, "Swap failed: " + e.getMessage(), Toast.LENGTH_SHORT).show());
                                }
                            }).start())
                            .show();
                    })
                    .show());
            } catch (Exception e) {
                uiHandler.post(() -> Toast.makeText(NativeConsoleActivity.this, "Room error: " + e.getMessage(), Toast.LENGTH_SHORT).show());
            }
        }, "FarmBot6-Seats").start();
    }

    private View makeVpadButton(String label, int fillColor, int sizeDp, final int bit, final int triggerKind) {
        TextView tv = new TextView(this);
        tv.setText(label);
        tv.setTextColor(Color.WHITE);
        tv.setTextSize(TypedValue.COMPLEX_UNIT_SP, sizeDp >= 48 ? 15 : 11);
        tv.setTypeface(Typeface.DEFAULT_BOLD);
        tv.setGravity(Gravity.CENTER);
        tv.setBackground(pillBg(fillColor, Color.parseColor("#88FFFFFF"), sizeDp / 2));
        final String baseLabel = label;
        final float[] trigStartY = new float[]{0f};
        final boolean[] trigDragged = new boolean[]{false};
        tv.setOnTouchListener((v, ev) -> {
            int act = ev.getActionMasked();
            boolean down = (act == MotionEvent.ACTION_DOWN || act == MotionEvent.ACTION_POINTER_DOWN);
            boolean move = (act == MotionEvent.ACTION_MOVE);
            boolean up = (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_POINTER_UP || act == MotionEvent.ACTION_CANCEL);
            // C6: Progressive slide-to-modulate analog triggers (tap = full 100%, vertical slide = smooth 0..100%!)
            if (triggerKind == 1 || triggerKind == 2) {
                if (down) {
                    v.setAlpha(1.0f);
                    v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
                    trigStartY[0] = ev.getY();
                    trigDragged[0] = false;
                    if (triggerKind == 1) gpLt = 1.0f; else gpRt = 1.0f;
                    sendGamepadState(true);
                    return true;
                }
                if (move) {
                    float dy = ev.getY() - trigStartY[0];
                    if (Math.abs(dy) > dp(6)) trigDragged[0] = true;
                    if (trigDragged[0]) {
                        float travel = Math.max(0.05f, Math.min(1.0f, 1.0f - (dy / Math.max(1f, (float) dp(72)))));
                        if (triggerKind == 1) gpLt = travel; else gpRt = travel;
                        tv.setText(baseLabel + "\n" + Math.round(travel * 100f) + "%");
                        sendGamepadState(false);
                    }
                    return true;
                }
                if (up) {
                    v.setAlpha(0.75f);
                    tv.setText(baseLabel);
                    if (triggerKind == 1) gpLt = 0.0f; else gpRt = 0.0f;
                    sendGamepadState(true);
                    return true;
                }
                return true;
            }
            if (!down && !up) return true;
            if (down) {
                v.setAlpha(1.0f);
                v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
                gpButtons |= bit;
            } else {
                v.setAlpha(0.75f);
                gpButtons &= ~bit;
            }
            sendGamepadState(true);
            return true;
        });
        tv.setAlpha(0.75f);
        return tv;
    }

    private FrameLayout buildVirtualStick(int stickSizePx, int nubSizePx, int nubColor, final boolean isRightStick) {
        FrameLayout stickBase = new FrameLayout(this);
        stickBase.setLayoutParams(new FrameLayout.LayoutParams(stickSizePx, stickSizePx));
        stickBase.setBackground(pillBg(Color.parseColor("#44141022"), Color.parseColor("#88A78BFA"), 56));
        final View nub = new View(this);
        nub.setBackground(pillBg(nubColor, Color.parseColor("#FFFFFFFF"), 22));
        stickBase.addView(nub, new FrameLayout.LayoutParams(nubSizePx, nubSizePx, Gravity.CENTER));
        final int[] activePid = new int[]{-1};
        stickBase.setOnTouchListener((v, ev) -> {
            int act = ev.getActionMasked();
            float cx = v.getWidth() * 0.5f;
            float cy = v.getHeight() * 0.5f;
            float maxR = Math.max(1f, (v.getWidth() - nubSizePx) * 0.5f);
            // C7: Bind strictly to one owning pointer ID so a second finger never hijacks or drops the stick!
            if (act == MotionEvent.ACTION_DOWN || act == MotionEvent.ACTION_POINTER_DOWN) {
                if (activePid[0] == -1) {
                    activePid[0] = ev.getPointerId(ev.getActionIndex());
                } else {
                    return true;
                }
            } else if (act == MotionEvent.ACTION_CANCEL) {
                activePid[0] = -1;
                nub.setTranslationX(0f);
                nub.setTranslationY(0f);
                if (isRightStick) { gpRx = 0f; gpRy = 0f; } else { gpLx = 0f; gpLy = 0f; }
                sendGamepadState(true);
                return true;
            } else if (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_POINTER_UP) {
                int upPid = ev.getPointerId(ev.getActionIndex());
                if (upPid == activePid[0] || act == MotionEvent.ACTION_UP) {
                    activePid[0] = -1;
                    nub.setTranslationX(0f);
                    nub.setTranslationY(0f);
                    if (isRightStick) { gpRx = 0f; gpRy = 0f; } else { gpLx = 0f; gpLy = 0f; }
                    sendGamepadState(true);
                }
                return true;
            }
            int pIdx = activePid[0] != -1 ? ev.findPointerIndex(activePid[0]) : -1;
            if (pIdx < 0) return true;
            float dx = ev.getX(pIdx) - cx;
            float dy = ev.getY(pIdx) - cy;
            float dist = (float) Math.hypot(dx, dy);
            if (dist > maxR) {
                dx = dx * maxR / dist;
                dy = dy * maxR / dist;
            }
            nub.setTranslationX(dx);
            nub.setTranslationY(dy);
            float nx = Math.max(-1f, Math.min(1f, dx / maxR));
            float ny = Math.max(-1f, Math.min(1f, dy / maxR));
            if (isRightStick) {
                gpRx = nx;
                gpRy = ny;
            } else {
                gpLx = nx;
                gpLy = ny;
            }
            sendGamepadState(false);
            return true;
        });
        return stickBase;
    }

    // --- Touch-Pad Layout Editor, 8-Way D-Pad, Live Input Tester & Stutter Bookmark ---
    private boolean padEditMode = false;
    private boolean padTesterVisible = false;
    private LinearLayout padEditorBar;
    private TextView padTesterView;
    private float padScale = 1.0f;
    private float padAlpha = 0.85f;
    private final java.util.LinkedHashMap<String, View> padGroups = new java.util.LinkedHashMap<>();

    private void triggerStutterBookmark() {
        recordDiagAnomaly("BOOKMARK: User marked stutter");
        final String sid = streamSessionId != null ? streamSessionId : "";
        final String tgt = currentTarget != null ? currentTarget : "";
        Toast.makeText(this, "⚑ Stutter marked in session report", Toast.LENGTH_SHORT).show();
        new Thread(() -> {
            try {
                JSONObject b = new JSONObject();
                b.put("session_id", sid);
                b.put("target", tgt);
                b.put("note", "User marked stutter on Pixel");
                FarmBotApi.postJson(NativeConsoleActivity.this, "/api/session-reports/bookmark", b);
            } catch (Exception ignored) {}
        }, "FarmBot6-Bookmark").start();
    }

    private void updatePadTesterText(float lx, float ly, float rx, float ry, float lt, float rt, int btns) {
        if (padTesterView == null) return;
        double rtt = diagInputRttCount > 0 ? (diagInputRttSumMs / diagInputRttCount) : 0.0;
        String txt = String.format(Locale.US,
            "PAD TESTER · RTT %.1fms\nL(%.2f, %.2f) R(%.2f, %.2f)\nLT %d%% · RT %d%% · BTNS 0x%04X",
            rtt, lx, ly, rx, ry, Math.round(lt * 100f), Math.round(rt * 100f), btns);
        padTesterView.setText(txt);
    }

    private void applyPadScaleAndAlpha() {
        for (View grp : padGroups.values()) {
            grp.setScaleX(padScale);
            grp.setScaleY(padScale);
            grp.setAlpha(padAlpha);
        }
    }

    private void savePadLayout() {
        try {
            JSONObject o = new JSONObject();
            o.put("scale", padScale);
            o.put("alpha", padAlpha);
            JSONObject pos = new JSONObject();
            for (java.util.Map.Entry<String, View> e : padGroups.entrySet()) {
                JSONArray xy = new JSONArray();
                xy.put(Math.round(e.getValue().getTranslationX()));
                xy.put(Math.round(e.getValue().getTranslationY()));
                pos.put(e.getKey(), xy);
            }
            o.put("pos", pos);
            getSharedPreferences("farmbot_vpad", MODE_PRIVATE).edit().putString("layout_v1", o.toString()).apply();
        } catch (Exception ignored) {}
    }

    private void loadPadLayout() {
        try {
            String raw = getSharedPreferences("farmbot_vpad", MODE_PRIVATE).getString("layout_v1", "");
            if (raw == null || raw.isEmpty()) return;
            JSONObject o = new JSONObject(raw);
            padScale = (float) Math.max(0.75, Math.min(1.35, o.optDouble("scale", 1.0)));
            padAlpha = (float) Math.max(0.35, Math.min(1.0, o.optDouble("alpha", 0.85)));
            JSONObject pos = o.optJSONObject("pos");
            if (pos != null) {
                for (java.util.Map.Entry<String, View> e : padGroups.entrySet()) {
                    JSONArray xy = pos.optJSONArray(e.getKey());
                    if (xy != null && xy.length() >= 2) {
                        e.getValue().setTranslationX((float) xy.optDouble(0, 0));
                        e.getValue().setTranslationY((float) xy.optDouble(1, 0));
                    }
                }
            }
            applyPadScaleAndAlpha();
        } catch (Exception ignored) {}
    }

    private void applyPadPreset(String preset) {
        for (View grp : padGroups.values()) {
            grp.setTranslationX(0f);
            grp.setTranslationY(0f);
        }
        padScale = 1.0f;
        padAlpha = 0.85f;
        if ("rpg".equals(preset)) {
            // Action RPG (Elden Ring): lift Right Stick slightly + bring ABXY & RB/RT closer for thumb-roll + camera!
            padScale = 1.08f;
            View rs = padGroups.get("right_stick");
            if (rs != null) { rs.setTranslationX(dp(14)); rs.setTranslationY(-dp(24)); }
            View r3 = padGroups.get("r3");
            if (r3 != null) { r3.setTranslationX(dp(14)); r3.setTranslationY(-dp(26)); }
            View rsh = padGroups.get("right_sh");
            if (rsh != null) { rsh.setTranslationY(dp(26)); }
            View lsh = padGroups.get("left_sh");
            if (lsh != null) { lsh.setTranslationY(dp(26)); }
        } else if ("racing".equals(preset)) {
            padScale = 1.15f;
            View lsh = padGroups.get("left_sh");
            if (lsh != null) { lsh.setTranslationY(dp(42)); }
            View rsh = padGroups.get("right_sh");
            if (rsh != null) { rsh.setTranslationY(dp(42)); }
        }
        applyPadScaleAndAlpha();
        savePadLayout();
        Toast.makeText(this, "Applied " + preset.toUpperCase(Locale.US) + " pad preset", Toast.LENGTH_SHORT).show();
    }

    private void togglePadEditMode() {
        if (!virtualPadVisible) {
            userToggledVpadManually = true;
            setVirtualPadVisible(true);
        }
        padEditMode = !padEditMode;
        if (padEditMode) {
            resetGamepadNeutral();
            if (padEditorBar != null) padEditorBar.setVisibility(View.VISIBLE);
            for (View grp : padGroups.values()) {
                grp.setBackground(pillBg(Color.parseColor("#336D28D9"), Color.parseColor("#CCF59E0B"), 12));
            }
            Toast.makeText(this, "Layout Editor ON — drag any control group!", Toast.LENGTH_SHORT).show();
        } else {
            if (padEditorBar != null) padEditorBar.setVisibility(View.GONE);
            for (View grp : padGroups.values()) {
                grp.setBackground(null);
            }
            savePadLayout();
            Toast.makeText(this, "Pad layout saved!", Toast.LENGTH_SHORT).show();
        }
    }

    private View wrapDraggablePadGroup(final String key, final View inner) {
        FrameLayout wrapper = new FrameLayout(this) {
            float downRawX, downRawY, startTx, startTy;
            @Override
            public boolean onInterceptTouchEvent(MotionEvent ev) {
                return padEditMode;
            }
            @Override
            public boolean onTouchEvent(MotionEvent ev) {
                if (!padEditMode) return super.onTouchEvent(ev);
                int act = ev.getActionMasked();
                if (act == MotionEvent.ACTION_DOWN) {
                    downRawX = ev.getRawX();
                    downRawY = ev.getRawY();
                    startTx = getTranslationX();
                    startTy = getTranslationY();
                    return true;
                } else if (act == MotionEvent.ACTION_MOVE) {
                    setTranslationX(startTx + (ev.getRawX() - downRawX));
                    setTranslationY(startTy + (ev.getRawY() - downRawY));
                    return true;
                } else if (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_CANCEL) {
                    savePadLayout();
                    return true;
                }
                return true;
            }
        };
        wrapper.addView(inner);
        padGroups.put(key, wrapper);
        return wrapper;
    }

    // Continuous 8-Way Slide D-Pad (supports smooth diagonal & directional roll without lifting thumb!)
    private FrameLayout buildContinuousDpad(int dpBoxSz, int dpBtnSz) {
        FrameLayout dpadBox = new FrameLayout(this);
        dpadBox.setBackground(pillBg(Color.parseColor("#331E293B"), Color.parseColor("#55A78BFA"), 20));
        final TextView dUp = (TextView) makeVpadButton("▲", Color.parseColor("#661E293B"), 32, 0, 0);
        final TextView dDn = (TextView) makeVpadButton("▼", Color.parseColor("#661E293B"), 32, 0, 0);
        final TextView dLt = (TextView) makeVpadButton("◀", Color.parseColor("#661E293B"), 32, 0, 0);
        final TextView dRt = (TextView) makeVpadButton("▶", Color.parseColor("#661E293B"), 32, 0, 0);
        dUp.setOnTouchListener(null); dDn.setOnTouchListener(null);
        dLt.setOnTouchListener(null); dRt.setOnTouchListener(null);
        dpadBox.addView(dUp, new FrameLayout.LayoutParams(dpBtnSz, dpBtnSz, Gravity.TOP | Gravity.CENTER_HORIZONTAL));
        dpadBox.addView(dDn, new FrameLayout.LayoutParams(dpBtnSz, dpBtnSz, Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL));
        dpadBox.addView(dLt, new FrameLayout.LayoutParams(dpBtnSz, dpBtnSz, Gravity.START | Gravity.CENTER_VERTICAL));
        dpadBox.addView(dRt, new FrameLayout.LayoutParams(dpBtnSz, dpBtnSz, Gravity.END | Gravity.CENTER_VERTICAL));
        final int[] activePid = new int[]{-1};
        dpadBox.setOnTouchListener((v, ev) -> {
            int act = ev.getActionMasked();
            if (act == MotionEvent.ACTION_DOWN || act == MotionEvent.ACTION_POINTER_DOWN) {
                if (activePid[0] == -1) activePid[0] = ev.getPointerId(ev.getActionIndex());
            } else if (act == MotionEvent.ACTION_CANCEL || act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_POINTER_UP) {
                int upPid = ev.getPointerId(ev.getActionIndex());
                if (act == MotionEvent.ACTION_CANCEL || act == MotionEvent.ACTION_UP || upPid == activePid[0]) {
                    activePid[0] = -1;
                    gpButtons &= ~0x0F;
                    dUp.setAlpha(0.75f); dDn.setAlpha(0.75f); dLt.setAlpha(0.75f); dRt.setAlpha(0.75f);
                    sendGamepadState(true);
                }
                return true;
            }
            int pIdx = activePid[0] != -1 ? ev.findPointerIndex(activePid[0]) : -1;
            if (pIdx < 0) return true;
            float cx = v.getWidth() * 0.5f;
            float cy = v.getHeight() * 0.5f;
            float dx = ev.getX(pIdx) - cx;
            float dy = ev.getY(pIdx) - cy;
            float r = (float) Math.hypot(dx, dy);
            int prevBits = gpButtons & 0x0F;
            int bits = 0;
            if (r > dp(8)) {
                double ang = Math.toDegrees(Math.atan2(dy, dx)); // -180..180, 0=right, -90=up
                if (ang > -157.5 && ang < -22.5) bits |= (1 << 0); // UP
                if (ang > 22.5 && ang < 157.5) bits |= (1 << 1);   // DOWN
                if (ang > 112.5 || ang < -112.5) bits |= (1 << 2); // LEFT
                if (ang > -67.5 && ang < 67.5) bits |= (1 << 3);   // RIGHT
            }
            if (bits != prevBits) {
                gpButtons = (gpButtons & ~0x0F) | bits;
                dUp.setAlpha((bits & 1) != 0 ? 1.0f : 0.70f);
                dDn.setAlpha((bits & 2) != 0 ? 1.0f : 0.70f);
                dLt.setAlpha((bits & 4) != 0 ? 1.0f : 0.70f);
                dRt.setAlpha((bits & 8) != 0 ? 1.0f : 0.70f);
                v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
                sendGamepadState(true);
            }
            return true;
        });
        return dpadBox;
    }

    private void buildVirtualGamepadOverlay(FrameLayout root) {
        virtualPadOverlay = new FrameLayout(this);
        virtualPadOverlay.setVisibility(View.GONE);
        padGroups.clear();

        int stickSize = dp(112);
        int nubSize = dp(42);

        // --- LEFT SIDE: Left Analog Stick (Move) + L3 + Continuous 8-Way D-Pad + LT/LB ---
        View leftStickBase = wrapDraggablePadGroup("left_stick", buildVirtualStick(stickSize, nubSize, Color.parseColor("#CC7C3AED"), false));
        FrameLayout.LayoutParams lsLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.START | Gravity.BOTTOM);
        lsLp.leftMargin = dp(24);
        lsLp.bottomMargin = dp(20);
        virtualPadOverlay.addView(leftStickBase, lsLp);

        int dpBoxSz = dp(96);
        int dpBtnSz = dp(32);
        FrameLayout dpadRaw = buildContinuousDpad(dpBoxSz, dpBtnSz);
        dpadRaw.setLayoutParams(new FrameLayout.LayoutParams(dpBoxSz, dpBoxSz));
        View dpadBox = wrapDraggablePadGroup("dpad", dpadRaw);
        FrameLayout.LayoutParams dpLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.START | Gravity.BOTTOM);
        dpLp.leftMargin = dp(148);
        dpLp.bottomMargin = dp(16);
        virtualPadOverlay.addView(dpadBox, dpLp);

        View l3Raw = makeVpadButton("L3", Color.parseColor("#77312E81"), 32, 1 << 6, 0);
        l3Raw.setLayoutParams(new FrameLayout.LayoutParams(dp(44), dp(30)));
        View l3Btn = wrapDraggablePadGroup("l3", l3Raw);
        FrameLayout.LayoutParams l3Lp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.START | Gravity.BOTTOM);
        l3Lp.leftMargin = dp(152);
        l3Lp.bottomMargin = dp(122);
        virtualPadOverlay.addView(l3Btn, l3Lp);

        LinearLayout leftShRaw = new LinearLayout(this);
        leftShRaw.setOrientation(LinearLayout.HORIZONTAL);
        View ltBtn = makeVpadButton("LT", Color.parseColor("#661E293B"), 40, 0, 1);
        View lbBtn = makeVpadButton("LB", Color.parseColor("#661E293B"), 40, 1 << 8, 0);
        LinearLayout.LayoutParams shLp = new LinearLayout.LayoutParams(dp(56), dp(34));
        shLp.rightMargin = dp(8);
        leftShRaw.addView(ltBtn, shLp);
        leftShRaw.addView(lbBtn, new LinearLayout.LayoutParams(dp(56), dp(34)));
        View leftSh = wrapDraggablePadGroup("left_sh", leftShRaw);
        FrameLayout.LayoutParams lshLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.START | Gravity.TOP);
        lshLp.leftMargin = dp(24);
        lshLp.topMargin = dp(14);
        virtualPadOverlay.addView(leftSh, lshLp);

        // --- RIGHT SIDE: Right Analog Stick (360° Camera) + R3 + Xbox ABXY Diamond + RB/RT ---
        View rightStickBase = wrapDraggablePadGroup("right_stick", buildVirtualStick(stickSize, nubSize, Color.parseColor("#CC06B6D4"), true));
        FrameLayout.LayoutParams rsLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.END | Gravity.BOTTOM);
        rsLp.rightMargin = dp(168);
        rsLp.bottomMargin = dp(18);
        virtualPadOverlay.addView(rightStickBase, rsLp);

        View r3Raw = makeVpadButton("R3", Color.parseColor("#770E7490"), 32, 1 << 7, 0);
        r3Raw.setLayoutParams(new FrameLayout.LayoutParams(dp(44), dp(30)));
        View r3Btn = wrapDraggablePadGroup("r3", r3Raw);
        FrameLayout.LayoutParams r3Lp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.END | Gravity.BOTTOM);
        r3Lp.rightMargin = dp(200);
        r3Lp.bottomMargin = dp(138);
        virtualPadOverlay.addView(r3Btn, r3Lp);

        FrameLayout abxyRaw = new FrameLayout(this);
        int boxSz = dp(140);
        int bSz = dp(46);
        abxyRaw.setLayoutParams(new FrameLayout.LayoutParams(boxSz, boxSz));
        View bY = makeVpadButton("Y", Color.parseColor("#99D97706"), 46, 1 << 15, 0);
        View bA = makeVpadButton("A", Color.parseColor("#9916A34A"), 46, 1 << 12, 0);
        View bX = makeVpadButton("X", Color.parseColor("#992563EB"), 46, 1 << 14, 0);
        View bB = makeVpadButton("B", Color.parseColor("#99DC2626"), 46, 1 << 13, 0);
        abxyRaw.addView(bY, new FrameLayout.LayoutParams(bSz, bSz, Gravity.TOP | Gravity.CENTER_HORIZONTAL));
        abxyRaw.addView(bA, new FrameLayout.LayoutParams(bSz, bSz, Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL));
        abxyRaw.addView(bX, new FrameLayout.LayoutParams(bSz, bSz, Gravity.START | Gravity.CENTER_VERTICAL));
        abxyRaw.addView(bB, new FrameLayout.LayoutParams(bSz, bSz, Gravity.END | Gravity.CENTER_VERTICAL));
        View abxyBox = wrapDraggablePadGroup("abxy", abxyRaw);
        FrameLayout.LayoutParams abLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.END | Gravity.BOTTOM);
        abLp.rightMargin = dp(18);
        abLp.bottomMargin = dp(18);
        virtualPadOverlay.addView(abxyBox, abLp);

        LinearLayout rightShRaw = new LinearLayout(this);
        rightShRaw.setOrientation(LinearLayout.HORIZONTAL);
        View rbBtn = makeVpadButton("RB", Color.parseColor("#661E293B"), 40, 1 << 9, 0);
        View rtBtn = makeVpadButton("RT", Color.parseColor("#661E293B"), 40, 0, 2);
        LinearLayout.LayoutParams rshItem = new LinearLayout.LayoutParams(dp(56), dp(34));
        rshItem.rightMargin = dp(8);
        rightShRaw.addView(rbBtn, rshItem);
        rightShRaw.addView(rtBtn, new LinearLayout.LayoutParams(dp(56), dp(34)));
        View rightSh = wrapDraggablePadGroup("right_sh", rightShRaw);
        FrameLayout.LayoutParams rshLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.END | Gravity.TOP);
        rshLp.rightMargin = dp(18);
        rshLp.topMargin = dp(14);
        virtualPadOverlay.addView(rightSh, rshLp);

        LinearLayout midRaw = new LinearLayout(this);
        midRaw.setOrientation(LinearLayout.HORIZONTAL);
        View backBtn = makeVpadButton("BACK", Color.parseColor("#66312E81"), 34, 1 << 5, 0);
        View startBtn = makeVpadButton("START", Color.parseColor("#66312E81"), 34, 1 << 4, 0);
        LinearLayout.LayoutParams mLp = new LinearLayout.LayoutParams(dp(54), dp(26));
        mLp.rightMargin = dp(10);
        midRaw.addView(backBtn, mLp);
        midRaw.addView(startBtn, new LinearLayout.LayoutParams(dp(54), dp(26)));
        View midBtns = wrapDraggablePadGroup("mid", midRaw);
        FrameLayout.LayoutParams midFrameLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL);
        midFrameLp.bottomMargin = dp(10);
        virtualPadOverlay.addView(midBtns, midFrameLp);

        // Floating Layout Editor Toolbar (top-center when padEditMode is ON)
        padEditorBar = new LinearLayout(this);
        padEditorBar.setOrientation(LinearLayout.HORIZONTAL);
        padEditorBar.setBackground(pillBg(Color.parseColor("#EE141026"), Color.parseColor("#CCF59E0B"), 12));
        padEditorBar.setPadding(dp(8), dp(4), dp(8), dp(4));
        padEditorBar.setVisibility(View.GONE);
        String[] edLabels = new String[]{"RPG", "Race", "Sz-", "Sz+", "Op-", "Op+", "Test", "Reset", "Done"};
        for (final String lbl : edLabels) {
            Button eb = new Button(this);
            eb.setText(lbl);
            eb.setAllCaps(false);
            eb.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
            eb.setTextColor(Color.WHITE);
            eb.setPadding(dp(7), dp(2), dp(7), dp(2));
            eb.setMinWidth(0); eb.setMinimumWidth(0);
            eb.setMinHeight(dp(28)); eb.setMinimumHeight(dp(28));
            eb.setBackground(pillBg(
                "Done".equals(lbl) ? Color.parseColor("#16A34A") : Color.parseColor("#334155"),
                Color.parseColor("#64748B"), 8));
            LinearLayout.LayoutParams elp = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(28));
            elp.rightMargin = dp(4);
            eb.setOnClickListener(v -> {
                if ("RPG".equals(lbl)) applyPadPreset("rpg");
                else if ("Race".equals(lbl)) applyPadPreset("racing");
                else if ("Sz-".equals(lbl)) { padScale = Math.max(0.75f, padScale - 0.1f); applyPadScaleAndAlpha(); savePadLayout(); }
                else if ("Sz+".equals(lbl)) { padScale = Math.min(1.35f, padScale + 0.1f); applyPadScaleAndAlpha(); savePadLayout(); }
                else if ("Op-".equals(lbl)) { padAlpha = Math.max(0.35f, padAlpha - 0.1f); applyPadScaleAndAlpha(); savePadLayout(); }
                else if ("Op+".equals(lbl)) { padAlpha = Math.min(1.0f, padAlpha + 0.1f); applyPadScaleAndAlpha(); savePadLayout(); }
                else if ("Test".equals(lbl)) {
                    padTesterVisible = !padTesterVisible;
                    if (padTesterView != null) padTesterView.setVisibility(padTesterVisible ? View.VISIBLE : View.GONE);
                } else if ("Reset".equals(lbl)) applyPadPreset("default");
                else if ("Done".equals(lbl)) togglePadEditMode();
            });
            padEditorBar.addView(eb, elp);
        }
        FrameLayout.LayoutParams edBarLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        edBarLp.topMargin = dp(10);
        virtualPadOverlay.addView(padEditorBar, edBarLp);

        // Live Local Input Tester Overlay
        padTesterView = new TextView(this);
        padTesterView.setTextColor(Color.parseColor("#6EE7B7"));
        padTesterView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        padTesterView.setTypeface(Typeface.MONOSPACE);
        padTesterView.setBackground(pillBg(Color.parseColor("#CC0F172A"), Color.parseColor("#6634D399"), 10));
        padTesterView.setPadding(dp(10), dp(6), dp(10), dp(6));
        padTesterView.setVisibility(View.GONE);
        FrameLayout.LayoutParams ptLp = new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.TOP | Gravity.CENTER_HORIZONTAL);
        ptLp.topMargin = dp(48);
        virtualPadOverlay.addView(padTesterView, ptLp);

        loadPadLayout();

        root.addView(virtualPadOverlay, new FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
    }

    @Override
    protected void onPause() {
        super.onPause();
        resetGamepadNeutral();
        // Give sendExecutor 60ms to flush the neutral gamepad frame before closing sockets!
        try { Thread.sleep(60); } catch (InterruptedException ignored) {}
        stopStream();
        stopAudio();
    }

    @Override
    protected void onResume() {
        super.onResume();
        enterImmersive();
        if (activeSurface != null && !running) {
            restartStream();
        }
    }

    @Override
    protected void onDestroy() {
        if (inputDeviceListener != null) {
            try {
                android.hardware.input.InputManager im =
                    (android.hardware.input.InputManager) getSystemService(INPUT_SERVICE);
                if (im != null) im.unregisterInputDeviceListener(inputDeviceListener);
            } catch (Exception ignored) {}
            inputDeviceListener = null;
        }
        if (altHeld) sendMod("alt", false);
        stopStream();
        stopAudio();
        sendExecutor.shutdownNow();
        super.onDestroy();
    }
}
