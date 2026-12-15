"""FarmBot Session Report v3 — Local Journal, Bounded Histograms, Redaction & Incident Analysis.

Zero third-party dependencies (stdlib only). Designed for near-zero overhead on hot
video/audio/input paths: all disk writes go through a bounded non-blocking queue and a
single background writer thread, with byte/age caps and torn-tail recovery on restart.
"""
import collections
import hashlib
import hmac
import json
import math
import os
import queue
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 3

# Disclosed bounded histogram bin edges (milliseconds):
# 0.5 ms precision in [0, 5], 1 ms in (5, 25], 2 ms in (25, 65], 5 ms in (65, 150],
# 25 ms in (150, 500], 100 ms in (500, 2000], 500 ms in (2000, 10000], +Inf overflow.
DEFAULT_HIST_EDGES_MS = (
    0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0,
    6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0,
    16.0, 17.0, 18.0, 19.0, 20.0, 22.0, 25.0,
    27.0, 29.0, 31.0, 33.0, 35.0, 37.0, 39.0, 41.0, 43.0, 45.0,
    47.0, 49.0, 51.0, 55.0, 60.0, 65.0,
    70.0, 75.0, 80.0, 85.0, 90.0, 95.0, 100.0, 110.0, 120.0, 130.0, 140.0, 150.0,
    175.0, 200.0, 225.0, 250.0, 300.0, 350.0, 400.0, 450.0, 500.0,
    600.0, 700.0, 800.0, 900.0, 1000.0, 1200.0, 1400.0, 1600.0, 1800.0, 2000.0,
    2500.0, 3000.0, 4000.0, 5000.0, 7500.0, 10000.0,
)

HIST_PRECISION_NOTE = (
    "Bounded histogram: 0.5ms bins <=5ms, 1ms <=25ms, 2-5ms <=150ms, "
    "25-100ms <=2000ms, 500-2500ms <=10000ms, +Inf overflow"
)


class BoundedHistogram:
    """Fixed-memory O(log B) latency distribution tracker with exact mean, count, max & bounded-bin percentiles."""

    __slots__ = ('edges', 'counts', 'total_count', 'total_sum', 'min_val', 'max_val')

    def __init__(self, edges=DEFAULT_HIST_EDGES_MS):
        self.edges = tuple(float(e) for e in edges)
        self.counts = [0] * (len(self.edges) + 1)
        self.total_count = 0
        self.total_sum = 0.0
        self.min_val = None
        self.max_val = None

    def observe(self, value_ms):
        try:
            v = float(value_ms)
        except (TypeError, ValueError):
            return
        if not math.isfinite(v) or v < 0.0:
            return
        # Binary search for bin
        lo = 0
        hi = len(self.edges)
        while lo < hi:
            mid = (lo + hi) // 2
            if v <= self.edges[mid]:
                hi = mid
            else:
                lo = mid + 1
        self.counts[lo] += 1
        self.total_count += 1
        self.total_sum += v
        if self.min_val is None or v < self.min_val:
            self.min_val = v
        if self.max_val is None or v > self.max_val:
            self.max_val = v

    def percentile(self, pct):
        """Return linear-interpolated percentile within the matching bounded bin, or None when empty."""
        if self.total_count <= 0:
            return None
        rank = (max(0.0, min(100.0, float(pct))) / 100.0) * self.total_count
        if rank <= 0.0:
            return round(self.min_val, 3) if self.min_val is not None else 0.0
        cum = 0
        n_edges = len(self.edges)
        for i, cnt in enumerate(self.counts):
            if cnt <= 0:
                continue
            prev_cum = cum
            cum += cnt
            if cum >= rank:
                lo_edge = 0.0 if i == 0 else self.edges[i - 1]
                hi_edge = self.edges[i] if i < n_edges else (self.max_val if self.max_val is not None else lo_edge)
                if self.max_val is not None and hi_edge > self.max_val:
                    hi_edge = self.max_val
                if self.min_val is not None and lo_edge < self.min_val and i == 0:
                    lo_edge = self.min_val
                frac = (rank - prev_cum) / max(1, cnt)
                est = lo_edge + (hi_edge - lo_edge) * frac
                return round(est, 2)
        return round(self.max_val, 2) if self.max_val is not None else None

    def summary(self):
        if self.total_count <= 0:
            return {
                'count': 0,
                'mean_ms': None,
                'p50_ms': None,
                'p95_ms': None,
                'p99_ms': None,
                'max_ms': None,
                'precision': HIST_PRECISION_NOTE,
            }
        return {
            'count': self.total_count,
            'mean_ms': round(self.total_sum / self.total_count, 2),
            'p50_ms': self.percentile(50.0),
            'p95_ms': self.percentile(95.0),
            'p99_ms': self.percentile(99.0),
            'max_ms': round(self.max_val, 2) if self.max_val is not None else None,
            'precision': HIST_PRECISION_NOTE,
        }

    def to_dict(self):
        return {
            'edges': list(self.edges),
            'counts': list(self.counts),
            'total_count': self.total_count,
            'total_sum': round(self.total_sum, 4),
            'min_val': self.min_val,
            'max_val': self.max_val,
        }

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            return cls()
        edges = data.get('edges') or DEFAULT_HIST_EDGES_MS
        h = cls(edges=edges)
        raw_counts = data.get('counts') or []
        if len(raw_counts) == len(h.counts):
            h.counts = [max(0, int(c)) for c in raw_counts]
            h.total_count = int(data.get('total_count') or sum(h.counts))
            h.total_sum = float(data.get('total_sum') or 0.0)
            h.min_val = data.get('min_val')
            h.max_val = data.get('max_val')
        return h

    def merge(self, other):
        if not isinstance(other, BoundedHistogram) or other.edges != self.edges:
            return
        for i, c in enumerate(other.counts):
            self.counts[i] += c
        self.total_count += other.total_count
        self.total_sum += other.total_sum
        if other.min_val is not None:
            self.min_val = other.min_val if self.min_val is None else min(self.min_val, other.min_val)
        if other.max_val is not None:
            self.max_val = other.max_val if self.max_val is None else max(self.max_val, other.max_val)


# ---- Consistent Per-Report Pseudonymization & Strict Secret Redaction ----

_SECRET_KEY_RE = re.compile(
    r'(token|secret|password|passwd|cookie|authorization|pair_key|api_key|webhook|'
    r'fb_session|bearer|credential|private_key|sync_secret|typed_text|save_bytes|raw_dump)',
    re.I,
)
_PSEUDO_KEY_MAP = (
    (re.compile(r'(device_id|dev_key|client_id)$', re.I), 'DEV'),
    (re.compile(r'(host_id|pc_id|machine_id)$', re.I), 'HOST'),
    (re.compile(r'(username|user_name|account_name|profile_name)$', re.I), 'USER'),
    (re.compile(r'(sha256|fingerprint|content_hash|file_hash)$', re.I), 'HASH'),
)
_WIN_USER_PATH_RE = re.compile(r'([A-Za-z]):\\Users\\([^\\/\s"\'\r\n]+)', re.I)
_POSIX_USER_PATH_RE = re.compile(r'/home/([^/\s"\'\r\n]+)', re.I)
_IPV4_RE = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')
_BEARER_RE = re.compile(r'(?i)(bearer\s+|fb_session=|token=|secret=|password=|api_key=)([A-Za-z0-9._~+/=-]{6,})')
_FULL_URL_RE = re.compile(r'https?://[^\s"\'<>]+', re.I)
_RAW_SHA_RE = re.compile(r'\b[a-fA-F0-9]{64}\b')


class ReportRedactor:
    """Sanitizes free text, stack traces, paths, secrets & replaces identifiers with consistent per-report aliases."""

    def __init__(self, salt=None):
        self._salt = (salt or secrets.token_hex(8)).encode('utf-8')
        self._aliases = {}
        self._counters = collections.Counter()

    def alias(self, kind, raw_val):
        s = str(raw_val or '').strip()
        if not s:
            return ''
        key = (kind, s.lower())
        existing = self._aliases.get(key)
        if existing:
            return existing
        self._counters[kind] += 1
        tag = f'<{kind}_{self._counters[kind]}>'
        self._aliases[key] = tag
        return tag

    def stable_content_id(self, raw_hash):
        """Convert a real SHA-256 into a consistent per-report pseudonymous content comparison ID."""
        s = str(raw_hash or '').strip().upper()
        if not s:
            return ''
        return self.alias('CID', s)

    def sanitize_text(self, text):
        if not isinstance(text, str):
            return text
        out = text
        out = _BEARER_RE.sub(lambda m: m.group(1) + '<REDACTED>', out)
        out = _FULL_URL_RE.sub(lambda m: self._redact_url(m.group(0)), out)
        out = _WIN_USER_PATH_RE.sub(
            lambda m: f'{m.group(1).upper()}:\\Users\\{self.alias("USER", m.group(2))}',
            out,
        )
        out = _POSIX_USER_PATH_RE.sub(
            lambda m: f'/home/{self.alias("USER", m.group(1))}',
            out,
        )
        out = _IPV4_RE.sub(lambda m: self.alias('IP', m.group(0)), out)
        out = _RAW_SHA_RE.sub(lambda m: self.stable_content_id(m.group(0)), out)
        return out

    def _redact_url(self, raw_url):
        # Preserve only route template (strip host/IP, credentials, and query params)
        m = re.match(r'^https?://[^/?#]+(/[^?#]*)?', raw_url, re.I)
        path_only = (m.group(1) if m and m.group(1) else '/')
        return f'<URL>{path_only}'

    def sanitize(self, value, key_name=''):
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                ks = str(k)
                if _SECRET_KEY_RE.search(ks):
                    out[ks] = '<REDACTED>'
                    continue
                pseudo_kind = None
                for rx, pkind in _PSEUDO_KEY_MAP:
                    if rx.search(ks):
                        pseudo_kind = pkind
                        break
                if pseudo_kind and isinstance(v, str) and v.strip():
                    out[ks] = self.alias(pseudo_kind, v)
                else:
                    out[ks] = self.sanitize(v, key_name=ks)
            return out
        if isinstance(value, list):
            return [self.sanitize(x, key_name=key_name) for x in value]
        if isinstance(value, str):
            return self.sanitize_text(value)
        return value


# ---- Event Allowlist & Structured Event Builder ----

ALLOWED_EVENT_FIELDS = frozenset({
    'run_id', 'attempt_id', 'operation_id', 'parent_id',
    'component', 'build', 'process_id', 'seq',
    'mono_s', 'utc', 'event_code', 'severity', 'operation',
    'expected', 'actual', 'duration_ms', 'outcome',
    'target', 'guest_target', 'frame_seq', 'details', 'error',
})

ALLOWED_ERROR_FIELDS = frozenset({
    'chain', 'file', 'function', 'line', 'code', 'timeout_ms', 'retries', 'final_outcome',
})


def make_run_id(prefix='run'):
    return f'{prefix}_{secrets.token_hex(6)}'


def make_op_id(prefix='op'):
    return f'{prefix}_{secrets.token_hex(4)}'


def utc_now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def _sanitize_error_obj(err):
    if not isinstance(err, dict):
        return None
    out = {}
    for k in ALLOWED_ERROR_FIELDS:
        if k in err and err[k] is not None:
            out[k] = err[k]
    return out or None


def build_event(
    *,
    run_id,
    component,
    build,
    operation,
    event_code,
    severity='info',
    attempt_id='',
    operation_id='',
    parent_id='',
    process_id='',
    seq=0,
    expected=None,
    actual=None,
    duration_ms=None,
    outcome='',
    target='',
    guest_target='',
    frame_seq=None,
    details=None,
    error=None,
):
    """Create a strictly allowlisted v3 telemetry event dictionary."""
    ev = {
        'run_id': str(run_id or ''),
        'attempt_id': str(attempt_id or ''),
        'operation_id': str(operation_id or make_op_id()),
        'parent_id': str(parent_id or ''),
        'component': str(component or 'unknown'),
        'build': str(build or ''),
        'process_id': str(process_id or f'{os.getpid()}'),
        'seq': int(seq),
        'mono_s': round(time.monotonic(), 4),
        'utc': utc_now_iso(),
        'event_code': str(event_code or ''),
        'severity': str(severity or 'info').lower(),
        'operation': str(operation or ''),
        'outcome': str(outcome or ''),
    }
    if expected is not None:
        ev['expected'] = expected
    if actual is not None:
        ev['actual'] = actual
    if duration_ms is not None:
        ev['duration_ms'] = round(float(duration_ms), 2)
    if target:
        ev['target'] = str(target)
    if guest_target:
        ev['guest_target'] = str(guest_target)
    if frame_seq is not None:
        ev['frame_seq'] = int(frame_seq)
    if isinstance(details, dict) and details:
        ev['details'] = dict(details)
    s_err = _sanitize_error_obj(error)
    if s_err:
        ev['error'] = s_err
    return ev


def group_repeating_anomalies(raw_anomalies, max_groups=30):
    """Group repeating anomaly strings with exact counts plus first, worst, and last examples."""
    if not raw_anomalies:
        return []
    groups = collections.OrderedDict()
    sev_re = re.compile(r'(\d+(?:\.\d+)?)\s*ms', re.I)
    ts_re = re.compile(r'^\[[^\]]+\]\s*')

    for item in raw_anomalies:
        if isinstance(item, dict):
            key = str(item.get('kind') or item.get('message') or 'event')
            text = str(item.get('example') or item.get('message') or key)
            sev_val = float(item.get('severity_ms') or 0.0)
            count_add = max(1, int(item.get('count') or 1))
        else:
            text = str(item or '').strip()
            if not text:
                continue
            body = ts_re.sub('', text)
            # Normalize numbers for grouping (e.g. "Frame freeze 764ms" -> "Frame freeze <N>ms")
            key = re.sub(r'\d+(?:\.\d+)?', '<N>', body)
            m = sev_re.search(body)
            sev_val = float(m.group(1)) if m else 0.0
            count_add = 1

        g = groups.get(key)
        if g is None:
            groups[key] = {
                'pattern': key,
                'count': count_add,
                'first': text,
                'worst': text,
                'worst_ms': sev_val,
                'last': text,
            }
        else:
            g['count'] += count_add
            g['last'] = text
            if sev_val >= g['worst_ms']:
                g['worst_ms'] = sev_val
                g['worst'] = text

    ordered = sorted(groups.values(), key=lambda x: (-x['worst_ms'], -x['count']))
    return ordered[:max_groups]


# ---- Bounded Rolling Context + Durable Local Append-Only Journal ----

class TelemetryJournal:
    """Process-wide bounded queue + background writer for v3 append-only JSONL run journals.

    Guarantees:
      - Zero disk I/O on video, audio, or input callbacks (non-blocking enqueue).
      - Rolling 30s detailed stage ring buffer + 10s post-incident capture window.
      - Priority preservation: drops routine stage samples first under pressure, never drops
        critical/error/save/bookmark records while queue has headroom.
      - Safe storage-unavailable fallback (records warning flag, stays in bounded memory).
      - Torn-tail detection & recovery on restart.
    """

    def __init__(
        self,
        journal_dir,
        component='host',
        build='6.0.0',
        max_queue=2048,
        max_total_bytes=16 * 1024 * 1024,
        max_age_sec=7 * 86400,
    ):
        self.dir = Path(journal_dir)
        self.component = str(component)
        self.build = str(build)
        self.process_id = f'{component}-{os.getpid()}-{secrets.token_hex(3)}'
        self.max_total_bytes = max(256 * 1024, int(max_total_bytes))
        self.max_age_sec = max(3600, int(max_age_sec))

        self._q = queue.Queue(maxsize=max(64, int(max_queue)))
        self._lock = threading.Lock()
        self._seq_by_run = collections.Counter()
        self._dropped_routine = 0
        self._dropped_critical = 0
        self._write_failures = 0
        self._storage_warning = ''
        self._acked_chunks = {}  # (run_id, source, attempt_id) -> set(seq)
        self._stage_ring = collections.deque(maxlen=600)  # ~30s rolling stage buffer
        self._capture_until_mono = {}  # run_id -> mono deadline for +10s post-incident retention
        self._stop = threading.Event()
        self._writer_thread = None

    def start(self):
        with self._lock:
            if self._writer_thread is not None and self._writer_thread.is_alive():
                return
            self._stop.clear()
            self._writer_thread = threading.Thread(
                target=self._writer_loop, daemon=True, name=f'TelemetryJournal-{self.component}'
            )
            self._writer_thread.start()

    def stop(self, flush_timeout=2.0):
        self.flush(timeout=flush_timeout)
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        t = self._writer_thread
        if t is not None and t.is_alive():
            t.join(timeout=max(0.2, float(flush_timeout)))

    def flush(self, timeout=2.0):
        ev = threading.Event()
        try:
            self._q.put(('__FLUSH__', ev), timeout=max(0.1, float(timeout)))
            ev.wait(timeout=max(0.1, float(timeout)))
        except Exception:
            pass

    def _next_seq(self, run_id):
        with self._lock:
            self._seq_by_run[run_id] += 1
            return self._seq_by_run[run_id]

    def record_stage_sample(self, run_id, sample_dict):
        """Zero-I/O hot-path hook: stores into rolling 30s ring, persisting automatically during +10s incident window."""
        now_m = time.monotonic()
        entry = {'mono_s': round(now_m, 4), 'run_id': str(run_id or ''), 'sample': sample_dict}
        persist = False
        with self._lock:
            self._stage_ring.append(entry)
            until = self._capture_until_mono.get(str(run_id or ''), 0.0)
            if until > now_m:
                persist = True
        if persist:
            self._enqueue_chunk(str(run_id or ''), 'stage_detail', entry, critical=False)

    def trigger_incident_window(self, run_id, post_sec=10.0):
        """Retain the last 30s of rolling stage samples and the next 10s (overlapping cleanly on repeats)."""
        rid = str(run_id or '')
        if not rid:
            return
        now_m = time.monotonic()
        cutoff = now_m - 30.0
        to_flush = []
        with self._lock:
            prev_until = self._capture_until_mono.get(rid, 0.0)
            self._capture_until_mono[rid] = max(prev_until, now_m + float(post_sec))
            for item in self._stage_ring:
                if item.get('run_id') == rid and item.get('mono_s', 0.0) >= cutoff:
                    to_flush.append(item)
        if to_flush:
            self._enqueue_chunk(rid, 'stage_context_30s', {'samples': to_flush[-120:]}, critical=False)

    def record_event(
        self,
        *,
        run_id,
        operation,
        event_code,
        severity='info',
        attempt_id='',
        operation_id='',
        parent_id='',
        expected=None,
        actual=None,
        duration_ms=None,
        outcome='',
        target='',
        guest_target='',
        frame_seq=None,
        details=None,
        error=None,
        sync_fsync=False,
    ):
        rid = str(run_id or '')
        if not rid:
            return None
        seq = self._next_seq(rid)
        ev = build_event(
            run_id=rid,
            component=self.component,
            build=self.build,
            process_id=self.process_id,
            seq=seq,
            attempt_id=attempt_id,
            operation_id=operation_id,
            parent_id=parent_id,
            operation=operation,
            event_code=event_code,
            severity=severity,
            expected=expected,
            actual=actual,
            duration_ms=duration_ms,
            outcome=outcome,
            target=target,
            guest_target=guest_target,
            frame_seq=frame_seq,
            details=details,
            error=error,
        )
        is_crit = str(severity).lower() in ('error', 'critical', 'high', 'warn', 'warning') or bool(error)
        if is_crit:
            self.trigger_incident_window(rid, post_sec=10.0)
        if sync_fsync:
            self._write_line_sync(rid, {'kind': 'event', 'seq': seq, 'source': self.component, 'attempt_id': attempt_id, 'data': ev}, fsync=True)
        else:
            self._enqueue_chunk(rid, 'event', ev, critical=is_crit, seq_override=seq, attempt_id=attempt_id)
        return ev

    def record_chunk(self, run_id, source, attempt_id, seq, payload, kind='chunk'):
        """Idempotently ingest a remote chunk (deduped by run_id, source, attempt_id, seq)."""
        rid = str(run_id or '').strip()
        src = str(source or 'unknown').strip()
        att = str(attempt_id or '').strip()
        seq_i = int(seq or 0)
        if not rid:
            return {'ok': False, 'error': 'Missing run_id'}
        dedup_key = (rid, src, att)
        with self._lock:
            seen = self._acked_chunks.setdefault(dedup_key, set())
            if seq_i > 0 and seq_i in seen:
                return {'ok': True, 'duplicate': True, 'run_id': rid, 'source': src, 'attempt_id': att, 'ack_seq': seq_i}
            if seq_i > 0:
                seen.add(seq_i)
                if len(seen) > 4096:
                    # Keep latest window bounded
                    min_keep = max(seen) - 2048
                    self._acked_chunks[dedup_key] = {x for x in seen if x >= min_keep}
        ok = self._write_line_sync(
            rid,
            {'kind': kind, 'seq': seq_i, 'source': src, 'attempt_id': att, 'received_utc': utc_now_iso(), 'data': payload},
            fsync=True,
        )
        return {
            'ok': ok,
            'duplicate': False,
            'run_id': rid,
            'source': src,
            'attempt_id': att,
            'ack_seq': seq_i,
            'storage_warning': self._storage_warning if not ok else '',
        }

    def _enqueue_chunk(self, run_id, kind, data, critical=False, seq_override=None, attempt_id=''):
        self.start()
        seq = seq_override if seq_override is not None else self._next_seq(run_id)
        item = (run_id, {'kind': kind, 'seq': seq, 'source': self.component, 'attempt_id': attempt_id, 'data': data})
        try:
            self._q.put_nowait(item)
        except queue.Full:
            if critical:
                # Evict one older item to preserve critical evidence
                try:
                    self._q.get_nowait()
                    with self._lock:
                        self._dropped_routine += 1
                    self._q.put_nowait(item)
                except Exception:
                    with self._lock:
                        self._dropped_critical += 1
            else:
                with self._lock:
                    self._dropped_routine += 1

    def _journal_path(self, run_id):
        safe = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(run_id or 'unknown'))[:64]
        return self.dir / f'journal_{safe}.jsonl'

    def _write_line_sync(self, run_id, obj, fsync=False):
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            path = self._journal_path(run_id)
            line = json.dumps(obj, separators=(',', ':'), default=str) + '\n'
            with open(path, 'a', encoding='utf-8') as fh:
                fh.write(line)
                fh.flush()
                if fsync:
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
            return True
        except Exception as exc:
            with self._lock:
                self._write_failures += 1
                self._storage_warning = f'Journal storage unavailable: {exc}'
            return False

    def _writer_loop(self):
        writes = 0
        while not self._stop.is_set() or not self._q.empty():
            try:
                item = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            if isinstance(item, tuple) and len(item) == 2 and item[0] == '__FLUSH__':
                item[1].set()
                continue
            run_id, obj = item
            self._write_line_sync(run_id, obj, fsync=False)
            writes += 1
            if writes % 200 == 0:
                self.prune()

    def prune(self):
        """Enforce byte and age limits on local journal files."""
        try:
            if not self.dir.is_dir():
                return
            now = time.time()
            files = []
            for p in self.dir.glob('journal_*.jsonl'):
                try:
                    st = p.stat()
                    if (now - st.st_mtime) > self.max_age_sec:
                        p.unlink()
                        continue
                    files.append((st.st_mtime, st.st_size, p))
                except OSError:
                    pass
            total = sum(sz for _, sz, _ in files)
            if total > self.max_total_bytes:
                files.sort(key=lambda x: x[0])  # oldest first
                for _, sz, p in files:
                    if total <= self.max_total_bytes:
                        break
                    try:
                        p.unlink()
                        total -= sz
                    except OSError:
                        pass
        except OSError:
            pass

    def health_snapshot(self):
        with self._lock:
            return {
                'component': self.component,
                'build': self.build,
                'process_id': self.process_id,
                'dropped_routine': self._dropped_routine,
                'dropped_critical': self._dropped_critical,
                'write_failures': self._write_failures,
                'storage_warning': self._storage_warning,
            }

    def read_run_journal(self, run_id):
        """Read all complete entries for run_id, flagging any torn/corrupt tail line."""
        path = self._journal_path(run_id)
        entries = []
        torn_tail = False
        corrupt_lines = 0
        if not path.is_file():
            return {'entries': [], 'torn_tail': False, 'corrupt_lines': 0, 'exists': False}
        raw_lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
        for idx, line in enumerate(raw_lines):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    entries.append(obj)
                else:
                    corrupt_lines += 1
                    if idx == len(raw_lines) - 1:
                        torn_tail = True
            except ValueError:
                corrupt_lines += 1
                if idx == len(raw_lines) - 1:
                    torn_tail = True
        return {
            'entries': entries,
            'torn_tail': torn_tail,
            'corrupt_lines': corrupt_lines,
            'exists': True,
        }


# ---- Collection Health & Source Coverage Calculator ----

def compute_source_coverage(record):
    """Build explicit source coverage & collection health metrics distinguishing 0, unavailable, and N/A."""
    intended = record.get('intended') or {}
    target = str(intended.get('target') or '')
    src = str(record.get('source') or '').lower()
    expected = []
    if src == 'android':
        expected.append('android')
    elif src == 'web':
        expected.append('web')
    expected.append('host')
    if target == 'vm:gaming':
        expected.append('guest_vm')
    elif target.startswith('emu:') or src == 'farm-worker':
        expected.append('farm_worker')

    connected = []
    if src in ('android', 'web') and (record.get('actual') or record.get('client_timeline') or record.get('events')):
        connected.append(src)
    if record.get('host_metrics') or record.get('host_timeline') or record.get('operations') or src == 'pc-host' or any(
        (ev.get('component') in ('host', 'host_service')) for ev in (record.get('events') or [])
    ):
        connected.append('host')
    if target == 'vm:gaming':
        vm_cov = record.get('guest_telemetry_status') or {}
        if vm_cov.get('status') == 'matched' or (record.get('host_timeline') and vm_cov.get('status') != 'unavailable'):
            connected.append('guest_vm')
    if 'farm_worker' in expected and any(
        (ev.get('component') in ('farm_worker', 'astra_bot')) for ev in (record.get('events') or [])
    ):
        connected.append('farm_worker')

    # Sequence continuity per source from structured events
    seq_by_src = collections.defaultdict(list)
    builds_by_src = {}
    for ev in (record.get('events') or []):
        comp = str(ev.get('component') or 'unknown')
        if ev.get('seq'):
            seq_by_src[comp].append(int(ev['seq']))
        if ev.get('build'):
            builds_by_src[comp] = str(ev['build'])

    seq_health = {}
    for comp, seqs in seq_by_src.items():
        uniq = sorted(set(seqs))
        missing_ranges = []
        for a, b in zip(uniq, uniq[1:]):
            if b > a + 1:
                missing_ranges.append([a + 1, b - 1])
        seq_health[comp] = {
            'first_seq': uniq[0],
            'last_seq': uniq[-1],
            'count': len(uniq),
            'missing_ranges': missing_ranges,
        }

    distinct_builds = sorted(set(builds_by_src.values()))
    build_mismatch = len(distinct_builds) > 1
    health = record.get('collection_health') or {}
    return {
        'expected_sources': expected,
        'connected_sources': sorted(set(connected)),
        'missing_sources': [s for s in expected if s not in connected],
        'guest_telemetry_status': record.get('guest_telemetry_status') or (
            {'status': 'not_applicable'} if target != 'vm:gaming' else {'status': 'unavailable', 'reason': 'no_guest_checkpoint'}
        ),
        'builds_by_source': builds_by_src,
        'build_mismatch': build_mismatch,
        'sequence_health': seq_health,
        'dropped_routine': int(health.get('dropped_routine') or 0),
        'dropped_critical': int(health.get('dropped_critical') or 0),
        'write_failures': int(health.get('write_failures') or 0),
        'storage_warning': str(health.get('storage_warning') or ''),
        'torn_tail': bool(record.get('torn_tail', False)),
        'upload_status': str(record.get('upload_status') or 'saved'),
        'sampling_mode': str(record.get('sampling_mode') or '1s_independent_timer'),
    }


# ---- Incident Root-Cause Analyzer (Page 1 + Chronological Index) ----

_OWNER_BY_OP = {
    'save_import': 'FarmBot5/vm_bridge.py',
    'save_export': 'FarmBot5/vm_bridge.py',
    'vm_boot': 'FarmBot5/vm_bridge.py',
    'vm_shutdown': 'FarmBot5/vm_bridge.py',
    'game_launch': 'FarmBot5/gaming_room.py',
    'game_close': 'FarmBot5/gaming_room.py',
    'capture': 'FarmBot5/stream_runtime.py',
    'encode': 'FarmBot5/native_worker/farmbot7_nvenc.cpp',
    'proxy_forward': 'FarmBot5/vm_bridge.py',
    'audio': 'FarmBot5/audio_streamer.py',
    'decode': 'FarmBot5/android_native/src/com/personal/farmbot5/NativeConsoleActivity.java',
    'farming': 'astra/astra_bot.py',
    'ocr': 'astra/vision.py',
    'service': 'FarmBot5/host_service.py',
    'api': 'FarmBot5/host.py',
}


def analyze_incidents_v3(record):
    """Build structured incidents (I-001, I-002, ...) with earliest evidenced cause, confidence & needed evidence."""
    incidents = []
    idx = 0

    def _add(severity, title, window_label, observed, recorded, unknown, needed, check,
             confidence='suspected', owner='', evidence_ids=None, onset_s=None,
             match_method='direct', ambiguous=False):
        nonlocal idx
        idx += 1
        incidents.append({
            'id': f'I-{idx:03d}',
            'severity': severity.upper(),
            'title': title,
            'window': window_label,
            'onset_s': onset_s,
            'confidence': confidence,
            'observed': observed,
            'recorded': recorded,
            'unknown': unknown,
            'needed': needed,
            'check': check,
            'owner': owner,
            'evidence_ids': list(evidence_ids or []),
            'match_method': match_method,
            'ambiguous': bool(ambiguous),
        })

    actual = record.get('actual') or {}
    intended = record.get('intended') or {}
    host = record.get('host_metrics') or {}
    c_tl = record.get('client_timeline') or []
    h_tl = record.get('host_timeline') or []
    events = record.get('events') or []
    csync = record.get('clock_sync') or {}
    clock_unc_ms = float(csync.get('uncertainty_ms') or 0.0) if isinstance(csync, dict) else 0.0
    max_corr_s = max(1.5, (clock_unc_ms / 1000.0) + 1.0)

    # 1. Structured operation failures (earliest failing operation first — save, VM, farming, API, audio, decode)
    op_failures = [
        ev for ev in events
        if str(ev.get('severity') or '').lower() in ('error', 'critical', 'high')
        or str(ev.get('outcome') or '').lower() in ('failed', 'blocked', 'conflict', 'interrupted', 'timeout')
    ]
    op_failures.sort(key=lambda e: (float(e.get('mono_s') or 0.0), int(e.get('seq') or 0)))

    grouped_ops = collections.OrderedDict()
    for ev in op_failures:
        key = str(ev.get('parent_id') or ev.get('operation_id') or ev.get('event_code') or ev.get('operation'))
        grouped_ops.setdefault(key, []).append(ev)

    for grp_key, evs in grouped_ops.items():
        first = evs[0]
        op = str(first.get('operation') or 'operation')
        code = str(first.get('event_code') or 'error')
        outcome = str(first.get('outcome') or 'failed')
        err = first.get('error') or {}
        det = first.get('details') or {}
        is_timeout = ('timeout' in code.lower() or outcome == 'timeout')
        conf = 'suspected' if is_timeout else 'confirmed'
        obs_parts = [f'{op} ({code}) -> {outcome}']
        if first.get('expected') is not None or first.get('actual') is not None:
            obs_parts.append(f'expected={first.get("expected")} actual={first.get("actual")}')
        if first.get('duration_ms') is not None:
            obs_parts.append(f'duration={first["duration_ms"]}ms')
        if err.get('code'):
            obs_parts.append(f'os/proto_code={err["code"]}')
        downstream = [f'{e.get("operation")}:{e.get("event_code")}' for e in evs[1:4]]
        rec_str = f'component={first.get("component")} seq={first.get("seq")}'
        if downstream:
            rec_str += f' | downstream={", ".join(downstream)}'
        if det:
            brief = ', '.join(f'{k}={v}' for k, v in list(det.items())[:4])
            rec_str += f' | {brief}'
        unk = (
            'Timeout shows deadline was exceeded; root stall inside peer or OS requires peer-side trace'
            if is_timeout else
            'None (failing operation directly evidenced)'
        )
        need = (
            f'Matched peer operation {first.get("operation_id")} completion event'
            if is_timeout else
            'Verify fix with disposable fixture test'
        )
        _add(
            severity='HIGH' if str(first.get('severity')).lower() in ('critical', 'error', 'high') else 'MEDIUM',
            title=f'{op} failed ({code})',
            window_label=f'utc={first.get("utc", "?")}',
            observed=' | '.join(obs_parts),
            recorded=rec_str,
            unknown=unk,
            needed=need,
            check=f'Reproduce {op} with fixture test in test_session_report_v3.py',
            confidence=conf,
            owner=_OWNER_BY_OP.get(op, f'component:{first.get("component", "unknown")}'),
            evidence_ids=[e.get('operation_id') for e in evs if e.get('operation_id')],
            onset_s=float(first.get('mono_s') or 0.0),
            match_method='operation_id',
        )

    # 2. Zero-frame / startup failure attempt
    frames = int(actual.get('frames') or 0)
    if frames == 0 and str(record.get('source') or '').lower() in ('android', 'web'):
        _add(
            severity='HIGH',
            title='Zero frames received during stream attempt',
            window_label=f'0.0s to {record.get("duration_sec", 0)}s',
            observed=f'0 frames rendered over {record.get("duration_sec", 0)}s on {intended.get("target", "?")}',
            recorded=f'transport={actual.get("transport", "?")} link={actual.get("link", "?")} host_enc_fps={host.get("enc_fps", "unavailable")}',
            unknown='Whether connection failed during handshake, capture init, or encoder startup' if not op_failures else 'See preceding operation failure',
            needed='Handshake status, capture init event, and first IDR frame sequence number',
            check='Run startup probe with unreachable or stalled encoder fixture and confirm 0-frame report is retained',
            confidence='confirmed',
            owner='FarmBot5/host.py',
            onset_s=0.0,
        )

    # 3. Video freeze / stall windows (correlated by frame_seq first, then clock-uncertainty window)
    if c_tl:
        def _gap(w):
            return max(
                float(w.get('pkt_max_ms') or 0.0),
                float(w.get('dec_max_ms') or 0.0),
                float(w.get('ren_max_ms') or 0.0),
            )
        bad_wins = [w for w in c_tl if _gap(w) >= 50.0 or int(w.get('frz') or 0) > 0 or int(w.get('fps') or 0) == 0]
        bad_wins.sort(key=_gap, reverse=True)
        for w in bad_wins[:8]:
            wt = float(w.get('t') or 0.0)
            pkt_g = float(w.get('pkt_max_ms') or 0.0)
            dec_g = float(w.get('dec_max_ms') or 0.0)
            ren_g = float(w.get('ren_max_ms') or 0.0)
            # Match by frame_seq first if present, else inspect ALL host samples overlapping
            # the FULL freeze span [wt - max(1.0, gap_s) - tol, wt + tol] so recovery after a
            # stall never hides an earlier encoder/capture drop and falsely blames the network!
            hs = None
            span_cands = []
            match_method = 'none'
            ambiguous = False
            gap_s = max(1.0, max(pkt_g, dec_g, ren_g) / 1000.0)
            span_start = max(0.0, wt - gap_s - max_corr_s)
            span_end = wt + max_corr_s
            intended_fps_val = float((intended or {}).get('fps') or 60.0)
            if h_tl:
                wf = w.get('frame_seq')
                if wf is not None:
                    exact = [x for x in h_tl if x.get('frame_seq') == wf]
                    if exact:
                        hs = exact[0]
                        span_cands = exact
                        match_method = 'frame_seq'
                if hs is None:
                    span_cands = [
                        x for x in h_tl
                        if span_start <= float(x.get('t') or 0.0) <= span_end
                    ]
                    if span_cands:
                        # Pick the worst evidenced host sample inside the freeze span (lowest enc / highest cap_max / highest ws_max)
                        def _host_severity(x):
                            enc_v = x.get('enc')
                            enc_drop = max(0.0, intended_fps_val - float(enc_v)) if enc_v is not None else 0.0
                            cap_v = float(x.get('cap_max') or 0.0)
                            ws_v = float(x.get('ws_max') or 0.0)
                            return (
                                1 if (cap_v >= 50.0 or (enc_v is not None and float(enc_v) < intended_fps_val * 0.6)) else 0,
                                cap_v + enc_drop * 10.0 + ws_v,
                                -abs(float(x.get('t') or 0.0) - wt),
                            )
                        span_cands.sort(key=_host_severity, reverse=True)
                        hs = span_cands[0]
                        match_method = 'freeze_span' if gap_s > 1.0 else 'time_window'
                        near_wt = [x for x in span_cands if abs(float(x.get('t') or 0.0) - wt) <= (clock_unc_ms / 1000.0 + 0.5)]
                        if len(near_wt) > 1:
                            ambiguous = True

            obs = f'Packet gap {pkt_g:.1f} ms | Decode gap {dec_g:.1f} ms | Render gap {ren_g:.1f} ms | fps={w.get("fps")}'
            rec_s = (
                f'decoder_timeouts={actual.get("decoder_timeouts", 0)}, '
                f'queue_overflows={actual.get("queue_overflows", 0)}'
            )
            if hs:
                enc_val = hs.get('enc')
                enc_low = (enc_val is not None and intended_fps_val >= 20.0 and float(enc_val) < intended_fps_val * 0.6)
                cap_hi = float(hs.get('cap_max') or 0) >= 50.0
                ws_hi = float(hs.get('ws_max') or 0) >= 50.0
                rec_s += (
                    f' | matched_host({match_method}{",ambiguous" if ambiguous else ""}, '
                    f't=+{hs.get("t")}s, span_samples={len(span_cands)}): '
                    f'cap={hs.get("cap")} cap_max={hs.get("cap_max")}ms '
                    f'ws_max={hs.get("ws_max")}ms enc={enc_val}'
                )
                if cap_hi:
                    conf = 'confirmed'
                    unk = 'None (host capture stall directly evidenced during freeze span)'
                    need = 'Check GPU/DXGI contention during window'
                    owner = 'FarmBot5/stream_runtime.py'
                elif enc_low:
                    conf = 'confirmed'
                    unk = f'Encoder output dropped to {enc_val} FPS during freeze span (capture/GPU/VM scheduling stall)'
                    need = 'Check VM RAM pressure, GPU utilization, and NVENC encode latency'
                    owner = 'FarmBot5/native_worker/farmbot7_nvenc.cpp'
                elif ws_hi:
                    conf = 'confirmed'
                    unk = 'Whether socket backpressure was caused by LAN/WAN congestion or receiver stall'
                    need = 'Host proxy write stall vs phone socket read timestamps'
                    owner = 'FarmBot5/vm_bridge.py'
                elif pkt_g < 40.0 and dec_g >= 50.0:
                    conf = 'confirmed'
                    unk = 'None (packet arrival smooth; phone MediaCodec decode delayed)'
                    need = 'Phone decoder input/output queue timing'
                    owner = 'FarmBot5/android_native/src/com/personal/farmbot5/NativeConsoleActivity.java'
                else:
                    conf = 'suspected'
                    unk = 'All host samples across freeze span were healthy while packet arrival stalled; forwarding or network delay suspected'
                    need = 'Proxy read/write stall counters and phone arrival sequence numbers'
                    owner = 'FarmBot5/vm_bridge.py'
            else:
                conf = 'unknown'
                unk = 'Where packet delivery stalled. Capture, encode, forwarding and network remain possible.'
                need = 'Matching host/guest frame output, proxy read/write stall bytes, and phone arrival sequence numbers'
                owner = 'FarmBot5/vm_bridge.py'

            _add(
                severity='HIGH' if _gap(w) >= 200.0 or int(w.get('fps') or 0) == 0 else 'MEDIUM',
                title='Video stalled' if int(w.get('fps') or 0) > 0 else 'Zero-FPS video stall',
                window_label=f'Window ending around +{wt:.1f} s',
                observed=obs,
                recorded=rec_s,
                unknown=unk,
                needed=need,
                check='Repeat same profile with controlled forwarding/capture stall fixture and verify first delayed stage',
                confidence=conf,
                owner=owner,
                onset_s=wt,
                match_method=match_method,
                ambiguous=ambiguous,
            )

    return incidents
