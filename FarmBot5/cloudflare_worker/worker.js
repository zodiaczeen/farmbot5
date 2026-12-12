/**
 * FarmBot 6 Permanent Multi-PC Directory & Auto-Sync Worker (100% Free Cloudflare Workers + KV).
 *
 * Endpoints (Authorization: Bearer <SYNC_SECRET>):
 *   POST /update   -> Upserts a PC's active https://*.trycloudflare.com URL into the global PC registry + `latest`.
 *                     Body: { url, pc_id?, name?, owner? }
 *   GET  /pcs      -> Lists all available PCs in the system with online status & live tunnel URLs.
 *   GET  /resolve  -> Returns the latest single PC URL (backwards compatible).
 */
const ONLINE_WINDOW_MS = 30 * 60 * 1000; // 30 min heartbeat window
const PRUNE_WINDOW_MS = 7 * 24 * 60 * 60 * 1000; // 7 days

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

      const record = { id: rawId, name: rawName, owner, url: targetUrl, updated_at: now };
      await env.FARMBOT_KV.put('latest', JSON.stringify(record));

      let registry = {};
      try {
        const prev = await env.FARMBOT_KV.get('pcs');
        if (prev) registry = JSON.parse(prev) || {};
      } catch (_) {
        registry = {};
      }
      registry[rawId] = record;
      for (const [k, v] of Object.entries(registry)) {
        if (!v || !v.updated_at || now - v.updated_at > PRUNE_WINDOW_MS) {
          delete registry[k];
        }
      }
      await env.FARMBOT_KV.put('pcs', JSON.stringify(registry));
      return jsonResp({ ok: true, ...record, total_pcs: Object.keys(registry).length }, 200);
    }

    if (request.method === 'GET' && url.pathname === '/pcs') {
      const now = Date.now();
      let registry = {};
      try {
        const raw = await env.FARMBOT_KV.get('pcs');
        if (raw) registry = JSON.parse(raw) || {};
      } catch (_) {
        registry = {};
      }
      // Fallback: seed from legacy `latest` if `pcs` is empty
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

    return jsonResp({ ok: true, service: 'farmbot6-sync' }, 200);
  },
};
