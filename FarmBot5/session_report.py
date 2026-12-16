"""Ultra-lightweight Intended-vs-Actual streaming session report writer & formatter.

Uses only stdlib and tiny scalar counters (< 4 KB RAM, zero background threads).
Every streaming session writes a compact JSON + plain-text report to `<root>/session_reports/`
so the phone or PC can 1-click copy and share exactly what was intended vs what actually happened.
"""
import hashlib
import io
import json
import os
import re
import secrets
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path


import telemetry_journal as tj

_SENSITIVE_KEY_RE = re.compile(r'(token|secret|password|cookie|authorization|pair_key|api_key|webhook)', re.I)
_USER_PATH_RE = re.compile(r'[A-Za-z]:\\Users\\[^\\/\s"\']+', re.I)
_IPV4_RE = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')


def _redact_value(val, redactor=None):
    """Redact credentials, local user paths, raw IPs & pseudonymize identifiers consistently."""
    r = redactor if redactor is not None else tj.ReportRedactor()
    return r.sanitize(val)


def _percentile(vals, pct):
    """Return linear-interpolated percentile for finite numeric values, or None when empty."""
    xs = sorted(float(v) for v in (vals or []) if v is not None)
    if not xs:
        return None
    if len(xs) == 1:
        return round(xs[0], 2)
    k = (len(xs) - 1) * (max(0.0, min(100.0, float(pct))) / 100.0)
    lo = int(k)
    hi = min(len(xs) - 1, lo + 1)
    frac = k - lo
    return round(xs[lo] + (xs[hi] - xs[lo]) * frac, 2)


def _compute_stage_stats(record):
    """R2: Compute per-stage p50/p95/p99 intervals and >=33ms/>=50ms gap counts from timelines."""
    c_tl = record.get('client_timeline') or []
    h_tl = record.get('host_timeline') or []
    pkt_v = [float(w['pkt_max_ms']) for w in c_tl if w.get('pkt_max_ms') is not None]
    dec_v = [float(w['dec_max_ms']) for w in c_tl if w.get('dec_max_ms') is not None]
    ren_v = [float(w['ren_max_ms']) for w in c_tl if w.get('ren_max_ms') is not None]
    cap_v = [float(w['cap_max']) for w in h_tl if w.get('cap_max') is not None]
    ws_v = [float(w['ws_max']) for w in h_tl if w.get('ws_max') is not None]
    return {
        'sampling_unit': '1s_window_max',
        'pkt_ms': {'p50': _percentile(pkt_v, 50), 'p95': _percentile(pkt_v, 95), 'p99': _percentile(pkt_v, 99)},
        'dec_ms': {'p50': _percentile(dec_v, 50), 'p95': _percentile(dec_v, 95), 'p99': _percentile(dec_v, 99)},
        'ren_ms': {'p50': _percentile(ren_v, 50), 'p95': _percentile(ren_v, 95), 'p99': _percentile(ren_v, 99)},
        'cap_ms': {'p50': _percentile(cap_v, 50), 'p95': _percentile(cap_v, 95), 'p99': _percentile(cap_v, 99)},
        'ws_ms': {'p50': _percentile(ws_v, 50), 'p95': _percentile(ws_v, 95), 'p99': _percentile(ws_v, 99)},
        'ren_windows_ge_33ms': sum(1 for v in ren_v if v >= 33.3),
        'ren_windows_ge_50ms': sum(1 for v in ren_v if v >= 50.0),
    }


def _safe_slug(text, fallback='device'):
    s = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(text or '').strip()).strip('_')
    return (s or fallback)[:32]


def analyze_verdicts(record):
    """Compare intended vs actual metrics and return concise human-readable findings."""
    intended = record.get('intended') or {}
    actual = record.get('actual') or {}
    host = record.get('host_metrics') or {}
    issues = []

    iw = int(intended.get('width') or 0)
    ih = int(intended.get('height') or 0)
    aw = int(actual.get('width') or 0)
    ah = int(actual.get('height') or 0)
    ifps = float(intended.get('fps') or 0)
    afps = float(actual.get('fps_avg') or actual.get('fps_last') or 0)
    frames = int(actual.get('frames') or 0)
    has_client_timing = (
        frames > 0
        or float(actual.get('frame_interval_avg_ms') or 0) > 0.0
        or float(actual.get('frame_interval_max_ms') or 0) > 0.0
        or float(actual.get('jitter_avg_ms') or 0) > 0.0
        or int(actual.get('freezes') or 0) > 0
        or float(actual.get('render_interval_avg_ms') or 0) > 0.0
    )
    has_video_samples = (afps > 0.0 or has_client_timing)

    if not has_video_samples:
        issues.append('NO MEASUREMENTS: no displayed frames or timing samples were recorded')
        anomalies = record.get('anomalies') or []
        if anomalies:
            issues.append(f'ANOMALIES LOGGED: {len(anomalies)} event(s)')
        return issues

    if iw > 0 and aw > 0 and (aw < iw or ah < ih):
        issues.append(f'RESOLUTION MISMATCH: intended {iw}x{ih}, got {aw}x{ah}')

    if ifps >= 30 and afps > 0 and afps < ifps * 0.85:
        issues.append(f'LOW FPS: intended {ifps:.0f} FPS, actual avg {afps:.1f} FPS')

    stage = 'decoder output' if record.get('source') == 'android' else 'client frame'
    jitter = float(actual.get('jitter_avg_ms') or 0)
    if has_client_timing and jitter >= 6.0:
        issues.append(f'HIGH JITTER: avg {stage} interval deviation {jitter:.1f} ms')

    max_int = float(actual.get('frame_interval_max_ms') or 0)
    freezes = int(actual.get('freezes') or 0)
    if has_client_timing and freezes > 0:
        issues.append(f'FREEZES DETECTED: {freezes} {stage} gaps >= 50ms (max gap {max_int:.0f} ms)')

    rtt_avg = float(actual.get('input_ack_avg_ms') or 0)
    rtt_max = float(actual.get('input_ack_max_ms') or 0)
    rtt_disc = int(actual.get('input_ack_discarded') or 0)
    rtt_disc_max = float(actual.get('input_ack_discarded_max_ms') or 0)
    has_rtt = (rtt_avg > 0.0 or rtt_max > 0.0 or rtt_disc > 0)
    link = str(actual.get('link') or host.get('link') or '').lower()
    rtt_avg_lim = 160.0 if link == 'wan' else 60.0
    rtt_max_lim = 350.0 if link == 'wan' else 150.0
    if has_rtt and (rtt_avg >= rtt_avg_lim or rtt_max >= rtt_max_lim or rtt_disc > 0):
        disc_s = f', discarded(>=5000ms)={rtt_disc} (max {rtt_disc_max:.0f} ms)' if rtt_disc > 0 else ''
        issues.append(f'CONTROL RTT SPIKE: avg {rtt_avg:.1f} ms, max {rtt_max:.0f} ms{disc_s}')

    pkt_loss = int(actual.get('webrtc_packets_lost') or 0)
    if pkt_loss > 0:
        issues.append(f'WEBRTC PACKET LOSS: {pkt_loss} packets lost')

    reconn = int(actual.get('control_reconnects') or 0)
    if reconn > 0:
        issues.append(f'CONTROL RECONNECTS: {reconn} drop(s) during session')

    host_fps = float(host.get('enc_fps_avg') if host.get('enc_fps_avg') is not None else (host.get('enc_fps') or 0))
    host_enc_in = float(host.get('enc_in_fps_avg') if host.get('enc_in_fps_avg') is not None else (host.get('enc_in_fps') or 0))
    host_fresh_fps = float(host.get('fresh_cap_fps_avg') if host.get('fresh_cap_fps_avg') is not None else (host.get('fresh_cap_fps') or 0))
    host_rep_fps = float(host.get('repeat_fps_avg') if host.get('repeat_fps_avg') is not None else (host.get('repeat_fps') or 0))
    host_cap_mode = str(host.get('cap_mode') or '').lower()
    host_gdi_pct = float(host.get('gdi_pct_session') if host.get('gdi_pct_session') is not None else (host.get('gdi_pct') or 0))
    dxgi_fail_cnt = int(host.get('dxgi_fail_count') or 0)

    # R1: Flag presentation gaps >=50 ms even when average FPS is 60, and flag repeated frames during verified motion.
    c_tl_v = record.get('client_timeline') or []
    render_gap_ms = max(
        [float(actual.get('render_interval_max_ms') or 0.0)]
        + [float(w.get('ren_max_ms') or 0.0) for w in c_tl_v]
    )
    if render_gap_ms >= 50.0:
        issues.append(f'PRESENTATION GAP (proxy): {render_gap_ms:.1f} ms')
    if record.get('motion_expected') is True and host_fresh_fps > 0 and host_rep_fps >= host_fresh_fps * 0.5:
        issues.append(f'REPEATED FRAMES DURING MOTION: fresh={host_fresh_fps:.1f} FPS, repeat={host_rep_fps:.1f} FPS')
    ws_send_max = float(
        host.get('ws_send_ms_max_session')
        if host.get('ws_send_ms_max_session') is not None
        else (host.get('ws_send_ms_max') if host.get('ws_send_ms_max') is not None else (host.get('max_send_ms') or 0))
    )
    if host_gdi_pct >= 20.0 and ((ifps >= 30 and (host_fps < ifps * 0.85 or (afps > 0 and afps < ifps * 0.85))) or host_cap_mode == 'gdi'):
        issues.append(
            f'PC CAPTURE SLOW (GDI FALLBACK): session gdi={host_gdi_pct:.0f}%, '
            f'host enc_avg={host_fps:.1f} FPS, cap_ms_max={host.get("cap_ms_max_session", host.get("cap_ms_max", 0))}ms'
        )
    elif ifps >= 30 and host_fps > 0 and host_fps < ifps * 0.85:
        if host_cap_mode == 'gdi':
            issues.append(
                f'PC CAPTURE SLOW (GDI FALLBACK): host enc_fps={host_fps:.1f}, '
                f'gdi={host_gdi_pct:.0f}%, cap_ms={host.get("cap_ms_avg", 0)}ms'
            )
        elif host_enc_in > 0 and host_enc_in < ifps * 0.80:
            issues.append(
                f'PC CAPTURE SLOW: enc_in_fps={host_enc_in:.1f} '
                f'(fresh={host_fresh_fps:.1f}, cap={host_cap_mode or "?"})'
            )
        else:
            issues.append(
                f'PC ENCODER SLOW: host enc_fps={host_fps:.1f} '
                f'(enc_in={host_enc_in if host_enc_in > 0 else "?"}, backend={host.get("backend", "?")})'
            )
    if dxgi_fail_cnt > 0:
        err_snip = str(host.get('dxgi_last_error') or host.get('dxgi_err') or '')[:90]
        issues.append(f'DXGI INIT FAILURES: {dxgi_fail_cnt} failure(s)' + (f' ({err_snip})' if err_snip else ''))
    if ws_send_max >= 80.0:
        issues.append(f'PHONE SOCKET BACKPRESSURE: ws_send_ms_max={ws_send_max:.1f} ms')

    host_ovf = int(host.get('host_overflows') or 0)
    if host_ovf > 0:
        issues.append(f'HOST QUEUE OVERFLOWS: {host_ovf} keyframe reset(s)')

    dec_to = int(actual.get('decoder_timeouts') or 0)
    q_ovf = int(actual.get('queue_overflows') or 0)
    skipped = int(actual.get('frames_skipped') or 0)
    rec_cnt = int(actual.get('recovery_count') or 0)
    rec_max = float(actual.get('recovery_max_ms') or 0)
    if dec_to > 0 or q_ovf > 0 or rec_cnt > 0 or rec_max > 0.0:
        issues.append(
            f'PHONE DECODER RECOVERY: overflows={q_ovf}, timeouts={dec_to}, '
            f'recoveries={rec_cnt}, skipped={skipped}, max_recovery={actual.get("recovery_max_ms", 0)}ms'
        )
    elif skipped > 0:
        issues.append(
            f'PHONE FRAMES SKIPPED (pacing): skipped={skipped} '
            f'(0 overflows, 0 timeouts, 0 decoder recoveries)'
        )

    anomalies = record.get('anomalies') or []
    anomalies_total = int(record.get('anomalies_total') or len(anomalies))
    anomalies_omitted = int(record.get('anomalies_omitted') or max(0, anomalies_total - len(anomalies)))
    if anomalies or anomalies_total > 0:
        if anomalies_omitted > 0:
            issues.append(
                f'ANOMALIES LOGGED: {len(anomalies)} shown ({anomalies_omitted} omitted, {anomalies_total} total)'
            )
        else:
            issues.append(f'ANOMALIES LOGGED: {len(anomalies)} event(s)')

    if not issues:
        w_lbl = f'{aw}x{ah}' if aw > 0 else 'res unavailable'
        rtt_lbl = f'Control RTT {rtt_avg:.1f}ms' if has_rtt else 'Control RTT unavailable'
        if has_client_timing:
            issues.append(
                f'OK: matched intended {w_lbl} @ {afps:.1f} FPS '
                f'(jitter {jitter:.1f}ms, 0 freezes, {rtt_lbl})'
            )
        else:
            issues.append(
                f'OK (host-only, display smoothness unverified): matched intended {w_lbl} @ {afps:.1f} FPS '
                f'(phone timing unavailable, {rtt_lbl})'
            )
    return issues


def format_report_text(record):
    """Render a compact, copy-paste-ready Intended vs Actual diagnostic report."""
    intended = record.get('intended') or {}
    actual = record.get('actual') or {}
    host = record.get('host_metrics') or {}
    verdicts = record.get('verdicts') or analyze_verdicts(record)
    anomalies = record.get('anomalies') or []
    ts_str = record.get('timestamp') or datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    has_client_timing = (
        int(actual.get('frames') or 0) > 0
        or float(actual.get('frame_interval_avg_ms') or 0) > 0.0
        or float(actual.get('frame_interval_max_ms') or 0) > 0.0
        or float(actual.get('jitter_avg_ms') or 0) > 0.0
        or int(actual.get('freezes') or 0) > 0
        or float(actual.get('render_interval_avg_ms') or 0) > 0.0
    )
    rtt_disc = int(actual.get('input_ack_discarded') or 0)
    pings_sent = int(actual.get('input_pings_sent') or 0)
    pongs_recv = int(actual.get('input_pongs_received') or 0)
    has_rtt = (float(actual.get('input_ack_avg_ms') or 0) > 0.0 or float(actual.get('input_ack_max_ms') or 0) > 0.0 or rtt_disc > 0)
    if has_rtt:
        extra_rtt = []
        if rtt_disc > 0:
            extra_rtt.append(f'discarded>=5s:{rtt_disc}')
        if pings_sent > 0 and pongs_recv < pings_sent:
            extra_rtt.append(f'replies:{pongs_recv}/{pings_sent}')
        extra_s = (', ' + ', '.join(extra_rtt)) if extra_rtt else ''
        rtt_str = f'Control RTT avg {actual.get("input_ack_avg_ms", 0)}ms (max {actual.get("input_ack_max_ms", 0)}ms{extra_s})'
    else:
        rtt_str = 'Control RTT unavailable'
    if has_client_timing:
        timing_str = (
            f'Avg {actual.get("frame_interval_avg_ms", 0)}ms | '
            f'Max {actual.get("frame_interval_max_ms", 0)}ms | '
            f'Jitter {actual.get("jitter_avg_ms", 0)}ms | '
            f'{"Decoder output" if record.get("source") == "android" else "Client frame"} gaps (>=50ms): {actual.get("freezes", 0)}'
        )
    else:
        timing_str = 'unavailable (host-only report)'
    lines = [
        f'=== FarmBot5 Session Report ({record.get("build", "v6")}) ===',
        f'Time: {ts_str} | Session: {record.get("session_id", "?")} | Duration: {record.get("duration_sec", 0)}s | Source: {record.get("source", "?")} ({record.get("device_name", "unknown")})',
        '',
        '--- Intended vs Actual ---',
        f'Target / Link   : {intended.get("target", "?")} | Link: {actual.get("link") or host.get("link") or actual.get("transport", "?")}',
        f'Resolution      : Intended {intended.get("width", "?")}x{intended.get("height", "?")} ({intended.get("quality", "?")}) -> Actual {actual.get("width") or "unavailable"}x{actual.get("height") or "unavailable"}',
        f'Frame Rate      : Intended {intended.get("fps", "?")} FPS -> Actual avg {actual.get("fps_avg", 0)} FPS (last {actual.get("fps_last", 0)} FPS)',
        f'Codec / Backend : Intended {intended.get("codec", actual.get("codec", "?"))} -> Actual {actual.get("codec") or host.get("codec", "?")} ({actual.get("backend") or host.get("backend", "?")})',
        f'Frame Timing    : {timing_str}',
        f'Input / Touch   : Mode {intended.get("touch_mode", "?")} | {rtt_str} | Coalesced moves: {actual.get("coalesced_moves", 0)} (host: {host.get("input_coalesced", 0)})',
    ]
    if (
        float(actual.get('render_interval_avg_ms') or 0) > 0.0
        or int(actual.get('queue_overflows') or 0) > 0
        or int(actual.get('decoder_timeouts') or 0) > 0
        or int(actual.get('frames_skipped') or 0) > 0
        or float(actual.get('recovery_max_ms') or 0) > 0.0
    ):
        tsrc = actual.get('timing_source') or 'legacy_release_vsync_proxy'
        hz_s = f' | Display {actual.get("display_refresh_hz")}Hz' if actual.get('display_refresh_hz') else ''
        qage_s = f' | QAge p95/max {actual.get("queue_age_p95_ms", 0)}/{actual.get("queue_age_max_ms", 0)}ms' if actual.get('queue_age_max_ms') else ''
        lines.append(
            f'Render / Recov  : Render avg {actual.get("render_interval_avg_ms", 0)}ms '
            f'(max {actual.get("render_interval_max_ms", 0)}ms, src={tsrc}){hz_s}{qage_s} | '
            f'Skipped {actual.get("frames_skipped", 0)} | '
            f'QueueOvf {actual.get("queue_overflows", 0)} | '
            f'DecTimeouts {actual.get("decoder_timeouts", 0)} | '
            f'Recovery max {actual.get("recovery_max_ms", 0)}ms'
        )
    st_stats = record.get('stage_percentiles') or _compute_stage_stats(record)
    if st_stats and st_stats.get('ren_ms', {}).get('p95') is not None:
        rm = st_stats['ren_ms']
        pm = st_stats['pkt_ms']
        dm = st_stats['dec_ms']
        lines.append(
            f'1s-Win Max p50/95/99: pkt={pm["p50"]}/{pm["p95"]}/{pm["p99"]}ms | '
            f'dec={dm["p50"]}/{dm["p95"]}/{dm["p99"]}ms | '
            f'ren={rm["p50"]}/{rm["p95"]}/{rm["p99"]}ms '
            f'(slow 1s-windows >=33ms: {st_stats["ren_windows_ge_33ms"]}, >=50ms: {st_stats["ren_windows_ge_50ms"]})'
        )
    csync = record.get('clock_sync') or actual.get('clock_sync')
    if isinstance(csync, dict) and csync.get('rtt_ms') is not None:
        raw_unc = csync.get('uncertainty_ms')
        try:
            disp_unc = max(0.5, float(raw_unc)) if raw_unc is not None else '?'
        except (TypeError, ValueError):
            disp_unc = raw_unc
        basis = str(csync.get('clock_basis') or 'monotonic_uptime_delta')
        lines.append(
            f'Clock Sync ({basis}): offset={csync.get("offset_ms")}ms | rtt={csync.get("rtt_ms")}ms | '
            f'uncertainty>=+/-{disp_unc}ms | samples={csync.get("samples", 0)}'
        )
    if actual.get('transport') == 'webrtc' or actual.get('webrtc_packets_lost') or actual.get('webrtc_jitter_buf_ms'):
        lines.append(
            f'WebRTC Stats    : Packets Lost {actual.get("webrtc_packets_lost", 0)} | '
            f'JitterBuf {actual.get("webrtc_jitter_buf_ms", 0)}ms | '
            f'Dropped {actual.get("webrtc_frames_dropped", 0)} | '
            f'Control Reconnects {actual.get("control_reconnects", 0)}'
        )
    if host:
        ws_avg = host.get('ws_send_ms_avg', 0)
        ws_max = host.get('ws_send_ms_max_session', host.get('ws_send_ms_max', host.get('max_send_ms', 0)))
        gdi_s = host.get('gdi_pct_session', host.get('gdi_pct', 0))
        enc_avg = host.get('enc_fps_avg') if host.get('enc_fps_avg') is not None else host.get('enc_fps', 'unavailable')
        enc_min = host.get('enc_fps_min') if 'enc_fps_min' in host else host.get('enc_fps', 'unavailable')
        if enc_min is None:
            enc_min = 'unavailable'
        cap_max = host.get('cap_ms_max_session', host.get('cap_ms_max', 0))
        dxgi_f = int(host.get('dxgi_fail_count') or 0)
        dxgi_err_val = host.get('dxgi_last_error') or host.get('dxgi_err') or ''
        dxgi_err_s = f' | dxgi_err={dxgi_err_val[:80]}' if dxgi_err_val else ''
        lines.append(
            f'PC Host Metrics : fresh_avg={host.get("fresh_cap_fps_avg", host.get("fresh_cap_fps", "?"))} | '
            f'rep_avg={host.get("repeat_fps_avg", host.get("repeat_fps", "?"))} | '
            f'enc_avg={enc_avg} (min {enc_min}, last {host.get("enc_fps", 0)}) | '
            f'cap={host.get("cap_mode", "?")} (gdi_session {gdi_s}%) | '
            f'dxgi_fails={dxgi_f} | cap_ms_max={cap_max} | '
            f'ws_send_ms={ws_avg}/{ws_max} | host_ovf={host.get("host_overflows", 0)} | '
            f'retries={host.get("retries", 0)} | queue_max={host.get("input_max_depth", 0)}{dxgi_err_s}'
        )
    lines.append('')
    lines.append('--- Verdict (What Happened) ---')
    for v in verdicts:
        lines.append(f'- {v}')
    c_tl = record.get('client_timeline') or []
    h_tl = record.get('host_timeline') or []
    if c_tl:
        def _worst_gap_ms(w):
            return max(
                float(w.get('pkt_max_ms') or 0.0),
                float(w.get('dec_max_ms') or 0.0),
                float(w.get('ren_max_ms') or 0.0),
            )
        worst = [w for w in c_tl if _worst_gap_ms(w) >= 50.0 or int(w.get('frz') or 0) > 0]
        worst.sort(key=_worst_gap_ms, reverse=True)
        if worst:
            lines.append('')
            lines.append('--- Freeze Correlation (Worst 1s Windows) ---')
            for w in worst[:8]:
                wt_s = float(w.get('t') or 0.0)
                hs = min(h_tl, key=lambda x: abs(float(x.get('t') or 0.0) - wt_s)) if h_tl else None
                if hs is not None and abs(float(hs.get('t') or 0.0) - wt_s) > 1.5:
                    hs = None
                h_str = (
                    f'host[+{hs.get("t")}s {hs.get("cap")} gdi={hs.get("gdi_pct")}% '
                    f'fresh={hs.get("fresh")} enc={hs.get("enc") if hs.get("enc") is not None else "unavailable"} '
                    f'cap_max={hs.get("cap_max")}ms ws_max={hs.get("ws_max")}ms '
                    f'dxgi_fails={hs.get("dxgi_fails", 0)}]'
                ) if hs else 'host[no sample within 1.5s]'
                lines.append(
                    f'  * [+{wt_s:.1f}s] phone[fps={w.get("fps")} pkt_max={w.get("pkt_max_ms")}ms '
                    f'dec_max={w.get("dec_max_ms")}ms ren_max={w.get("ren_max_ms")}ms '
                    f'skip={w.get("skip", 0)} frz={w.get("frz", 0)}] | {h_str}'
                )
    if anomalies:
        anomalies_total = int(record.get('anomalies_total') or len(anomalies))
        anomalies_omitted = int(record.get('anomalies_omitted') or max(0, anomalies_total - len(anomalies)))
        grouped = record.get('grouped_anomalies') or tj.group_repeating_anomalies(anomalies)
        lines.append('')
        hdr = f'--- Anomalies / Events ({len(anomalies)} shown' + (f', {anomalies_omitted} omitted of {anomalies_total} total' if anomalies_omitted > 0 else '') + ') ---'
        lines.append(hdr)
        for ev in anomalies[:30]:
            lines.append(f'  * {ev}')
        if grouped:
            lines.append('  Grouped summary (exact counts + first / worst / last):')
            for g in grouped[:10]:
                lines.append(f'    - {g["pattern"]} x{g["count"]} | first: {g["first"]} | worst: {g["worst"]} | last: {g["last"]}')
    return '\n'.join(lines) + '\n'


def render_diagnostic_report_v3(record, redactor=None):
    """Render the single-file, redacted UTF-8 Diagnostic Report from canonical JSON (Page 1 findings + full evidence)."""
    red = redactor if redactor is not None else tj.ReportRedactor()
    safe = red.sanitize(dict(record or {}))
    schema_v = int(safe.get('schema_version') or 2)
    rev = int(safe.get('report_revision') or 1)
    intended = safe.get('intended') or {}
    actual = safe.get('actual') or {}
    host = safe.get('host_metrics') or {}
    cov = safe.get('source_coverage') or tj.compute_source_coverage(safe)
    incidents = safe.get('incidents') or tj.analyze_incidents_v3(safe)
    hists = safe.get('histograms') or {}
    legacy_unverified = list(safe.get('legacy_fields_unverified') or [])
    if schema_v <= 2 and actual.get('queue_age_p95_ms') is not None and actual.get('queue_age_mean_ms') is None:
        if 'actual.queue_age_p95_ms (legacy mean written into p95 field)' not in legacy_unverified:
            legacy_unverified.append('actual.queue_age_p95_ms (legacy mean written into p95 field)')

    run_id = safe.get('run_id') or safe.get('session_id') or '?'
    sid = safe.get('session_id') or run_id
    attempt_id = safe.get('attempt_id') or ''
    src = safe.get('source') or '?'
    tgt = intended.get('target') or '?'
    gtgt = intended.get('guest_target') or ''
    link = actual.get('link') or host.get('link') or actual.get('transport') or '?'
    dur = safe.get('duration_sec', 0)
    build = safe.get('build') or '?'
    codec = actual.get('codec') or intended.get('codec') or '?'
    iw, ih, ifps = intended.get('width', '?'), intended.get('height', '?'), intended.get('fps', '?')

    lines = []
    # ---- PAGE 1: Executive Summary & Top-8 Incidents ----
    lines.append(f'Session {sid}    run={run_id}' + (f' attempt={attempt_id}' if attempt_id else '') + f'    {build}    {src} to {tgt}' + (f' (guest:{gtgt})' if gtgt else '') + f' over {link}    {dur} s')
    lines.append(
        f'Requested {iw}x{ih}@{ifps} {codec}    '
        f'Received {actual.get("fps_avg", 0)} FPS average    '
        f'Final sample {actual.get("fps_last", 0)} FPS    '
        f'Frames {actual.get("frames", 0)}'
    )
    lines.append(
        f'{actual.get("freezes", 0)} frame gaps >= 50 ms    '
        f'Longest {actual.get("frame_interval_max_ms", 0)} ms    '
        f'Peak control RTT {actual.get("input_ack_max_ms", 0)} ms'
        + (f' (discarded>=5s: {actual.get("input_ack_discarded", 0)})' if int(actual.get('input_ack_discarded') or 0) > 0 else '')
    )
    missing = cov.get('missing_sources') or []
    ev_status = 'Evidence complete' if not missing and not cov.get('torn_tail') else 'Evidence incomplete'
    lines.append(
        f'{ev_status}    Schema v{schema_v} rev {rev}    Status: {cov.get("upload_status", "saved")}    '
        f'Connected: {", ".join(cov.get("connected_sources") or ["none"])}    '
        f'Missing: {", ".join(missing) if missing else "none"}'
        + ('    [TORN JOURNAL TAIL DETECTED]' if cov.get('torn_tail') else '')
    )
    if legacy_unverified:
        lines.append('Legacy unverified fields: ' + '; '.join(legacy_unverified))
    lines.append('')

    if incidents:
        lines.append('=== Top Incidents (Page 1) ===')
        for inc in incidents[:8]:
            lines.append(f'{inc["id"]}  {inc["severity"]}  {inc["title"]}    {inc["window"]}    [{inc.get("confidence", "suspected")}]')
            lines.append(f'  Observed   {inc["observed"]}')
            lines.append(f'  Recorded   {inc["recorded"]}')
            lines.append(f'  Unknown    {inc["unknown"]}')
            lines.append(f'  Needed     {inc["needed"]}')
            lines.append(f'  Check      {inc["check"]}')
            if inc.get('owner'):
                lines.append(f'  Owner      {inc["owner"]}' + (f'  Evidence: {", ".join(inc["evidence_ids"])}' if inc.get('evidence_ids') else ''))
            lines.append('')
    else:
        lines.append('No incidents recorded for this session.')
        lines.append('')

    # ---- Chronological Index of ALL Incidents ----
    if incidents:
        lines.append('=== Chronological Incident Index ===')
        chrono = sorted(incidents, key=lambda x: (x.get('onset_s') if x.get('onset_s') is not None else 1e12, x['id']))
        for inc in chrono:
            amb = ' [AMBIGUOUS_TIME_MATCH]' if inc.get('ambiguous') else ''
            lines.append(
                f'  {inc["id"]} | {inc["severity"]} | {inc["window"]} | {inc["title"]} '
                f'| confidence={inc.get("confidence")} | match={inc.get("match_method", "direct")}{amb}'
            )
        lines.append('')

    # ---- True Latency Distributions & Window Maxima ----
    lines.append('=== Latency Distributions & Stage Metrics ===')
    if actual.get('queue_age_mean_ms') is not None or actual.get('queue_age_samples'):
        lines.append(
            f'Queue Age (frame-level): mean={actual.get("queue_age_mean_ms")}ms | '
            f'p95={actual.get("queue_age_p95_ms")}ms | max={actual.get("queue_age_max_ms")}ms | '
            f'samples={actual.get("queue_age_samples", 0)}'
        )
    elif actual.get('queue_age_p95_ms') is not None:
        lines.append(
            f'Queue Age (legacy v2, UNVERIFIED mean-as-p95): value={actual.get("queue_age_p95_ms")}ms | '
            f'max={actual.get("queue_age_max_ms", "unavailable")}ms'
        )
    for hname, hsum in sorted(hists.items()):
        if isinstance(hsum, dict) and hsum.get('count', 0) > 0:
            lines.append(
                f'Histogram[{hname}]: count={hsum["count"]} mean={hsum["mean_ms"]}ms '
                f'p50={hsum["p50_ms"]}ms p95={hsum["p95_ms"]}ms p99={hsum["p99_ms"]}ms max={hsum["max_ms"]}ms'
            )
            if hsum.get('precision'):
                lines.append(f'  Precision: {hsum["precision"]}')
    st_stats = safe.get('stage_percentiles') or _compute_stage_stats(safe)
    if st_stats and st_stats.get('ren_ms', {}).get('p95') is not None:
        pm, dm, rm = st_stats['pkt_ms'], st_stats['dec_ms'], st_stats['ren_ms']
        cm, wm = st_stats.get('cap_ms') or {}, st_stats.get('ws_ms') or {}
        lines.append(
            f'1s-Window Max p50/95/99 (NOT per-frame): '
            f'pkt={pm["p50"]}/{pm["p95"]}/{pm["p99"]}ms | '
            f'dec={dm["p50"]}/{dm["p95"]}/{dm["p99"]}ms | '
            f'ren={rm["p50"]}/{rm["p95"]}/{rm["p99"]}ms | '
            f'cap={cm.get("p50")}/{cm.get("p95")}/{cm.get("p99")}ms | '
            f'ws={wm.get("p50")}/{wm.get("p95")}/{wm.get("p99")}ms'
        )
    lines.append('')

    # ---- Collection Health & Source Coverage ----
    lines.append('=== Collection Health & Source Coverage ===')
    lines.append(f'Expected sources : {", ".join(cov.get("expected_sources") or []) or "none"}')
    lines.append(f'Connected sources: {", ".join(cov.get("connected_sources") or []) or "none"}')
    lines.append(f'Missing sources  : {", ".join(cov.get("missing_sources") or []) or "none"}')
    gts = cov.get('guest_telemetry_status') or {}
    lines.append(f'Guest telemetry  : {gts.get("status", "unknown")}' + (f' ({gts.get("reason")})' if gts.get('reason') else ''))
    lines.append(
        f'Sampling / Drops : mode={cov.get("sampling_mode")} | dropped_routine={cov.get("dropped_routine", 0)} | '
        f'dropped_critical={cov.get("dropped_critical", 0)} | write_failures={cov.get("write_failures", 0)}'
    )
    if cov.get('build_mismatch'):
        lines.append(f'Build mismatch   : YES ({cov.get("builds_by_source")})')
    if cov.get('storage_warning'):
        lines.append(f'Storage warning  : {cov.get("storage_warning")}')
    seq_h = cov.get('sequence_health') or {}
    for comp, sh in sorted(seq_h.items()):
        lines.append(
            f'  Source[{comp}]: seq {sh["first_seq"]}..{sh["last_seq"]} '
            f'(count={sh["count"]}, missing_ranges={sh["missing_ranges"]})'
        )
    lines.append('')

    # ---- Grouped Anomalies ----
    grouped = safe.get('grouped_anomalies') or tj.group_repeating_anomalies(safe.get('anomalies') or [])
    if grouped:
        lines.append('=== Grouped Repeating Anomalies ===')
        for g in grouped:
            lines.append(f'  * {g["pattern"]} (count={g["count"]})')
            lines.append(f'      first: {g["first"]}')
            lines.append(f'      worst: {g["worst"]}')
            lines.append(f'      last : {g["last"]}')
        lines.append('')

    # ---- Structured Subsystem Events & Operations ----
    events = safe.get('events') or []
    if events:
        lines.append(f'=== Subsystem Operation Evidence ({len(events)} events) ===')
        for ev in events[:120]:
            det_s = ''
            if isinstance(ev.get('details'), dict) and ev['details']:
                det_s = ' | ' + ', '.join(f'{k}={v}' for k, v in list(ev['details'].items())[:10])
            err_s = ''
            if isinstance(ev.get('error'), dict) and ev['error']:
                err_s = ' | err=' + json.dumps(ev['error'], separators=(',', ':'))
            lines.append(
                f'  [{ev.get("utc", "?")}] #{ev.get("seq", 0)} {ev.get("component")}/{ev.get("operation")} '
                f'{ev.get("event_code")} ({ev.get("severity")}) -> {ev.get("outcome", "")}'
                + (f' op={ev.get("operation_id")}' if ev.get('operation_id') else '')
                + (f' parent={ev.get("parent_id")}' if ev.get('parent_id') else '')
                + (f' dur={ev.get("duration_ms")}ms' if ev.get('duration_ms') is not None else '')
                + det_s + err_s
            )
        if len(events) > 120:
            lines.append(f'  ... ({len(events) - 120} additional events omitted from text preview; present in canonical JSON)')
        lines.append('')

    # ---- Classic Intended vs Actual Summary (redacted) ----
    lines.append('=== Detailed Summary (Redacted) ===')
    lines.append(format_report_text(safe).rstrip())
    return '\n'.join(lines) + '\n'


class SessionReportStore:
    """Thread-safe bounded report store on disk (<root>/session_reports/)."""

    def __init__(self, root_dir, max_files=60):
        self.dir = Path(root_dir) / 'session_reports'
        self.max_files = max(5, int(max_files))
        self._lock = threading.Lock()
        self._host_by_target = {}
        self._host_by_session = {}
        self._timeline_by_target = {}
        self._timeline_by_session = {}
        self._bookmarks_by_session = {}
        self._client_sids = {}
        self._host_files_by_sid = {}
        self._files_by_run_id = {}
        self._upload_receipts = {}
        self._game_names = {}
        self._events_by_run = {}
        self._guest_status_by_run = {}
        self.journal = tj.TelemetryJournal(self.dir / 'journals', component='host')

    def remember_game(self, run_id, target, title):
        if not run_id or not title:
            return
        with self._lock:
            self._game_names[(run_id, target)] = str(title)[:100]
            while len(self._game_names) > 256:
                self._game_names.pop(next(iter(self._game_names)))

    def record_bookmark(self, session_id='', target='', note='Manual stutter mark'):
        """R2: Record a user-triggered stutter bookmark attached to the active session without pausing play."""
        sid = str(session_id or '').strip()
        tgt = str(target or '').strip()
        entry = {
            'wall_time': datetime.now().strftime('%H:%M:%S.%f')[:-3],
            'mono_s': round(time.monotonic(), 3),
            'target': tgt,
            'note': str(note or 'Manual stutter mark')[:120],
        }
        key = (sid, tgt) if sid else ('', tgt)
        with self._lock:
            lst = self._bookmarks_by_session.setdefault(key, [])
            lst.append(entry)
            if len(lst) > 32:
                del lst[:-32]
        return {'ok': True, 'bookmark': entry}

    def has_client_report(self, session_id, target=''):
        full_sid = str(session_id or '').strip()
        tgt = str(target or '').strip()
        if not full_sid:
            return False
        with self._lock:
            if tgt:
                return (full_sid, tgt) in self._client_sids
            return any(k[0] == full_sid for k in self._client_sids)

    def get_host_telemetry(self, session_id='', target=''):
        """Return stored host_metrics + host_timeline strictly matching (session_id, target) — never substitutes another session."""
        sid = str(session_id or '').strip()
        tgt = str(target or '').strip()
        with self._lock:
            if sid and tgt:
                hm = self._host_by_session.get((sid, tgt))
                htl = self._timeline_by_session.get((sid, tgt))
                return {
                    'ok': bool(hm or htl),
                    'matched_exact': bool(hm or htl),
                    'session_id': sid,
                    'target': tgt,
                    'host_metrics': dict(hm) if hm else None,
                    'host_timeline': list(htl) if htl else None,
                }
            hm = self._host_by_target.get(tgt) if tgt else None
            htl = self._timeline_by_target.get(tgt) if tgt else None
            return {
                'ok': bool(hm or htl),
                'matched_exact': False,
                'session_id': sid,
                'target': tgt,
                'host_metrics': dict(hm) if hm else None,
                'host_timeline': list(htl) if htl else None,
            }

    def record_host_metrics(self, target, metrics, session_id='', timeline=None):
        tgt = str(target or '').strip()
        sid = str(session_id or '').strip()
        snap = dict(metrics or {})
        tl = list(timeline) if timeline is not None else None
        with self._lock:
            if sid and tgt:
                self._host_by_session[(sid, tgt)] = snap
                if tl is not None:
                    self._timeline_by_session[(sid, tgt)] = tl
                if len(self._host_by_session) > 64:
                    old_k = next(iter(self._host_by_session))
                    self._host_by_session.pop(old_k, None)
                    self._timeline_by_session.pop(old_k, None)
            elif tgt:
                # Only populate legacy unscoped target cache when NO session_id was supplied
                self._host_by_target[tgt] = snap
                if tl is not None:
                    self._timeline_by_target[tgt] = tl

    def record_run_event(self, run_id, **kwargs):
        """Attach a structured v3 operation/decision event to run_id (journaled + in-memory bounded ring)."""
        rid = str(run_id or '').strip()
        if not rid:
            return None
        ev = self.journal.record_event(run_id=rid, **kwargs)
        if ev is not None:
            with self._lock:
                lst = self._events_by_run.setdefault(rid, [])
                lst.append(ev)
                if len(lst) > 512:
                    del lst[:-512]
                if len(self._events_by_run) > 64:
                    self._events_by_run.pop(next(iter(self._events_by_run)))
        return ev

    def set_guest_telemetry_status(self, run_id, status, reason='', detail=''):
        rid = str(run_id or '').strip()
        if not rid:
            return
        with self._lock:
            self._guest_status_by_run[rid] = {
                'status': str(status),
                'reason': str(reason or ''),
                'detail': str(detail or '')[:200],
                'updated_utc': tj.utc_now_iso(),
            }
            if len(self._guest_status_by_run) > 64:
                self._guest_status_by_run.pop(next(iter(self._guest_status_by_run)))

    def ingest_chunk(self, run_id, source, attempt_id, seq, chunk_data):
        """Idempotently ingest a streaming/late telemetry chunk; merges into existing report & bumps revision."""
        rid = str(run_id or '').strip()
        src = str(source or 'unknown').strip()
        att = str(attempt_id or '').strip()
        seq_i = int(seq or 0)
        ack = self.journal.record_chunk(rid, src, att, seq_i, chunk_data, kind='chunk')
        if not ack.get('ok') or ack.get('duplicate'):
            return ack
        data = chunk_data if isinstance(chunk_data, dict) else {}
        with self._lock:
            # Buffer events & host checkpoints for active or not-yet-finalized runs
            evs = data.get('events')
            if isinstance(evs, list) and evs:
                lst = self._events_by_run.setdefault(rid, [])
                lst.extend(evs)
                if len(lst) > 512:
                    del lst[:-512]
            if data.get('host_metrics') and data.get('target'):
                self._host_by_session[(rid, str(data['target']))] = dict(data['host_metrics'])
            if data.get('host_timeline') and data.get('target'):
                cur_htl = self._timeline_by_session.setdefault((rid, str(data['target'])), [])
                cur_htl.extend(data['host_timeline'])
                if len(cur_htl) > 1200:
                    del cur_htl[:-1200]
            # If report is already saved on disk, merge late chunk idempotently & bump report_revision!
            existing_paths = self._files_by_run_id.get(rid)
            if existing_paths:
                txt_p, json_p = existing_paths
                if json_p.is_file():
                    try:
                        rec = json.loads(json_p.read_text(encoding='utf-8'))
                        if data.get('host_metrics'):
                            rec['host_metrics'] = dict(data['host_metrics'])
                            rec['guest_telemetry_status'] = {'status': 'matched', 'reason': 'late_chunk_merged'}
                        if data.get('host_timeline'):
                            htl = list(rec.get('host_timeline') or [])
                            htl.extend(data['host_timeline'])
                            rec['host_timeline'] = htl
                            rec['raw_host_timeline'] = list(htl)
                        if data.get('client_timeline'):
                            ctl = list(rec.get('client_timeline') or [])
                            ctl.extend(data['client_timeline'])
                            rec['client_timeline'] = ctl
                            rec['raw_client_timeline'] = list(ctl)
                        if isinstance(evs, list) and evs:
                            all_evs = list(rec.get('events') or [])
                            all_evs.extend(evs)
                            rec['events'] = all_evs
                        rec['report_revision'] = int(rec.get('report_revision') or 1) + 1
                        rec['stage_percentiles'] = _compute_stage_stats(rec)
                        rec['source_coverage'] = tj.compute_source_coverage(rec)
                        rec['incidents'] = tj.analyze_incidents_v3(rec)
                        rec['verdicts'] = analyze_verdicts(rec)
                        new_txt = format_report_text(rec)
                        self._write_atomic_pair_unlocked(txt_p, json_p, rec, new_txt)
                        ack['merged_late'] = True
                        ack['report_revision'] = rec['report_revision']
                    except Exception:
                        pass
        return ack

    def rebuild_partial_from_journal(self, run_id, build='8.0.0-alpha3'):
        """Rebuild a partial v3 report from complete local journal entries after crash/restart; flags torn tails."""
        rid = str(run_id or '').strip()
        if not rid:
            return {'ok': False, 'error': 'Missing run_id'}
        jdata = self.journal.read_run_journal(rid)
        if not jdata.get('exists') or not jdata.get('entries'):
            return {'ok': False, 'error': 'No journal entries for run_id', 'torn_tail': bool(jdata.get('torn_tail'))}
        events = []
        client_tl = []
        host_tl = []
        host_metrics = None
        source = 'supervisor'
        target = ''
        for entry in jdata['entries']:
            kind = entry.get('kind')
            d = entry.get('data')
            if kind == 'event' and isinstance(d, dict):
                events.append(d)
                if d.get('target') and not target:
                    target = str(d['target'])
                if d.get('component') and source == 'supervisor':
                    source = str(d['component'])
            elif kind == 'chunk' and isinstance(d, dict):
                if isinstance(d.get('events'), list):
                    events.extend(d['events'])
                if isinstance(d.get('client_timeline'), list):
                    client_tl.extend(d['client_timeline'])
                if isinstance(d.get('host_timeline'), list):
                    host_tl.extend(d['host_timeline'])
                if isinstance(d.get('host_metrics'), dict):
                    host_metrics = dict(d['host_metrics'])
                if d.get('target') and not target:
                    target = str(d['target'])
        payload = {
            'run_id': rid,
            'session_id': rid,
            'source': source,
            'device_name': 'Recovered Journal',
            'duration_sec': 0.0,
            'outcome': 'interrupted',
            'upload_status': 'partial',
            'torn_tail': bool(jdata.get('torn_tail')),
            'corrupt_journal_lines': int(jdata.get('corrupt_lines') or 0),
            'intended': {'target': target or 'unknown'},
            'actual': {'frames': 0},
            'events': events,
            'client_timeline': client_tl,
            'host_timeline': host_tl,
        }
        if host_metrics:
            payload['host_metrics'] = host_metrics
        return self.save(payload, build=build, force=True)

    @staticmethod
    def _write_atomic_pair_unlocked(txt_path, json_path, record, text):
        json_payload = json.dumps(record, indent=2)
        json_tmp = json_path.parent / ('.' + json_path.name + '.tmp')
        txt_tmp = txt_path.parent / ('.' + txt_path.name + '.tmp')
        try:
            with open(json_tmp, 'w', encoding='utf-8') as jf:
                jf.write(json_payload)
                jf.flush()
                try:
                    os.fsync(jf.fileno())
                except OSError:
                    pass
            os.replace(str(json_tmp), str(json_path))
            with open(txt_tmp, 'w', encoding='utf-8') as tf:
                tf.write(text)
                tf.flush()
                try:
                    os.fsync(tf.fileno())
                except OSError:
                    pass
            os.replace(str(txt_tmp), str(txt_path))
        except Exception:
            for tmp_p in (json_tmp, txt_tmp):
                try:
                    if tmp_p.exists():
                        tmp_p.unlink()
                except OSError:
                    pass
            raise

    def save(self, payload, build='8.0.0-alpha3', force=False):
        record = dict(payload or {})
        src_val = str(record.get('source') or '').strip()
        dur_val = float(record.get('duration_sec') or 0)
        actual_d = record.get('actual') if isinstance(record.get('actual'), dict) else {}
        outcome_val = str(record.get('outcome') or '').strip().lower()
        has_events = bool(record.get('events') or record.get('anomalies'))
        has_any_metric = bool(actual_d.get('frames') or actual_d.get('fps_avg') or actual_d.get('fps_last'))
        # Retain zero-frame failed attempts & runs with structured events; skip only anonymous empty 0s noise!
        if not force and not src_val and dur_val < 1.0 and not has_any_metric and not has_events and outcome_val not in ('failed', 'interrupted', 'blocked', 'conflict'):
            return {'ok': False, 'skipped': True, 'error': 'Skipped empty 0s session report', 'text': ''}
        is_pc_host = (src_val.lower() == 'pc-host')
        if is_pc_host and not force and not has_any_metric and not has_events and outcome_val not in ('failed', 'interrupted'):
            return {'ok': False, 'skipped': True, 'error': 'Skipped empty pc-host report', 'text': ''}
        record['build'] = str(record.get('build') or build)
        record['timestamp'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        record['saved_at'] = time.time()
        raw_run_id = str(record.get('run_id') or '').strip()
        raw_sid = str(record.get('session_id') or '').strip()
        full_sid = raw_sid or raw_run_id or secrets.token_hex(4)
        run_id = raw_run_id or full_sid
        record['session_id'] = full_sid
        record['run_id'] = run_id
        sid_slug = _safe_slug(full_sid, 'sid')
        tgt = str((record.get('intended') or {}).get('target') or '').strip()
        key = (full_sid, tgt)
        # A new console can retry the previous upload before its first POST finishes.
        # Match the whole payload, not just the run ID. Never discard a changed report.
        receipt = None
        if not force and (raw_run_id or raw_sid) and not is_pc_host:
            canonical = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
            receipt = hashlib.sha256(canonical).digest()
        with self._lock:
            title = self._game_names.get((run_id, tgt)) or self._game_names.get(key)
            if title:
                record['game_name'] = title
            if receipt and receipt in self._upload_receipts:
                prev_txt, prev_json = self._upload_receipts[receipt]
                if prev_txt.is_file() and prev_json.is_file():
                    previous = json.loads(prev_json.read_text(encoding='utf-8'))
                    return {'ok': True, 'duplicate': True, 'file': prev_txt.name,
                            'path': str(prev_txt), 'session_id': full_sid, 'run_id': run_id,
                            'report_revision': previous.get('report_revision', 1),
                            'upload_status': previous.get('upload_status', 'saved'),
                            'text': prev_txt.read_text(encoding='utf-8'),
                            'verdicts': previous.get('verdicts', [])}
            # R5: Key strictly by full un-truncated (session_id, target) so long IDs & different monitors never collide!
            if is_pc_host:
                if key in self._client_sids or (not tgt and any(k[0] == full_sid for k in self._client_sids)):
                    return {'ok': False, 'skipped': True, 'error': 'Client report already recorded for session', 'text': ''}
            lookup_id = raw_run_id or raw_sid
            if not record.get('host_metrics') and tgt:
                # Strict match by (run_id/session_id, target); NEVER substitute another session's data!
                hm = self._host_by_session.get((lookup_id, tgt)) if lookup_id else self._host_by_target.get(tgt)
                if hm:
                    record['host_metrics'] = dict(hm)
            if not record.get('host_timeline') and tgt:
                htl = self._timeline_by_session.get((lookup_id, tgt)) if lookup_id else self._timeline_by_target.get(tgt)
                if htl:
                    record['host_timeline'] = list(htl)
            # Attach buffered run events & deduplicate by (component, seq, operation_id) so journal rebuilds never duplicate!
            run_evs = self._events_by_run.pop(run_id, None) or (self._events_by_run.pop(raw_sid, None) if raw_sid else None)
            if run_evs or record.get('events'):
                merged_evs = []
                seen_ev = set()
                for ev in (list(run_evs or []) + list(record.get('events') or [])):
                    ek = (ev.get('component'), ev.get('seq'), ev.get('operation_id')) if isinstance(ev, dict) else id(ev)
                    if ek in seen_ev:
                        continue
                    seen_ev.add(ek)
                    merged_evs.append(ev)
                record['events'] = merged_evs
            gts = self._guest_status_by_run.pop(run_id, None) or (self._guest_status_by_run.pop(raw_sid, None) if raw_sid else None)
            if gts and 'guest_telemetry_status' not in record:
                record['guest_telemetry_status'] = gts
            elif tgt == 'vm:gaming' and 'guest_telemetry_status' not in record:
                if record.get('host_metrics') or record.get('host_timeline'):
                    record['guest_telemetry_status'] = {'status': 'matched', 'reason': 'exact_session_match'}
                else:
                    record['guest_telemetry_status'] = {'status': 'unavailable', 'reason': 'no_matching_guest_sample'}
            # Normalize any raw histogram dicts passed in into standardized summaries
            raw_hists = record.get('histograms')
            if isinstance(raw_hists, dict):
                norm_h = {}
                for hname, hval in raw_hists.items():
                    if isinstance(hval, dict) and 'counts' in hval:
                        norm_h[hname] = tj.BoundedHistogram.from_dict(hval).summary()
                    elif isinstance(hval, dict):
                        norm_h[hname] = hval
                record['histograms'] = norm_h
            # R2: Preserve raw timelines separately and attach bookmarks + stage percentiles!
            if record.get('host_timeline') and 'raw_host_timeline' not in record:
                record['raw_host_timeline'] = list(record['host_timeline'])
            if record.get('client_timeline') and 'raw_client_timeline' not in record:
                record['raw_client_timeline'] = list(record['client_timeline'])
            bms = self._bookmarks_by_session.pop((raw_sid, tgt), None) or self._bookmarks_by_session.pop(('', tgt), None)
            if bms:
                record['bookmarks'] = bms
                anoms = list(record.get('anomalies') or [])
                for bm in bms:
                    anoms.append(f'[{bm["wall_time"]}] BOOKMARK: {bm["note"]}')
                record['anomalies'] = anoms
            if record.get('anomalies') and 'grouped_anomalies' not in record:
                record['grouped_anomalies'] = tj.group_repeating_anomalies(record['anomalies'])
            record['stage_percentiles'] = _compute_stage_stats(record)
            record['collection_health'] = dict(self.journal.health_snapshot(), **(record.get('collection_health') or {}))
            record['schema_version'] = tj.SCHEMA_VERSION
            record['report_revision'] = int(record.get('report_revision') or 1)
            record['upload_status'] = str(record.get('upload_status') or 'saved')
            record['source_coverage'] = tj.compute_source_coverage(record)
            record['incidents'] = tj.analyze_incidents_v3(record)
            record['verdicts'] = analyze_verdicts(record)
            text = format_report_text(record)
            self.dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            slug = _safe_slug(record.get('device_name') or record.get('source'), 'session')
            uniq = secrets.token_hex(4)
            base = f'session_{stamp}_{slug}_{sid_slug}_{uniq}'
            txt_path = self.dir / f'{base}.txt'
            json_path = self.dir / f'{base}.json'
            self._write_atomic_pair_unlocked(txt_path, json_path, record, text)
            if receipt:
                self._upload_receipts[receipt] = (txt_path, json_path)
                if len(self._upload_receipts) > 128:
                    self._upload_receipts.pop(next(iter(self._upload_receipts)))
            self._files_by_run_id[run_id] = (txt_path, json_path)
            if len(self._files_by_run_id) > 128:
                self._files_by_run_id.pop(next(iter(self._files_by_run_id)))
            if not is_pc_host:
                self._client_sids[key] = True
                if len(self._client_sids) > 128:
                    self._client_sids.pop(next(iter(self._client_sids)))
                prev_host = self._host_files_by_sid.pop(key, None)
                if prev_host:
                    for fp in prev_host:
                        try:
                            Path(fp).unlink()
                        except OSError:
                            pass
            else:
                self._host_files_by_sid[key] = (txt_path, json_path)
                if len(self._host_files_by_sid) > 128:
                    self._host_files_by_sid.pop(next(iter(self._host_files_by_sid)))
            self._prune_unlocked()
            return {
                'ok': True,
                'file': txt_path.name,
                'path': str(txt_path),
                'session_id': full_sid,
                'run_id': run_id,
                'report_revision': record['report_revision'],
                'upload_status': record['upload_status'],
                'text': text,
                'verdicts': record['verdicts'],
            }

    def _pins_path(self):
        return self.dir / 'pins.json'

    def _load_pins_unlocked(self):
        try:
            p = self._pins_path()
            if p.is_file():
                data = json.loads(p.read_text(encoding='utf-8'))
                if isinstance(data, list):
                    return {str(x) for x in data}
        except Exception:
            pass
        return set()

    def _save_pins_unlocked(self, pins):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / '.pins.json.tmp'
        tmp.write_text(json.dumps(sorted(pins), indent=2), encoding='utf-8')
        os.replace(str(tmp), str(self._pins_path()))

    def pin_report(self, filename, pinned=True):
        """Pin or unpin a report so pinned incidents are NEVER silently pruned."""
        name = Path(str(filename or '')).name
        if not name.startswith('session_') or not name.endswith('.txt'):
            raise ValueError('Invalid session report filename')
        with self._lock:
            if not (self.dir / name).is_file():
                raise FileNotFoundError('Session report not found')
            pins = self._load_pins_unlocked()
            if pinned:
                pins.add(name)
            else:
                pins.discard(name)
            self._save_pins_unlocked(pins)
            return {'ok': True, 'file': name, 'pinned': bool(pinned)}

    def delete_report(self, filename, force=False):
        name = Path(str(filename or '')).name
        if not name.startswith('session_') or not name.endswith('.txt'):
            raise ValueError('Invalid session report filename')
        with self._lock:
            pins = self._load_pins_unlocked()
            if name in pins and not force:
                raise PermissionError('Report is pinned; unpin before deleting')
            p = self.dir / name
            jp = p.with_suffix('.json')
            removed = False
            for fp in (p, jp):
                if fp.exists():
                    fp.unlink()
                    removed = True
            if name in pins:
                pins.discard(name)
                self._save_pins_unlocked(pins)
            return {'ok': removed, 'file': name}

    def export_session(self, filename, fmt='pdf'):
        """Read immutable sidecars outside the stream lock. All exports are local."""
        import report_book
        if fmt not in ('pdf', 'txt', 'json'):
            raise ValueError('Unsupported report format')
        name = str(filename or '')
        if name != Path(name).name or not name.startswith('session_') or not name.endswith('.txt'):
            raise ValueError('Select a saved session')
        path = self.dir / name
        if not path.is_file():
            raise FileNotFoundError('Report no longer available')
        jp = path.with_suffix('.json')
        if not jp.is_file():
            if fmt == 'txt':
                _, body = self.export_diagnostic_report(name)
                return 'FarmBot-report.txt', body.encode('utf-8'), 'text/plain; charset=utf-8'
            raise ValueError('This older report only has text. Choose TXT.')
        record = json.loads(jp.read_text(encoding='utf-8'))
        if not isinstance(record, dict):
            raise ValueError('Report data unavailable')
        stamp = ''.join(c for c in str(record.get('timestamp', '')) if c in '0123456789')[:14]
        stem = 'FarmBot-' + (stamp or 'session')
        red = tj.ReportRedactor()
        if fmt == 'json':
            return stem + '.json', json.dumps(red.sanitize(record), ensure_ascii=False, indent=2).encode('utf-8'), 'application/json'
        history = []
        for other in self.dir.glob('session_*.json'):
            if other == jp:
                continue
            try:
                row = json.loads(other.read_text(encoding='utf-8'))
                if isinstance(row, dict):
                    history.append(report_book.summary(row))
            except (OSError, TypeError, ValueError, AttributeError):
                continue
        book = report_book.Book(record, history, red.sanitize_text)
        if fmt == 'txt':
            return stem + '.txt', book.text().encode('utf-8-sig'), 'text/plain; charset=utf-8'
        return stem + '.pdf', book.pdf(), 'application/pdf'

    def export_master_pdf(self):
        """Generate one unified Master Engineering PDF Book covering ALL saved sessions, leaderboards, per-minute logs & changelog."""
        import report_book
        records = []
        for jp in sorted(self.dir.glob('session_*.json'), reverse=True)[:120]:
            try:
                row = json.loads(jp.read_text(encoding='utf-8'))
                if isinstance(row, dict):
                    records.append(row)
            except (OSError, TypeError, ValueError, AttributeError):
                continue
        red = tj.ReportRedactor()
        book = report_book.MasterBook(records, red.sanitize_text)
        stamp = datetime.now().strftime('%Y%m%d_%H%M')
        return f'FarmBot-Master-Report-{stamp}.pdf', book.pdf(), 'application/pdf'

    def export_diagnostic_report(self, filename):
        """Export one redacted UTF-8 diagnostic text file generated from the canonical JSON (v2 & v3 compatible)."""
        name = Path(str(filename or '')).name
        if not name.startswith('session_') or not name.endswith('.txt'):
            raise ValueError('Invalid session report filename')
        with self._lock:
            txt_p = self.dir / name
            if not txt_p.is_file():
                raise FileNotFoundError('Session report not found')
            jp = txt_p.with_suffix('.json')
            rec = json.loads(jp.read_text(encoding='utf-8')) if jp.is_file() else {}
            raw_txt = txt_p.read_text(encoding='utf-8')
        red = tj.ReportRedactor()
        diag_text = render_diagnostic_report_v3(rec, redactor=red) if rec else red.sanitize_text(raw_txt)
        diag_name = name[:-4] + '_diagnostic.txt'
        return diag_name, diag_text

    def export_support_bundle(self, filename):
        """Export a redacted v3 support-bundle ZIP (manifest, diagnostic_report, summary, source_coverage, operations, crashes, timelines, sha256sums)."""
        name = Path(str(filename or '')).name
        if not name.startswith('session_') or not name.endswith('.txt'):
            raise ValueError('Invalid session report filename')
        with self._lock:
            txt_p = self.dir / name
            if not txt_p.is_file():
                raise FileNotFoundError('Session report not found')
            raw_txt = txt_p.read_text(encoding='utf-8')
            jp = txt_p.with_suffix('.json')
            rec = json.loads(jp.read_text(encoding='utf-8')) if jp.is_file() else {}
        red = tj.ReportRedactor()
        safe_rec = _redact_value(rec, redactor=red)
        safe_txt = _redact_value(raw_txt, redactor=red)
        diag_txt = render_diagnostic_report_v3(rec, redactor=red) if rec else safe_txt
        c_tl = safe_rec.get('raw_client_timeline') or safe_rec.get('client_timeline') or []
        h_tl = safe_rec.get('raw_host_timeline') or safe_rec.get('host_timeline') or []
        events = safe_rec.get('events') or []
        crashes = [ev for ev in events if 'crash' in str(ev.get('event_code') or '').lower() or str(ev.get('severity') or '').lower() == 'critical']
        incidents = list(safe_rec.get('incidents') or [])
        for w in c_tl:
            worst_ms = max(float(w.get('pkt_max_ms') or 0), float(w.get('dec_max_ms') or 0), float(w.get('ren_max_ms') or 0))
            if worst_ms >= 50.0 or int(w.get('frz') or 0) > 0:
                incidents.append({'type': 'window_hitch', 'worst_ms': round(worst_ms, 2), **w})
        for bm in (safe_rec.get('bookmarks') or []):
            incidents.append({'type': 'manual_bookmark', **bm})
        for an in (safe_rec.get('anomalies') or []):
            incidents.append({'type': 'anomaly', 'message': an})

        src_cov = safe_rec.get('source_coverage') or tj.compute_source_coverage(safe_rec)
        manifest = {
            'schema_version': int(safe_rec.get('schema_version') or 2),
            'report_revision': int(safe_rec.get('report_revision') or 1),
            'exported_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'redacted': True,
            'run_id': safe_rec.get('run_id', safe_rec.get('session_id', '')),
            'session_id': safe_rec.get('session_id', ''),
            'build': safe_rec.get('build', ''),
            'source': safe_rec.get('source', ''),
            'target': (safe_rec.get('intended') or {}).get('target', ''),
            'timing_source': (safe_rec.get('actual') or {}).get('timing_source', 'unknown'),
            'upload_status': safe_rec.get('upload_status', 'saved'),
            'verdicts': safe_rec.get('verdicts') or [],
        }
        config_doc = {
            'intended': safe_rec.get('intended') or {},
            'actual': safe_rec.get('actual') or {},
            'host_metrics': safe_rec.get('host_metrics') or {},
            'stage_percentiles': safe_rec.get('stage_percentiles') or {},
            'histograms': safe_rec.get('histograms') or {},
        }
        csync = safe_rec.get('clock_sync')
        files = {
            'manifest.json': json.dumps(manifest, indent=2).encode('utf-8'),
            'diagnostic_report.txt': diag_txt.encode('utf-8'),
            'summary.md': ('# FarmBot Support Bundle\n\n```\n' + safe_txt + '```\n').encode('utf-8'),
            'source_coverage.json': json.dumps(src_cov, indent=2).encode('utf-8'),
            'incidents.jsonl': ('\n'.join(json.dumps(x) for x in incidents) + ('\n' if incidents else '')).encode('utf-8'),
            'operations.jsonl': ('\n'.join(json.dumps(x) for x in events) + ('\n' if events else '')).encode('utf-8'),
            'crash_records.jsonl': ('\n'.join(json.dumps(x) for x in crashes) + ('\n' if crashes else '')).encode('utf-8'),
            'pc.events.jsonl': ('\n'.join(json.dumps(x) for x in h_tl) + ('\n' if h_tl else '')).encode('utf-8'),
            'pixel.events.jsonl': ('\n'.join(json.dumps(x) for x in c_tl) + ('\n' if c_tl else '')).encode('utf-8'),
            'clock-sync.jsonl': ((json.dumps(csync) + '\n') if csync else '').encode('utf-8'),
            'configuration.json': json.dumps(config_doc, indent=2).encode('utf-8'),
        }
        checksum_lines = [f'{hashlib.sha256(data).hexdigest()}  {fname}' for fname, data in sorted(files.items())]
        files['sha256sums.txt'] = ('\n'.join(checksum_lines) + '\n').encode('utf-8')

        bio = io.BytesIO()
        with zipfile.ZipFile(bio, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for fname, data in files.items():
                zf.writestr(fname, data)
        bundle_name = name[:-4] + '_support_bundle.zip'
        return bundle_name, bio.getvalue()

    def _prune_unlocked(self):
        pins = self._load_pins_unlocked()
        txts = sorted(self.dir.glob('session_*.txt'), key=lambda p: p.stat().st_mtime, reverse=True)
        unpinned = [p for p in txts if p.name not in pins]
        for old in unpinned[self.max_files:]:
            try:
                old.unlink()
            except OSError:
                pass
            jp = old.with_suffix('.json')
            if jp.exists():
                try:
                    jp.unlink()
                except OSError:
                    pass

    def list_reports(self, limit=15, offset=0, target='', symptom=''):
        limit = max(1, min(100, int(limit or 15)))
        offset = max(0, int(offset or 0))
        want_tgt = str(target or '').strip().lower()
        want_sym = str(symptom or '').strip().lower()
        with self._lock:
            if not self.dir.exists():
                return []
            pins = self._load_pins_unlocked()
            txts = sorted(self.dir.glob('session_*.txt'), key=lambda p: p.stat().st_mtime, reverse=True)
            parsed = []
            client_keys = set()
            for p in txts:
                summary = ''
                src = ''
                sid = ''
                tgt = ''
                verdicts_all = ''
                metrics = {}
                jp = p.with_suffix('.json')
                if jp.exists():
                    try:
                        j = json.loads(jp.read_text(encoding='utf-8'))
                        vs = j.get('verdicts') or []
                        summary = vs[0] if vs else ''
                        actual = j.get('actual') or {}
                        metrics['game'] = str(j.get('game_name') or (j.get('intended') or {}).get('game_name') or '')[:100]
                        metrics['duration_sec'] = j.get('duration_sec')
                        metrics['timestamp'] = str(j.get('timestamp') or '')[:19]
                        metrics['transport'] = str(actual.get('transport') or '')[:32]
                        metrics['freezes'] = actual.get('freezes')
                        metrics['has_data'] = True
                        for field, key in [('fps_avg','fps'), ('input_ack_avg_ms','rtt_ms'),
                                           ('jitter_avg_ms','jitter_ms')]:
                            value = actual.get(field)
                            if type(value) in (int, float) and 0 <= value < 60000:
                                metrics[key] = value
                        for field, key in [('fresh_cap_fps_avg', 'fresh_fps'), ('repeat_fps_avg', 'repeat_fps')]:
                            value = (j.get('host_metrics') or {}).get(field)
                            if type(value) in (float, int) and 0 <= value < 1000:
                                metrics[key] = value
                        metrics['fps_tail'] = [w['fps'] for w in (j.get('client_timeline') or [])[-24:]
                                               if isinstance(w, dict) and type(w.get('fps')) in (int, float)
                                               and 0 <= w['fps'] <= 1000]
                        verdicts_all = ' '.join(str(v) for v in vs).lower()
                        src = str(j.get('source') or '').lower()
                        sid = str(j.get('session_id') or '').strip()
                        tgt = str((j.get('intended') or {}).get('target') or '').strip()
                        if sid:
                            # Group retried uploads on graphs while preserving every report in Files.
                            identity = [sid, tgt, src, j.get('attempt_id')]
                            metrics['history_id'] = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                    except Exception:
                        pass
                if src and src != 'pc-host' and sid:
                    client_keys.add((sid, tgt))
                parsed.append((p, summary, src, sid, tgt, verdicts_all, metrics))
            out = []
            for p, summary, src, sid, tgt, verdicts_all, metrics in parsed:
                if src == 'pc-host':
                    if sid and ((sid, tgt) in client_keys or (not tgt and any(k[0] == sid for k in client_keys))):
                        continue
                    if summary.startswith('NO MEASUREMENTS:'):
                        continue
                if want_tgt and tgt.lower() != want_tgt:
                    continue
                if want_sym and want_sym not in verdicts_all:
                    continue
                out.append({
                    'file': p.name,
                    'mtime': p.stat().st_mtime,
                    'size': p.stat().st_size,
                    'target': tgt,
                    'source': src,
                    'pinned': p.name in pins,
                    'summary': summary,
                    **metrics,
                })
            return out[offset:offset + limit]

    def read_report(self, filename):
        name = Path(str(filename or '')).name
        if not name.startswith('session_') or not name.endswith('.txt'):
            raise ValueError('Invalid session report filename')
        with self._lock:
            p = self.dir / name
            if not p.is_file():
                raise FileNotFoundError('Session report not found')
            return {'ok': True, 'file': p.name, 'path': str(p), 'text': p.read_text(encoding='utf-8')}

    def latest(self):
        with self._lock:
            if not self.dir.exists():
                return {'ok': False, 'error': 'No session reports recorded yet', 'text': ''}
            txts = sorted(self.dir.glob('session_*.txt'), key=lambda p: p.stat().st_mtime, reverse=True)
            if not txts:
                return {'ok': False, 'error': 'No session reports recorded yet', 'text': ''}
            p = txts[0]
            return {'ok': True, 'file': p.name, 'path': str(p), 'text': p.read_text(encoding='utf-8')}
