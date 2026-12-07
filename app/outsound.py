#!/usr/bin/env python3
"""OutSound – simple window for choosing the audio output (speakers, HDMI, Sonos over
AirPlay), its volume, and the Sonos buffer length. Uses only pactl/systemctl, so it
works on any PipeWire desktop (CachyOS/KDE) without anything else running.

The buffer is the raop.latency.ms rule in
~/.config/pipewire/pipewire.conf.d/raop-discover.conf; changing it restarts PipeWire.

  outsound          the window (or, if a tray copy runs, opens that one)
  outsound --tray   an icon in the top bar / tray; a click drops the window down
  outsound --tray --show   the same, with the window open (the menu entry uses this)
"""
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request

from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtGui import QAction, QCursor, QFont, QGuiApplication, QIcon
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QGroupBox, QHBoxLayout,
                             QLabel, QMenu, QMessageBox, QPushButton, QSlider, QSystemTrayIcon,
                             QVBoxLayout, QWidget)

CONF = os.path.expanduser("~/.config/pipewire/pipewire.conf.d/raop-discover.conf")
CONF_TEMPLATE = """\
# AirPlay (RAOP) outputs: Sonos speakers, HomePods, Apple TV.
# Encryption is picked per device from its "et" record (Sonos: auth_setup, not RSA).
# Sonos over Wi-Fi: receiver buffer (raop.latency.ms) so short Wi-Fi stalls aren't heard.
# The "OutSound" app (outsound) changes the number below.
context.modules = [
    {   name = libpipewire-module-raop-discover
        # Optional: if the module is missing (pipewire-zeroconf not installed),
        # PipeWire keeps running instead of failing to start with no sound at all.
        flags = [ ifexists nofail ]
        args = {
            stream.rules = [
                {   matches = [ { raop.hostname = "~Sonos.*" } ]
                    actions = { create-stream = {
                        raop.latency.ms = %d
                        # Clock: PipeWire's system timer, never a mic or speaker that happens
                        # to run (a driver switch makes the timestamps jump, Sonos goes quiet).
                        stream.props = { node.group = "pipewire.dummy" }
                    } }
                }
            ]
        }
    }
]
"""
BUFFERS_MS = [500, 750, 1000, 1500, 2000, 3000, 4000, 5000]
# raop-sink adds a fixed 250 ms (RAOP_LATENCY_MS) to the buffer: what you hear is the sum.
RAOP_EXTRA_MS = 250
DEFAULT_BUFFER_MS = 3000
LATENCY_RE = re.compile(r"raop\.latency\.ms\s*=\s*(\d+)")
ENV = dict(os.environ, LC_ALL="C")

# Czech on a Czech system, English everywhere else.
CZECH = next((os.environ[v] for v in ("LC_ALL", "LC_MESSAGES", "LANG") if os.environ.get(v)),
             "").startswith("cs")


def tr(cs, en):
    return cs if CZECH else en


def seconds(ms):
    text = f"{ms / 1000:g} s"
    return text.replace(".", ",") if CZECH else text


def buffer_label(ms):
    return f"{seconds(ms)}   ({tr('celkem', 'total')} {seconds(ms + RAOP_EXTRA_MS)})"


def run(*args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=5, env=ENV).stdout
    except (subprocess.SubprocessError, OSError):
        return ""


def pactl_json(*what):
    try:
        return json.loads(run("pactl", "-f", "json", "list", *what) or "[]")
    except ValueError:
        return []


# ---- output names ----------------------------------------------------------

_sonos_names = {}   # ip -> friendly name (looked up in the background)

# AirPlay speakers that were switched off without saying goodbye stay in Avahi's
# cache (and so as PipeWire outputs) for a while: check that they answer.
_reachable = {}     # (ip, port) -> True/False
_checking = threading.Lock()
_last_check = 0.0
# Output buttons: the one that plays must stand out in any theme (Yaru dark draws a
# checked button almost like a normal one). Border in the theme's highlight colour + bold.
OUTPUT_STYLE = ("QPushButton { text-align: left; padding-left: 12px; }"
                "QPushButton:checked { border: 2px solid palette(highlight); border-radius: 4px;"
                " font-weight: bold; }")
CHECK_EVERY = 10    # seconds


def airplay_addr(sink):
    m = re.match(r"raop_sink\..*\.(\d+\.\d+\.\d+\.\d+)\.(\d+)$", sink["name"])
    return (m.group(1), int(m.group(2))) if m else None


def _check_reachable(addrs):
    if not _checking.acquire(blocking=False):
        return
    try:
        for addr in addrs:
            try:
                socket.create_connection(addr, timeout=1.5).close()
                _reachable[addr] = True
            except OSError:
                _reachable[addr] = False
    finally:
        _checking.release()


def check_reachable(sinks, force=False):
    global _last_check
    now = time.monotonic()
    if force or now - _last_check >= CHECK_EVERY:
        _last_check = now
        addrs = [a for a in map(airplay_addr, sinks) if a]
        threading.Thread(target=_check_reachable, args=(addrs,), daemon=True).start()


def is_reachable(sink):
    addr = airplay_addr(sink)
    return addr is None or _reachable.get(addr, True)


_search = {"running": False, "result": None}


def _search_network():
    """Ask the network for AirPlay speakers now (new ones show up at once)."""
    try:
        out = subprocess.run(["avahi-browse", "-t", "-r", "-p", "_raop._tcp"],
                             capture_output=True, text=True, timeout=8).stdout
        found = {}  # ip -> name
        for line in out.splitlines():
            f = line.split(";")
            if line.startswith("=") and f[2] == "IPv4" and len(f) > 7:
                name = re.sub(r"\\(\d{3})", lambda m: chr(int(m.group(1))), f[3])
                # avahi escapes UTF-8 bytes one by one: undo that
                name = name.encode("latin-1", "replace").decode("utf-8", "replace")
                found[f[7]] = name.split("@", 1)[-1]
        _search["result"] = found
    except (subprocess.SubprocessError, OSError):
        _search["result"] = -1
    _search["running"] = False


def _lookup_sonos(ip):
    try:
        with urllib.request.urlopen(f"http://{ip}:1400/xml/device_description.xml", timeout=3) as r:
            xml = r.read().decode(errors="replace")
    except OSError:
        return
    room = re.search(r"<roomName>([^<]*)", xml)
    disp = re.search(r"<displayName>([^<]*)", xml)
    room = room.group(1) if room else "Sonos"
    if disp and room.strip().lower() == "sonos":
        room = f"Sonos {disp.group(1)}"
    _sonos_names[ip] = room


def friendly(sink):
    name, desc = sink["name"], sink.get("description") or sink["name"]
    m = re.match(r"raop_sink\..*\.(\d+\.\d+\.\d+\.\d+)\.\d+$", name)
    if m:
        ip = m.group(1)
        if ip not in _sonos_names:
            _sonos_names[ip] = None
            threading.Thread(target=_lookup_sonos, args=(ip,), daemon=True).start()
        base = _sonos_names.get(ip) or desc
        if not is_reachable(sink):
            return f"📡  {base}   " + tr("(nedostupný – vypnutý?)", "(unavailable – switched off?)")
        return f"📡  {base}   " + tr("(přes Wi-Fi)", "(over Wi-Fi)")
    if "Speaker" in name or "speaker" in desc.lower():
        return "💻  " + tr("Reproduktory počítače", "Computer speakers")
    m = re.search(r"HDMI(\d+)", name)
    if m:
        return "🖥  " + tr("Monitor / televize", "Monitor / TV") + f" (HDMI {m.group(1)})"
    if "Headphones" in name or "headphone" in desc.lower():
        return "🎧  " + tr("Sluchátka", "Headphones")
    if name.startswith("bluez"):
        return f"🎧  {desc}   (Bluetooth)"
    return f"🔈  {desc}"


def plugged_in(sink):
    """False for outputs with nothing connected (HDMI without a monitor)."""
    ports = {p["name"]: p.get("availability") for p in sink.get("ports", [])}
    return ports.get(sink.get("active_port")) != "not available"


def sort_key(sink):
    n = sink["name"]
    return (0 if n.startswith("raop") else 1 if "Speaker" in n else 2, friendly(sink))


# ---- buffer config ---------------------------------------------------------

def read_buffer_ms():
    try:
        with open(CONF) as f:
            m = LATENCY_RE.search(f.read())
        return int(m.group(1)) if m else None
    except OSError:
        return None


def conf_lacks_clock_pin():
    """An older config: AirPlay on, but without node.group (Sonos follows any sound card)."""
    try:
        with open(CONF) as f:
            text = f.read()
    except OSError:
        return False
    return bool(LATENCY_RE.search(text)) and "node.group" not in text


def write_buffer_ms(ms):
    os.makedirs(os.path.dirname(CONF), exist_ok=True)
    try:
        with open(CONF) as f:
            text = f.read()
    except OSError:
        text = ""
    if LATENCY_RE.search(text) and "node.group" in text:
        text = LATENCY_RE.sub(f"raop.latency.ms = {ms}", text, count=1)
    else:
        # missing, or from an older version: the whole template, so new settings arrive too
        text = CONF_TEMPLATE % ms
    tmp = CONF + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, CONF)


# ---- health checks: what is missing for the Sonos to play, and how to fix it -----

AUDIO_UNITS = ["pipewire.socket", "pipewire.service", "pipewire-pulse.socket",
               "pipewire-pulse.service", "wireplumber.service"]
# reset-failed first: after a failed start (start-limit-hit) a plain restart is refused
RESTART_AUDIO = ("systemctl --user reset-failed " + " ".join(AUDIO_UNITS) + " 2>/dev/null; "
                 "systemctl --user restart pipewire.service pipewire-pulse.service wireplumber.service")
VANISH_WINDOW = 90   # s: an output that disappears this soon after being picked is suspicious
CHECK_EVERY = 10     # s: health checks (find_problem)
HIDDEN_REFRESH_MS = 10000   # tray mode, drawer closed: slow refresh for tooltip and watch


def active(unit, user=False):
    return run("systemctl", *(["--user"] if user else []), "is-active", unit).strip() == "active"


def has_raop_module():
    dirs = [run("pkg-config", "--variable=moduledir", "libpipewire-0.3").strip(),
            "/usr/lib/pipewire-0.3", "/usr/lib64/pipewire-0.3",
            "/usr/lib/x86_64-linux-gnu/pipewire-0.3", "/usr/lib/aarch64-linux-gnu/pipewire-0.3"]
    return any(d and os.path.exists(os.path.join(d, "libpipewire-module-raop-discover.so"))
               for d in dirs)


def home_network():
    """The network of the interface with the default route, e.g. 192.168.50.0/24.
    (Not the first private network: Docker, VPN or libvirt bridges sort before it.)"""
    m = re.search(r"\bdev (\S+)", run("ip", "-4", "route", "show", "default"))
    if not m:
        return None
    for line in run("ip", "-4", "route", "show", "scope", "link", "dev", m.group(1)).splitlines():
        if line and "/" in line.split()[0]:
            return line.split()[0]
    return None


def firewall():
    return "ufw" if active("ufw") else "firewalld" if active("firewalld") else None


def firewall_rules(fw, net):
    """Shell command (run as root) that lets the Sonos in."""
    if fw == "ufw":   # ufw skips rules that already exist
        return (f"ufw allow from {net} proto udp to any port 6001:6010 comment 'AirPlay (PipeWire RAOP)'"
                f" && ufw allow from {net} proto tcp to any port 3689 comment 'AirPlay DACP (Sonos buttons)'")
    return (f"firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address={net} "
            "port port=6001-6010 protocol=udp accept'"
            f" && firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address={net} "
            "port port=3689 protocol=tcp accept' && firewall-cmd --reload")


def as_root(cmd):
    """cmd run as root through the desktop's password dialog (pkexec), or None."""
    return f"pkexec sh -c {shlex.quote(cmd)}" if shutil.which("pkexec") else None


class Problem:
    def __init__(self, text, fix_label=None, fix=None, restarts=False, manual=None):
        self.text = text                # what is wrong
        self.fix_label = fix_label      # button text (None: no button)
        self.fix = fix                  # shell command, or ENABLE_AIRPLAY
        self.restarts = restarts        # the fix interrupts the sound
        self.manual = manual            # command for a terminal when there is no button


ENABLE_AIRPLAY = object()


def root_problem(text, root_cmd, manual, restart=False):
    fix = as_root(root_cmd) if root_cmd else None
    if fix and restart:
        fix = f"{fix} && {{ {RESTART_AUDIO}; }}"
    return Problem(text, tr("Opravit", "Fix") if fix else None, fix, restarts=restart,
                   manual=None if fix else manual)


def find_problem():
    """The first thing that stops the Sonos from playing, or None."""
    if not active("pipewire.service", user=True):
        return Problem(tr("Zvuk neběží (PipeWire se nespustil).",
                          "Audio is not running (PipeWire failed to start)."),
                       tr("Spustit zvuk", "Start audio"), RESTART_AUDIO)
    if not has_raop_module():
        return root_problem(
            tr("Chybí balíček pipewire-zeroconf, bez něj se Sonos nenajde.",
               "The pipewire-zeroconf package is missing; without it the Sonos can't be found."),
            "pacman -S --needed --noconfirm pipewire-zeroconf" if shutil.which("pacman") else None,
            "sudo pacman -S --needed pipewire-zeroconf", restart=True)
    if read_buffer_ms() is None:
        return Problem(tr("Výstupy AirPlay (Sonos) nejsou zapnuté.",
                          "AirPlay outputs (Sonos) are not enabled."),
                       tr("Zapnout", "Enable"), ENABLE_AIRPLAY, restarts=True)
    if conf_lacks_clock_pin():
        return Problem(tr("Nastavení Sonosu je ze starší verze: Sonos se řídí hodinami zrovna "
                          "běžící zvukové karty a může zmlknout, když se zapne mikrofon.",
                          "The Sonos setup is from an older version: the Sonos follows the clock "
                          "of whichever sound card runs and can go quiet when the mic starts."),
                       tr("Aktualizovat", "Update"), ENABLE_AIRPLAY, restarts=True)
    if not active("avahi-daemon"):
        return root_problem(
            tr("Neběží avahi-daemon, bez něj se Sonos v síti nenajde.",
               "avahi-daemon is not running; without it the Sonos can't be found."),
            "systemctl enable --now avahi-daemon", "sudo systemctl enable --now avahi-daemon")
    return None


def vanished_problem(addr):
    """The Sonos was picked and its output disappeared soon after (runs in a thread)."""
    try:
        socket.create_connection(addr, timeout=2).close()
    except OSError:
        return Problem(tr("Sonos přestal odpovídat. Je zapnutý a připojený k síti?",
                          "The Sonos stopped answering. Is it on and connected to the network?"))
    fw, net = firewall(), home_network()
    if fw and net:
        rules = firewall_rules(fw, net)
        return root_problem(
            tr(f"Sonos zmizel krátce po výběru, i když odpovídá. Nejspíš ho blokuje firewall ({fw}): "
               f"je potřeba povolit síť {net}.",
               f"The Sonos disappeared soon after it was picked although it answers. The firewall ({fw}) "
               f"is probably blocking it: the network {net} needs to be allowed."),
            rules, "sudo sh -c " + shlex.quote(rules), restart=True)
    return Problem(tr("Sonos zmizel krátce po výběru, i když odpovídá. Neblokuje počítač firewall "
                      "(UDP 6001–6010 ze Sonosu)?",
                      "The Sonos disappeared soon after it was picked although it answers. Is a firewall "
                      "blocking it (UDP 6001–6010 from the Sonos)?"))


# ---- window ----------------------------------------------------------------

class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("OutSound")
        self.setWindowIcon(QIcon.fromTheme("audio-speakers"))
        self.setMinimumWidth(460)
        f = self.font()
        f.setPointSizeF(f.pointSizeF() * 1.25)
        self.setFont(f)

        self.sinks = []
        self.default = None
        self.buttons = {}          # sink name -> QPushButton
        self.user_volume_until = 0  # ignore refreshes right after the user moves the slider
        self.search_pending = False

        root = QVBoxLayout(self)

        # 0) what is wrong + a button that fixes it (hidden when all is well)
        self.problem = None
        self.problem_until = 0      # a "vanished" hint stays for a while
        self.watch = None           # (sink name, addr, time) of a just-picked Sonos
        self.vanished = None        # set by a background check: Problem
        self.fixing = None          # running fix: "running", or its exit code
        self.next_check = 0.0         # monotonic time of the next find_problem()
        self.problem_box = QGroupBox()
        self.problem_box.setStyleSheet("QGroupBox { background: #fff3cd; border: 1px solid #e0c25c;"
                                       " border-radius: 6px; } QLabel { color: #533f03; }")
        lay = QHBoxLayout(self.problem_box)
        self.problem_text = QLabel()
        self.problem_text.setWordWrap(True)
        self.problem_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.problem_fix = QPushButton()
        self.problem_fix.clicked.connect(self.on_fix)
        lay.addWidget(self.problem_text, 1)
        lay.addWidget(self.problem_fix)
        self.problem_box.hide()
        root.addWidget(self.problem_box)

        # 1) output
        box = QGroupBox(tr("Kam má hrát zvuk", "Where to play sound"))
        box_lay = QVBoxLayout(box)
        self.out_layout = QVBoxLayout()
        box_lay.addLayout(self.out_layout)
        self.search = QPushButton("🔄  " + tr("Hledat zařízení v síti", "Search the network"))
        self.search.setToolTip(tr("Seznam se obnovuje sám. Tímhle se síť zeptá hned teď.",
                                   "The list updates by itself. This asks the network right now."))
        self.search.clicked.connect(self.on_search)
        box_lay.addWidget(self.search, 0, Qt.AlignmentFlag.AlignRight)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        root.addWidget(box)

        # 2) volume
        box = QGroupBox(tr("Hlasitost", "Volume"))
        lay = QHBoxLayout(box)
        self.mute = QPushButton("🔊")
        self.mute.setCheckable(True)
        self.mute.setToolTip(tr("Ztlumit / zapnout zvuk", "Mute / unmute"))
        self.mute.setFixedWidth(56)
        self.mute.toggled.connect(self.on_mute)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setPageStep(5)
        self.slider.valueChanged.connect(self.on_volume)
        self.vol_label = QLabel("– %")
        self.vol_label.setMinimumWidth(60)
        self.vol_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.mute)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.vol_label)
        root.addWidget(box)

        # 3) Sonos buffer
        box = QGroupBox(tr("Zpoždění Sonosu (buffer)", "Sonos delay (buffer)"))
        lay = QVBoxLayout(box)
        row = QHBoxLayout()
        self.buffer = QComboBox()
        for ms in BUFFERS_MS:
            self.buffer.addItem(buffer_label(ms), ms)
        self.apply = QPushButton(tr("Použít", "Apply"))
        self.apply.clicked.connect(self.on_apply_buffer)
        self.buffer.currentIndexChanged.connect(self.update_apply)
        row.addWidget(self.buffer, 1)
        row.addWidget(self.apply)
        lay.addLayout(row)
        hint = QLabel(tr("Delší = méně výpadků při slabé Wi-Fi, ale zvuk začne hrát později.\n"
                         "Při změně se zvuk na pár sekund přeruší.",
                         "Longer = fewer dropouts on weak Wi-Fi, but the sound starts later.\n"
                         "Changing it interrupts the sound for a few seconds."))
        hint.setWordWrap(True)
        small = QFont(self.font())
        small.setPointSizeF(self.font().pointSizeF() * 0.8)
        hint.setFont(small)
        lay.addWidget(hint)
        root.addWidget(box)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setFont(small)
        root.addWidget(self.status)

        self.tray = None          # set by main() in --tray mode
        self.hidden_at = 0.0
        self.notified = None      # text of the problem last shown as a notification
        self.load_buffer()
        self.refresh()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(2000)

    # -- drawer (tray mode) --
    def make_drawer(self, tray):
        """Frameless window that drops down from the top bar and hides when it loses focus."""
        self.tray = tray
        self.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.WindowStaysOnTopHint)
        self.setObjectName("drawer")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet("#drawer { border: 1px solid palette(mid); }")

    def toggle_drawer(self):
        # A click on the tray icon first takes focus away (which hides the drawer), then
        # arrives here: don't reopen what that same click just closed.
        if self.isVisible() or time.monotonic() - self.hidden_at < 0.4:
            self.hide()
        else:
            self.open_drawer()

    def open_drawer(self):
        if self.tray:
            screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
            geo = screen.availableGeometry()
            self.adjustSize()
            self.move(geo.right() - self.width() - 8, geo.top() + 8)
        else:   # a plain window may be minimised: show() alone leaves it minimised
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def _owns(self, w):
        while w is not None:
            if w is self:
                return True
            w = w.parentWidget()
        return False

    def _hide_if_unfocused(self):
        # Not while one of our dialogs is open: it would stay behind on its own and its
        # answer would land on a hidden window. The next focus change after it closes hides.
        if QApplication.activeModalWidget() is not None:
            return
        if self.isVisible() and not self._owns(QApplication.activeWindow()):
            self.hide()

    def changeEvent(self, e):
        # getattr: Qt sends change events while __init__ is still building the window
        if (getattr(self, "tray", None) and e.type() == QEvent.Type.ActivationChange
                and not self.isActiveWindow()):
            QTimer.singleShot(150, self._hide_if_unfocused)   # let a dialog of ours take focus
        super().changeEvent(e)

    def keyPressEvent(self, e):
        if self.tray and e.key() == Qt.Key.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(e)

    def showEvent(self, e):
        self.refresh()
        self.timer.start(2000)
        super().showEvent(e)

    def hideEvent(self, e):
        # No pactl every 2 s while nobody looks. In the tray a slow check stays on, so the
        # tooltip and the "Sonos stopped responding" watch keep working.
        if self.tray:
            self.timer.start(HIDDEN_REFRESH_MS)
        else:
            self.timer.stop()
        self.hidden_at = time.monotonic()
        super().hideEvent(e)

    def update_tray_tip(self):
        if not self.tray:
            return
        cur = self.current()
        tip = "OutSound: " + (friendly(cur) if cur else "–")
        p = self.problem
        if p:
            tip += "\n⚠ " + p.text
            if p.text != self.notified and not self.isVisible():
                self.tray.showMessage("OutSound", p.text, QSystemTrayIcon.MessageIcon.Warning)
        self.notified = p.text if p else None    # once per problem, again if it comes back
        self.tray.setToolTip(tip)

    # -- problems --
    def update_problem(self, sinks):
        names = {s["name"] for s in sinks}
        if self.watch:
            name, addr, since = self.watch
            if time.monotonic() - since > VANISH_WINDOW:
                self.watch = None
            elif name not in names:
                self.watch = None
                threading.Thread(target=lambda: setattr(self, "vanished", vanished_problem(addr)),
                                 daemon=True).start()
        if self.vanished:
            self.problem, self.vanished = self.vanished, None
            self.problem_until = time.monotonic() + 120
        if self.fixing == "running":
            return
        if self.fixing is not None:
            ok, self.fixing = self.fixing == 0, None
            self.problem, self.problem_until, self.next_check = None, 0, 0.0
            self.status.setText(tr("Opraveno.", "Fixed.") if ok else
                                tr("Oprava se nepovedla nebo byla zrušena.", "The fix failed or was cancelled."))
        if time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + CHECK_EVERY
            found = find_problem()
            if found or time.monotonic() > self.problem_until:
                self.problem = found
        p = self.problem
        self.problem_box.setVisible(p is not None)
        if p:
            text = p.text
            if p.manual:
                text += "\n" + tr("V terminálu: ", "In a terminal: ") + p.manual
            self.problem_text.setText(text)
            self.problem_fix.setVisible(bool(p.fix_label))
            self.problem_fix.setText(p.fix_label or "")
            self.problem_fix.setEnabled(True)

    def on_fix(self):
        p = self.problem
        if not p or not p.fix or self.fixing == "running":
            return
        if p.restarts and QMessageBox.question(
                self, "OutSound", p.text + "\n\n" + tr("Opravit? Zvuk se na pár sekund přeruší.",
                                                       "Fix it? The sound will stop for a few seconds.")
                ) != QMessageBox.StandardButton.Yes:
            return
        cmd = p.fix
        if cmd is ENABLE_AIRPLAY:
            try:
                write_buffer_ms(read_buffer_ms() or DEFAULT_BUFFER_MS)   # keep the user's buffer
            except OSError as e:
                QMessageBox.warning(self, tr("Chyba", "Error"), str(e))
                return
            self.load_buffer()
            cmd = RESTART_AUDIO
        self.fixing = "running"
        self.watch = None
        self.problem_fix.setEnabled(False)
        self.status.setText(tr("Opravuji…", "Fixing…"))

        def work():
            try:
                code = subprocess.run(["sh", "-c", cmd]).returncode
            except OSError:
                code = 1
            self.fixing = code
        threading.Thread(target=work, daemon=True).start()

    # -- outputs --
    def refresh(self):
        self.default = run("pactl", "get-default-sink").strip()
        sinks = [s for s in pactl_json("sinks")
                 if s["name"] == self.default or plugged_in(s)]
        sinks.sort(key=sort_key)
        check_reachable(sinks)
        self.update_problem(sinks)
        if self.search_pending and not _search["running"]:
            self.search_pending = False
            self.search.setEnabled(True)
            found = _search["result"]
            if found is None or found == -1:
                self.status.setText(tr("Hledání se nepovedlo (chybí avahi?).",
                                           "The search failed (is avahi missing?)."))
            else:
                ours = {a[0] for a in map(airplay_addr, sinks) if a}
                other = sorted(n for ip, n in found.items() if ip not in ours)
                text = tr(f"V síti je AirPlay zařízení: {len(found)}, v seznamu: {len(found) - len(other)}.",
                          f"AirPlay devices on the network: {len(found)}, in the list: {len(found) - len(other)}.")
                if other:
                    text += "\n" + tr("Nejdou použít (AirPlay 2): ", "Can't be used (AirPlay 2): ") + ", ".join(other)
                self.status.setText(text)
        names = [s["name"] for s in sinks]
        if names != [s["name"] for s in self.sinks]:
            for b in self.buttons.values():
                self.group.removeButton(b)
                b.deleteLater()
            self.buttons = {}
            for s in sinks:
                b = QPushButton()
                b.setCheckable(True)
                b.setMinimumHeight(44)
                b.setStyleSheet(OUTPUT_STYLE)
                b.clicked.connect(lambda _=False, n=s["name"]: self.on_select(n))
                self.group.addButton(b)
                self.out_layout.addWidget(b)
                self.buttons[s["name"]] = b
            if not sinks:
                self.status.setText(tr("Žádný zvukový výstup nenalezen.", "No audio output found."))
        self.sinks = sinks
        for s in sinks:
            b = self.buttons[s["name"]]
            b.setText(friendly(s))
            b.setChecked(s["name"] == self.default)
            b.setEnabled(is_reachable(s) or s["name"] == self.default)
        self.show_volume()
        self.update_tray_tip()

    def on_search(self):
        if _search["running"]:
            return
        _search["running"] = True
        self.search_pending = True
        self.search.setEnabled(False)
        self.status.setText(tr("Hledám zařízení v síti…", "Searching the network…"))
        threading.Thread(target=_search_network, daemon=True).start()
        check_reachable(self.sinks, force=True)

    def current(self):
        return next((s for s in self.sinks if s["name"] == self.default), None)

    def on_select(self, name):
        addr = airplay_addr({"name": name})
        self.watch = (name, addr, time.monotonic()) if addr else None
        run("pactl", "set-default-sink", name)
        moved = 0
        for si in pactl_json("sink-inputs"):
            run("pactl", "move-sink-input", str(si["index"]), name)
            moved += 1
        self.status.setText(tr("Výstup přepnut.", "Output switched.") if moved else
                            tr("Výstup přepnut (zatím nic nehraje).", "Output switched (nothing is playing yet)."))
        self.user_volume_until = 0
        self.refresh()

    # -- volume --
    def show_volume(self):
        s = self.current()
        enabled = s is not None
        for w in (self.slider, self.mute):
            w.setEnabled(enabled)
        if not enabled:
            self.vol_label.setText("– %")
            return
        if self.slider.isSliderDown() or time.monotonic() < self.user_volume_until:
            return
        vols = [int(v["value_percent"].rstrip("%")) for v in s.get("volume", {}).values()] or [0]
        v = max(vols)
        self.slider.blockSignals(True)
        self.slider.setValue(min(v, 100))
        self.slider.blockSignals(False)
        self.vol_label.setText(f"{v} %")
        self.mute.blockSignals(True)
        self.mute.setChecked(bool(s.get("mute")))
        self.mute.setText("🔇" if s.get("mute") else "🔊")
        self.mute.blockSignals(False)

    def on_volume(self, v):
        s = self.current()
        if s is None:
            return
        self.user_volume_until = time.monotonic() + 1.5
        self.vol_label.setText(f"{v} %")
        run("pactl", "set-sink-volume", s["name"], f"{v}%")

    def on_mute(self, on):
        s = self.current()
        if s is None:
            return
        run("pactl", "set-sink-mute", s["name"], "1" if on else "0")
        self.mute.setText("🔇" if on else "🔊")

    # -- buffer --
    def load_buffer(self):
        self.buffer_ms = read_buffer_ms()
        ms = self.buffer_ms or DEFAULT_BUFFER_MS
        i = self.buffer.findData(ms)
        if i < 0:
            self.buffer.addItem(buffer_label(ms), ms)
            i = self.buffer.count() - 1
        self.buffer.blockSignals(True)
        self.buffer.setCurrentIndex(i)
        self.buffer.blockSignals(False)
        self.update_apply()

    def update_apply(self):
        self.apply.setEnabled(self.buffer.currentData() != self.buffer_ms)

    def on_apply_buffer(self):
        ms = self.buffer.currentData()
        ok = QMessageBox.question(
            self, tr("Změnit buffer", "Change buffer"),
            tr(f"Nastavit buffer Sonosu na {self.buffer.currentText()}?\n\n"
               "Zvuk se na pár sekund přeruší.",
               f"Set the Sonos buffer to {self.buffer.currentText()}?\n\n"
               "The sound will stop for a few seconds."))
        if ok != QMessageBox.StandardButton.Yes:
            return
        try:
            write_buffer_ms(ms)
        except OSError as e:
            QMessageBox.warning(self, tr("Chyba", "Error"),
                                tr("Nastavení se nepodařilo uložit:", "Could not save the setting:") + f"\n{e}")
            return
        self.watch = None          # the outputs disappear for a moment: not a problem
        self.status.setText(tr("Restartuji zvuk…", "Restarting audio…"))
        self.apply.setEnabled(False)
        subprocess.Popen(["sh", "-c", RESTART_AUDIO])
        QTimer.singleShot(4000, lambda: self.status.setText(
            tr("Hotovo. Sonos se znovu objeví do pár sekund.",
               "Done. Sonos will be back in a few seconds.")))
        self.load_buffer()


# Single-instance socket: a full path in the private runtime dir (/run/user/<uid>), not a
# bare name, which Qt would put in the shared /tmp where another user could take it.
_RUNTIME = os.environ.get("XDG_RUNTIME_DIR")
INSTANCE = (os.path.join(_RUNTIME, "outsound.sock") if _RUNTIME and os.path.isdir(_RUNTIME)
            else f"outsound-{os.getuid()}")
TRAY_WAIT_S = 10     # at login the panel's tray may come up after us


def tell_running_copy():
    """True if another OutSound runs: it was asked to show itself."""
    sock = QLocalSocket()
    sock.connectToServer(INSTANCE)
    if not sock.waitForConnected(300):
        return False
    sock.write(b"show\n")
    sock.waitForBytesWritten(300)
    return True


def claim_instance():
    """The listening server, or None if another copy runs (and was asked to show)."""
    if tell_running_copy():
        return None
    server = QLocalServer()
    if server.listen(INSTANCE):
        return server
    # Taken: a copy that started just now (connect again), or a stale socket after a
    # crash (nobody answers). Only then remove it: never another copy's live socket.
    if tell_running_copy():
        return None
    QLocalServer.removeServer(INSTANCE)
    if not server.listen(INSTANCE):
        print(f"outsound: single-instance socket unavailable: {server.errorString()}",
              file=sys.stderr)       # still run; a later start may open a second copy
    return server


def setup_tray(app, w):
    app.setQuitOnLastWindowClosed(False)
    tray = QSystemTrayIcon(QIcon.fromTheme("audio-speakers-symbolic",
                                           QIcon.fromTheme("audio-speakers")), app)
    w.make_drawer(tray)
    menu = QMenu()
    # Some trays (GNOME AppIndicator) open this menu on any click: keep "Open" first.
    open_act = QAction(tr("Otevřít OutSound", "Open OutSound"), menu)
    open_act.triggered.connect(w.open_drawer)
    quit_act = QAction(tr("Ukončit", "Quit"), menu)
    quit_act.triggered.connect(app.quit)
    menu.addAction(open_act)
    menu.addSeparator()
    menu.addAction(quit_act)
    tray.setContextMenu(menu)
    w.tray_menu = menu                       # keep a Python reference: the tray doesn't own it
    tray.activated.connect(lambda reason: w.toggle_drawer()
                           if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
    w.update_tray_tip()
    tray.show()
    w.timer.start(HIDDEN_REFRESH_MS)         # drawer closed: slow refresh only
    if "--show" in sys.argv[1:]:
        QTimer.singleShot(500, w.open_drawer)   # once the tray icon is placed


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("OutSound")
    app.setDesktopFileName("outsound")

    # One copy: a second start (menu, autostart) only asks the running one to show itself.
    server = claim_instance()
    if server is None:
        return 0

    w = Window()
    if "--tray" in sys.argv[1:]:
        w.timer.stop()
        deadline = time.monotonic() + TRAY_WAIT_S

        def try_tray():
            if QSystemTrayIcon.isSystemTrayAvailable():
                setup_tray(app, w)
            elif time.monotonic() < deadline:
                QTimer.singleShot(500, try_tray)
            else:
                w.show()                     # no tray at all: the plain window
        try_tray()
    else:
        w.show()

    def on_connection():
        c = server.nextPendingConnection()
        if c:
            c.disconnected.connect(c.deleteLater)
            w.open_drawer()
    server.newConnection.connect(on_connection)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
