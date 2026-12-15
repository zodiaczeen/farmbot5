/**
 * FarmBot 6/7 Permanent Multi-PC Directory, Auto-Sync & Cloudflare Realtime TURN Worker.
 *
 * Endpoints (Authorization: Bearer <SYNC_SECRET>):
 *   POST /update   -> Upserts a PC's active https://*.trycloudflare.com URL into the global PC registry + `latest`.
 *                     Body: { url, pc_id?, name?, owner? }
 *   GET  /pcs      -> Lists all available PCs in the system with online status & live tunnel URLs.
 *   GET  /resolve  -> Returns the latest single PC URL (backwards compatible).
 *   GET  /turn     -> Generates short-lived Cloudflare Realtime TURN ICE server credentials (1 TB/mo free).
 *   POST /turn     -> Same as GET /turn; optional JSON body { ttl?: number } (300..86400s).
 *
 * Optional Worker Secrets for /turn:
 *   TURN_KEY_ID     -> Cloudflare Realtime TURN Token ID (from Cloudflare Dashboard -> Realtime -> TURN)
 *   TURN_API_TOKEN  -> Cloudflare Realtime TURN API Token
 */
const ONLINE_WINDOW_MS = 30 * 60 * 1000; // 30 min heartbeat window
const PRUNE_WINDOW_MS = 7 * 24 * 60 * 60 * 1000; // 7 days
const DEFAULT_STUN_ICE = [
  { urls: ['stun:stun.cloudflare.com:3478', 'stun:stun.l.google.com:19302'] },
];

function jsonResp(obj, status = 200) {
  return new Response(status === 204 ? null : JSON.stringify(obj), {
    status,
    headers: {
      'Content-Type': 'application/json',
      'Cache-Control': 'no-store',
      'Access-Control-Allow-Origin': '*',
      'Access-Control-Allow-Headers': 'Authorization, Content-Type',
      'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    },
  });
}

export default {
  async fetch(request, env) {
    if (request.method === 'OPTIONS') {
      return jsonResp({ ok: true }, 204);
    }

    const url = new URL(request.url);
    const secret = (env.SYNC_SECRET || '').trim();
    if (!secret) {
      return jsonResp({ ok: false, error: 'SYNC_SECRET not configured' }, 500);
    }

    const auth = (request.headers.get('Authorization') || '').trim();
    const provided = auth.startsWith('Bearer ') ? auth.slice(7).trim() : '';
    if (!provided || provided !== secret) {
      return jsonResp({ ok: false, error: 'Unauthorized' }, 401);
    }

    if (request.method === 'POST' && url.pathname === '/update') {
      let body = {};
      try {
        body = await request.json();
      } catch (_) {
        return jsonResp({ ok: false, error: 'Invalid JSON' }, 400);
      }
      const targetUrl = String(body.url || '').trim().replace(/\/+$/, '');
      if (!/^https:\/\/[a-z0-9.-]+(?::\d+)?$/i.test(targetUrl)) {
        return jsonResp({ ok: false, error: 'Invalid HTTPS URL' }, 400);
      }
      const now = Date.now();
      const rawName = String(body.name || body.hostname || 'FarmBot PC').trim().slice(0, 60) || 'FarmBot PC';
      const rawId = String(body.pc_id || rawName)
        .trim()
        .toLowerCase()
        .replace(/[^a-z0-9_-]+/g, '-')
        .replace(/^-+|-+$/g, '')
        .slice(0, 48) || 'pc-default';
      const owner = String(body.owner || '').trim().slice(0, 48);
      const hostId = String(body.host_id || '').trim().slice(0, 64);

      const record = { id: rawId, host_id: hostId, name: rawName, owner, url: targetUrl, updated_at: now };
      const ttlSec = Math.max(60, Math.floor(PRUNE_WINDOW_MS / 1000));
      // Store each PC under its own KV key (pc:<id>) to eliminate concurrent read-modify-write races
      // and prevent a transient registry read failure from erasing other registered PCs.
      await env.FARMBOT_KV.put('pc:' + rawId, JSON.stringify(record), { expirationTtl: ttlSec });
      await env.FARMBOT_KV.put('latest', JSON.stringify(record));

      // Keep legacy `pcs` index updated only when the existing value reads & parses cleanly;
      // never overwrite existing PCs with `{}` on a KV read/parse failure.
      let totalPcs = 1;
      try {
        if (typeof env.FARMBOT_KV.list === 'function') {
          const listed = await env.FARMBOT_KV.list({ prefix: 'pc:' });
          totalPcs = Math.max(1, (listed && Array.isArray(listed.keys)) ? listed.keys.length : 1);
        } else {
          const prev = await env.FARMBOT_KV.get('pcs');
          let registry = {};
          if (prev !== null && prev !== undefined && prev !== '') {
            const parsed = JSON.parse(prev);
            if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
              throw new Error('Invalid pcs registry');
            }
            registry = parsed;
          }
          registry[rawId] = record;
          for (const [k, v] of Object.entries(registry)) {
            if (!v || !v.updated_at || now - v.updated_at > PRUNE_WINDOW_MS) {
              delete registry[k];
            }
          }
          await env.FARMBOT_KV.put('pcs', JSON.stringify(registry));
          totalPcs = Object.keys(registry).length;
        }
      } catch (_) {
        // Per-PC key `pc:<id>` is already safely persisted; skip rewriting legacy aggregate `pcs`.
      }
      return jsonResp({ ok: true, ...record, total_pcs: totalPcs }, 200);
    }

    if (request.method === 'GET' && url.pathname === '/pcs') {
      const now = Date.now();
      const registry = {};
      // 1. Load legacy `pcs` map if present (backwards compatibility)
      try {
        const raw = await env.FARMBOT_KV.get('pcs');
        if (raw) {
          const parsed = JSON.parse(raw);
          if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
            for (const [k, v] of Object.entries(parsed)) {
              if (v && v.url && (!v.updated_at || now - v.updated_at <= PRUNE_WINDOW_MS)) {
                registry[k] = v;
              }
            }
          }
        }
      } catch (_) {}
      // 2. Overlay authoritative per-PC keys `pc:*` (race-free)
      try {
        if (typeof env.FARMBOT_KV.list === 'function') {
          let cursor = undefined;
          do {
            const page = await env.FARMBOT_KV.list(cursor ? { prefix: 'pc:', cursor } : { prefix: 'pc:' });
            const keys = (page && Array.isArray(page.keys)) ? page.keys : [];
            const vals = await Promise.all(keys.map((k) => env.FARMBOT_KV.get(k.name).catch(() => null)));
            for (const rawVal of vals) {
              if (!rawVal) continue;
              try {
                const rec = JSON.parse(rawVal);
                if (rec && rec.url && (!rec.updated_at || now - rec.updated_at <= PRUNE_WINDOW_MS)) {
                  const idKey = rec.id || 'pc-default';
                  const prev = registry[idKey];
                  if (!prev || (rec.updated_at || 0) >= (prev.updated_at || 0)) {
                    registry[idKey] = rec;
                  }
                }
              } catch (_) {}
            }
            cursor = (page && !page.list_complete) ? page.cursor : undefined;
          } while (cursor);
        }
      } catch (_) {}
      // 3. Fallback: seed from legacy `latest` if still empty
      if (Object.keys(registry).length === 0) {
        try {
          const latestRaw = await env.FARMBOT_KV.get('latest');
          if (latestRaw) {
            const latest = JSON.parse(latestRaw);
            if (latest && latest.url) {
              registry[latest.id || 'pc-default'] = {
                id: latest.id || 'pc-default',
                name: latest.name || 'Primary PC',
                owner: latest.owner || '',
                url: latest.url,
                updated_at: latest.updated_at || now,
              };
            }
          }
        } catch (_) {}
      }
      const pcs = Object.values(registry)
        .filter((p) => p && p.url)
        .map((p) => ({
          id: p.id || 'pc-default',
          host_id: p.host_id || '',
          name: p.name || 'FarmBot PC',
          owner: p.owner || '',
          url: p.url,
          updated_at: p.updated_at || 0,
          online: now - (p.updated_at || 0) <= ONLINE_WINDOW_MS,
        }))
        .sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
      return jsonResp({ ok: true, pcs }, 200);
    }

    if (request.method === 'GET' && url.pathname === '/resolve') {
      const raw = await env.FARMBOT_KV.get('latest');
      if (!raw) {
        return jsonResp({ ok: false, url: '', error: 'No tunnel published yet' }, 404);
      }
      const rec = JSON.parse(raw);
      return jsonResp({ ok: true, ...rec }, 200);
    }

    if ((request.method === 'GET' || request.method === 'POST') && url.pathname === '/turn') {
      const turnKeyId = String(env.TURN_KEY_ID || '').trim();
      const turnApiToken = String(env.TURN_API_TOKEN || '').trim();
      let ttl = 43200; // 12 hours default
      if (request.method === 'POST') {
        try {
          const body = await request.json();
          if (body && Number.isFinite(Number(body.ttl))) {
            ttl = Math.max(300, Math.min(86400, Math.floor(Number(body.ttl))));
          }
        } catch (_) {}
      } else {
        const qTtl = Number(url.searchParams.get('ttl'));
        if (Number.isFinite(qTtl) && qTtl > 0) {
          ttl = Math.max(300, Math.min(86400, Math.floor(qTtl)));
        }
      }
      if (!turnKeyId || !turnApiToken) {
        return jsonResp({
          ok: true,
          turn_enabled: false,
          ttl,
          iceServers: DEFAULT_STUN_ICE,
          note: 'TURN_KEY_ID / TURN_API_TOKEN not configured on worker; returning STUN-only.',
        }, 200);
      }
      try {
        const cfUrl = `https://rtc.live.cloudflare.com/v1/turn/keys/${encodeURIComponent(turnKeyId)}/credentials/generate-ice-servers`;
        const cfResp = await fetch(cfUrl, {
          method: 'POST',
          headers: {
            Authorization: `Bearer ${turnApiToken}`,
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ ttl }),
        });
        if (!cfResp.ok) {
          const errText = await cfResp.text().catch(() => '');
          return jsonResp({
            ok: true,
            turn_enabled: false,
            ttl,
            iceServers: DEFAULT_STUN_ICE,
            error: `Cloudflare TURN API HTTP ${cfResp.status}: ${errText.slice(0, 160)}`,
          }, 200);
        }
        const data = await cfResp.json();
        let rawServers = data && data.iceServers;
        if (rawServers && !Array.isArray(rawServers)) {
          rawServers = [rawServers];
        }
        if (!Array.isArray(rawServers) || rawServers.length === 0) {
          return jsonResp({
            ok: true,
            turn_enabled: false,
            ttl,
            iceServers: DEFAULT_STUN_ICE,
            error: 'Empty iceServers returned by Cloudflare TURN API',
          }, 200);
        }
        return jsonResp({
          ok: true,
          turn_enabled: true,
          ttl,
          iceServers: rawServers,
        }, 200);
      } catch (err) {
        return jsonResp({
          ok: true,
          turn_enabled: false,
          ttl,
          iceServers: DEFAULT_STUN_ICE,
          error: String(err && err.message ? err.message : err),
        }, 200);
      }
    }

    return jsonResp({ ok: true, service: 'farmbot6-sync' }, 200);
  },
};
