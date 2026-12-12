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


_SENSITIVE_KEY_RE = re.compile(r'(token|secret|password|cookie|authorization|pair_key|api_key|webhook)', re.I)
_USER_PATH_RE = re.compile(r'[A-Za-z]:\\Users\\[^\\/\s"\']+', re.I)
_IPV4_RE = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')


def _redact_value(val):
    """Redact credentials, local user paths, and raw IP addresses from support-bundle exports."""
    if isinstance(val, dict):
        out = {}
        for k, v in val.items():
            if _SENSITIVE_KEY_RE.search(str(k)):
                out[k] = '<REDACTED>'
            else:
                out[k] = _redact_value(v)
        return out
    if isinstance(val, list):
        return [_redact_value(x) for x in val]
    if isinstance(val, str):
        s = _USER_PATH_RE.sub(r'C:\\Users\\<USER>', val)
        s = _IPV4_RE.sub('<IP>', s)
        return s
    return val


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

    jitter = float(actual.get('jitter_avg_ms') or 0)
    if has_client_timing and jitter >= 6.0:
        issues.append(f'HIGH JITTER: avg frame interval deviation {jitter:.1f} ms')

    max_int = float(actual.get('frame_interval_max_ms') or 0)
    freezes = int(actual.get('freezes') or 0)
    if has_client_timing and freezes > 0:
        issues.append(f'FREEZES DETECTED: {freezes} gaps >= 50ms (max gap {max_int:.0f} ms)')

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
    if render_gap_ms >= 50.0 and not any(s.startswith('FREEZES DETECTED:') for s in issues):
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
            f'Freezes(>=50ms): {actual.get("freezes", 0)}'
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
        lines.append('')
        hdr = f'--- Anomalies / Events ({len(anomalies)} shown' + (f', {anomalies_omitted} omitted of {anomalies_total} total' if anomalies_omitted > 0 else '') + ') ---'
        lines.append(hdr)
        for ev in anomalies[:30]:
            lines.append(f'  * {ev}')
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
        """Return stored host_metrics + host_timeline for (session_id, target) so parent Host can join VM telemetry."""
        sid = str(session_id or '').strip()
        tgt = str(target or '').strip()
        with self._lock:
            hm = self._host_by_session.get((sid, tgt)) if (sid and tgt) else None
            if hm is None and tgt:
                hm = self._host_by_target.get(tgt)
            htl = self._timeline_by_session.get((sid, tgt)) if (sid and tgt) else None
            if htl is None and tgt:
                htl = self._timeline_by_target.get(tgt)
            return {
                'ok': bool(hm or htl),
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
            if tgt:
                self._host_by_target[tgt] = snap
                if tl is not None:
                    self._timeline_by_target[tgt] = tl

    def save(self, payload, build='6.0.0', force=False):
        record = dict(payload or {})
        src_val = str(record.get('source') or '').strip()
        dur_val = float(record.get('duration_sec') or 0)
        actual_d = record.get('actual') if isinstance(record.get('actual'), dict) else {}
        has_any_metric = bool(actual_d.get('frames') or actual_d.get('fps_avg') or actual_d.get('fps_last'))
        if not force and not src_val and dur_val < 1.0 and not has_any_metric:
            return {'ok': False, 'skipped': True, 'error': 'Skipped empty 0s session report', 'text': ''}
        is_pc_host = (src_val.lower() == 'pc-host')
        if is_pc_host and not force and not has_any_metric:
            return {'ok': False, 'skipped': True, 'error': 'Skipped empty pc-host report', 'text': ''}
        record['build'] = str(record.get('build') or build)
        record['timestamp'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        record['saved_at'] = time.time()
        raw_sid = str(record.get('session_id') or '').strip()
        full_sid = raw_sid if raw_sid else secrets.token_hex(4)
        record['session_id'] = full_sid
        sid_slug = _safe_slug(full_sid, 'sid')
        tgt = str((record.get('intended') or {}).get('target') or '').strip()
        key = (full_sid, tgt)
        with self._lock:
            # R5: Key strictly by full un-truncated (session_id, target) so long IDs & different monitors never collide!
            if is_pc_host:
                if key in self._client_sids or (not tgt and any(k[0] == full_sid for k in self._client_sids)):
                    return {'ok': False, 'skipped': True, 'error': 'Client report already recorded for session', 'text': ''}
            if not record.get('host_metrics') and tgt:
                # Strict match by (session_id, target) or exact target only — NEVER cross-blame another monitor!
                hm = self._host_by_session.get((raw_sid, tgt)) if raw_sid else None
                if hm is None and not raw_sid:
                    hm = self._host_by_target.get(tgt)
                if hm:
                    record['host_metrics'] = dict(hm)
            if not record.get('host_timeline') and tgt:
                htl = self._timeline_by_session.get((raw_sid, tgt)) if raw_sid else None
                if htl is None and not raw_sid:
                    htl = self._timeline_by_target.get(tgt)
                if htl:
                    record['host_timeline'] = list(htl)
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
            record['stage_percentiles'] = _compute_stage_stats(record)
            record['schema_version'] = 2
            record['verdicts'] = analyze_verdicts(record)
            text = format_report_text(record)
            self.dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            slug = _safe_slug(record.get('device_name') or record.get('source'), 'session')
            uniq = secrets.token_hex(4)
            base = f'session_{stamp}_{slug}_{sid_slug}_{uniq}'
            txt_path = self.dir / f'{base}.txt'
            json_path = self.dir / f'{base}.json'
            # R4: Atomic JSON-first commit (write tmp -> fsync -> replace) BEFORE marking _client_sids or removing superseded host files!
            json_payload = json.dumps(record, indent=2)
            json_tmp = self.dir / f'.{base}.json.tmp'
            txt_tmp = self.dir / f'.{base}.txt.tmp'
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
            return {'ok': True, 'file': txt_path.name, 'path': str(txt_path), 'session_id': full_sid, 'text': text, 'verdicts': record['verdicts']}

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

    def export_support_bundle(self, filename):
        """Export a redacted support-bundle ZIP (manifest, summary, incidents, timelines, clock-sync, sha256sums)."""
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
        safe_rec = _redact_value(rec)
        safe_txt = _redact_value(raw_txt)
        c_tl = safe_rec.get('raw_client_timeline') or safe_rec.get('client_timeline') or []
        h_tl = safe_rec.get('raw_host_timeline') or safe_rec.get('host_timeline') or []
        incidents = []
        for w in c_tl:
            worst_ms = max(float(w.get('pkt_max_ms') or 0), float(w.get('dec_max_ms') or 0), float(w.get('ren_max_ms') or 0))
            if worst_ms >= 50.0 or int(w.get('frz') or 0) > 0:
                incidents.append({'type': 'window_hitch', 'worst_ms': round(worst_ms, 2), **w})
        for bm in (safe_rec.get('bookmarks') or []):
            incidents.append({'type': 'manual_bookmark', **bm})
        for an in (safe_rec.get('anomalies') or []):
            incidents.append({'type': 'anomaly', 'message': an})

        manifest = {
            'schema_version': int(safe_rec.get('schema_version') or 2),
            'exported_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'redacted': True,
            'session_id': safe_rec.get('session_id', ''),
            'build': safe_rec.get('build', ''),
            'source': safe_rec.get('source', ''),
            'target': (safe_rec.get('intended') or {}).get('target', ''),
            'timing_source': (safe_rec.get('actual') or {}).get('timing_source', 'unknown'),
            'verdicts': safe_rec.get('verdicts') or [],
        }
        config_doc = {
            'intended': safe_rec.get('intended') or {},
            'actual': safe_rec.get('actual') or {},
            'host_metrics': safe_rec.get('host_metrics') or {},
            'stage_percentiles': safe_rec.get('stage_percentiles') or {},
        }
        csync = safe_rec.get('clock_sync')
        files = {
            'manifest.json': json.dumps(manifest, indent=2).encode('utf-8'),
            'summary.md': ('# FarmBot Support Bundle\n\n```\n' + safe_txt + '```\n').encode('utf-8'),
            'incidents.jsonl': ('\n'.join(json.dumps(x) for x in incidents) + ('\n' if incidents else '')).encode('utf-8'),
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
                jp = p.with_suffix('.json')
                if jp.exists():
                    try:
                        j = json.loads(jp.read_text(encoding='utf-8'))
                        vs = j.get('verdicts') or []
                        summary = vs[0] if vs else ''
                        verdicts_all = ' '.join(str(v) for v in vs).lower()
                        src = str(j.get('source') or '').lower()
                        sid = str(j.get('session_id') or '').strip()
                        tgt = str((j.get('intended') or {}).get('target') or '').strip()
                    except Exception:
                        pass
                if src and src != 'pc-host' and sid:
                    client_keys.add((sid, tgt))
                parsed.append((p, summary, src, sid, tgt, verdicts_all))
            out = []
            for p, summary, src, sid, tgt, verdicts_all in parsed:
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
