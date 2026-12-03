package com.personal.farmbot5;

import android.content.Context;
import android.content.SharedPreferences;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;

/**
 * Sends Wake-on-LAN (WoL) UDP Magic Packets on local Wi-Fi (and optional remote WoL webhook for 5G).
 */
public class WakeOnLan {
    public static byte[] parseMac(String macStr) {
        if (macStr == null) return null;
        String clean = macStr.trim().replace("-", ":").replace(".", ":");
        String[] parts = clean.split(":");
        if (parts.length != 6) return null;
        byte[] bytes = new byte[6];
        try {
            for (int i = 0; i < 6; i++) {
                bytes[i] = (byte) Integer.parseInt(parts[i], 16);
            }
            return bytes;
        } catch (NumberFormatException e) {
            return null;
        }
    }

    public static byte[] buildMagicPacket(byte[] macBytes) {
        byte[] pkt = new byte[6 + 16 * 6];
        for (int i = 0; i < 6; i++) pkt[i] = (byte) 0xFF;
        for (int i = 6; i < pkt.length; i += 6) {
            System.arraycopy(macBytes, 0, pkt, i, 6);
        }
        return pkt;
    }

    public static String wakePc(Context ctx) {
        SharedPreferences prefs = ctx.getSharedPreferences(FarmBotApi.PREFS_NAME, Context.MODE_PRIVATE);
        String macStr = prefs.getString(FarmBotApi.KEY_WOL_MAC, "");
        String broadcast = prefs.getString(FarmBotApi.KEY_WOL_BROADCAST, "255.255.255.255");
        String webhook = prefs.getString(FarmBotApi.KEY_WOL_WEBHOOK, "");

        boolean sentLan = false;
        boolean sentHook = false;
        StringBuilder err = new StringBuilder();

        byte[] mac = parseMac(macStr);
        if (mac != null) {
            byte[] magic = buildMagicPacket(mac);
            String[] targets = (broadcast != null && !broadcast.isEmpty() && !"255.255.255.255".equals(broadcast))
                ? new String[]{broadcast, "255.255.255.255"}
                : new String[]{"255.255.255.255"};
            int[] ports = new int[]{9, 7};
            try (DatagramSocket sock = new DatagramSocket()) {
                sock.setBroadcast(true);
                for (int burst = 0; burst < 3; burst++) {
                    for (String host : targets) {
                        try {
                            InetAddress addr = InetAddress.getByName(host);
                            for (int port : ports) {
                                sock.send(new DatagramPacket(magic, magic.length, addr, port));
                                sentLan = true;
                            }
                        } catch (Exception e) {
                            if (err.length() == 0) err.append(e.getMessage());
                        }
                    }
                    if (burst < 2) Thread.sleep(110);
                }
            } catch (Exception e) {
                err.append(e.getMessage());
            }
        }

        if (webhook != null && (webhook.startsWith("https://") || webhook.startsWith("http://"))) {
            HttpURLConnection conn = null;
            try {
                conn = (HttpURLConnection) new URL(webhook).openConnection();
                conn.setConnectTimeout(6000);
                conn.setReadTimeout(6000);
                conn.setRequestMethod("POST");
                int code = conn.getResponseCode();
                sentHook = (code >= 200 && code < 400);
            } catch (Exception e) {
                if (err.length() > 0) err.append("; ");
                err.append("webhook: ").append(e.getMessage());
            } finally {
                if (conn != null) conn.disconnect();
            }
        }

        if (sentLan && sentHook) return "Sent Wake-on-LAN (" + macStr + ") + Remote Hook! Waiting for PC...";
        if (sentLan) return "Sent Wake-on-LAN magic packet to " + macStr + "! Retrying connection...";
        if (sentHook) return "Triggered remote Wake webhook! Waiting for PC...";
        if (mac == null) return "No PC MAC saved yet — connect once while PC is awake (or set MAC in Menu -> Wake-on-LAN).";
        return "Wake failed: " + err;
    }
}
