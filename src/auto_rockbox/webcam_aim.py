"""`arb webcam aim`: a page on this PC for a person aiming the bench camera
and dialling in its image.

The page shows the publisher's latest frame (`arb webcam serve` keeps the
camera; the page only reads its frames), refreshed every second and turned
upright by [webcam] rotate, with a Rotate button (a quarter turn clockwise
more, remembered by the browser) and a control per camera setting: a
slider, switch or menu with its value, range and default. A change goes to
the camera at once through v4l2-ctl, which works while the publisher
streams. Focus goes through webcam.Focus.set (from the minimum, the way that
proved sharp), and the publisher logs the change.

Save writes the camera's settings to this workspace's auto-rockbox.toml,
which the publisher applies at every start: the focus to [webcam] focus, a
manual exposure to [webcam] exposure (auto exposure: that key goes), every
other active control to [webcam.controls] (rewritten whole). Reset puts the
camera back to the saved set, defaults for any control the set lacks. Run
it from the workspace the publisher runs in. Nothing is saved on its own: a
change left unsaved lasts until the camera is reset or unplugged.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import re
import threading
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import webcam
from .publish import atomic_write
from .workspace import CONFIG_NAME, ConfigError, Workspace

KINDS = ("int", "bool", "menu")
EXPOSURE = ("auto_exposure", "exposure_time_absolute")
MANUAL_EXPOSURE = 1             # auto_exposure's manual mode (V4L2_EXPOSURE_MANUAL)
STALE_S = 5                     # a frame this old: the publisher has stopped


@dataclass(frozen=True)
class Control:
    name: str
    kind: str                   # int, bool or menu
    minimum: int
    maximum: int
    step: int
    default: int
    value: int
    inactive: bool              # its automatic mode is on
    menu: dict[int, str] = field(default_factory=dict)


def parse_list(listing: str) -> list[Control]:
    """The int, bool and menu controls in `v4l2-ctl --list-ctrls-menus` output"""
    out: list[Control] = []
    for line in listing.splitlines():
        m = re.match(r"^\s*([a-z][a-z0-9_]*)\s+0x[0-9a-f]+\s+\((\w+)\)\s*:(.*)$", line)
        if m:
            name, kind, rest = m.groups()
            if kind not in KINDS:
                continue
            f = {k: int(v) for k, v in re.findall(r"\b(min|max|step|default|value)=(-?\d+)", rest)}
            if "value" not in f:
                continue
            flags = re.search(r"flags=(\S+)", rest)
            out.append(Control(name, kind, f.get("min", 0), f.get("max", 1), f.get("step", 1),
                               f.get("default", f["value"]), f["value"],
                               bool(flags and "inactive" in flags[1])))
        elif out and out[-1].kind == "menu" and (item := re.match(r"^\s+(\d+): (.+)$", line)):
            out[-1].menu[int(item[1])] = item[2].strip()
    return out


# ---------------------------------------------------------------- saving

def _toml_value(v: int | str) -> str:
    return f'"{v}"' if isinstance(v, str) else str(v)


def _section(text: str, header: str) -> tuple[int, int] | None:
    """The span of the table HEADER (its header line to the next table)"""
    m = re.search(rf"(?m)^\[{re.escape(header)}\][ \t]*(#.*)?$", text)
    if not m:
        return None
    nxt = re.search(r"(?m)^\[", text[m.end():])
    return m.start(), m.end() + nxt.start() if nxt else len(text)


def save_text(text: str, keys: dict[str, int | str | None],
              controls: dict[str, int]) -> str:
    """TEXT (a workspace toml) with [webcam] KEYS set (None: removed), each
    line's comment kept, and [webcam.controls] rewritten as CONTROLS"""
    if (span := _section(text, "webcam.controls")) is not None:
        text = text[:span[0]] + text[span[1]:]
    if _section(text, "webcam") is None:
        text = text.rstrip("\n") + ("\n\n" if text.strip() else "") + "[webcam]\n"
    for key, value in keys.items():
        start, end = _section(text, "webcam") or (0, 0)
        body = text[start:end]
        m = re.search(rf"(?m)^{key}[ \t]*=[ \t]*([^#\n]*?)[ \t]*(#.*)?$", body)
        if value is None:
            if m:
                body = body[:m.start()] + body[m.end() + 1:]
        elif m:
            body = body[:m.start(1)] + _toml_value(value) + body[m.end(1):]
        else:
            head = body.index("\n") + 1 if "\n" in body else len(body)
            body = body[:head] + f"{key} = {_toml_value(value)}\n" + body[head:]
        text = text[:start] + body + text[end:]
    start, end = _section(text, "webcam") or (0, 0)
    block = ("[webcam.controls]               # arb webcam aim's Save; the publisher sets "
             "these at start\n" + "".join(f"{k} = {v}\n" for k, v in sorted(controls.items())))
    before = text[:end].rstrip("\n") + "\n\n"
    after = text[end:]
    return before + block + ("\n" + after if after.strip() else "")


# ---------------------------------------------------------------- the camera

class Aim:
    """The page's state and actions, apart from HTTP"""

    def __init__(self, ws: Workspace) -> None:
        self.ws = ws
        self.s = webcam.Settings.of(ws)
        self.lock = threading.Lock()        # one camera change at a time
        try:
            self.focus: webcam.Focus | None = webcam.Focus(self.s.device)
        except webcam.FocusError:
            self.focus = None               # a fixed-focus camera
        self.cache: list[Control] = []
        self.message = ""

    def _list(self) -> list[Control]:
        self.cache = parse_list(webcam.v4l2_ctl(self.s.device, "--list-ctrls-menus"))
        return self.cache

    def controls(self) -> list[Control]:
        """The camera's controls now (the last read while a change runs),
        focus first"""
        if self.lock.acquire(blocking=False):
            try:
                self._list()
            finally:
                self.lock.release()
        first = (self.focus.range.auto, "focus_absolute") if self.focus else ()
        return sorted(self.cache, key=lambda c: c.name not in first)

    def state(self) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        with contextlib.suppress(OSError, ValueError):
            meta = json.loads(self.s.latest.with_suffix(".json").read_text())
        age = None
        if isinstance(c := meta.get("captured_utc"), str):
            age = (datetime.now(UTC) - datetime.fromisoformat(c)).total_seconds()
        try:
            controls, message = self.controls(), self.message
        except webcam.ControlError as e:
            controls, message = self.cache, f"the camera's controls: {e}"
        return {"frame": meta.get("frame"), "age_s": age, "stale_s": STALE_S,
                "turn": -self.ws.section("webcam").integer("rotate", 0) % 360,
                "busy": self.lock.locked(), "message": message,
                "controls": [asdict(c) for c in controls]}

    def set(self, name: str, value: int) -> str:
        c = next((c for c in self.controls() if c.name == name), None)
        if c is None:
            raise webcam.ControlError(f"the camera has no control {name}")
        if not c.minimum <= value <= c.maximum:
            raise webcam.ControlError(f"{name}: {c.minimum} to {c.maximum}")
        with self.lock:
            if self.focus and name == "focus_absolute":
                done = f"focus {self.focus.set(value)}"
            elif self.focus and name == self.focus.range.auto:
                done = f"focus {self.focus.set(None if value else self.focus.read().absolute)}"
            else:
                webcam.v4l2_ctl(self.s.device, f"--set-ctrl={name}={value}")
                done = f"{name} {value}"
        self.message = f"{datetime.now():%H:%M:%S} {done} (not saved)"
        return self.message

    def save(self) -> str:
        with self.lock:
            by = {c.name: c for c in self._list()}
            state = self.focus.read() if self.focus else None
        keys: dict[str, int | str | None] = {}
        if state:
            keys["focus"] = "auto" if state.autofocus else state.absolute
        if "auto_exposure" in by and "exposure_time_absolute" in by:
            manual = by["auto_exposure"].value == MANUAL_EXPOSURE
            keys["exposure"] = by["exposure_time_absolute"].value if manual else None
        skip = {*EXPOSURE, "focus_absolute", *([self.focus.range.auto] if self.focus else [])}
        controls = {n: c.value for n, c in by.items() if n not in skip and not c.inactive}
        path = self.ws.root / CONFIG_NAME
        text = save_text(path.read_text() if path.exists() else "", keys, controls)
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"saving would break {path}: {e}") from None
        atomic_write(path, text.encode())
        self.s = webcam.Settings.of(Workspace.find(self.ws.root))
        exposure = keys.get("exposure", "as it was")
        self.message = (f"{datetime.now():%H:%M:%S} saved to {path}: focus "
                        f"{keys.get('focus', 'fixed')}, exposure "
                        f"{'auto' if exposure is None else exposure}, "
                        f"{len(controls)} other controls")
        return self.message

    def reset(self) -> str:
        """The camera back to the saved set"""
        saved = webcam.Settings.of(Workspace.find(self.ws.root))
        with self.lock:
            by = {c.name: c for c in self._list()}
            if self.focus:
                self.focus.set(saved.focus)
            values = {n: c.default for n, c in by.items()
                      if n not in ("focus_absolute", *EXPOSURE)
                      and not (self.focus and n == self.focus.range.auto)}
            values.update(saved.controls)
            if "auto_exposure" in by:
                values["auto_exposure"] = (by["auto_exposure"].default if saved.exposure is None
                                           else MANUAL_EXPOSURE)
            failed = webcam.set_controls(saved.device, {n: v for n, v in values.items()
                                                        if "auto" in n})
            inactive = {c.name for c in self._list() if c.inactive}
            if saved.exposure is not None:
                values["exposure_time_absolute"] = saved.exposure
            failed += webcam.set_controls(saved.device, {
                n: v for n, v in values.items() if "auto" not in n and n not in inactive})
        self.s = saved
        self.message = (f"{datetime.now():%H:%M:%S} reset to the saved set"
                        + "".join(f"; not set: {f}" for f in failed))
        return self.message


# ---------------------------------------------------------------- the page

def make_server(aim: Aim, port: int) -> http.server.ThreadingHTTPServer:
    """The page on 127.0.0.1:PORT (0: any free port), for this PC's browser
    on the page alone: another Host is a DNS rebinding, a POST from another
    Origin another site's form or script (either could set the camera or
    rewrite the workspace's [webcam])"""
    ours: set[str] = set()                  # Host values: 127.0.0.1:PORT, localhost:PORT

    class Handler(http.server.BaseHTTPRequestHandler):
        def _ours(self, post: bool) -> bool:
            origin = self.headers.get("Origin")
            if self.headers.get("Host") in ours and not (
                    post and origin is not None and origin.removeprefix("http://") not in ours):
                return True
            self._json(403, {"message": "only this PC's browser on this page"})
            return False

        def _send(self, code: int, body: bytes, kind: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data: dict[str, Any]) -> None:
            self._send(code, json.dumps(data).encode(), "application/json")

        def do_GET(self) -> None:
            if not self._ours(post=False):
                return
            path = self.path.split("?")[0]
            if path == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/state.json":
                self._json(200, aim.state())
            elif path == "/frame.png":
                try:
                    self._send(200, aim.s.latest.read_bytes(), "image/png")
                except OSError:
                    self._json(404, {"message": "no frame yet (arb webcam serve)"})
            else:
                self._json(404, {"message": "no such page"})

        def do_POST(self) -> None:
            if not self._ours(post=True):
                return
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0))
                                 or b"{}")
                if self.path == "/set":
                    message = aim.set(str(req["name"]), int(req["value"]))
                elif self.path == "/save":
                    message = aim.save()
                elif self.path == "/reset":
                    message = aim.reset()
                else:
                    self._json(404, {"message": "no such action"})
                    return
            except (webcam.ControlError, ConfigError, OSError, ValueError, KeyError,
                    TypeError) as e:
                aim.message = f"{datetime.now():%H:%M:%S} failed: {e}"
                self._json(400, {"message": aim.message})
                return
            self._json(200, {"message": message})

        def log_message(self, format: str, *args: Any) -> None:
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    ours.update(f"{host}:{httpd.server_address[1]}" for host in ("127.0.0.1", "localhost"))
    return httpd


def serve(aim: Aim, port: int, minutes: float, echo: Callable[[str], object] = print,
          opened: Callable[[str], object] | None = None) -> None:
    """The page until Ctrl-C, or MINUTES (0: no limit)"""
    httpd = make_server(aim, port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    if minutes:
        timer = threading.Timer(minutes * 60, httpd.shutdown)
        timer.daemon = True
        timer.start()
    echo(f"aim page: {url}" + (f" (stops in {minutes:g} min)" if minutes else ""))
    if opened:
        opened(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


PAGE = """<!doctype html><meta charset=utf-8><title>Camera aim</title>
<meta name=viewport content="width=device-width">
<style>
body{margin:0;background:#111;color:#eee;font:17px system-ui,sans-serif;display:flex;height:100vh}
#view{flex:1;display:flex;align-items:center;justify-content:center;overflow:hidden}
#side{width:430px;overflow-y:auto;padding:10px 14px;background:#1c1c1c}
h1{font-size:24px;margin:4px 0 6px}
button{font:bold 19px system-ui,sans-serif;padding:10px 14px;margin:4px 6px 4px 0;border:0;
  border-radius:8px;background:#2f7d4f;color:#fff;cursor:pointer}
button.alt{background:#555}
#status{color:#aaa;font-size:15px}
#status.stale{color:#f66;font-weight:bold}
#msg{min-height:1.4em;color:#fd6;margin:6px 0}
.c{padding:8px 0;border-top:1px solid #333}
.c .top{display:flex;justify-content:space-between;gap:8px}
.c .v{font-weight:bold;color:#fd6}
.c small{color:#999}
.c .row{display:flex;align-items:center;gap:6px}
.c input[type=range]{flex:1;height:28px}
button.step{margin:0;padding:2px 0;width:46px;font-size:24px;background:#444}
.c input[type=checkbox]{width:26px;height:26px}
.c select{font-size:17px;width:100%}
.off{opacity:.45}
</style>
<div id=view><img id=img alt="waiting for a frame"></div>
<div id=side>
<h1>Camera aim</h1>
<div id=status>loading...</div>
<div><button onclick=turn()>Rotate 90&deg; &#8635;</button
><button onclick="act('save')">Save</button
><button class=alt onclick="act('reset')">Reset to saved</button></div>
<div id=msg></div>
<div id=controls></div>
</div>
<script>
const $ = id => document.getElementById(id);
let base = 0, built = '', editing = null, hold = {};
let extra = parseInt(localStorage.getItem('arbAimTurn') || '0');
function place() {
  const d = (base + extra * 90) % 360, side = d % 180 !== 0, img = $('img'), v = $('view');
  img.style.transform = 'rotate(' + d + 'deg)';
  img.style.maxWidth = (side ? v.clientHeight : v.clientWidth) + 'px';
  img.style.maxHeight = (side ? v.clientWidth : v.clientHeight) + 'px';
}
function turn() { extra = (extra + 1) % 4; localStorage.setItem('arbAimTurn', extra); place(); }
function label(c, v) {
  if (c.kind === 'menu') return c.menu[v] ?? v;
  if (c.kind === 'bool') return v ? 'on' : 'off';
  return v;
}
function build(cs) {
  const box = $('controls'); box.innerHTML = '';
  for (const c of cs) {
    const d = document.createElement('div'); d.className = 'c'; d.id = 'c_' + c.name;
    d.innerHTML = '<div class=top><span>' + c.name.replaceAll('_', ' ') +
      '</span><span class=v></span></div>';
    let i;
    if (c.kind === 'menu') {
      i = document.createElement('select');
      for (const [k, l] of Object.entries(c.menu)) i.add(new Option(l, k));
    } else if (c.kind === 'bool') {
      i = document.createElement('input'); i.type = 'checkbox';
    } else {
      i = document.createElement('input'); i.type = 'range';
      i.min = c.minimum; i.max = c.maximum; i.step = c.step;
      i.oninput = () => { editing = c.name; d.querySelector('.v').textContent = i.value; };
    }
    i.onchange = () => {
      editing = null;
      const value = c.kind === 'bool' ? (i.checked ? 1 : 0) : parseInt(i.value);
      act('set', {name: c.name, value});
    };
    let row = i;
    if (c.kind === 'int') {
      row = document.createElement('div'); row.className = 'row';
      const minus = document.createElement('button'), plus = document.createElement('button');
      minus.className = plus.className = 'step';
      minus.textContent = '\u2212'; plus.textContent = '+';
      minus.onclick = () => nudge(c, i, -1); plus.onclick = () => nudge(c, i, 1);
      row.append(minus, i, plus);
    }
    const r = document.createElement('small');
    d.appendChild(row); d.appendChild(r); box.appendChild(d);
  }
  built = cs.map(c => c.name).join();
}
function nudge(c, i, dir) {
  const v = Math.min(c.maximum, Math.max(c.minimum, parseInt(i.value) + dir * c.step));
  i.value = v; $('c_' + c.name).querySelector('.v').textContent = v;
  editing = null; hold[c.name] = Date.now() + 1500;   // the camera's value lags the click
  act('set', {name: c.name, value: v});
}
function show(cs, busy) {
  if (cs.map(c => c.name).join() !== built) build(cs);
  for (const c of cs) {
    const d = $('c_' + c.name), i = d.querySelector('input,select');
    const r = d.querySelector('small');
    d.classList.toggle('off', c.inactive);
    i.disabled = c.inactive || busy;
    d.querySelectorAll('button').forEach(b => { b.disabled = i.disabled; });
    if (editing === c.name || (hold[c.name] || 0) > Date.now()) continue;
    if (c.kind === 'bool') i.checked = !!c.value; else i.value = c.value;
    d.querySelector('.v').textContent = label(c, c.value);
    r.textContent = (c.kind === 'int' ? c.minimum + ' to ' + c.maximum + ', ' : '') +
      'default ' + label(c, c.default) + (c.inactive ? ' (its auto mode is on)' : '');
  }
}
async function tick() {
  try {
    const s = await (await fetch('state.json', {cache: 'no-store'})).json();
    base = s.turn; show(s.controls, s.busy);
    const st = $('status'), stale = s.age_s == null || s.age_s > s.stale_s;
    st.textContent = (s.age_s == null ? 'no frame yet' : 'frame ' + s.frame + ', ' +
      Math.round(s.age_s) + ' s old') + (s.busy ? ' - moving the lens...' : '') +
      (stale ? ' - is the publisher running? (arb webcam serve)' : '');
    st.classList.toggle('stale', stale);
    if (s.message) $('msg').textContent = s.message;
    const n = new Image();
    n.onload = () => { $('img').src = n.src; place(); };
    n.src = 'frame.png?' + Date.now();
  } catch (e) {
    $('status').textContent = 'the aim page has stopped (arb webcam aim)';
    $('status').classList.add('stale');
  }
  setTimeout(tick, 1000);
}
async function act(path, body) {
  $('msg').textContent = 'working...';
  try {
    const r = await fetch(path, {method: 'POST', body: JSON.stringify(body || {})});
    $('msg').textContent = (await r.json()).message;
  } catch (e) { $('msg').textContent = String(e); }
}
window.onresize = place;
tick();
</script>
"""
