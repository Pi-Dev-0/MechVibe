import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import Clutter from 'gi://Clutter';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';
import {Slider} from 'resource:///org/gnome/shell/ui/slider.js';

const {QuickMenuToggle, SystemIndicator} = QuickSettings;
const EXTENSION_DIR = import.meta.url.replace('file://', '').replace(
    /extension\.js$/, '');
const DAEMON_PATH = `${EXTENSION_DIR}daemon/mechvibe-daemon.py`;
const BUS_NAME = 'org.rashid.MechVibe';
const OBJECT_PATH = '/org/rashid/MechVibe';
const IFACE = 'org.rashid.MechVibe';

const PROFILES = [
    ['blue',   'Blue — Clicky',   'Sharp tactile click jacket snap'],
    ['brown',  'Brown — Tactile', 'Soft tactile bump, muted'],
    ['red',    'Red — Linear',    'Smooth linear travel, quiet'],
    ['thock',  'Thock — Deep',    'Deep, damped sound'],
    ['silent', 'Silent — Soft',   'Very quiet muted tap'],
];

const DBUS_XML = `
<node>
  <interface name="${IFACE}">
    <method name="SetState">
      <arg type="b" name="enabled" direction="in"/>
      <arg type="s" name="profile" direction="in"/>
      <arg type="d" name="volume" direction="in"/>
      <arg type="b" name="release" direction="in"/>
      <arg type="b" name="big" direction="in"/>
      <arg type="b" name="repeat" direction="in"/>
    </method>
    <method name="Test"/>
    <method name="Quit"/>
    <signal name="StateChanged">
      <arg type="b" name="enabled"/>
      <arg type="s" name="profile"/>
      <arg type="d" name="volume"/>
      <arg type="b" name="release"/>
      <arg type="b" name="big"/>
      <arg type="b" name="repeat"/>
    </signal>
  </interface>
</node>`;

export default class MechVibeExtension extends Extension {
    enable() {
        this._settings = this.getSettings();
        this._settingsConnections = [];
        this._daemonSub = null;
        this._daemonProc = null;
        this._starting = false;
        this._syncTimeout = null;
        this._proxy = Gio.DBusProxy.makeProxyWrapper(DBUS_XML);

        this._stylesheetFile = Gio.File.new_for_path(
            `${EXTENSION_DIR}stylesheet.css`);
        if (this._stylesheetFile.query_exists(null)) {
            St.ThemeContext.get_for_stage(global.stage).get_theme().load_stylesheet(
                this._stylesheetFile);
        }

        // Watch daemon name ownership so we can auto-start it on demand
        this._watchId = Gio.bus_watch_name(
            Gio.BusType.SESSION, BUS_NAME, Gio.BusNameWatcherFlags.NONE,
            () => {
                this._onDaemonAppeared();
            },
            () => {
                this._daemon = null;
                if (this._settings?.get_boolean('enabled'))
                    this._ensureDaemon();
            }
        );

        this._buildIndicator();

        // Settings -> daemon
        for (const key of ['enabled', 'profile', 'volume',
            'release-sound', 'big-key-boost', 'repeat-sound']) {
            const id = this._settings.connect(`changed::${key}`, () => {
                this._updateUI();
                this._syncDaemon();
            });
            this._settingsConnections.push(id);
        }

        this._updateUI();
        this._syncDaemon();
    }

    disable() {
        if (this._stylesheetFile) {
            St.ThemeContext.get_for_stage(global.stage).get_theme().unload_stylesheet(
                this._stylesheetFile);
            this._stylesheetFile = null;
        }
        for (const id of this._settingsConnections ?? [])
            this._settings?.disconnect(id);
        this._settingsConnections = [];

        if (this._watchId) {
            Gio.bus_unwatch_name(this._watchId);
            this._watchId = 0;
        }
        if (this._syncTimeout) {
            GLib.source_remove(this._syncTimeout);
            this._syncTimeout = null;
        }
        if (this._daemonSub) {
            this._daemon?.remove_signal_subscription?.(this._daemonSub);
            this._daemonSub = null;
        }
        this._daemon = null;

        if (this._indicator) {
            for (const item of this._indicator.quickSettingsItems ?? [])
                item.destroy?.();
            this._indicator.destroy?.();
            this._indicator = null;
        }
        this._statusIcon = null;
        this._tile = null;
        this._menuItems = null;
        this._settings = null;
    }

    _buildIndicator() {
        const indicator = new SystemIndicator();

        const statusIcon = indicator._addIndicator();
        statusIcon.icon_name = 'input-keyboard-symbolic';
        this._statusIcon = statusIcon;

        const tile = new QuickMenuToggle({
            title: 'MechVibe',
            subtitle: 'Off',
            icon_name: 'input-keyboard-symbolic',
            toggleMode: true,
            menuEnabled: true,
        });
        tile.menu.connect('open-state-changed', (menu, open) => {
            if (open)
                this._updateUI();
        });

        tile.menu.setHeader('input-keyboard-symbolic', 'MechVibe');
        this._buildMenu(tile.menu);

        tile.connect('clicked', () => {
            const next = !this._settings.get_boolean('enabled');
            this._settings.set_boolean('enabled', next);
        });

        indicator.quickSettingsItems.push(tile);
        Main.panel.statusArea.quickSettings.addExternalIndicator(indicator);

        this._indicator = indicator;
        this._tile = tile;
    }

    _buildMenu(menu) {
        const items = {};

        // Volume slider row
        const volBox = new St.BoxLayout({
            style_class: 'mechvibe-slider-row',
            x_expand: true,
        });
        const volIcon = new St.Icon({
            icon_name: 'audio-volume-high-symbolic',
            style_class: 'popup-menu-icon',
        });
        const slider = new Slider(this._settings.get_double('volume'));
        slider.x_expand = true;
        const volLabel = new St.Label({
            text: `${Math.round(this._settings.get_double('volume') * 100)}%`,
            x_align: Clutter.ActorAlign.END,
        });
        volBox.add_child(volIcon);
        volBox.add_child(slider);
        volBox.add_child(volLabel);
        const volItem = new PopupMenu.PopupBaseMenuItem({activate: false});
        volItem.add_child(volBox);
        menu.addMenuItem(volItem);
        slider.connect('notify::value', () => {
            const v = slider.value;
            volLabel.text = `${Math.round(v * 100)}%`;
            this._settings.set_double('volume', v);
        });

        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        // Profile header
        menu.addMenuItem(new PopupMenu.PopupMenuItem('Switch profile', {
            reactive: false,
            style_class: 'popup-subtitle-menu-item',
        }));

        const profileItems = {};
        for (const [id, label, desc] of PROFILES) {
            const item = new PopupMenu.PopupMenuItem(label, {
                style_class: 'mechvibe-profile-item',
            });
            item.add_child(new St.Label({
                text: desc,
                style_class: 'mechvibe-profile-desc',
                x_expand: true,
                x_align: Clutter.ActorAlign.END,
            }));
            const check = new St.Icon({
                icon_name: 'object-select-symbolic',
                style_class: 'popup-menu-icon mechvibe-check',
            });
            item.add_child(check);
            item.connect('activate', () => this._settings.set_string('profile', id));
            menu.addMenuItem(item);
            profileItems[id] = {item, check};
        }
        items.profileItems = profileItems;

        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        // Option toggles
        const optionDefs = [
            ['release-sound', 'Key-up sound', 'Play when releasing a key'],
            ['big-key-boost', 'Big key resonance', 'Deeper Space, Enter, Backspace'],
            ['repeat-sound', 'Held-key repeat', 'Play on auto-repeat'],
        ];
        const optionSwitches = {};
        for (const [key, label, desc] of optionDefs) {
            const active = this._settings.get_boolean(key);
            const item = new PopupMenu.PopupSwitchMenuItem(label, active);
            item.insert_child_at_index(new St.Label({
                text: desc,
                style_class: 'popup-menu-subtitle',
            }), 2);
            item.connect('toggled', (_item, state) =>
                this._settings.set_boolean(key, state));
            menu.addMenuItem(item);
            optionSwitches[key] = item;
        }
        items.optionSwitches = optionSwitches;

        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const testItem = new PopupMenu.PopupMenuItem('Test sound');
        testItem.connect('activate', () => this._testSound());
        menu.addMenuItem(testItem);

        const statusItem = new PopupMenu.PopupMenuItem('', {
            reactive: false,
            style_class: 'mechvibe-status-label',
        });
        menu.addMenuItem(statusItem);
        items.statusItem = statusItem;

        items.slider = slider;
        items.volLabel = volLabel;
        this._menuItems = items;
    }

    _updateUI() {
        const enabled = this._settings.get_boolean('enabled');
        const profile = this._settings.get_string('profile');
        const volume = this._settings.get_double('volume');
        const profileName = PROFILES.find(p => p[0] === profile)?.[1] ?? profile;

        this._tile.checked = enabled;
        this._tile.subtitle = enabled ? profileName : 'Off';
        this._statusIcon.visible = enabled;
        // SystemIndicator visibility syncs from its children
        this._indicator._syncIndicatorsVisible?.();

        if (!this._menuItems)
            return;
        const {slider, volLabel, profileItems, optionSwitches, statusItem} = this._menuItems;
        if (Math.abs(slider.value - volume) > 0.005)
            slider.value = volume;
        volLabel.text = `${Math.round(volume * 100)}%`;
        for (const [id, {check}] of Object.entries(profileItems))
            check.visible = id === profile;
        for (const [key, sw] of Object.entries(optionSwitches)) {
            const val = this._settings.get_boolean(key);
            if (sw.state !== val)
                sw.state = val;
        }
        statusItem.label.text = enabled
            ? 'Listening to keyboard…'
            : 'Click the tile to turn on';
    }

    _ensureDaemon() {
        if (this._daemon || this._starting)
            return;
        this._starting = true;
        const argv = ['python3', DAEMON_PATH];
        try {
            this._daemonProc = Gio.Subprocess.new(argv, Gio.SubprocessFlags.NONE);
            this._daemonProc.wait_async(null, (proc) => {
                this._starting = false;
                try {
                    const status = proc.wait_check(null);
                    console.log(`MechVibe daemon exited: ${status}`);
                } catch (e) {
                    console.error(`MechVibe daemon error: ${e.message}`);
                }
            });
            GLib.timeout_add(GLib.PRIORITY_DEFAULT, 1500, () => {
                this._starting = false;
                return GLib.SOURCE_REMOVE;
            });
        } catch (e) {
            this._starting = false;
            console.error(`Failed to start MechVibe daemon: ${e.message}`);
        }
    }

    _onDaemonAppeared() {
        this._daemon = new this._proxy(
            Gio.DBus.session, BUS_NAME, OBJECT_PATH,
            (proxy, error) => {
                if (error) {
                    console.error(`MechVibe D-Bus error: ${error.message}`);
                    return;
                }
                this._syncDaemon();
            });
    }

    _syncDaemon() {
        if (this._syncTimeout)
            GLib.source_remove(this._syncTimeout);
        this._syncTimeout = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 80, () => {
            this._syncTimeout = null;
            const s = this._settings;
            if (!s)
                return GLib.SOURCE_REMOVE;
            if (s.get_boolean('enabled') && !this._daemon)
                this._ensureDaemon();
            if (!this._daemon)
                return GLib.SOURCE_REMOVE;
            this._daemon.SetStateRemote(
                s.get_boolean('enabled'),
                s.get_string('profile'),
                s.get_double('volume'),
                s.get_boolean('release-sound'),
                s.get_boolean('big-key-boost'),
                s.get_boolean('repeat-sound'),
                (result, error) => {
                    if (error)
                        console.error(`MechVibe SetState failed: ${error.message}`);
                }
            );
            return GLib.SOURCE_REMOVE;
        });
    }

    _testSound() {
        if (!this._daemon) {
            this._settings.set_boolean('enabled', true);
            GLib.timeout_add(GLib.PRIORITY_DEFAULT, 400, () => {
                this._daemon?.TestRemote(() => {});
                return GLib.SOURCE_REMOVE;
            });
            return;
        }
        this._daemon.TestRemote((result, error) => {
            if (error)
                console.error(`MechVibe Test failed: ${error.message}`);
        });
    }
}
