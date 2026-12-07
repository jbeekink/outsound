/* OutSound in GNOME's system menu (GNOME 42): where the sound plays, and the Sonos delay.
 *
 * Two rows under the volume and brightness sliders. GNOME's own slider already sets the
 * volume of the default output (the Sonos too, once it is picked), so this adds no slider.
 * Problems and fixes stay in the OutSound app: "OutSound Settings" under the output list.
 * Same rules as app/outsound.py: friendly(), sink_icon(), plugged_in(), sort_key(),
 * BUFFERS_MS, RESTART_AUDIO. Change them in both places.
 */
'use strict';

const { Clutter, Gio, GLib, GObject, Gvc, Shell } = imports.gi;
const Main = imports.ui.main;
const PopupMenu = imports.ui.popupMenu;
const ModalDialog = imports.ui.modalDialog;
const Dialog = imports.ui.dialog;
const Volume = imports.ui.status.volume;

const CONF = GLib.build_filenamev([GLib.get_user_config_dir(), 'pipewire', 'pipewire.conf.d',
    'raop-discover.conf']);
// raop-sink adds a fixed 250 ms (RAOP_LATENCY_MS) to the buffer: what you hear is the sum.
const BUFFERS_MS = [250, 500, 750, 1000, 1500, 2000, 3000, 4000, 5000];
const RAOP_EXTRA_MS = 250;
const LATENCY_RE = /raop\.latency\.ms\s*=\s*(\d+)/;
const AUDIO_UNITS = 'pipewire.socket pipewire.service pipewire-pulse.socket ' +
    'pipewire-pulse.service wireplumber.service';
// reset-failed first: after a failed start (start-limit-hit) a plain restart is refused
const RESTART_AUDIO = `systemctl --user reset-failed ${AUDIO_UNITS} 2>/dev/null; ` +
    'systemctl --user restart pipewire.service pipewire-pulse.service wireplumber.service';
// The new default output, and every playing stream moved to it: like the app's on_select().
const SELECT = 'pactl set-default-sink "$1" && ' +
    'for i in $(pactl list short sink-inputs | cut -f1); do pactl move-sink-input "$i" "$1"; done';
const AIRPLAY_RE = /^raop_sink\..*\.(\d+\.\d+\.\d+\.\d+)\.(\d+)$/;
const REACH_EVERY_S = 10;    // at most one "is the Sonos switched on?" check per 10 s

const CZECH = GLib.get_language_names()[0].startsWith('cs');

function tr(cs, en) {
    return CZECH ? cs : en;
}

function seconds(ms) {
    const text = `${ms / 1000} s`;
    return CZECH ? text.replace('.', ',') : text;
}

function bufferLabel(ms) {
    return `${seconds(ms)}   (${tr('celkem', 'total')} ${seconds(ms + RAOP_EXTRA_MS)})`;
}

function friendly(sink, reachable) {
    const name = sink.get_name(), desc = sink.get_description() || name;
    if (AIRPLAY_RE.test(name)) {   // PipeWire names the Sonos by its room (Slaapkamer)
        return reachable ? `${desc}  ·  Wi-Fi`
            : `${desc}  ·  ${tr('nedostupný – vypnutý?', 'unavailable – switched off?')}`;
    }
    if (name.includes('Speaker') || desc.toLowerCase().includes('speaker'))
        return tr('Reproduktory počítače', 'Computer speakers');
    const m = name.match(/HDMI(\d+)/) || desc.match(/HDMI \/ DisplayPort (\d+)/);
    if (m)
        return `${tr('Monitor / televize', 'Monitor / TV')} (HDMI ${m[1]})`;
    if (name.includes('Headphones') || desc.toLowerCase().includes('headphone'))
        return tr('Sluchátka', 'Headphones');
    if (name.startsWith('bluez'))
        return `${desc}  ·  Bluetooth`;
    return desc;
}

function sinkIcon(sink) {
    const name = sink.get_name(), desc = (sink.get_description() || '').toLowerCase();
    if (name.startsWith('raop_sink.'))
        return 'audio-speakers-symbolic';
    // same order as friendly(): "Speaker + Headphones" is the computer's speakers
    if (name.includes('Speaker') || desc.includes('speaker'))
        return 'computer-symbolic';
    if (/HDMI\d+/.test(name) || desc.includes('hdmi'))
        return 'video-display-symbolic';
    if (name.startsWith('bluez') || name.includes('Headphones') || desc.includes('headphone'))
        return 'audio-headphones-symbolic';
    return 'audio-speakers-symbolic';
}

// False for outputs with nothing connected (HDMI without a monitor).
function pluggedIn(sink) {
    if (sink.get_ports().length === 0)   // the Sonos: get_port() would log a CRITICAL
        return true;
    const port = sink.get_port();
    return !port || port.available;
}

function sortKey(sink) {
    const n = sink.get_name();
    return n.startsWith('raop') ? 0 : n.includes('Speaker') ? 1 : 2;
}

function readBufferMs() {
    try {
        const [, bytes] = GLib.file_get_contents(CONF);
        const m = LATENCY_RE.exec(new TextDecoder().decode(bytes));
        return m ? parseInt(m[1]) : null;
    } catch (e) {
        return null;    // no AirPlay config: no delay row
    }
}

// false: an older config without the clock pin. The app rewrites that one whole.
function writeBufferMs(ms) {
    const [, bytes] = GLib.file_get_contents(CONF);
    const text = new TextDecoder().decode(bytes);
    if (!LATENCY_RE.test(text) || !text.includes('node.group'))
        return false;
    GLib.file_set_contents(CONF, text.replace(LATENCY_RE, `raop.latency.ms = ${ms}`));   // temp + rename
    return true;
}

function spawn(argv) {
    try {
        const proc = Gio.Subprocess.new(argv, Gio.SubprocessFlags.NONE);
        proc.wait_check_async(null, (p, res) => {
            try {
                p.wait_check_finish(res);
            } catch (e) {
                logError(e, `OutSound: ${argv[argv.length - 1]}`);
            }
        });
    } catch (e) {
        logError(e, 'OutSound');
    }
}

function openApp() {
    const app = Shell.AppSystem.get_default().lookup_app('outsound.desktop');
    if (app)
        app.activate();
    else
        spawn([GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', 'outsound'])]);
}

const ConfirmDialog = GObject.registerClass(
class OutSoundConfirmDialog extends ModalDialog.ModalDialog {
    _init(title, description, okLabel, onOk) {
        super._init();
        this.contentLayout.add_child(new Dialog.MessageDialogContent({ title, description }));
        this.setButtons([
            { label: tr('Zrušit', 'Cancel'), action: () => this.close(), key: Clutter.KEY_Escape },
            { label: okLabel, action: () => { this.close(); onOk(); }, default: true },
        ]);
    }
});

class OutSoundMenu {
    constructor() {
        this._control = Volume.getMixerControl();   // the Shell's own PulseAudio connection
        this._reachable = new Map();                 // "ip:port" -> bool; unknown = reachable
        this._lastReach = 0;
        this._cancel = new Gio.Cancellable();

        this._output = new PopupMenu.PopupSubMenuMenuItem('', true);
        this._delay = new PopupMenu.PopupSubMenuMenuItem('', true);
        this._delay.icon.icon_name = 'document-open-recent-symbolic';

        // Right under the sliders: after brightness (or volume), before the separator.
        const aggregate = Main.panel.statusArea.aggregateMenu;
        this._menu = aggregate.menu;
        const items = this._menu._getMenuItems();
        let at = items.indexOf(aggregate._brightness?.menu);
        if (at < 0)
            at = items.indexOf(aggregate._volume?.menu);
        at = at < 0 ? 0 : at + 1;
        this._menu.addMenuItem(this._output, at);
        this._menu.addMenuItem(this._delay, at + 1);

        this._controlIds = ['state-changed', 'stream-added', 'stream-removed', 'default-sink-changed']
            .map(signal => this._control.connect(signal, () => this._update()));
        this._openId = this._menu.connect('open-state-changed', (menu, open) => {
            if (open) {
                this._update();          // the delay may have changed in the app
                this._checkReachable();
            }
        });
        this._update();
    }

    _isReachable(sink) {
        const m = AIRPLAY_RE.exec(sink.get_name());
        return !m || this._reachable.get(`${m[1]}:${m[2]}`) !== false;
    }

    _sinks() {
        if (this._control.get_state() !== Gvc.MixerControlState.READY)
            return [];
        const def = this._control.get_default_sink();
        const defId = def ? def.get_id() : -1;
        return this._control.get_sinks()
            .filter(s => s.get_id() === defId || pluggedIn(s))
            .map(s => ({ sink: s, label: friendly(s, this._isReachable(s)), current: s.get_id() === defId }))
            .sort((a, b) => sortKey(a.sink) - sortKey(b.sink) || a.label.localeCompare(b.label));
    }

    _update() {
        const sinks = this._sinks();
        const cur = sinks.find(x => x.current);
        this._output.visible = sinks.length > 0;
        this._output.label.text = cur ? cur.label : tr('Žádný výstup', 'No output');
        this._output.icon.icon_name = cur ? sinkIcon(cur.sink) : 'audio-speakers-symbolic';
        const out = this._output.menu;
        out.removeAll();
        for (const x of sinks) {
            const item = new PopupMenu.PopupImageMenuItem(x.label, sinkIcon(x.sink));
            item.setOrnament(x.current ? PopupMenu.Ornament.DOT : PopupMenu.Ornament.NONE);
            item.setSensitive(x.current || this._isReachable(x.sink));
            const name = x.sink.get_name();
            if (!x.current)
                item.connect('activate', () => spawn(['sh', '-c', SELECT, 'sh', name]));
            out.addMenuItem(item);
        }
        out.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        out.addAction(tr('Nastavení OutSound', 'OutSound Settings'), openApp);

        const ms = readBufferMs();
        this._delay.visible = ms !== null;
        if (ms === null)
            return;
        this._delay.label.text = `${tr('Zpoždění Sonosu', 'Sonos delay')}  ${seconds(ms)}`;
        const delay = this._delay.menu;
        delay.removeAll();
        const values = BUFFERS_MS.includes(ms) ? BUFFERS_MS : [...BUFFERS_MS, ms].sort((a, b) => a - b);
        for (const v of values) {
            const item = new PopupMenu.PopupMenuItem(bufferLabel(v));
            item.setOrnament(v === ms ? PopupMenu.Ornament.DOT : PopupMenu.Ornament.NONE);
            if (v !== ms)
                item.connect('activate', () => this._askBuffer(v));
            delay.addMenuItem(item);
        }
    }

    _askBuffer(ms) {
        new ConfirmDialog(
            tr('Změnit zpoždění Sonosu', 'Change the Sonos delay'),
            tr(`Nastavit buffer Sonosu na ${bufferLabel(ms)}?\n\nZvuk se na pár sekund přeruší.`,
                `Set the Sonos buffer to ${bufferLabel(ms)}?\n\nThe sound will stop for a few seconds.`),
            tr('Použít', 'Apply'),
            () => this._setBuffer(ms)).open();
    }

    _setBuffer(ms) {
        let written;
        try {
            written = writeBufferMs(ms);
        } catch (e) {
            Main.notifyError('OutSound', `${tr('Nastavení se nepodařilo uložit:', 'Could not save the setting:')} ${e.message}`);
            return;
        }
        if (!written) {   // older config: the app offers its "Update" fix
            Main.notify('OutSound', tr('Nastavení je ze starší verze: OutSound ho aktualizuje.',
                'The setting is from an older version: OutSound will update it.'));
            openApp();
            return;
        }
        spawn(['sh', '-c', RESTART_AUDIO]);
    }

    // Is each Sonos switched on? A TCP connect to its AirPlay port, like the app's check.
    _checkReachable() {
        const now = GLib.get_monotonic_time() / 1e6;
        if (now - this._lastReach < REACH_EVERY_S)
            return;
        this._lastReach = now;
        for (const sink of this._control.get_sinks()) {
            const m = AIRPLAY_RE.exec(sink.get_name());
            if (!m)
                continue;
            const key = `${m[1]}:${m[2]}`;
            const client = new Gio.SocketClient({ timeout: 2 });
            client.connect_to_host_async(m[1], parseInt(m[2]), this._cancel, (c, res) => {
                let ok = false;
                try {
                    c.connect_to_host_finish(res).close(null);
                    ok = true;
                } catch (e) {
                    if (e.matches(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                        return;    // disabled meanwhile
                }
                if (this._reachable.get(key) !== ok) {
                    this._reachable.set(key, ok);
                    this._update();
                }
            });
        }
    }

    destroy() {
        this._cancel.cancel();
        this._controlIds.forEach(id => this._control.disconnect(id));
        this._menu.disconnect(this._openId);
        this._output.destroy();
        this._delay.destroy();
    }
}

class Extension {
    enable() {
        this._outsound = new OutSoundMenu();
    }

    disable() {
        this._outsound?.destroy();
        this._outsound = null;
    }
}

function init() {
    return new Extension();
}
