/*
 * Local stand-in for the internet, used by tests/launcher_test.py.
 *
 * The browser under test opens the launcher's REAL addresses, but every host
 * name is mapped to this process on 127.0.0.1, so nothing reaches production:
 *
 *   hoebtech.github.io                    index.html from this checkout
 *   games.gamenightguild.app              TLS in front of a LOCAL Game Night app
 *   gng-tournaments.gamenightguild.app    a stand-in page (not the real service)
 *
 * POST /<site>/<mode> on the control port changes how a site behaves:
 *   up | down (connection dropped) | hang (accepted, never answered)
 *   | booting (a 502 page, as a host shows while a service starts)
 *   | cut (up, until a TV asks for a game's board: from that moment down)
 * POST /<site>/when?on=REGEX&do=HOW&times=N loses exactly the next N requests
 * whose address matches, at that moment and not before (0 = every one):
 *   down (the network goes, until `up`) | drop | hang (never answered)
 *   | half (the answer breaks off in the middle) | error (a 502 page)
 * GET /log returns every request seen.
 *
 * Usage: node edge.js TLS_PORT CONTROL_PORT APP_PORT KEY CERT
 */
const https = require('https'), http = require('http'), net = require('net');
const fs = require('fs'), path = require('path');
const [tlsPort, ctlPort, appPort, key, cert] = process.argv.slice(2);
const SITES = { 'hoebtech.github.io': 'launcher', 'games.gamenightguild.app': 'games',
                'gng-tournaments.gamenightguild.app': 'tour' };
const mode = { launcher: 'up', games: 'up', tour: 'up' };
const log = [];
const rules = {};

function forward(req) {
  return Object.assign({}, req.headers, { 'x-forwarded-proto': 'https',
    'x-forwarded-host': req.headers.host, 'x-forwarded-for': '203.0.113.9' });
}
function gate(req, sock) {              // true = answer normally
  const site = SITES[(req.headers.host || '').split(':')[0]];
  log.push({ t: Date.now(), site, mode: mode[site], method: req.method, url: req.url });
  const rule = rules[site];
  req.how = '';
  if (rule && rule.on.test(req.url)) {
    if (rule.times && !(rule.times -= 1)) { delete rules[site]; }
    log[log.length - 1].lost = req.how = rule.how;
    if (rule.how === 'down') { setMode(site, 'down'); }
    if (rule.how === 'drop') { sock.destroy(); return null; }
    if (rule.how === 'hang') { return null; }
  }
  if (mode[site] === 'cut' && /\/tv\/board/.test(req.url)) { setMode(site, 'down'); }
  if (!site || mode[site] === 'down') { sock.destroy(); return null; }
  if (mode[site] === 'hang') { return null; }
  return site;
}
const server = https.createServer({ key: fs.readFileSync(key), cert: fs.readFileSync(cert) }, (req, res) => {
  const site = gate(req, req.socket);
  if (!site) { return; }
  if (mode[site] === 'booting' || req.how === 'error') {
    res.writeHead(502, { 'content-type': 'text/html' });
    res.end('<!doctype html><title>502</title>Service starting'); return;
  }
  if (site !== 'games' && req.url.startsWith('/__frame?')) {       // a page of that origin, framing an address
    res.writeHead(200, { 'content-type': 'text/html' });
    res.end(`<script>said=[];addEventListener('message',e=>said.push([e.origin,JSON.stringify(e.data)]))</script><iframe src="${req.url.slice(9)}"></iframe>`);
    return;
  }
  if (site === 'launcher') {
    if (req.url.split('?')[0] !== '/gng-display-board/') { res.writeHead(404); res.end(); return; }
    res.writeHead(200, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'max-age=600' });
    res.end(fs.readFileSync(path.join(__dirname, '..', 'index.html'))); return;
  }
  if (site === 'tour') {
    res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
    res.end('<!doctype html><title>Tournaments stand-in</title><body style="margin:0;background:#123;color:#fff;' +
            'font:6vw sans-serif;display:grid;place-items:center;height:100vh">Tournaments stand-in'); return;
  }
  const up = http.request({ host: '127.0.0.1', port: appPort, method: req.method, path: req.url, headers: forward(req) },
    (r) => {
      res.writeHead(r.statusCode, r.headers);
      if (req.how !== 'half') { r.pipe(res); return; }
      const whole = []; r.on('data', (d) => whole.push(d));
      r.on('end', () => { const b = Buffer.concat(whole); res.write(b.subarray(0, b.length >> 1), () => setTimeout(() => res.socket.destroy(), 50)); });
    });
  up.on('error', () => { if (!res.headersSent) { res.writeHead(502); } res.end(); });
  res.on('close', () => up.destroy());
  req.pipe(up);
});
const open = new Set();
function setMode(site, m) {
  mode[site] = m;
  if (site === 'games' && m !== 'up' && m !== 'cut') { open.forEach((s) => s.destroy()); }
}
server.on('upgrade', (req, sock, head) => {
  const site = gate(req, sock);
  if (site !== 'games' || (mode.games !== 'up' && mode.games !== 'cut')) { sock.destroy(); return; }
  const up = net.connect(appPort, '127.0.0.1', () => {
    const h = forward(req);
    up.write(`${req.method} ${req.url} HTTP/1.1\r\n` + Object.keys(h).map((k) => `${k}: ${h[k]}\r\n`).join('') + '\r\n');
    up.write(head); up.pipe(sock); sock.pipe(up);
  });
  open.add(sock);
  const end = () => { open.delete(sock); up.destroy(); sock.destroy(); };
  up.on('error', end); sock.on('error', end); up.on('close', end); sock.on('close', end);
});
server.on('tlsClientError', () => {});
server.listen(+tlsPort, '127.0.0.1');
http.createServer((req, res) => {
  if (req.url === '/log') { res.end(JSON.stringify(log)); return; }
  const at = new URL(req.url, 'http://x'), [, site, m] = at.pathname.split('/'), q = at.searchParams;
  if (m === 'when') { rules[site] = { on: new RegExp(q.get('on')), how: q.get('do'), times: +q.get('times') }; }
  else { delete rules[site]; setMode(site, m); }
  res.end('ok');
}).listen(+ctlPort, '127.0.0.1', () => console.log('ready'));
