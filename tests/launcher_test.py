#!/usr/bin/env python3
"""GNG-TV-001 / 002 / 003: the Fire Stick launcher, driven end to end in real Chromium.

    python tests/launcher_test.py --games PATH_TO_game-night-guild-games --out DIR [--headed]

Run it with a Python that has the games repository's requirements and its
tests/tools/real_server_requirements.txt installed. PATH should be an exported
COPY of that repository (`git archive`): it is only read, but Python may write
caches. `--headed` (needs a display, e.g. xvfb-run) adds the checks that need
the browser's own Back button.

What is REAL: this checkout's index.html, unmodified, at its real addresses
(tests/edge.js maps the host names to this machine); the Game Night application
under gunicorn with its own databases, host forms and teams; Chromium.
What is SIMULATED: the remote (keyboard arrows / Enter / history Back), the
Tournaments service (a stand-in page), power cuts (SIGKILL), Wi-Fi loss
(Playwright offline mode, dropped connections). No Fire TV or Silk is involved.
"""
import argparse, importlib.util, json, os, re, signal, socket, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import urlencode, urlparse

ap = argparse.ArgumentParser()
ap.add_argument("--games", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--headed", action="store_true")
ap.add_argument("--only", default="", help="comma-separated section names")
A = ap.parse_args()
HERE, GAMES, OUT = Path(__file__).resolve().parent, Path(A.games).resolve(), Path(A.out).resolve()
OUT.mkdir(parents=True, exist_ok=True)

sys.argv = [sys.argv[0], str(OUT / "app")]
sys.path.insert(0, str(GAMES))
spec = importlib.util.spec_from_file_location("journey", GAMES / "docs/live/gng_live_001_browser_journey.py")
j = importlib.util.module_from_spec(spec)
spec.loader.exec_module(j)
v = j.v
import requests  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

LAUNCHER = "https://hoebtech.github.io/gng-display-board/"
EVENT = "https://games.gamenightguild.app/event/tv"
TOUR = "https://gng-tournaments.gamenightguild.app/board"
BOARDS = [("Linked Up", "linked_up", "/linked/tv/board"), ("Off the Top", "off_the_top", "/offtop/tv/board"),
          ("Survey Says", "survey_says", "/survey/tv/board"), ("Pub Trivia", "trivia", "/trivia/tv/board")]
SIZES = {"1080p": (1920, 1080, 1), "720p": (1280, 720, 1), "silk-960x540@2": (960, 540, 2)}
RESULTS, NOTES = [], []


def check(ok, label, detail=""):
    RESULTS.append({"section": SECTION, "ok": bool(ok), "check": label, "detail": str(detail)[:400]})
    print(("  PASS " if ok else "  FAIL ") + label + ("" if ok or detail == "" else f" -> {detail}"), flush=True)
    return bool(ok)


def note(text):
    NOTES.append({"section": SECTION, "note": text})
    print("  NOTE " + text, flush=True)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Edge:
    def __init__(self, app_port):
        self.tls, self.ctl = free_port(), free_port()
        d = tempfile.mkdtemp(prefix="gngtv-edge-")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj",
                        "/CN=local-test", "-keyout", f"{d}/k.pem", "-out", f"{d}/c.pem"], check=True, capture_output=True)
        self.p = subprocess.Popen(["node", str(HERE / "edge.js"), str(self.tls), str(self.ctl), str(app_port),
                                   f"{d}/k.pem", f"{d}/c.pem"], stdout=subprocess.PIPE, text=True)
        assert self.p.stdout.readline().strip() == "ready"

    def when(self, site, on, how, times=1):
        """Lose exactly the next `times` requests whose address matches `on` (0 = all): see edge.js."""
        self._ctl(f"{site}/when?" + urlencode({"on": on, "do": how, "times": times}))

    def _ctl(self, path):
        return requests.get(f"http://127.0.0.1:{self.ctl}/{path}", timeout=5, proxies={"http": None}).text

    def set(self, site, mode):
        self._ctl(f"{site}/{mode}")

    def log(self):
        return json.loads(self._ctl("log"))

    def args(self):
        hosts = ("hoebtech.github.io", "games.gamenightguild.app", "gng-tournaments.gamenightguild.app")
        rules = ", ".join(f"MAP {h} 127.0.0.1:{self.tls}" for h in hosts)
        # Every other name fails to resolve and no proxy is used: production is unreachable.
        return ["--no-proxy-server", f"--host-resolver-rules={rules}, MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"]


class TV:
    """One TV. `press` is the only input; `presses` proves when nobody touched it."""

    def __init__(self, ctx, page=None):
        self.ctx, self.page, self.presses, self.errors = ctx, page or ctx.new_page(), 0, []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))

    def open(self, url=LAUNCHER):
        self.page.goto(url)
        return self

    def press(self, *keys):
        for k in keys:
            self.presses += 1
            self.page.keyboard.press(k)
            self.page.wait_for_timeout(60)

    def back(self):
        self.presses += 1
        try:
            self.page.go_back(wait_until="commit", timeout=8000)
        except Exception:  # noqa: BLE001  same-document Back, or nothing to go back to
            pass
        self.page.wait_for_timeout(350)

    def focus(self):
        return self.page.evaluate("document.activeElement && document.activeElement.id")

    def view(self):
        return self.page.evaluate("document.body.dataset.view")

    def words(self, sel):
        return self.page.evaluate("s => document.querySelector(s).textContent.trim()", sel)

    def event(self):
        """The event TV: the launcher's frame once that is on screen (GNG-TV-003), else the page itself."""
        try:
            if self.page.evaluate("document.body && document.body.dataset.tv") == "on":
                return next(f for f in self.page.frames if f.parent_frame == self.page.main_frame and f.url.startswith("http"))
        except Exception:  # noqa: BLE001  mid-navigation
            pass
        return self.page.main_frame

    def board(self):
        """The game's own board, while the event TV shows it inside its page."""
        try:
            ev = self.event()
            if ev.evaluate("!!document.body && document.body.dataset.board === 'yes'"):
                return next(f for f in self.page.frames if f.parent_frame == ev and f.url.startswith("http"))
        except Exception:  # noqa: BLE001  mid-navigation, or no board
            pass
        return None

    def at(self, url):
        """Whether that address is ON SCREEN: the page's own, or what it shows in its frame."""
        u, seen = urlparse(url), [self.event().url] + [f.url for f in [self.board()] if f]
        return any((urlparse(s).netloc, urlparse(s).path) == (u.netloc, u.path) for s in seen)

    def body(self):
        return (self.board() or self.event()).inner_text("body")

    def wait(self, fn, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            try:
                if fn():
                    return True
            except Exception:  # noqa: BLE001  mid-navigation
                pass
            self.page.wait_for_timeout(100)
        return False

    def screen(self):
        return self.event().evaluate("""() => { if (document.body.dataset.board === 'yes') return 'board'; const s=[...document.querySelectorAll('[data-screen]')].filter(e=>!e.hidden);
            return s.length===1 ? s[0].dataset.screen : null; }""")

    def role(self, name):
        return self.event().evaluate("""r => { const n=[...document.querySelectorAll('[data-role="'+r+'"]')]
            .find(e=>!e.closest('[hidden]')); return n && n.textContent.trim(); }""", name)

    def event_screen(self, name, seconds=15):
        return self.wait(lambda: self.at(EVENT) and self.screen() == name, seconds)

    def shot(self, name):
        self.page.wait_for_timeout(450)
        self.page.screenshot(path=str(OUT / f"{name}.png"))


def ctx_for(browser, size="1080p", **kw):
    w, h, dpr = SIZES[size]
    return browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=dpr,
                               ignore_https_errors=True, **kw)


SAFE = """() => {
  const W=innerWidth, H=innerHeight, bad=[], de=document.documentElement;
  if (de.scrollWidth>W || de.scrollHeight>H) bad.push('scrolls');
  let min=1e9;
  for (const el of document.querySelectorAll('#screen *')) {
    const r=el.getBoundingClientRect(); if(!r.width||!el.checkVisibility()) continue;
    if (el.tagName==='IMG') continue;                        // trimmed by its .logo window, which is measured
    const name=el.id||el.className||el.tagName, box=[r.left,r.top,r.right,r.bottom].map(Math.round);
    if (r.left < W*.05-1 || r.right > W*.95+1 || r.top < H*.05-1 || r.bottom > H*.95+1) bad.push(name+' '+box);
    const pick=el.closest('.pick');
    if (pick && pick!==el) { const p=pick.getBoundingClientRect(), s=getComputedStyle(pick);
      if (r.left < p.left+parseFloat(s.paddingLeft)*.8 || r.right > p.right-parseFloat(s.paddingRight)*.8+1 || r.top<p.top || r.bottom>p.bottom+1) bad.push('spills '+name+' '+box); }
    if ([...el.childNodes].some(n=>n.nodeType===3&&n.textContent.trim())) min=Math.min(min, parseFloat(getComputedStyle(el).fontSize)*1920/W);
  }
  // Text drawn outside the choice it belongs to (a wrapping or mis-stacked label).
  for (const p of document.querySelectorAll('.pick')) { if (!p.checkVisibility()) continue; const b=p.getBoundingClientRect(), c=document.createRange();
    c.selectNodeContents(p); for (const r of c.getClientRects()) if (r.width && (r.left<b.left-1||r.right>b.right+1||r.top<b.top-1||r.bottom>b.bottom+1)) { bad.push('text outside '+p.id); break; } }
  const f=document.querySelector('#force');
  if (f.checkVisibility()) { const q=f.getBoundingClientRect();
    for (const el of f.parentNode.querySelectorAll('.pick:not(#force) span')) { const c=document.createRange(); c.selectNodeContents(el);
      for (const r of c.getClientRects()) if (r.left<q.right&&r.right>q.left&&r.top<q.bottom&&r.bottom>q.top) bad.push('under Open anyway: '+(el.id||el.className)); } }
  return {bad, min: Math.round(min*10)/10};
}"""
UP = "Server is up"
HELD = "Got it. Opening as soon as it can."
TOUR_UP = "Its own board. Does not wait for the games."


# --------------------------------------------------------------------------
def s_lobby(b, edge, server, host):
    """The generic lobby: a fresh server, nothing loaded, no game chosen. Runs before any content exists."""
    for size in ("1080p", "720p"):
        tv = TV(ctx_for(b, size)).open(); tv.press("Enter")
        check(tv.event_screen("tv01"), f"{size}: one OK shows the generic lobby", tv.page.url)
        text = tv.body().lower()           # the screen draws names in capitals
        named = [n for n, _k, _p in BOARDS if n.lower() in text]
        check(len(text) > 50 and not named, f"{size}: it names no game", named or text[:200])
        tv.shot(f"night-00-generic-lobby-{size}")
        tv.ctx.close()


def s_layout(b, edge, server, host):
    """Every view inside the title-safe area, at every size; the remote's path through the menu."""
    for size in SIZES:
        ctx = ctx_for(b, size)
        tv = TV(ctx).open()
        check(tv.focus() == "night" and tv.view() == "menu", f"{size}: opens on the menu with Game Night focused", tv.focus())
        check(tv.wait(lambda: tv.words("#st-t") == UP), f"{size}: status: {UP}", tv.words("#st-t"))
        def fits(label):
            r = tv.page.evaluate(SAFE)
            check(not r["bad"] and r["min"] >= 32, f"{size}: {label} is inside the 5% safe area, nothing spills, text >= 32px at 1080p", r)
        gold = lambda: tv.page.evaluate("""() => [...document.querySelectorAll('.pick')].filter(p => p.checkVisibility()
            && getComputedStyle(p).backgroundColor === 'rgb(255, 201, 30)' && p.querySelector('.ok').checkVisibility()).map(p => p.id).join()""")
        ok_keys = lambda: tv.page.evaluate("[...document.querySelectorAll('.ok')].filter(o => o.checkVisibility()).length")
        one = lambda i: gold() == i and ok_keys() == 1
        check(one("night"), f"{size}: exactly one choice is gold, and only it carries the OK key", gold())
        fits("menu, Game Night selected"); tv.shot(f"after-menu-{size}")
        tv.press("ArrowDown"); check(tv.focus() == "tour" and one("tour"), f"{size}: Down goes to Tournaments")
        fits("menu, Tournaments selected"); tv.shot(f"after-menu-tournaments-{size}")
        tv.press("ArrowDown"); check(tv.focus() == "to-advanced" and one("to-advanced"), f"{size}: Down goes to Advanced")
        fits("menu, Advanced selected"); tv.shot(f"after-menu-advanced-{size}")
        tv.press("ArrowDown", "ArrowLeft", "ArrowRight"); check(tv.focus() == "to-advanced", f"{size}: keys with nowhere to go do nothing")
        tv.press("Enter"); check(tv.view() == "advanced" and tv.focus() == "b-survey", f"{size}: OK opens Advanced")
        fits("Advanced"); tv.shot(f"after-advanced-{size}")
        path = []
        for _ in range(4):
            tv.press("ArrowDown"); path.append(tv.focus() if one(tv.focus()) else None)
        check(path == ["b-linked", "b-offtop", "b-trivia", "from-advanced"], f"{size}: Down walks the four boards", path)
        fits("Advanced, Back to menu selected")
        tv.back(); check(tv.view() == "menu" and tv.focus() == "to-advanced", f"{size}: Back leaves Advanced to where it was", tv.focus())
        tv.press("ArrowUp", "ArrowUp"); check(tv.focus() == "night", f"{size}: Up, Up is Game Night again")
        check(not tv.errors, f"{size}: no script error", tv.errors)
        ctx.close()
    ctx = ctx_for(b); tv = TV(ctx).open()
    moving = tv.page.evaluate("""() => [...document.querySelectorAll('*')].filter(e => { const s=getComputedStyle(e);
        return s.animationName!=='none' || s.transitionDuration!=='0s'; }).length""")
    check(moving == 0, "nothing animates, so there is no motion to reduce", moving)
    ctx.close()


def s_weight(b, edge, server, host):
    """Light enough for a stick: bytes, requests, first paint on a slowed CPU."""
    size = (HERE.parent / "index.html").stat().st_size
    check(size < 196068, "the page is smaller than the one it replaces (196,068 bytes)", size)
    ctx = ctx_for(b)
    tv = TV(ctx)
    cdp = ctx.new_cdp_session(tv.page)
    cdp.send("Emulation.setCPUThrottlingRate", {"rate": 6})
    reqs = []
    tv.page.on("request", lambda r: reqs.append(r.url) if not r.url.startswith("data:") else None)
    tv.open()
    tv.page.wait_for_timeout(1500)
    fcp = tv.page.evaluate("performance.getEntriesByName('first-contentful-paint')[0].startTime")
    hosts = sorted({urlparse(u).netloc for u in reqs})
    check(len(reqs) == 3 and len(hosts) == 3, "three requests: the page and one check per service", reqs)
    check(fcp < 2500, "first paint under 2.5 s with the CPU slowed 6x", round(fcp))
    note(f"{size} bytes; first paint {fcp:.0f} ms at 6x CPU slowdown (container, not a Fire Stick)")
    ctx.close()


def s_tournaments(b, edge, server, host):
    """Tournaments opens and returns with the game server completely down."""
    edge.set("games", "down")
    ctx = ctx_for(b); tv = TV(ctx).open()
    check(tv.wait(lambda: tv.words("#st-t") == "Waking up") and tv.words("#tour-sub") == TOUR_UP,
          "the two are separate: the games are down, Tournaments is ready", (tv.words("#st-t"), tv.words("#tour-sub")))
    tv.press("ArrowDown", "Enter")
    check(tv.wait(lambda: tv.at(TOUR), 5), "game server down: Tournaments still opens with one OK", tv.page.url)
    check(tv.page.url == TOUR, "at exactly the address it had before", tv.page.url)
    tv.back()
    check(tv.wait(lambda: tv.view() == "menu" and tv.focus() == "tour"), "Back returns to the menu on Tournaments")
    edge.set("games", "up"); edge.set("tour", "down")
    tv.open(); tv.press("Enter")
    check(tv.wait(lambda: tv.at(EVENT), 8), "the reverse: Tournaments down, Game Night opens", tv.page.url)
    edge.set("tour", "up"); ctx.close()


def s_advanced(b, edge, server, host):
    """Four standalone boards, from the running application."""
    ctx = ctx_for(b); tv = TV(ctx).open(); tv.page.wait_for_timeout(600)
    tv.press("ArrowDown", "ArrowDown", "Enter")
    order = [(BOARDS[2], "b-survey"), (BOARDS[0], "b-linked"), (BOARDS[1], "b-offtop"), (BOARDS[3], "b-trivia")]
    for i, ((name, _key, path), bid) in enumerate(order):
        tv.press(*["ArrowDown"] * bool(i))
        tv.page.wait_for_timeout(500)
        check(tv.focus() == bid, f"{name}: focused", tv.focus())
        tv.press("Enter")
        ok = tv.wait(lambda: tv.at("https://games.gamenightguild.app" + path), 8)
        tv.page.wait_for_load_state("load")
        check(ok and "gngev-tv-follow" not in tv.page.content(), f"{name}: OK opens its own board, which does not follow the event", tv.page.url)
        tv.shot(f"board-advanced-{_key}")
        tv.back()
        check(tv.wait(lambda: tv.view() == "advanced" and tv.focus() == bid), f"{name}: Back returns to Advanced on the same choice", (tv.view(), tv.focus()))
    tv.back()
    check(tv.view() == "menu", "Back again: the menu")
    tv.press("Enter"); tv.page.wait_for_timeout(600); tv.press("ArrowUp"); tv.press(*["ArrowDown"] * 4)
    check(tv.focus() == "from-advanced", "the on-screen Back is last in the list", tv.focus())
    tv.press("Enter"); tv.page.wait_for_timeout(300)
    check(tv.view() == "menu" and tv.focus() == "to-advanced", "and it returns to the menu too", (tv.view(), tv.focus()))
    ctx.close()


def s_remote(b, edge, server, host):
    """Clumsy remotes: held OK, double OK, pointer, repeats, Back while waiting."""
    ctx = ctx_for(b); tv = TV(ctx).open()          # no pause: an OK pressed at once must count
    tv.press("Enter")
    ok = tv.wait(lambda: tv.at(EVENT), 5)
    check(ok and tv.presses == 1, "ONE OK from a cold open lands on the event TV", tv.page.url)
    check(tv.event().url == EVENT + "?launcher=1", "exact address, in the launcher's own frame", tv.event().url)
    for i in range(6):
        tv.back()
        if not check(tv.wait(lambda: tv.at(LAUNCHER) and tv.view() == "menu" and tv.focus() == "night", 6), f"round {i+1}: Back shows the menu"):
            break
        tv.page.wait_for_timeout(9500 if i == 0 else 550)
        if i == 0:
            check(tv.at(LAUNCHER) and tv.view() == "menu", "and it STAYS on the menu (nothing re-opens by itself)")
        tv.press("Enter")
        tv.wait(lambda: tv.at(EVENT), 6)
    length = tv.page.evaluate("history.length")
    check(length <= 4, "history does not grow with repeated trips", length)
    ctx.close()

    edge.set("games", "down")
    ctx = ctx_for(b); tv = TV(ctx).open(); tv.page.wait_for_timeout(600)
    tv.press("Enter", "Enter", "Enter")
    check(tv.view() == "opening" and tv.words("#night-cta") == HELD, "extra OKs while waiting do nothing")
    held = tv.page.evaluate("getComputedStyle(document.querySelector('#night')).backgroundColor + [...document.querySelectorAll('.ok')].some(o => o.checkVisibility())")
    check(held == "rgb(0, 20, 52)false", "a saved press looks different from a selection: dark, framed, no OK key", held)
    tv.back()
    check(tv.view() == "menu" and tv.focus() == "night" and tv.words("#night-cta") == "Open when ready", "Back while waiting cancels it")
    tv.press("Enter"); tv.page.wait_for_timeout(600); tv.press("ArrowDown"); tv.page.wait_for_timeout(300)
    check(tv.view() == "menu" and tv.focus() == "tour", "moving to another choice cancels it too, and lands there", (tv.view(), tv.focus()))
    tv.press("ArrowUp"); tv.page.wait_for_timeout(600); tv.press("Enter"); tv.page.wait_for_timeout(600)
    tv.page.mouse.click(1400, 950); tv.page.wait_for_timeout(500)
    check(tv.view() == "advanced", "a cursor click on Advanced while waiting opens Advanced", tv.view())
    tv.back(); check(tv.view() == "menu", "and Back from there is the menu", tv.view())
    tv.press("ArrowUp", "ArrowUp")
    edge.set("games", "up"); tv.page.wait_for_timeout(5000)
    check(tv.at(LAUNCHER), "a cancelled press does not come back when the server answers")
    tv.page.keyboard.down("ArrowDown"); [tv.page.keyboard.down("ArrowDown") for _ in range(6)]; tv.page.keyboard.up("ArrowDown")
    check(tv.focus() == "to-advanced", "a held arrow stops at the end")
    tv.page.mouse.move(1000, 300, steps=4)
    check(tv.focus() == "night", "Silk's cursor: hovering moves the focus")
    tv.page.evaluate("document.activeElement.blur()"); tv.press("Enter")
    check(tv.wait(lambda: tv.at(EVENT), 5), "OK with the focus lost still opens Game Night")
    ctx.close()
    ctx = ctx_for(b); tv = TV(ctx).open(); tv.page.wait_for_timeout(600)
    tv.page.mouse.click(1400, 770)
    check(tv.wait(lambda: tv.at(TOUR), 5), "a cursor click on Tournaments opens it")
    ctx.close()
    ctx = ctx_for(b, java_script_enabled=False); p = ctx.new_page(); p.goto(LAUNCHER)
    p.click("#night"); check(p.url.startswith(EVENT), "with scripts off the choices are still plain links", p.url)
    ctx.close()


def s_coldstart(b, edge, server, host):
    """Waking server, dead server, no network. Every wait is bounded."""
    ctx = ctx_for(b); tv = TV(ctx)
    edge.set("games", "booting"); tv.open(); tv.page.wait_for_timeout(800)
    check(tv.words("#st-t") == "Waking up", "a 502 'starting' page is not mistaken for the app", tv.words("#st-t"))
    r = tv.page.evaluate(SAFE); check(not r["bad"], "waking screen fits", r); tv.shot("after-waking-1080p")
    first = tv.words("#st-d"); tv.press("Enter"); tv.page.wait_for_timeout(7000)
    check(tv.view() == "opening" and tv.words("#night-cta") == HELD and "so far" in first and first != tv.words("#st-d"),
          "cold start: the press is saved, and the seconds count on", (first, tv.words("#st-d")))
    r = tv.page.evaluate(SAFE); check(not r["bad"], "waiting screen fits", r)
    tv.shot("after-waking-ok-pressed-1080p")
    edge.set("games", "up")
    n = tv.presses
    check(tv.wait(lambda: tv.at(EVENT), 8) and tv.presses == n, "the moment the app answers it opens, untouched")
    ctx.close()

    # Dead for longer than the fast window: choices, then quiet checks, then stop. Clock is fast-forwarded.
    ctx = ctx_for(b); tv = TV(ctx); tv.page.clock.install()
    edge.set("games", "down"); tv.open(); tv.page.clock.run_for(1000); tv.press("Enter")
    n0 = len(edge.log())
    for _ in range(100):
        tv.page.clock.run_for(1000); time.sleep(.03)
    tries = [e for e in edge.log()[n0:] if e["site"] == "games"]
    check(tv.words("#st-t") == "Not answering" and tv.words("#night-cta") == "Try again" and tv.focus() == "night",
          "after 90 s: says it plainly, OK is Try again", (tv.words("#st-t"), tv.words("#night-cta"), tv.focus()))
    check("Tournaments works" in tv.words("#st-d"), "and points to Tournaments, which does answer", tv.words("#st-d"))
    check(5 <= len(tries) <= 90, "retries were bounded", len(tries))
    r = tv.page.evaluate(SAFE); check(not r["bad"], "not-answering screen fits", r)
    tv.shot("after-not-answering-1080p")
    tv.press("ArrowRight"); check(tv.focus() == "force" and tv.view() == "opening", "Right reaches Open anyway without cancelling", tv.focus())
    r = tv.page.evaluate(SAFE); check(not r["bad"], "and fits", r); tv.shot("after-not-answering-open-anyway-1080p")
    tv.press("ArrowLeft"); check(tv.focus() == "night", "Left goes back", tv.focus())
    for _ in range(24):
        tv.page.clock.run_for(30000); time.sleep(.06)
    check("stopped trying" in tv.words("#night-sub"), "about ten minutes later it stops and says so", tv.words("#night-sub"))
    n1 = len(edge.log())
    for _ in range(20):
        tv.page.clock.run_for(30000); time.sleep(.03)
    check(len(edge.log()) == n1, "and really makes no more requests", len(edge.log()) - n1)
    edge.set("games", "up"); tv.press("Enter")
    for _ in range(10):
        tv.page.clock.run_for(500); time.sleep(.05)
    check(tv.wait(lambda: tv.at(EVENT), 6), "Try again works after giving up", tv.page.url)
    ctx.close()

    # Tournaments and a single board wait, fail and offer the same things.
    for service, keys, name in (("tour", ["ArrowDown"], "tournaments"), ("games", ["ArrowDown", "ArrowDown", "Enter"], "board")):
        ctx = ctx_for(b); tv = TV(ctx); tv.page.clock.install()
        edge.set(service, "down"); tv.open(); tv.page.clock.run_for(1000); tv.press(*keys); tv.page.clock.run_for(1000); tv.press("Enter")
        for _ in range(100):
            tv.page.clock.run_for(1000); time.sleep(.03)
        r = tv.page.evaluate(SAFE); check(not r["bad"] and tv.page.locator("#force").is_visible(), f"{name}: not-answering state fits", r)
        tv.shot(f"after-not-answering-{name}-1080p")
        open_anyway_is_right(tv, name)
        tv.press("ArrowRight")
        edge.set(service, "up"); tv.press("Enter")
        check(tv.wait(lambda: not tv.at(LAUNCHER), 6), f"{name}: Open anyway opens it", tv.page.url)
        ctx.close()

    # It comes back during the quiet checks: opens untouched.
    ctx = ctx_for(b); tv = TV(ctx); tv.page.clock.install()
    edge.set("games", "down"); tv.open(); tv.page.clock.run_for(1000); tv.press("Enter")
    for _ in range(125):
        tv.page.clock.run_for(1000); time.sleep(.03)
    edge.set("games", "up"); n = tv.presses
    for _ in range(3):
        try:
            tv.page.clock.run_for(15000)
        except Exception:  # noqa: BLE001  navigating
            pass
        time.sleep(.3)
    check(tv.wait(lambda: tv.at(EVENT), 6) and tv.presses == n, "server back during the quiet checks: opens untouched", tv.page.url)
    ctx.close()

    # Requests that hang are cut off, not waited on for ever.
    ctx = ctx_for(b); tv = TV(ctx)
    edge.set("games", "hang"); tv.open(); tv.page.wait_for_timeout(600); tv.press("Enter")
    tv.page.wait_for_timeout(2000); edge.set("games", "up")
    check(tv.wait(lambda: tv.at(EVENT), 27), "a hung first request is dropped after 20 s and the next one opens it")
    ctx.close()

    # Wi-Fi off, then on.
    ctx = ctx_for(b); tv = TV(ctx).open(); tv.page.wait_for_timeout(600)
    ctx.set_offline(True)
    check(tv.wait(lambda: tv.words("#st-t") == "Reconnecting" and "No network" in tv.words("#st-d") and "Connection lost" in tv.words("#tour-sub"), 5),
          "Wi-Fi lost on the menu: says so, for both choices", (tv.words("#st-t"), tv.words("#st-d"), tv.words("#tour-sub")))
    r = tv.page.evaluate(SAFE); check(not r["bad"], "reconnecting screen fits", r)
    tv.shot("after-menu-no-network-1080p")
    tv.press("Enter"); tv.page.wait_for_timeout(2500)
    check(tv.view() == "opening" and tv.words("#night-cta") == HELD, "OK with no Wi-Fi: the press is saved", tv.words("#night-cta"))
    tv.shot("after-no-network-ok-pressed-1080p")
    n, t = tv.presses, time.time(); ctx.set_offline(False)
    check(tv.wait(lambda: tv.at(EVENT), 8) and tv.presses == n, "Wi-Fi back: carries on untouched")
    note(f"opened {time.time()-t:.1f} s after the network returned")
    ctx.close()
    # The server goes away while the menu is up, then returns, with nobody there.
    ctx = ctx_for(b); tv = TV(ctx); tv.page.clock.install(); tv.open(); tv.page.clock.run_for(1000)
    check(tv.wait(lambda: tv.words("#st-t") == UP, 5), "menu left open: server up", tv.words("#st-t"))
    edge.set("games", "down"); tv.page.clock.run_for(300000); time.sleep(.3); tv.page.clock.run_for(5000)
    check(tv.words("#st-t") == "Not answering" and "Wi-Fi" not in tv.words("#st-d") and "Tournaments works" in tv.words("#st-d"),
          "five minutes later it notices the server went away, without blaming the Wi-Fi", (tv.words("#st-t"), tv.words("#st-d")))
    time.sleep(.2); tv.shot("after-games-stopped-1080p")
    edge.set("games", "up"); tv.page.clock.run_for(4000); time.sleep(.3); tv.page.clock.run_for(1000)
    check(tv.words("#st-t") == UP and tv.at(LAUNCHER), "and notices it is back, without opening anything", tv.words("#st-t"))
    ctx.close()


def s_hold(b, edge, server, host):
    """Regressions for the design review of 9c90e27."""
    # 1. A silent game server must not hold the browser's own page load open.
    for press in (False, True):
        ctx = ctx_for(b); tv = TV(ctx); edge.set("games", "hang"); asked = len([e for e in edge.log() if e["site"] == "games"])
        if press:                                      # an OK that lands before the page has loaded
            tv.page.add_init_script("document.addEventListener('DOMContentLoaded', () => document.getElementById('night').click())")
        t = time.time(); tv.page.goto(LAUNCHER, wait_until="load", timeout=40000); took = time.time() - t
        check(took < 2, f"silent game server: the page load finishes at once{' (OK pressed during it)' if press else ''}", f"{took:.1f} s")
        note(f"load event after {took:.2f} s with the game server silent{', OK pressed first' if press else ''}")
        check(tv.wait(lambda: len([e for e in edge.log() if e["site"] == "games"]) > asked and tv.words("#st-t") == "Waking up", 8), "and the server was asked, after the load", tv.words("#st-t"))
        if press:
            check(tv.view() == "opening", "that early OK is saved", tv.view())
            edge.set("games", "up"); check(tv.wait(lambda: tv.at(EVENT), 27), "and opens Game Night when the server answers", tv.page.url)
        edge.set("games", "up"); ctx.close()

    # 2. Only Game Night is carried on after a restart (new context = new browser session).
    ids = ("tour", "b-survey", "b-linked", "b-offtop", "b-trivia", "to-advanced", "nonsense")
    for i in ids:
        ctx = ctx_for(b); tv = TV(ctx)
        tv.page.add_init_script("if (!window.name) { window.name = 'seeded'; localStorage.setItem('gngtv_last', JSON.stringify({id: '%s', at: Date.now() - 600000})); }" % i)
        tv.open(); tv.page.wait_for_timeout(400)
        check(tv.view() == "menu" and tv.focus() == "night" and tv.page.evaluate("localStorage.gngtv_last") is None,
              f"saved '{i}' from before is ignored and forgotten: menu, Game Night selected", (tv.view(), tv.focus()))
        if i == "tour":
            tv.page.wait_for_timeout(9500); check(tv.at(LAUNCHER) and tv.view() == "menu", "and nothing opens by itself", tv.page.url)
        ctx.close()
    ctx = ctx_for(b); tv = TV(ctx)
    tv.page.add_init_script("localStorage.setItem('gngtv_last', JSON.stringify({id: 'night', at: Date.now() - 600000}))")
    tv.open(); check(tv.view() == "resume", "saved 'night' is still carried on", tv.view()); ctx.close()
    for state, label in (({"v": "opening", "id": "tour"}, "waiting for Tournaments"), ({"v": "opening", "id": "b-trivia"}, "waiting for one board"),
                         ({"v": "advanced", "f": "b-offtop"}, "Advanced")):
        ctx = ctx_for(b); tv = TV(ctx).open()
        tv.page.evaluate("s => { history.replaceState(s, ''); sessionStorage.clear(); }", state)
        tv.page.reload(); tv.page.wait_for_timeout(1500)
        check(tv.at(LAUNCHER) and tv.view() == "menu" and tv.focus() == "night", f"a page brought back on '{label}' starts at the menu", (tv.page.url, tv.view(), tv.focus()))
        ctx.close()
    for keys, where, name in ((["ArrowDown", "Enter"], TOUR, "Tournaments"), (["ArrowDown", "ArrowDown", "Enter", "Enter"], None, "a single board")):
        ctx = ctx_for(b); tv = TV(ctx).open()
        for k in keys:
            tv.press(k); tv.page.wait_for_timeout(600)
        check(tv.wait(lambda: not tv.at(LAUNCHER)) and (where is None or tv.page.url == where), f"{name} is still directly selectable", tv.page.url)
        p2 = ctx.new_page(); tv2 = TV(ctx, p2).open(); p2.wait_for_timeout(500)       # same storage, new tab session
        check(tv2.view() == "menu" and tv2.focus() == "night", f"after {name}, a fresh start is the menu", tv2.view()); ctx.close()

    # 3. The Wi-Fi is only named when nothing answers.
    ctx = ctx_for(b); tv = TV(ctx).open(); tv.wait(lambda: tv.words("#st-t") == UP)
    seen = lambda: tv.page.evaluate("document.querySelector('#screen').innerText")  # noqa: E731
    edge.set("games", "down"); tv.press("Enter"); tv.page.wait_for_timeout(1500); bad = ""
    for _ in range(24):
        tv.page.wait_for_timeout(500); s = seen()
        bad = bad or (s if any(w in s for w in ("Wi-Fi", "Connection lost", "Reconnecting", "No network")) else "")
    check(not bad and tv.words("#st-t") == "Not answering" and "Tournaments works" in tv.words("#st-d"),
          "game server stops, Tournaments answers: 12 s without a word about Wi-Fi", bad or tv.words("#st-d"))
    edge.set("tour", "down")
    check(tv.wait(lambda: tv.words("#st-t") == "Reconnecting" and "Wi-Fi" in tv.words("#st-d"), 15), "then Tournaments stops too: now it says to check the Wi-Fi", (tv.words("#st-t"), tv.words("#st-d")))
    edge.set("tour", "up"); ctx.close()
    ctx = ctx_for(b); tv = TV(ctx); tv.page.add_init_script("Object.defineProperty(navigator, 'onLine', { get: () => false })")
    edge.set("games", "down"); tv.open()
    check(tv.wait(lambda: "Tournaments works" in tv.words("#st-d") or tv.words("#st-t") == "Waking up", 5) and "Wi-Fi" not in seen(),
          "a TV that wrongly reports 'offline' while Tournaments answers: no word about Wi-Fi", tv.words("#st-d"))
    edge.set("games", "up"); ctx.close()

    # 5. A resting pointer never takes the selection; a moving one does.
    for x, y, where in ((1400, 960, "the last row"), (1400, 500, "a board")):
        ctx = ctx_for(b); tv = TV(ctx).open(); tv.page.mouse.move(x - 9, y); tv.page.mouse.move(x, y); tv.page.wait_for_timeout(300)
        tv.page.focus("#to-advanced"); tv.press("Enter"); tv.page.wait_for_timeout(700)
        check(tv.view() == "advanced" and tv.focus() == "b-survey", f"pointer resting over {where}: Advanced opens on Survey Says", tv.focus())
        tv.press("ArrowDown", "ArrowDown", "ArrowDown"); tv.page.mouse.move(x, y); tv.page.wait_for_timeout(500)
        check(tv.focus() == "b-trivia", "arrows win, and a report from the same place changes nothing", tv.focus())
        tv.page.mouse.move(x + 6, y)
        check(tv.focus() == ("from-advanced" if y == 960 else "b-linked"), "a real movement takes the selection", tv.focus())
        ctx.close()


def open_anyway_is_right(tv, name):
    """Open anyway is the last thing on the right of its choice, and Right is the key to it."""
    where = tv.page.evaluate("""() => { const f=document.querySelector('#force').getBoundingClientRect(), on=document.activeElement;
        const keys=[...on.querySelectorAll('.ok')].filter(e=>e.checkVisibility()).map(e=>e.getBoundingClientRect());
        return {focus: on.id, keys: keys.length, clear: keys.every(k=>k.right < f.left && k.bottom > f.top), row: on.getBoundingClientRect().right - f.right < 80}; }""")
    held = where["focus"]
    check(where["keys"] == 1 and where["clear"] and where["row"], f"{name}: Open anyway is drawn to the right of the OK key", where)
    tv.press("ArrowRight"); right = tv.focus(); view = tv.view()
    tv.press("ArrowLeft"); check(right == "force" and view == tv.view() == "opening" and tv.focus() == held,
                                 f"{name}: Right goes to it, Left comes back, nothing is cancelled", (right, view, tv.focus()))


def s_silent(b, edge, server, host):
    """Design review of 8eb7fc0: nothing answers at all, for longer than 90 s."""
    def run(tv, seconds, step=1000):
        for _ in range(int(seconds * 1000 / step)):
            tv.page.clock.run_for(step); time.sleep(.02)

    def wifi(tv, label, title):
        t, d, seen = tv.words("#st-t"), tv.words("#st-d"), tv.page.evaluate("document.querySelector('#screen').innerText")
        check(t == title and "Check the TV Wi-Fi" in d and "Tournaments works" not in seen, f"{label}: '{title}', check the TV Wi-Fi", (t, d))
        r = tv.page.evaluate(SAFE); check(not r["bad"], f"{label}: fits", r)

    # 1. Wi-Fi guidance stays: on the menu, and with each kind of choice waiting.
    for keys, name in (([], "menu"), (["Enter"], "Game Night"), (["ArrowDown", "Enter"], "Tournaments"), (["ArrowDown", "ArrowDown", "Enter", "Enter"], "a single board")):
        ctx = ctx_for(b, "720p"); tv = TV(ctx); tv.page.clock.install(); tv.open(); run(tv, 2)
        check(tv.wait(lambda: tv.words("#st-t") == UP, 5), f"{name}: both answered at first", tv.words("#st-t"))
        if name == "a single board":
            tv.press(*keys[:-1]); tv.page.clock.run_for(700); keys = keys[-1:]
        edge.set("games", "down"); edge.set("tour", "down")
        if keys:
            tv.press(*keys)
        else:
            tv.page.clock.run_for(300000)
        run(tv, 20); wifi(tv, f"{name}, 20 s of silence", "Reconnecting")
        run(tv, 100); wifi(tv, f"{name}, two minutes", "Reconnecting")
        tv.shot(f"after-silent-2min-{name.split()[-1].lower()}-720p")
        run(tv, 14 * 60, 30000); wifi(tv, f"{name}, stopped trying", "Not connected")
        if name == "Game Night":
            tv.shot("after-silent-stopped-720p")
            edge.set("tour", "up"); tv.press("Enter"); run(tv, 12)
            check("Wi-Fi" not in tv.words("#st-d"), "Tournaments answers again: the Wi-Fi is no longer blamed", (tv.words("#st-t"), tv.words("#st-d")))
        edge.set("games", "up"); edge.set("tour", "up"); ctx.close()

    # 2. "Tournaments works" is never said on an old answer. Every wording after the OK is recorded.
    for wait, label in ((0, "just now"), (45, "45 s ago"), (280, "minutes ago")):
        ctx = ctx_for(b, "720p"); tv = TV(ctx); tv.page.clock.install(); tv.open(); run(tv, 2)
        edge.set("games", "down"); tv.press("Enter"); run(tv, 110)
        check("Tournaments works" in tv.words("#st-d"), "games silent, Tournaments answering: says so", tv.words("#st-d"))
        edge.set("tour", "down")
        if wait:
            run(tv, wait, 5000)
        tv.page.evaluate("""() => { window.said=[]; const n=document.querySelector('#st-d'), k=()=>said.push(n.textContent);
            document.addEventListener('keydown', () => { said.length=0; setTimeout(k,0); }, true); new MutationObserver(k).observe(n,{childList:true,characterData:true,subtree:true}); }""")
        tv.press("Enter"); run(tv, 130)
        said = tv.page.evaluate("said")
        check(said and not any("Tournaments works" in s for s in said), f"Tournaments answered {label}, both silent at OK: never 'Tournaments works'", said)
        check("Check the TV Wi-Fi" in tv.words("#st-d"), "and it ends on the Wi-Fi", tv.words("#st-d"))
        edge.set("games", "up"); edge.set("tour", "up"); ctx.close()
    ctx = ctx_for(b, "720p"); tv = TV(ctx); tv.page.clock.install(); edge.set("games", "down"); tv.open(); run(tv, 100); run(tv, 13 * 60, 30000)
    # The five-minute look at Tournaments is over a minute old by now.
    n = tv.page.evaluate("performance.now()") / 1000 % 300; run(tv, max(0, 80 - n), 2000)
    check("Tournaments works" not in tv.words("#st-d") and tv.words("#st-d") == "OK tries again.", "nothing asked for minutes: no claim either way", tv.words("#st-d"))
    tv.press("Enter"); run(tv, 12); check("Tournaments works" in tv.words("#st-d") or tv.words("#st-t") == "Waking up", "one OK asks both again", (tv.words("#st-t"), tv.words("#st-d")))
    edge.set("games", "up"); ctx.close()


def s_room(b, edge, server, host):
    """More of the design review: the waiting and not-answering words have room at every size."""
    ROOM = """() => { const bad=[], rem=parseFloat(getComputedStyle(document.documentElement).fontSize), lines=el=>{ const c=document.createRange(); c.selectNodeContents(el);
        return [...new Set([...c.getClientRects()].map(r=>Math.round(r.top)))].length; }, wide=el=>{ const c=document.createRange(); c.selectNodeContents(el); return c.getBoundingClientRect(); };
      if (lines(document.querySelector('#st-d'))>2) bad.push('status: '+lines(document.querySelector('#st-d'))+' lines');
      for (const el of document.querySelectorAll('.sub,.cta')) { if (!el.checkVisibility()) continue; const p=el.closest('.pick').getBoundingClientRect(), r=wide(el), f=document.querySelector('#force');
        if (lines(el)>1) bad.push('wraps: '+el.textContent);
        let right=p.right-4*rem; if (f.checkVisibility()&&f.parentNode===el.closest('.cell')) { const q=f.getBoundingClientRect(); if (q.top<r.bottom&&q.bottom>r.top) right=q.left; }
        if (right-r.right < 2*rem) bad.push('only '+Math.round((right-r.right)/rem*16)+'px left after: '+el.textContent); }
      return bad; }"""
    for size in SIZES:
        def room(label):
            r = tv.page.evaluate(ROOM); f = tv.page.evaluate(SAFE)
            check(not r and not f["bad"], f"{size}: {label}: one line, 32px to spare, status in two lines", (r, f["bad"]))
        for service, keys, name in (("games", [], "Game Night"), ("tour", ["ArrowDown"], "Tournaments"), ("games", ["ArrowDown", "ArrowDown", "Enter"], "Advanced")):
            ctx = ctx_for(b, size); tv = TV(ctx); tv.page.clock.install()
            edge.set(service, "down"); tv.open(); tv.page.clock.run_for(1500); time.sleep(.2); tv.page.clock.run_for(28000); time.sleep(.1)
            for k in keys:
                tv.press(k); tv.page.clock.run_for(600)
            room(f"{name}, waking"); tv.shot(f"after-waking-{name.split()[0].lower()}-{size}")
            tv.press("Enter"); tv.page.clock.run_for(1000); time.sleep(.1); room(f"{name}, OK pressed")
            for _ in range(100):
                tv.page.clock.run_for(1000); time.sleep(.02)
            check(tv.page.locator("#force").is_visible(), f"{size}: {name}: not answering after 90 s")
            room(f"{name}, not answering"); tv.shot(f"after-not-answering-{name.split()[0].lower()}-{size}")
            open_anyway_is_right(tv, f"{size}: {name}")
            for _ in range(24):
                tv.page.clock.run_for(30000); time.sleep(.03)
            room(f"{name}, stopped trying")
            edge.set(service, "up"); ctx.close()


def s_restart(b, edge, server, host, pw=None):
    """The browser is closed or killed (power cut) and the bookmark is opened again."""
    v.choose_game(host, "linked_up")
    prof = tempfile.mkdtemp(prefix="gngtv-prof-")

    def boot():
        c = pw.chromium.launch_persistent_context(prof, headless=True, args=edge.args(), ignore_https_errors=True,
                                                  viewport={"width": 1920, "height": 1080})
        return c, TV(c, c.pages[0])

    c, tv = boot(); tv.open(); check(tv.view() == "menu", "first ever start: the menu, no countdown"); tv.page.wait_for_timeout(600)
    tv.press("Enter"); board = lambda: tv.at("https://games.gamenightguild.app/linked/tv/board")  # noqa: E731
    check(tv.wait(board, 12), "watching tonight's open game (Linked Up)", tv.page.url)
    c.close()
    c, tv = boot(); tv.open()
    check(tv.view() == "resume" and "Game Night" in tv.words("#re-title"), "browser restarted, bookmark opened: offers to carry on", tv.view())
    r = tv.page.evaluate(SAFE); check(not r["bad"], "resume screen fits", r)
    tv.shot("after-resume-1080p")
    check(tv.wait(board, 25) and tv.presses == 0, "untouched, it is back on the CURRENT game's board", tv.page.url)
    c.close()
    c, tv = boot(); tv.open()
    check(tv.view() == "menu" and tv.focus() == "night", "opened again within 3 minutes of a resume: the menu, no loop", tv.view())
    tv.page.wait_for_timeout(600); tv.press("Enter"); tv.wait(board, 12)
    c.close()
    c, tv = boot(); tv.open(); tv.press("ArrowDown"); tv.page.wait_for_timeout(10000)
    check(tv.view() == "resume" and tv.focus() == "re-menu", "an arrow stops the countdown", (tv.view(), tv.focus()))
    tv.press("Enter"); check(tv.view() == "menu", "Show menu shows the menu")
    c.close()
    c, tv = boot(); tv.open(); check(tv.view() == "menu", "and that choice is remembered after another restart", tv.view())
    tv.page.wait_for_timeout(600); tv.press("Enter"); tv.wait(board, 12); tv.back(); tv.wait(lambda: tv.view() == "menu")
    tv.page.wait_for_timeout(500); c.close()
    c, tv = boot(); tv.open(); check(tv.view() == "menu", "left with Back before the restart: the menu", tv.view())
    # Power cut: SIGKILL, no clean shutdown.
    tv.page.wait_for_timeout(600); tv.press("Enter"); tv.wait(board, 12); tv.page.wait_for_timeout(8000)
    pids = [int(p) for p in subprocess.run(["pgrep", "-f", prof], capture_output=True, text=True).stdout.split()]
    for p in pids:
        try:
            os.kill(p, signal.SIGKILL)
        except ProcessLookupError:
            pass
    time.sleep(1)
    try:
        c.close()
    except Exception:  # noqa: BLE001
        pass
    for f in Path(prof).glob("Singleton*"):
        f.unlink()
    edge.set("games", "down")          # and the network is slower to return than the TV
    c, tv = boot(); tv.open()
    check(tv.view() == "resume", "power cut (browser killed): offers to carry on", tv.view())
    check(tv.wait(lambda: tv.view() == "opening", 12), "server not reachable yet: the press is made for them and saved")
    tv.page.wait_for_timeout(4000); edge.set("games", "up")
    check(tv.wait(board, 25) and tv.presses == 0, "server reachable: back on the current game, remote untouched", tv.page.url)
    c.close()
    # Reopening the last page instead of the bookmark is the event TV's own job.
    c, tv = boot(); tv.open(EVENT); check(tv.wait(board, 12) and tv.presses == 0, "restarted straight onto /event/tv: the event TV finds the game itself")
    c.close(); v.choose_game(host, "")


def s_night(b, edge, server, host):
    """The whole night after ONE OK, at 1080p and 720p, remote untouched."""
    v.start_fresh(host); v.load_content(host); v.set_registration(host, True)
    tvs = []
    for size in ("1080p", "720p"):
        tv = TV(ctx_for(b, size)).open(); tv.size = size; tv.page.wait_for_timeout(600); tv.press("Enter"); tvs.append(tv)
    base = [tv.presses for tv in tvs]

    def both(fn, label, detail=lambda tv: tv.page.url):
        for tv in tvs:
            check(fn(tv), f"{tv.size}: {label}", detail(tv))

    def shots(name):
        for tv in tvs:
            tv.shot(f"night-{name}-{tv.size}")

    both(lambda tv: tv.event_screen("tv01"), "event lobby")
    phones = {}
    for code, name in zip(v.CODES[:3], ("The Regulars", "Brainiacs", "Quiz Khalifa")):
        phones[code] = v.Browser(server, code); phones[code].code = code; v.claim(phones[code], code, name)
    both(lambda tv: tv.wait(lambda: tv.role("team-count") == "3"), "team count follows three registrations live")
    both(lambda tv: "linked up" in tv.body().lower(), "content is loaded, so the lobby announces the first game: Linked Up")
    shots("0-lobby")
    skill = dict(zip(v.CODES[:3], (2, 1, 0)))
    play = {"linked_up": v.play_linked_up, "off_the_top": v.play_off_the_top,
            "survey_says": v.play_survey_says, "trivia": v.play_trivia}
    for i, (name, key, path) in enumerate(BOARDS, 1):
        url = "https://games.gamenightguild.app" + path
        v.choose_game(host, key)
        both(lambda tv: tv.event_screen("tv03", 6) and tv.role("tv03-name") == name, f"{name}: 'Next up' screen")
        both(lambda tv: tv.wait(lambda: tv.at(url), 14), f"{name}: goes to its board by itself")
        for code, p in phones.items():
            v.follow(p)
        check(all(v.in_game(p, key) for p in phones.values()), f"{name}: the three teams are in the game")
        before = [tv.body() for tv in tvs]
        play[key](server, host, phones, skill)
        for tv in tvs:
            tv.page.wait_for_timeout(1500)
        got = v.totals(server, key)
        check(sum(got.values()) > 0, f"{name}: a real round was played and scored", got)
        for tv, was in zip(tvs, before):
            check(tv.at(url) and tv.body() != was, f"{tv.size}: {name}: the board changed live as it was played")
        shots(f"{i}-{key}")
        if i == 2:                      # one direct game-to-game switch, the rest through a break
            continue
        v.choose_game(host, "")
        both(lambda tv: tv.event_screen("tv02", 15), f"after {name}: Intermission")
        shots(f"{i}b-intermission")
    host.open("/event/host/lifecycle", site="same-origin")
    host.submit(v.by_action("/lifecycle/end/review")); host.submit(v.by_action("/lifecycle/end"))
    both(lambda tv: tv.event_screen("tv05", 15), "End Event: 'Thanks for playing!'")
    shots("5-end")
    v.start_fresh(host)
    both(lambda tv: tv.event_screen("tv01", 15), "Start Fresh: lobby again")
    both(lambda tv: tv.at(EVENT), "the screen was the event TV's from the first OK to the last screen")
    check([tv.presses for tv in tvs] == base == [1, 1], "the remote was pressed exactly once all night", [tv.presses for tv in tvs])
    both(lambda tv: not tv.errors, "no page error", lambda tv: tv.errors)
    for tv in tvs:
        tv.back(); check(tv.wait(lambda: tv.at(LAUNCHER) and tv.view() == "menu"), f"{tv.size}: one Back after the whole night is the menu, not an old board", tv.page.url)
        tv.ctx.close()


def s_eventtv(b, edge, server, host):
    """After the launcher's one OK, the event TV looks after itself: every network loss, no remote."""
    v.start_fresh(host); v.load_content(host); v.set_registration(host, True)
    tv = TV(ctx_for(b)).open(); tv.page.wait_for_timeout(600); tv.press("Enter")
    check(tv.event_screen("tv01"), "event TV: the lobby", tv.screen())
    tv.event().evaluate("window.__same = 1")
    tv.ctx.set_offline(True); tv.page.wait_for_timeout(6000)
    check(tv.at(EVENT) and tv.screen() == "tv01", "event TV: Wi-Fi drops in the lobby, the screen stays")
    v.choose_game(host, "linked_up"); tv.ctx.set_offline(False)
    lu = "https://games.gamenightguild.app/linked/tv/board"
    check(tv.wait(lambda: tv.at(lu), 45), "event TV: Wi-Fi back, it catches up to the game opened meanwhile", tv.page.url)
    check(tv.event().evaluate("window.__same") == 1, "event TV: without its page ever changing")
    tv.ctx.set_offline(True); tv.page.wait_for_timeout(4000)
    v.choose_game(host, "trivia"); tv.page.wait_for_timeout(3000)
    check(tv.at(lu), "event TV: Wi-Fi drops on a board, the board stays")
    tv.ctx.set_offline(False)
    check(tv.wait(lambda: tv.at("https://games.gamenightguild.app/trivia/tv/board"), 60), "event TV: Wi-Fi back on a board, it moves to the current game", tv.page.url)
    tv.page.reload(); tv.page.wait_for_timeout(2500)
    check(tv.at("https://games.gamenightguild.app/trivia/tv/board"), "event TV: reload on a board keeps the board")
    server.stop(); tv.page.wait_for_timeout(5000); server.start()
    host2 = v.host_sign_in(server); v.choose_game(host2, "")
    check(tv.event_screen("tv02", 45), "event TV: server restarted under a board, it still follows the host")
    tv.page.reload(); check(tv.event_screen("tv02"), "event TV: reload in intermission stays in intermission")
    # The network goes in the five seconds between "Next up" and the board: once a dead end, in every game.
    n, tv.errors[:] = tv.presses, []
    tv.event().evaluate("window.__same = 2")
    for name, key, path in BOARDS:
        edge.set("games", "cut")            # up, until the TV asks for a board: then gone
        v.choose_game(host2, key)
        check(tv.event_screen("tv03", 10), f"{name}: 'Next up'", tv.screen())
        tv.page.wait_for_timeout(8000)
        check(tv.at(EVENT) and tv.screen() == "tv03" and tv.role("tv03-name") == name, f"{name}: network lost mid-switch: 'Next up' stays, no browser error page", (tv.page.url, tv.screen()))
        if key == "linked_up":
            tv.shot("network-lost-mid-switch-1080p")
        edge.set("games", "up"); t = time.time()
        check(tv.wait(lambda: tv.at("https://games.gamenightguild.app" + path), 40), f"{name}: and its board opens by itself", tv.screen())
        note(f"{name}: board on screen {time.time() - t:.1f} s after the network returned")
    # The host moves on while the TV is cut off mid-switch: it shows where the night is NOW.
    edge.set("games", "cut"); v.choose_game(host2, "linked_up"); tv.event_screen("tv03", 10); tv.page.wait_for_timeout(6000)
    v.choose_game(host2, "off_the_top"); edge.set("games", "up")
    check(tv.wait(lambda: tv.at("https://games.gamenightguild.app/offtop/tv/board"), 60), "cut off mid-switch while the host changes game: the current one", tv.screen())
    # A board that arrived without its script says so in the console; that try is never shown.
    errors = [e for e in tv.errors if "io is not defined" not in e]
    check(tv.event().evaluate("window.__same") == 2 and tv.presses == n and not errors, "all of it on one page, remote untouched, no page error", (tv.presses - n, errors))
    tv.back(); check(tv.wait(lambda: tv.at(LAUNCHER) and tv.view() == "menu"), "Back from a board is the menu", tv.page.url)
    tv.page.wait_for_timeout(600); tv.press("Enter")
    check(tv.wait(lambda: tv.at("https://games.gamenightguild.app/offtop/tv/board"), 12), "and one OK is back on the current game", tv.page.url)
    v.choose_game(host2, ""); tv.ctx.close()


def s_handoff(b, edge, server, host):
    """GNG-TV-003: the network goes AFTER the launcher's check and BEFORE the event screen is whole."""
    lu = "https://games.gamenightguild.app/linked/tv/board"
    asked = lambda pat: [e for e in edge.log() if e["site"] == "games" and re.search(pat, e["url"])]  # noqa: E731
    DOC, SCREEN = r"^/event/tv", "the first page itself"
    PARTS = [(DOC, SCREEN), (r"/event/static/event-tv\.js", "its own script"), (r"socket\.io\.min\.js", "the live-updates script"),
             (r"^/event/static/.*\.css|^/static/gng-tokens\.css", "its styles")]

    def calm(tv, label):
        """Never a browser error page, never a half-made screen: the launcher, holding the press."""
        check(tv.at(LAUNCHER) and tv.view() == "opening" and tv.words("#night-cta") in (HELD, "Try again") and tv.focus() == "night",
              f"{label}: the launcher stays, holding the press; no browser error page", (tv.page.url, tv.view()))

    def arrives(tv, n, label, where=lu, seconds=45):
        t = time.time()
        if check(tv.wait(lambda: tv.at(where), seconds) and tv.presses == n, f"{label}: opens by itself on the current screen", (tv.page.url, tv.presses - n)):
            note(f"{label}: {time.time() - t:.1f} s after the network returned")

    v.choose_game(host, "linked_up")
    for pat, what in PARTS:
        ctx = ctx_for(b); tv = TV(ctx).open(); tv.wait(lambda: tv.words("#st-t") == UP)
        edge.when("games", pat, "down"); m = len(asked(pat))
        tv.press("Enter")
        check(tv.wait(lambda: len(asked(pat)) > m, 8) and asked(pat)[m].get("lost") == "down", f"the network goes exactly when the TV asks for {what}")
        tv.page.wait_for_timeout(9000); calm(tv, f"{what} lost")
        if pat == DOC:
            tv.shot("handoff-lost-1080p"); r = tv.page.evaluate(SAFE); check(not r["bad"], "and that screen fits", r)
        n = tv.presses; edge.set("games", "up"); arrives(tv, n, f"{what} lost")
        if pat == DOC:
            tv.shot("handoff-recovered-1080p")
        tv.back(); check(tv.wait(lambda: tv.at(LAUNCHER) and tv.view() == "menu" and tv.focus() == "night"), "one Back is the menu", (tv.page.url, tv.view()))
        ctx.close()

    # The TV's own radio, not the server: the browser says offline, then online.
    ctx = ctx_for(b); tv = TV(ctx).open(); tv.wait(lambda: tv.words("#st-t") == UP)
    edge.when("games", DOC, "hang"); tv.press("Enter"); tv.wait(lambda: asked(DOC)[-1].get("lost"), 8); ctx.set_offline(True)
    tv.page.wait_for_timeout(6000); calm(tv, "TV's Wi-Fi off mid-handoff")
    n = tv.presses; v.choose_game(host, "trivia"); ctx.set_offline(False)
    arrives(tv, n, "TV's Wi-Fi back, the host having changed game", "https://games.gamenightguild.app/trivia/tv/board"); ctx.close()
    v.choose_game(host, "linked_up")

    # Dropped again and again, in every way a venue does it.
    for how, times, label in (("drop", 4, "connection dropped"), ("half", 2, "answer broken off half-way"), ("error", 4, "a 502 page")):
        ctx = ctx_for(b); tv = TV(ctx).open(); tv.wait(lambda: tv.words("#st-t") == UP)
        edge.when("games", DOC, how, times); m = len(asked(DOC)); tv.press("Enter"); n = tv.presses
        seen = []
        tv.wait(lambda: seen.append((tv.at(LAUNCHER) or tv.at(EVENT), tv.view())) or tv.at(lu), 60)
        check(tv.at(lu) and tv.presses == n and all(s == (True, "opening") for s in seen[:-1]), f"{label}, {times} times running: never shown, then the board by itself", (set(seen), tv.page.url))
        check(times < len(asked(DOC)[m:]) <= times + 3, "asked again a bounded number of times", len(asked(DOC)[m:])); ctx.close()
    ctx = ctx_for(b); tv = TV(ctx).open(); tv.wait(lambda: tv.words("#st-t") == UP)
    tv.press("Enter"); n = tv.presses
    for pat, _w in PARTS:                              # lost at the page, back, lost at a part, back ...
        edge.when("games", pat, "down"); m = len(asked(pat)); tv.wait(lambda: len(asked(pat)) > m, 40); tv.page.wait_for_timeout(1500); edge.set("games", "up")
    arrives(tv, n, "lost at a different step four times"); ctx.close()

    # A silent font site, a missing picture, and a file that never comes.
    ctx = ctx_for(b); ctx.route("https://fonts.googleapis.com/**", lambda r: None); tv = TV(ctx).open(); tv.press("Enter")
    check(tv.wait(lambda: tv.at(EVENT), 8), "a font site that never answers holds nothing back", tv.page.url); ctx.close()
    ctx = ctx_for(b); edge.when("games", r"gng-(title|logo|mark)[^?]*\.png$", "drop", 0); m, t = len(asked(DOC)), time.time(); tv = TV(ctx).open(); tv.press("Enter")
    check(tv.wait(lambda: tv.at(EVENT), 60), "a picture that never comes delays the screen, but not for ever", tv.page.url)
    check(len(asked(DOC)[m:]) == 6 and time.time() - t < 25, "after exactly six tries, each waiting its own time", (len(asked(DOC)[m:]), round(time.time() - t))); edge.set("games", "up"); ctx.close()

    # Restarted after a power cut: nobody presses anything, and the network goes at the same moment.
    ctx = ctx_for(b); tv = TV(ctx)
    tv.page.add_init_script("if (!window.name && window === top) { window.name = 'x'; localStorage.setItem('gngtv_last', JSON.stringify({id: 'night', at: Date.now() - 600000})); }")
    edge.when("games", DOC, "down"); m = len(asked(DOC)); tv.open(); check(tv.view() == "resume", "auto-resume is offered", tv.view())
    check(tv.wait(lambda: len(asked(DOC)) > m, 20), "it asks for the screen by itself"); tv.page.wait_for_timeout(6000); calm(tv, "auto-resume")
    v.choose_game(host, "survey_says"); edge.set("games", "up"); arrives(tv, 0, "auto-resume", "https://games.gamenightguild.app/survey/tv/board")
    edge.when("games", DOC, "down"); tv.page.reload(); tv.page.wait_for_timeout(5000); calm(tv, "page reloaded while on TV, network lost")
    edge.set("games", "up"); arrives(tv, 0, "reloaded", "https://games.gamenightguild.app/survey/tv/board"); ctx.close()

    # The remote while it is trying: Back and Tournaments still work; Open anyway is a plain visit.
    ctx = ctx_for(b); tv = TV(ctx).open(); tv.wait(lambda: tv.words("#st-t") == UP); edge.when("games", DOC, "down"); tv.press("Enter"); tv.page.wait_for_timeout(3000)
    tv.back(); check(tv.view() == "menu" and tv.focus() == "night" and len(tv.page.frames) == 1, "Back while it is trying cancels it, frame and all", (tv.view(), len(tv.page.frames)))
    edge.set("games", "up"); tv.page.wait_for_timeout(4500); check(tv.at(LAUNCHER) and tv.view() == "menu", "and it does not come back")
    edge.when("games", DOC, "down"); tv.press("Enter"); tv.page.wait_for_timeout(3000); tv.press("ArrowDown"); tv.page.wait_for_timeout(600); tv.press("Enter")
    check(tv.wait(lambda: tv.page.url == TOUR, 8), "Tournaments opens while Game Night cannot", tv.page.url); edge.set("games", "up"); ctx.close()
    ctx = ctx_for(b); tv = TV(ctx); tv.page.clock.install(); tv.open(); tv.page.clock.run_for(1000)
    edge.when("games", DOC + r"\?launcher", "error", 0); tv.press("Enter")
    for _ in range(45):
        tv.page.clock.run_for(1000); time.sleep(.04)
    check(tv.page.locator("#force").is_visible() and "slow to arrive" in tv.words("#night-sub"), "refused for 45 s: says so and offers Open anyway", tv.words("#night-sub"))
    r = tv.page.evaluate(SAFE); check(not r["bad"], "and fits", r); open_anyway_is_right(tv, "handoff")
    for _ in range(60):
        tv.page.clock.run_for(30000); time.sleep(.05)
    m = len(edge.log()); [tv.page.clock.run_for(30000) or time.sleep(.03) for _ in range(10)]
    check("stopped trying" in tv.words("#night-sub") and not [e for e in edge.log()[m:] if e["site"] == "games"], "after 15 minutes of that it stops", tv.words("#night-sub"))
    tv.press("ArrowRight", "Enter"); check(tv.wait(lambda: tv.page.url == EVENT, 6), "Open anyway goes to the event TV's own address", tv.page.url)
    edge.set("games", "up"); ctx.close(); v.choose_game(host, "")


def s_frame(b, edge, server, host):
    """GNG-TV-003: who may frame what, between real, different local origins; and what the launcher believes."""
    v.choose_game(host, "linked_up"); G = "https://games.gamenightguild.app"
    ctx = ctx_for(b); tv = TV(ctx).open(); tv.press("Enter")
    check(tv.wait(lambda: tv.at(G + "/linked/tv/board"), 20), "the launcher shows the event TV and the game's board in it", tv.page.url)
    check([urlparse(f.url).netloc for f in tv.page.frames] == ["hoebtech.github.io", "games.gamenightguild.app", "games.gamenightguild.app"], "three pages, two different origins", [f.url for f in tv.page.frames])
    check(not [c for c in ctx.cookies() if "games" in c["domain"] and c.get("sameSite") == "None"], "the games server sets no cookie another site's frame could carry")
    check(tv.page.evaluate("""() => { try { return document.querySelector('#tv').contentDocument === null; } catch (e) { return true; } }""")
          and tv.event().evaluate("() => { try { return !!parent.document; } catch (e) { return 'closed'; } }") == "closed", "neither page can read the other")
    check(tv.event().evaluate("""() => { try { top.location.href = 'https://example.invalid/'; } catch (e) { return 'refused'; } return 'tried'; }""") and tv.page.wait_for_timeout(500) is None and tv.page.url == LAUNCHER,
          "the frame cannot move the launcher's page", tv.page.url)
    # Lies told to the launcher while a screen is up change nothing.
    tv.page.evaluate("() => { for (const s of ['parts','nearly','ready']) postMessage({gngtv:1,state:s}, '*'); }"); tv.page.wait_for_timeout(1500)
    check(tv.at(G + "/linked/tv/board"), "messages from anywhere else do not take a screen down"); ctx.close()

    def framed(outer, inner):
        """A page at `outer` frames `inner`; the address the browser put in the frame."""
        c = ctx_for(b); p = c.new_page()
        p.goto(outer + "/__frame?" + inner); p.wait_for_timeout(1800); f = p.frames[1] if len(p.frames) > 1 else None
        got = (f.url if f else "", p.evaluate("said")); c.close(); return got
    here, tour = "https://hoebtech.github.io", "https://gng-tournaments.gamenightguild.app"
    ok, said = framed(here, G + "/event/tv?launcher=1")
    check(ok.startswith(G), "launcher's origin: /event/tv?launcher=1 is shown", ok)
    check(said == [["https://games.gamenightguild.app", '{"gngtv":1,"state":"ready"}']], "it says one word, and nothing of the night", said)
    for inner in ("/event/tv", "/event/tv?launcher=2", "/event/tv?launcher=1&launcher=1", "/event/host/", "/admin/login", "/event/", "/event/join?launcher=1", "/linked/tv/board", "/linked/tv/board?launcher=1", "/linked/host/login?launcher=1", "/event/host/?launcher=1"):
        got, said = framed(here, G + inner); check(not got.startswith(G) and not said, f"launcher's origin: {inner} is refused", got)
    for inner in ("/event/tv?launcher=1", "/linked/tv/board?event_tv=1&launcher=1", "/event/tv"):
        got, said = framed(tour, G + inner); check(not got.startswith(G) and not said, f"another origin: {inner} is refused", got)

    # What the launcher believes: the right origin AND the right window AND the right word.
    edge.when("games", r"^/event/tv", "hang", 0); ctx = ctx_for(b); tv = TV(ctx).open(); tv.press("Enter"); tv.wait(lambda: tv.page.evaluate("!!document.querySelector('#tv')"), 6)
    on = lambda: tv.page.evaluate("document.body.dataset.tv")  # noqa: E731
    tv.page.evaluate("""() => { const f = document.querySelector('#tv'), O = 'https://games.gamenightguild.app', say = (o, s, d) => dispatchEvent(new MessageEvent('message', {origin: o, source: s, data: d}));
        postMessage({gngtv: 1, state: 'ready'}, '*'); say('https://hoebtech.github.io', f.contentWindow, {gngtv:1,state:'ready'}); say('https://games.gamenightguild.app.evil.test', f.contentWindow, {gngtv:1,state:'ready'});
        say('null', f.contentWindow, {gngtv:1,state:'ready'}); say(O, window, {gngtv:1,state:'ready'}); say(O, null, {gngtv:1,state:'ready'});
        for (const d of [null, 'ready', 1, {}, {state:'ready'}, {gngtv:'1',state:'ready'}, {gngtv:1,state:'READY'}, {gngtv:1,state:['ready']}, {gngtv:2,state:'ready'}]) say(O, f.contentWindow, d); }""")
    tv.page.wait_for_timeout(400); check(on() is None and tv.view() == "opening" and not tv.errors, "wrong origin, wrong window, wrong words: all ignored", (on(), tv.errors))
    tv.page.evaluate("dispatchEvent(new MessageEvent('message', {origin: 'https://games.gamenightguild.app', source: document.querySelector('#tv').contentWindow, data: {gngtv:1,state:'ready'}}))")
    check(on() == "on", "(control: the same message with all three right is believed)"); edge.set("games", "up"); ctx.close(); v.choose_game(host, "")


def s_uiback(b, edge, server, host, pw=None):
    """The browser's OWN Back (headed), which may skip pages that moved on without a key press."""
    prof = tempfile.mkdtemp(prefix="gngtv-ui-")

    def boot():
        c = pw.chromium.launch_persistent_context(prof, headless=False, args=edge.args(), ignore_https_errors=True, no_viewport=True)
        return c, TV(c, c.pages[0])

    from Xlib import X, XK, display
    from Xlib.ext import xtest
    d = display.Display()

    def ui_back(tv):
        tv.page.bring_to_front(); alt, left = (d.keysym_to_keycode(XK.string_to_keysym(k)) for k in ("Alt_L", "Left"))
        for kind, code in ((X.KeyPress, alt), (X.KeyPress, left), (X.KeyRelease, left), (X.KeyRelease, alt)):
            xtest.fake_input(d, kind, code); d.sync(); time.sleep(.05)
        tv.page.wait_for_timeout(1500)

    c, tv = boot(); tv.open(); tv.page.wait_for_timeout(800); tv.press("Enter"); tv.wait(lambda: tv.at(EVENT))
    ui_back(tv); check(tv.at(LAUNCHER) and tv.view() == "menu", "browser Back after an OK: the menu", tv.page.url)
    tv.page.wait_for_timeout(600); tv.press("ArrowDown", "ArrowDown", "Enter"); ui_back(tv)
    check(tv.at(LAUNCHER) and tv.view() == "menu", "browser Back from Advanced: the menu", (tv.page.url, tv.view()))
    tv.press("ArrowUp", "ArrowUp"); tv.page.wait_for_timeout(600); tv.press("Enter"); tv.wait(lambda: tv.at(EVENT)); tv.page.wait_for_timeout(6000); c.close()
    c, tv = boot(); tv.open(); check(tv.view() == "resume", "restarted: resume offered"); check(tv.wait(lambda: tv.at(EVENT), 20), "resumed untouched")
    ui_back(tv)
    note(f"browser Back after an UNTOUCHED resume lands on: {tv.page.url}")
    c.close()
    c, tv = boot(); tv.open(); check(tv.view() == "menu", "reopening the bookmark then gives the menu", tv.view())
    # After games have come and gone on the event TV, one Back is still the menu.
    tv.page.wait_for_timeout(600); tv.press("Enter"); tv.wait(lambda: tv.at(EVENT))
    for _, key, path in BOARDS[:2]:
        v.choose_game(host, key); check(tv.wait(lambda: tv.at("https://games.gamenightguild.app" + path), 20), f"on the {key} board")
    ui_back(tv); check(tv.at(LAUNCHER) and tv.view() == "menu", "browser Back from the second game's board: the menu", tv.page.url)
    v.choose_game(host, ""); c.close()


SECTIONS = [s_lobby, s_layout, s_weight, s_tournaments, s_advanced, s_remote, s_hold, s_silent, s_room, s_coldstart, s_restart, s_night, s_eventtv, s_handoff, s_frame]
if A.headed:
    SECTIONS = [s_uiback]
if A.only:
    SECTIONS = [f for f in SECTIONS if f.__name__[2:] in A.only.split(",")]
SECTION = ""
server = j.Server("launcher", tree=GAMES).start()
edge = Edge(server.port)
try:
    host, loaded = v.host_sign_in(server), False
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=edge.args())
        for fn in SECTIONS:
            SECTION = fn.__name__[2:]
            print(f"\n== {SECTION}: {(fn.__doc__ or '').strip().splitlines()[0]}", flush=True)
            for site in ("launcher", "games", "tour"):
                edge.set(site, "up")
            if fn is not s_lobby and not loaded:
                v.load_content(host); v.set_registration(host, True); loaded = True
            try:
                kw = {"pw": pw} if "pw" in fn.__code__.co_varnames[:fn.__code__.co_argcount] else {}
                fn(browser, edge, server, host, **kw)
            except Exception as exc:  # noqa: BLE001  a crash is a failure, not a gap
                import traceback; traceback.print_exc()
                check(False, "section ran to the end", repr(exc))
        browser.close()
finally:
    edge.p.terminate(); server.stop()
bad = [r for r in RESULTS if not r["ok"]]
(OUT / ("results-headed.json" if A.headed else "results.json")).write_text(json.dumps({"passed": len(RESULTS) - len(bad), "total": len(RESULTS), "results": RESULTS, "notes": NOTES}, indent=1))
print(f"\n{len(RESULTS)-len(bad)}/{len(RESULTS)} passed")
sys.exit(1 if bad else 0)
