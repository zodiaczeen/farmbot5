package com.personal.farmbot5;

import android.content.Context;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Enumeration;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Pure-Java Direct P2P UDP video + unordered 0-retransmit gamepad client with RFC 5389 STUN
 * hole-punching and lightweight XOR Parity FEC (recovers single lost packets in 0ms!).
 *
 * Bypasses Cloudflare Tunnel whenever NAT permits direct UDP; falls back seamlessly to
 * Dual-Socket Cloudflare WebSocket if campus firewalls block UDP.
 */
public class UdpP2pClient {
    public interface Listener {
        void onP2pConnected(String peerDesc, String streamInfoJson);
        void onVideoPacket(byte[] framedAu); // [isKey(1B)][tsMs(4B)][Annex-B AU]
        void onControlReply(JSONObject msg);
        void onFallbackToWs(String reason);
    }

    private static final byte[] MAGIC = new byte[]{'F', 'B', '6', 'U'};
    private static final int PKT_HELLO = 1;
    private static final int PKT_HELLO_ACK = 2;
    private static final int PKT_VIDEO_CHUNK = 3;
    private static final int PKT_CONTROL = 4;
    private static final int PKT_CONTROL_REPLY = 5;
    private static final int PKT_NACK_KF = 6;
    private static final int PKT_BYE = 7;
    private static final int PKT_FEC_PARITY = 8;
    private static final int HEADER_LEN = 13;
    private static final int STUN_MAGIC = 0x2112A442;

    private final Context ctx;
    private final Listener listener;
    private final AtomicBoolean closed = new AtomicBoolean(false);
    private final AtomicBoolean active = new AtomicBoolean(false);
    private final SecureRandom rng = new SecureRandom();
    private final Object sendLock = new Object();

    private volatile DatagramSocket sock;
    private volatile InetAddress peerAddr;
    private volatile int peerPort;
    private volatile byte[] tokenBytes;
    private volatile byte[] tokenPrefix;
    private volatile String remoteSessionId = "";
    private volatile long lastRxMs = 0L;
    private volatile long lastVideoProgressMs = 0L;
    private volatile boolean handshakeDone = false;
    private volatile boolean notifiedConnected = false;
    private volatile String pendingInfoJson = "";
    private volatile String activeTransportLabel = "udp-p2p";
    private volatile String activeRouteMode = "auto";
    private final java.util.concurrent.ConcurrentHashMap<String, Long> candidateRttsMs = new java.util.concurrent.ConcurrentHashMap<>();

    public String getActiveTransportLabel() {
        return activeTransportLabel;
    }

    public String getActiveRouteMode() {
        return activeRouteMode;
    }

    public JSONObject getCandidateRttsJson() {
        JSONObject out = new JSONObject();
        for (Map.Entry<String, Long> e : candidateRttsMs.entrySet()) {
            try { out.put(e.getKey(), e.getValue()); } catch (Exception ignored) {}
        }
        return out;
    }
    private final java.util.ArrayDeque<Long> lossEpisodeTimestamps = new java.util.ArrayDeque<>();
    private final java.util.TreeMap<Long, byte[]> reorderPending = new java.util.TreeMap<>();
    private int reorderedRepaired = 0;
    private int latePacketsDropped = 0;
    private int ctrlSeq = 0;
    private final java.util.concurrent.atomic.AtomicInteger fbFramesRx = new java.util.concurrent.atomic.AtomicInteger(0);
    private final java.util.concurrent.atomic.AtomicInteger fbFramesLost = new java.util.concurrent.atomic.AtomicInteger(0);
    private final java.util.concurrent.atomic.AtomicInteger fbFecRecovered = new java.util.concurrent.atomic.AtomicInteger(0);

    public int[] drainFeedbackCounters() {
        return new int[]{
            fbFramesRx.getAndSet(0),
            fbFramesLost.getAndSet(0),
            fbFecRecovered.getAndSet(0),
        };
    }

    private static final class FecGroup {
        final int groupStart;
        final int groupLen;
        final int lenXor;
        final byte[] parity;
        FecGroup(int gs, int gl, int lx, byte[] p) {
            this.groupStart = gs;
            this.groupLen = gl;
            this.lenXor = lx;
            this.parity = p;
        }
    }

    private static final class FrameSlot {
        final long frameId;
        final int chunkCnt;
        final boolean isKey;
        final int tsMs;
        final long createdMs = System.currentTimeMillis();
        final byte[][] chunks;
        int received = 0;
        final List<FecGroup> fecs = new ArrayList<>(4);
        FrameSlot(long fid, int cnt, boolean key, int ts) {
            this.frameId = fid;
            this.chunkCnt = cnt;
            this.isKey = key;
            this.tsMs = ts;
            this.chunks = new byte[cnt][];
        }
    }

    private final Map<Long, FrameSlot> slots = new HashMap<>();
    private long lastEmittedFrameId = -1L;
    private long lastNackMs = 0L;
    private boolean awaitingKeyframe = false;
    private long awaitingKeyframeSinceMs = 0L;
    private int consecutiveLossEvents = 0;

    public UdpP2pClient(Context ctx, Listener listener) {
        this.ctx = ctx.getApplicationContext();
        this.listener = listener;
    }

    public boolean isActive() {
        return active.get() && !closed.get();
    }

    public void startAsync(String target, String quality, int fps, String codec, boolean gaming) {
        startAsync(target, quality, fps, codec, gaming, false, "", "auto");
    }

    public void startAsync(String target, String quality, int fps, String codec, boolean gaming, boolean preferLan, String runId) {
        startAsync(target, quality, fps, codec, gaming, preferLan, runId, "auto");
    }

    public void startAsync(String target, String quality, int fps, String codec, boolean gaming, boolean preferLan, String runId, String routeMode) {
        final String mode = (routeMode != null && !routeMode.isEmpty()) ? routeMode.trim().toLowerCase() : "auto";
        this.activeRouteMode = mode;
        new Thread(() -> runSession(target, quality, fps, codec, gaming, preferLan, runId, mode), "FarmBot7-UdpP2P").start();
    }

    public boolean sendControlJson(String jsonText) {
        if (!isActive() || jsonText == null) return false;
        DatagramSocket s = sock;
        InetAddress addr = peerAddr;
        int port = peerPort;
        byte[] pref = tokenPrefix;
        if (s == null || addr == null || port <= 0 || pref == null) return false;
        try {
            byte[] jb = jsonText.getBytes(StandardCharsets.UTF_8);
            int seq;
            synchronized (sendLock) {
                seq = ++ctrlSeq;
            }
            byte[] pkt = new byte[HEADER_LEN + 4 + jb.length];
            System.arraycopy(MAGIC, 0, pkt, 0, 4);
            pkt[4] = (byte) PKT_CONTROL;
            System.arraycopy(pref, 0, pkt, 5, 8);
            pkt[13] = (byte) ((seq >> 24) & 0xFF);
            pkt[14] = (byte) ((seq >> 16) & 0xFF);
            pkt[15] = (byte) ((seq >> 8) & 0xFF);
            pkt[16] = (byte) (seq & 0xFF);
            System.arraycopy(jb, 0, pkt, 17, jb.length);
            synchronized (sendLock) {
                s.send(new DatagramPacket(pkt, pkt.length, addr, port));
            }
            return true;
        } catch (Exception ignored) {
            return false;
        }
    }

    private void sendRaw(byte[] pkt, InetAddress addr, int port) {
        DatagramSocket s = sock;
        if (s == null || addr == null || port <= 0 || closed.get()) return;
        try {
            synchronized (sendLock) {
                s.send(new DatagramPacket(pkt, pkt.length, addr, port));
            }
        } catch (Exception ignored) {}
    }

    private byte[] buildPacket(int type, byte[] body) {
        int blen = body != null ? body.length : 0;
        byte[] pkt = new byte[HEADER_LEN + blen];
        System.arraycopy(MAGIC, 0, pkt, 0, 4);
        pkt[4] = (byte) (type & 0xFF);
        System.arraycopy(tokenPrefix, 0, pkt, 5, 8);
        if (blen > 0) System.arraycopy(body, 0, pkt, HEADER_LEN, blen);
        return pkt;
    }

    private static boolean isPrivateLanIp(String ip) {
        if (ip == null) return false;
        if (ip.startsWith("192.168.") || ip.startsWith("10.") || ip.startsWith("127.")) return true;
        if (ip.startsWith("172.")) {
            String[] p = ip.split("\\.");
            if (p.length == 4) {
                try {
                    int b = Integer.parseInt(p[1]);
                    return b >= 16 && b <= 31;
                } catch (Exception ignored) {}
            }
        }
        return false;
    }

    private static String getLocalIpv4() {
        try {
            Enumeration<NetworkInterface> en = NetworkInterface.getNetworkInterfaces();
            while (en != null && en.hasMoreElements()) {
                NetworkInterface ni = en.nextElement();
                if (!ni.isUp() || ni.isLoopback()) continue;
                Enumeration<InetAddress> addrs = ni.getInetAddresses();
                while (addrs.hasMoreElements()) {
                    InetAddress a = addrs.nextElement();
                    if (a instanceof Inet4Address && !a.isLoopbackAddress()) {
                        return a.getHostAddress();
                    }
                }
            }
        } catch (Exception ignored) {}
        return "";
    }

    private static String[] stunDiscover(DatagramSocket s, SecureRandom rng) {
        String[][] servers = {
            {"stun.l.google.com", "19302"},
            {"stun.cloudflare.com", "3478"},
        };
        try {
            s.setSoTimeout(550);
            for (String[] srv : servers) {
                try {
                    byte[] tx = new byte[12];
                    rng.nextBytes(tx);
                    byte[] req = new byte[20];
                    req[0] = 0x00; req[1] = 0x01; // Binding Request
                    req[2] = 0x00; req[3] = 0x00;
                    req[4] = (byte) ((STUN_MAGIC >> 24) & 0xFF);
                    req[5] = (byte) ((STUN_MAGIC >> 16) & 0xFF);
                    req[6] = (byte) ((STUN_MAGIC >> 8) & 0xFF);
                    req[7] = (byte) (STUN_MAGIC & 0xFF);
                    System.arraycopy(tx, 0, req, 8, 12);
                    InetAddress sa = InetAddress.getByName(srv[0]);
                    int sp = Integer.parseInt(srv[1]);
                    s.send(new DatagramPacket(req, req.length, sa, sp));
                    byte[] buf = new byte[512];
                    DatagramPacket dp = new DatagramPacket(buf, buf.length);
                    s.receive(dp);
                    int len = dp.getLength();
                    if (len < 20) continue;
                    int mtype = ((buf[0] & 0xFF) << 8) | (buf[1] & 0xFF);
                    int mlen = ((buf[2] & 0xFF) << 8) | (buf[3] & 0xFF);
                    int cookie = ((buf[4] & 0xFF) << 24) | ((buf[5] & 0xFF) << 16) | ((buf[6] & 0xFF) << 8) | (buf[7] & 0xFF);
                    if (mtype != 0x0101 || cookie != STUN_MAGIC) continue;
                    int pos = 20;
                    int end = Math.min(len, 20 + mlen);
                    while (pos + 4 <= end) {
                        int atype = ((buf[pos] & 0xFF) << 8) | (buf[pos + 1] & 0xFF);
                        int alen = ((buf[pos + 2] & 0xFF) << 8) | (buf[pos + 3] & 0xFF);
                        pos += 4;
                        if (pos + alen > end) break;
                        if (atype == 0x0020 && alen >= 8 && (buf[pos + 1] & 0xFF) == 0x01) {
                            int xport = (((buf[pos + 2] & 0xFF) << 8) | (buf[pos + 3] & 0xFF)) ^ (STUN_MAGIC >>> 16);
                            int b0 = (buf[pos + 4] & 0xFF) ^ ((STUN_MAGIC >> 24) & 0xFF);
                            int b1 = (buf[pos + 5] & 0xFF) ^ ((STUN_MAGIC >> 16) & 0xFF);
                            int b2 = (buf[pos + 6] & 0xFF) ^ ((STUN_MAGIC >> 8) & 0xFF);
                            int b3 = (buf[pos + 7] & 0xFF) ^ (STUN_MAGIC & 0xFF);
                            return new String[]{b0 + "." + b1 + "." + b2 + "." + b3, String.valueOf(xport)};
                        }
                        if (atype == 0x0001 && alen >= 8 && (buf[pos + 1] & 0xFF) == 0x01) {
                            int mport = ((buf[pos + 2] & 0xFF) << 8) | (buf[pos + 3] & 0xFF);
                            String ip = (buf[pos + 4] & 0xFF) + "." + (buf[pos + 5] & 0xFF) + "."
                                + (buf[pos + 6] & 0xFF) + "." + (buf[pos + 7] & 0xFF);
                            return new String[]{ip, String.valueOf(mport)};
                        }
                        pos += (alen + 3) & ~3;
                    }
                } catch (Exception ignored) {}
            }
        } catch (Exception ignored) {}
        return new String[]{"", "0"};
    }

    private static byte[] hexToBytes(String hex) {
        if (hex == null || (hex.length() & 1) != 0) return null;
        int n = hex.length() / 2;
        byte[] out = new byte[n];
        for (int i = 0; i < n; i++) {
            out[i] = (byte) Integer.parseInt(hex.substring(i * 2, i * 2 + 2), 16);
        }
        return out;
    }

    private void runSession(String target, String quality, int fps, String codec, boolean gaming, boolean preferLan, String runId, String routeMode) {
        try {
            if ("cloudflare".equals(routeMode)) return;
            DatagramSocket s = new DatagramSocket();
            s.setReceiveBufferSize(512 * 1024);
            s.setSendBufferSize(256 * 1024);
            // DSCP Expedited Forwarding (EF = 46 -> 0xB8): maps to Wi-Fi WMM AC_VO & cellular priority queue
            try { s.setTrafficClass(0xB8); } catch (Exception ignored) {}
            this.sock = s;

            boolean skipStun = preferLan && !"wan_direct".equals(routeMode) && !"azure".equals(routeMode);
            String localIp = getLocalIpv4();
            int localPort = s.getLocalPort();
            String[] stun = skipStun ? new String[]{"", "0"} : stunDiscover(s, rng);
            if (closed.get()) return;

            JSONObject req = new JSONObject();
            req.put("target", target);
            req.put("quality", quality);
            req.put("fps", fps);
            req.put("codec", codec);
            req.put("gaming", gaming);
            req.put("prefer_lan", "lan".equals(routeMode) || (preferLan && "auto".equals(routeMode)));
            req.put("route_mode", routeMode);
            if (runId != null && !runId.isEmpty()) req.put("run_id", runId);
            req.put("client_local_ip", localIp);
            req.put("client_local_port", localPort);
            req.put("client_public_ip", stun[0]);
            req.put("client_public_port", Integer.parseInt(stun[1]));

            JSONObject resp = FarmBotApi.postJson(ctx, "/api/p2p/offer", req);
            if (closed.get() || resp == null || !resp.optBoolean("ok", false)) return;

            remoteSessionId = resp.optString("session_id", "");
            tokenBytes = hexToBytes(resp.optString("token", ""));
            if (tokenBytes == null || tokenBytes.length < 16) return;
            tokenPrefix = Arrays.copyOf(tokenBytes, 8);

            final String turnSource = resp.optString("turn_source", "");
            final String relayLabel = "custom_turn".equals(turnSource) ? "udp-azure-turn" : "udp-cf-turn";
            final List<Object[]> lanCandidates = new ArrayList<>();
            final List<Object[]> stunCandidates = new ArrayList<>();
            final List<Object[]> relayCandidates = new ArrayList<>();
            final java.util.concurrent.ConcurrentHashMap<String, String> endpointLabels = new java.util.concurrent.ConcurrentHashMap<>();
            final java.util.concurrent.ConcurrentHashMap<String, Long> firstSentMs = new java.util.concurrent.ConcurrentHashMap<>();
            candidateRttsMs.clear();

            int hostLocalPort = resp.optInt("host_port", 0);
            JSONArray lanArr = resp.optJSONArray("host_lan_ips");
            if (lanArr != null && hostLocalPort > 0 && !"wan_direct".equals(routeMode) && !"azure".equals(routeMode)) {
                for (int i = 0; i < lanArr.length(); i++) {
                    String lip = lanArr.optString(i, "");
                    if (!lip.isEmpty()) {
                        try {
                            InetAddress ia = InetAddress.getByName(lip);
                            lanCandidates.add(new Object[]{ia, hostLocalPort});
                            endpointLabels.put(ia.getHostAddress() + ":" + hostLocalPort, "udp-lan");
                        } catch (Exception ignored) {}
                    }
                }
            }
            String stunIp = resp.optString("host_stun_ip", "");
            int stunPort = resp.optInt("host_stun_port", 0);
            String relayIp = resp.optString("host_relay_ip", "");
            int relayPort = resp.optInt("host_relay_port", 0);
            String pubIp = resp.optString("host_public_ip", "");
            int pubPort = resp.optInt("host_public_port", 0);
            if (!"lan".equals(routeMode) && !"azure".equals(routeMode) && !stunIp.isEmpty() && stunPort > 0) {
                try {
                    InetAddress ia = InetAddress.getByName(stunIp);
                    stunCandidates.add(new Object[]{ia, stunPort});
                    endpointLabels.put(ia.getHostAddress() + ":" + stunPort, "udp-direct-wan");
                } catch (Exception ignored) {}
            }
            if (!"lan".equals(routeMode) && !"wan_direct".equals(routeMode) && !relayIp.isEmpty() && relayPort > 0) {
                try {
                    InetAddress ia = InetAddress.getByName(relayIp);
                    relayCandidates.add(new Object[]{ia, relayPort});
                    endpointLabels.put(ia.getHostAddress() + ":" + relayPort, relayLabel);
                } catch (Exception ignored) {}
            }
            // Backwards compatibility with older hosts that only send host_public_ip/port
            if (!"lan".equals(routeMode) && stunCandidates.isEmpty() && relayCandidates.isEmpty() && !pubIp.isEmpty() && pubPort > 0) {
                try {
                    InetAddress ia = InetAddress.getByName(pubIp);
                    boolean isRelay = resp.optBoolean("turn_relay", false) || "azure".equals(routeMode);
                    if (isRelay) {
                        relayCandidates.add(new Object[]{ia, pubPort});
                        endpointLabels.put(ia.getHostAddress() + ":" + pubPort, relayLabel);
                    } else {
                        stunCandidates.add(new Object[]{ia, pubPort});
                        endpointLabels.put(ia.getHostAddress() + ":" + pubPort, "udp-direct-wan");
                    }
                } catch (Exception ignored) {}
            }
            if (lanCandidates.isEmpty() && stunCandidates.isEmpty() && relayCandidates.isEmpty()) return;

            final boolean raceWanBestRtt = "auto".equals(routeMode) && !stunCandidates.isEmpty() && !relayCandidates.isEmpty();
            final byte[] helloPkt = buildPacket(PKT_HELLO, tokenBytes);
            Thread puncher = new Thread(() -> {
                long startPunch = System.currentTimeMillis();
                long endPunch = startPunch + 3000L;
                while (!closed.get() && !handshakeDone && !active.get() && System.currentTimeMillis() < endPunch) {
                    long nowP = System.currentTimeMillis();
                    long elapsed = nowP - startPunch;
                    // Tier 1 (0ms): Direct LAN UDP (~2-5ms, 0 relay cost)
                    for (Object[] c : lanCandidates) {
                        InetAddress ia = (InetAddress) c[0]; int pt = (Integer) c[1];
                        firstSentMs.putIfAbsent(ia.getHostAddress() + ":" + pt, nowP);
                        sendRaw(helloPkt, ia, pt);
                    }
                    // Tier 2 & 3 (after 220ms LAN head-start): punch Direct STUN & Best TURN Relay in parallel
                    // so we compare actual measured RTT instead of blindly taking the first responder!
                    long wanDelay = lanCandidates.isEmpty() ? 0L : 220L;
                    if (elapsed >= wanDelay) {
                        for (Object[] c : stunCandidates) {
                            InetAddress ia = (InetAddress) c[0]; int pt = (Integer) c[1];
                            firstSentMs.putIfAbsent(ia.getHostAddress() + ":" + pt, nowP);
                            sendRaw(helloPkt, ia, pt);
                        }
                        for (Object[] c : relayCandidates) {
                            InetAddress ia = (InetAddress) c[0]; int pt = (Integer) c[1];
                            firstSentMs.putIfAbsent(ia.getHostAddress() + ":" + pt, nowP);
                            sendRaw(helloPkt, ia, pt);
                        }
                    }
                    try { Thread.sleep(100); } catch (InterruptedException ignored) { break; }
                }
            }, "FarmBot6-UdpPunch");
            puncher.start();

            s.setSoTimeout(200);
            byte[] buf = new byte[2048];
            DatagramPacket dp = new DatagramPacket(buf, buf.length);
            long startWaitMs = System.currentTimeMillis();
            long lastKeepaliveMs = startWaitMs;
            long bestPickDeadlineMs = 0L;
            InetAddress bestAddr = null;
            int bestPort = 0;
            String bestLabel = "udp-p2p";
            long bestRttMs = Long.MAX_VALUE;
            notifiedConnected = false;
            handshakeDone = false;
            pendingInfoJson = "";
            lastVideoProgressMs = 0L;
            lossEpisodeTimestamps.clear();

            while (!closed.get()) {
                long now = System.currentTimeMillis();
                // Commit lowest-RTT WAN winner once the 200ms comparison window expires
                if (!handshakeDone && bestAddr != null && bestPickDeadlineMs > 0L && now >= bestPickDeadlineMs) {
                    peerAddr = bestAddr;
                    peerPort = bestPort;
                    activeTransportLabel = bestLabel;
                    handshakeDone = true;
                    // Re-confirm winning path so farmbot7_nvenc.exe locks onto the lowest-latency peer
                    sendRaw(helloPkt, peerAddr, peerPort);
                }
                // N2: Stay on WebSocket if UDP fails to deliver a verified keyframe within 3.5s of start!
                if (!active.get() && (now - startWaitMs) > (handshakeDone ? 3500L : 3000L)) {
                    break;
                }
                // N4: Video-progress watchdog runs independently of control/keepalive packets!
                if (active.get() && awaitingKeyframe && awaitingKeyframeSinceMs > 0L && (now - awaitingKeyframeSinceMs) > 950L) {
                    if (active.getAndSet(false) && listener != null) {
                        listener.onFallbackToWs("Keyframe wait timeout");
                    }
                    break;
                }
                if (active.get() && lastVideoProgressMs > 0L && (now - lastVideoProgressMs) > 1800L) {
                    if (active.getAndSet(false) && listener != null) {
                        listener.onFallbackToWs("UDP video stall");
                    }
                    break;
                }
                if (active.get() && lastRxMs > 0L && (now - lastRxMs) > 2600L) {
                    if (active.getAndSet(false) && listener != null) {
                        listener.onFallbackToWs("UDP timeout");
                    }
                    break;
                }
                if ((active.get() || handshakeDone) && (now - lastKeepaliveMs) >= 3000L) {
                    lastKeepaliveMs = now;
                    sendRaw(helloPkt, peerAddr, peerPort);
                }
                try {
                    s.receive(dp);
                } catch (SocketTimeoutException te) {
                    continue;
                }
                int len = dp.getLength();
                if (len < HEADER_LEN) continue;
                if (buf[0] != MAGIC[0] || buf[1] != MAGIC[1] || buf[2] != MAGIC[2] || buf[3] != MAGIC[3]) continue;
                boolean tokOk = true;
                for (int i = 0; i < 8; i++) {
                    if (buf[5 + i] != tokenPrefix[i]) { tokOk = false; break; }
                }
                if (!tokOk) continue;

                int ptype = buf[4] & 0xFF;
                long rxNow = System.currentTimeMillis();
                lastRxMs = rxNow;

                if (ptype == PKT_HELLO_ACK) {
                    InetAddress fromAddr = dp.getAddress();
                    int fromPort = dp.getPort();
                    String epKey = fromAddr.getHostAddress() + ":" + fromPort;
                    String candLabel = endpointLabels.get(epKey);
                    if (candLabel == null) {
                        candLabel = isPrivateLanIp(fromAddr.getHostAddress()) ? "udp-lan" : "udp-direct-wan";
                    }
                    Long sentAt = firstSentMs.get(epKey);
                    long candRtt = (sentAt != null && rxNow >= sentAt) ? (rxNow - sentAt) : 50L;
                    candidateRttsMs.put(candLabel, candRtt);
                    if (len > HEADER_LEN + 16) {
                        String infoJson = new String(buf, HEADER_LEN + 16, len - (HEADER_LEN + 16), StandardCharsets.UTF_8);
                        if (!infoJson.isEmpty()) pendingInfoJson = infoJson;
                    }
                    if (!handshakeDone) {
                        if ("udp-lan".equals(candLabel) || !raceWanBestRtt) {
                            peerAddr = fromAddr;
                            peerPort = fromPort;
                            activeTransportLabel = candLabel;
                            handshakeDone = true;
                        } else {
                            // Compare WAN Direct STUN vs TURN Relay RTT (prefer direct WAN if within 12ms tie!)
                            boolean better = (bestAddr == null)
                                || ("udp-direct-wan".equals(candLabel) && candRtt <= bestRttMs + 12L)
                                || (!"udp-direct-wan".equals(bestLabel) && candRtt < bestRttMs)
                                || ("udp-direct-wan".equals(bestLabel) && candRtt + 12L < bestRttMs);
                            if (better) {
                                bestAddr = fromAddr;
                                bestPort = fromPort;
                                bestLabel = candLabel;
                                bestRttMs = candRtt;
                            }
                            if (bestPickDeadlineMs == 0L) {
                                bestPickDeadlineMs = rxNow + 200L;
                            }
                            // If both direct WAN and TURN relay answered, commit winner immediately!
                            if (candidateRttsMs.containsKey("udp-direct-wan") && candidateRttsMs.containsKey(relayLabel)) {
                                peerAddr = bestAddr;
                                peerPort = bestPort;
                                activeTransportLabel = bestLabel;
                                handshakeDone = true;
                                sendRaw(helloPkt, peerAddr, peerPort);
                            }
                        }
                    }
                } else if (ptype == PKT_VIDEO_CHUNK) {
                    if (!handshakeDone && bestAddr != null) {
                        peerAddr = bestAddr;
                        peerPort = bestPort;
                        activeTransportLabel = bestLabel;
                        handshakeDone = true;
                    }
                    if (len < HEADER_LEN + 11) continue;
                    handleVideoChunk(buf, HEADER_LEN, len - HEADER_LEN);
                } else if (ptype == PKT_FEC_PARITY) {
                    if (len < HEADER_LEN + 14) continue;
                    handleFecParity(buf, HEADER_LEN, len - HEADER_LEN);
                } else if (ptype == PKT_CONTROL_REPLY) {
                    if (len > HEADER_LEN + 4 && listener != null) {
                        try {
                            String txt = new String(buf, HEADER_LEN + 4, len - (HEADER_LEN + 4), StandardCharsets.UTF_8);
                            listener.onControlReply(new JSONObject(txt));
                        } catch (Exception ignored) {}
                    }
                } else if (ptype == PKT_BYE) {
                    if (active.getAndSet(false) && listener != null) {
                        listener.onFallbackToWs("Peer closed UDP");
                    }
                    break;
                }
            }
        } catch (Exception ignored) {
            if (active.getAndSet(false) && listener != null) {
                listener.onFallbackToWs("UDP error");
            }
        } finally {
            close();
        }
    }

    private static long readU32(byte[] b, int off) {
        return ((long) (b[off] & 0xFF) << 24)
            | ((long) (b[off + 1] & 0xFF) << 16)
            | ((long) (b[off + 2] & 0xFF) << 8)
            | (long) (b[off + 3] & 0xFF);
    }

    private void handleVideoChunk(byte[] b, int off, int bodyLen) {
        long fid = readU32(b, off);
        int cIdx = b[off + 4] & 0xFF;
        int cCnt = b[off + 5] & 0xFF;
        boolean isKey = (b[off + 6] & 0x01) != 0;
        int tsMs = (int) readU32(b, off + 7);
        int dataLen = bodyLen - 11;
        if (cCnt <= 0 || cIdx >= cCnt || dataLen < 0) return;
        if (lastEmittedFrameId >= 0 && fid <= lastEmittedFrameId) return;

        FrameSlot slot = slots.get(fid);
        if (slot == null) {
            if (slots.size() >= 4) pruneOldSlots(fid);
            slot = new FrameSlot(fid, cCnt, isKey, tsMs);
            slots.put(fid, slot);
        }
        if (slot.chunks[cIdx] == null) {
            byte[] part = new byte[dataLen];
            System.arraycopy(b, off + 11, part, 0, dataLen);
            slot.chunks[cIdx] = part;
            slot.received++;
        }
        tryFecAndEmit(slot);
    }

    private void handleFecParity(byte[] b, int off, int bodyLen) {
        long fid = readU32(b, off);
        int gStart = b[off + 4] & 0xFF;
        int gLen = b[off + 5] & 0xFF;
        boolean isKey = (b[off + 6] & 0x01) != 0;
        int tsMs = (int) readU32(b, off + 7);
        int lenXor = ((b[off + 11] & 0xFF) << 8) | (b[off + 12] & 0xFF);
        int cCnt = b[off + 13] & 0xFF;
        int pLen = bodyLen - 14;
        if (cCnt <= 0 || gLen < 2 || pLen <= 0) return;
        if (lastEmittedFrameId >= 0 && fid <= lastEmittedFrameId) return;

        FrameSlot slot = slots.get(fid);
        if (slot == null) {
            if (slots.size() >= 4) pruneOldSlots(fid);
            slot = new FrameSlot(fid, cCnt, isKey, tsMs);
            slots.put(fid, slot);
        }
        byte[] parity = new byte[pLen];
        System.arraycopy(b, off + 14, parity, 0, pLen);
        slot.fecs.add(new FecGroup(gStart, gLen, lenXor, parity));
        tryFecAndEmit(slot);
    }

    private void tryFecAndEmit(FrameSlot slot) {
        if (slot.received < slot.chunkCnt && !slot.fecs.isEmpty()) {
            for (FecGroup fg : slot.fecs) {
                int missingIdx = -1;
                int end = Math.min(slot.chunkCnt, fg.groupStart + fg.groupLen);
                for (int i = fg.groupStart; i < end; i++) {
                    if (slot.chunks[i] == null) {
                        if (missingIdx >= 0) { missingIdx = -2; break; }
                        missingIdx = i;
                    }
                }
                if (missingIdx >= 0) {
                    byte[] rec = Arrays.copyOf(fg.parity, fg.parity.length);
                    int recLen = fg.lenXor;
                    for (int i = fg.groupStart; i < end; i++) {
                        if (i == missingIdx) continue;
                        byte[] c = slot.chunks[i];
                        recLen ^= c.length;
                        if (c.length > rec.length) rec = Arrays.copyOf(rec, c.length);
                        for (int j = 0; j < c.length; j++) rec[j] ^= c[j];
                    }
                    if (recLen >= 0 && recLen <= rec.length) {
                        slot.chunks[missingIdx] = Arrays.copyOf(rec, recLen);
                        slot.received++;
                        fbFecRecovered.incrementAndGet();
                    }
                }
            }
        }
        if (slot.received == slot.chunkCnt) {
            int totalBytes = 5;
            for (int i = 0; i < slot.chunkCnt; i++) totalBytes += slot.chunks[i].length;
            byte[] framed = new byte[totalBytes];
            framed[0] = (byte) (slot.isKey ? 1 : 0);
            framed[1] = (byte) ((slot.tsMs >> 24) & 0xFF);
            framed[2] = (byte) ((slot.tsMs >> 16) & 0xFF);
            framed[3] = (byte) ((slot.tsMs >> 8) & 0xFF);
            framed[4] = (byte) (slot.tsMs & 0xFF);
            int p = 5;
            for (int i = 0; i < slot.chunkCnt; i++) {
                byte[] c = slot.chunks[i];
                System.arraycopy(c, 0, framed, p, c.length);
                p += c.length;
            }
            long now = System.currentTimeMillis();
            // N5: Allow a short 12ms reorder window for an immediately preceding incomplete frame before declaring loss!
            if (!slot.isKey && lastEmittedFrameId >= 0L && slot.frameId == lastEmittedFrameId + 2L) {
                FrameSlot prevIncomplete = slots.get(lastEmittedFrameId + 1L);
                if (prevIncomplete != null && (now - prevIncomplete.createdMs) < 12L && reorderPending.size() < 2) {
                    reorderPending.put(slot.frameId, framed);
                    slots.remove(slot.frameId);
                    return;
                }
            }
            boolean skippedIncomplete = false;
            List<Long> stale = new ArrayList<>();
            for (Long k : slots.keySet()) {
                if (k <= slot.frameId) {
                    if (k < slot.frameId) {
                        skippedIncomplete = true;
                        latePacketsDropped++;
                    }
                    stale.add(k);
                }
            }
            for (Long k : stale) slots.remove(k);
            boolean frameGap = (lastEmittedFrameId >= 0L && slot.frameId > lastEmittedFrameId + 1L) || skippedIncomplete;
            lastEmittedFrameId = slot.frameId;
            if (slot.isKey) {
                reorderPending.clear();
                awaitingKeyframe = false;
                awaitingKeyframeSinceMs = 0L;
                // N2: Only commit UDP active and pause WebSocket AFTER proving UDP delivered a usable IDR keyframe!
                if (!notifiedConnected && peerAddr != null && peerPort > 0) {
                    notifiedConnected = true;
                    active.set(true);
                    if (listener != null) {
                        listener.onP2pConnected(peerAddr.getHostAddress() + ":" + peerPort, pendingInfoJson);
                    }
                }
            } else if (frameGap) {
                fbFramesLost.incrementAndGet();
                reorderPending.clear();
                // N4: Sliding 10s loss-episode counter (never cleared by a single keyframe!)
                if (!awaitingKeyframe) {
                    awaitingKeyframe = true;
                    awaitingKeyframeSinceMs = now;
                }
                lossEpisodeTimestamps.addLast(now);
                while (!lossEpisodeTimestamps.isEmpty() && (now - lossEpisodeTimestamps.peekFirst()) > 10000L) {
                    lossEpisodeTimestamps.pollFirst();
                }
                if (now - lastNackMs > 500L) {
                    lastNackMs = now;
                    sendRaw(buildPacket(PKT_NACK_KF, null), peerAddr, peerPort);
                }
                if (lossEpisodeTimestamps.size() >= 4 && active.getAndSet(false) && listener != null) {
                    listener.onFallbackToWs("High UDP packet loss");
                } else if (awaitingKeyframeSinceMs > 0L && (now - awaitingKeyframeSinceMs) > 950L
                        && active.getAndSet(false) && listener != null) {
                    listener.onFallbackToWs("Keyframe wait timeout");
                }
                return;
            } else if (awaitingKeyframe) {
                if (awaitingKeyframeSinceMs > 0L && (now - awaitingKeyframeSinceMs) > 950L) {
                    if (active.getAndSet(false) && listener != null) {
                        listener.onFallbackToWs("Keyframe wait timeout");
                    }
                }
                return;
            }
            if (!notifiedConnected) {
                // Wait for the first UDP keyframe before forwarding packets to decoder
                return;
            }
            lastVideoProgressMs = now;
            fbFramesRx.incrementAndGet();
            if (listener != null) listener.onVideoPacket(framed);
            // Flush any buffered next frame that arrived slightly out-of-order (N5)!
            while (!reorderPending.isEmpty() && reorderPending.firstKey() == lastEmittedFrameId + 1L) {
                long nextFid = reorderPending.firstKey();
                byte[] nextFramed = reorderPending.remove(nextFid);
                lastEmittedFrameId = nextFid;
                reorderedRepaired++;
                fbFramesRx.incrementAndGet();
                if (listener != null && nextFramed != null) listener.onVideoPacket(nextFramed);
            }
        }
    }

    private void pruneOldSlots(long incomingFid) {
        long oldest = Long.MAX_VALUE;
        for (Long k : slots.keySet()) {
            if (k < oldest) oldest = k;
        }
        if (oldest < incomingFid) slots.remove(oldest);
    }

    public void close() {
        if (!closed.compareAndSet(false, true)) return;
        active.set(false);
        try {
            if (tokenPrefix != null && peerAddr != null && peerPort > 0) {
                sendRaw(buildPacket(PKT_BYE, null), peerAddr, peerPort);
            }
        } catch (Exception ignored) {}
        DatagramSocket s = sock;
        sock = null;
        if (s != null) {
            try { s.close(); } catch (Exception ignored) {}
        }
        final String sid = remoteSessionId;
        if (sid != null && !sid.isEmpty()) {
            new Thread(() -> {
                try {
                    JSONObject b = new JSONObject();
                    b.put("session_id", sid);
                    FarmBotApi.postJson(ctx, "/api/p2p/close", b);
                } catch (Exception ignored) {}
            }, "FarmBot6-UdpClose").start();
        }
    }
}
