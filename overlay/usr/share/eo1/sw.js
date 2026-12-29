// Minimal EO1bian PWA service worker: enables Android "Share -> EO1" Web Share Target.
// Network-first passthrough (no offline page cache bloat); injects saved token header for /share POSTs.
const META_CACHE = 'eo1-meta-v1';

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', ev => ev.waitUntil(self.clients.claim()));

self.addEventListener('message', ev => {
  if (ev.data && ev.data.type === 'set-token' && typeof ev.data.token === 'string') {
    ev.waitUntil(
      caches.open(META_CACHE).then(c => c.put('/__eo1_token', new Response(ev.data.token)))
    );
  }
});

self.addEventListener('fetch', ev => {
  const url = new URL(ev.request.url);
  if (ev.request.method === 'POST' && url.pathname === '/share') {
    ev.respondWith((async () => {
      try {
        const c = await caches.open(META_CACHE);
        const r = await c.match('/__eo1_token');
        const tok = r ? (await r.text()).trim() : '';
        const fd = await ev.request.formData();
        if (tok && !fd.has('token')) fd.append('token', tok);
        const resp = await fetch('/share', {
          method: 'POST',
          body: fd,
          headers: tok ? {'X-EO1-Token': tok} : {},
          credentials: 'same-origin',
        });
        if (resp.redirected) return Response.redirect(resp.url, 303);
        const j = await resp.json().catch(() => ({}));
        const n = j.count || 0;
        const q = resp.ok ? `shared=${n}` : `shareErr=${encodeURIComponent(j.statustext || 'Upload failed')}`;
        return Response.redirect('/?' + q, 303);
      } catch (e) {
        return Response.redirect('/?shareErr=' + encodeURIComponent('Could not reach EO1'), 303);
      }
    })());
  }
});
