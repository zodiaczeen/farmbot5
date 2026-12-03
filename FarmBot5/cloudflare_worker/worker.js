/**
 * FarmBot 6 Permanent Auto-Sync Worker (100% Free Cloudflare Workers + KV, zero domain, zero card).
 *
 * Stores ONLY the latest active `https://*.trycloudflare.com` URL (never your FarmBot pairing key).
 * Both POST /update (from PC) and GET /resolve (from Pixel 7a APK) require Authorization: Bearer <SYNC_SECRET>.
 *
 * Bindings required in Cloudflare Dashboard (or wrangler.toml):
 *   - KV Namespace binding: FARMBOT_KV
 *   - Secret env var:       SYNC_SECRET (paste the secret shown in FarmBot 6 -> Diagnostics)
 */
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const secret = (env.SYNC_SECRET || '').trim();
    if (!secret) {
      return new Response(JSON.stringify({ ok: false, error: 'SYNC_SECRET not configured' }), {
        status: 500,
        headers: { 'Content-Type': 'application/json' },
      });
    }

    const auth = (request.headers.get('Authorization') || '').trim();
    const provided = auth.startsWith('Bearer ') ? auth.slice(7).trim() : '';
    if (!provided || provided !== secret) {
      return new Response(JSON.stringify({ ok: false, error: 'Unauthorized' }), {
        status: 401,
        headers: { 'Content-Type': 'application/json' },
      });
    }

    if (request.method === 'POST' && url.pathname === '/update') {
      let body = {};
      try {
        body = await request.json();
      } catch (_) {
        return new Response(JSON.stringify({ ok: false, error: 'Invalid JSON' }), {
          status: 400,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      const targetUrl = String(body.url || '').trim().replace(/\/+$/, '');
      if (!/^https:\/\/[a-z0-9.-]+(?::\d+)?$/i.test(targetUrl)) {
        return new Response(JSON.stringify({ ok: false, error: 'Invalid HTTPS URL' }), {
          status: 400,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      const record = { url: targetUrl, updated_at: Date.now() };
      await env.FARMBOT_KV.put('latest', JSON.stringify(record));
      return new Response(JSON.stringify({ ok: true, ...record }), {
        status: 200,
        headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
      });
    }

    if (request.method === 'GET' && url.pathname === '/resolve') {
      const raw = await env.FARMBOT_KV.get('latest');
      if (!raw) {
        return new Response(JSON.stringify({ ok: false, url: '', error: 'No tunnel published yet' }), {
          status: 404,
          headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
        });
      }
      const rec = JSON.parse(raw);
      return new Response(JSON.stringify({ ok: true, ...rec }), {
        status: 200,
        headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
      });
    }

    return new Response(JSON.stringify({ ok: true, service: 'farmbot6-sync' }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  },
};
