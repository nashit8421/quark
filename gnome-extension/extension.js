import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import {MessageDialogContent} from 'resource:///org/gnome/shell/ui/dialog.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {ModalDialog} from 'resource:///org/gnome/shell/ui/modalDialog.js';

const BUS = 'io.quark.WindowCapture';
const PATH = '/io/quark/WindowCapture';
const MAX_EDGE = 1280;
const MAX_BYTES = 2 * 1024 * 1024;
const XML = `<node><interface name="${BUS}">
  <method name="Identify">
    <arg type="u" direction="in"/><arg type="s" direction="in"/>
    <arg type="u" direction="in"/><arg type="u" direction="in"/>
    <arg type="t" direction="out"/>
  </method>
  <method name="Capture">
    <arg type="t" direction="in"/><arg type="u" direction="in"/><arg type="s" direction="in"/>
    <arg type="u" direction="in"/><arg type="u" direction="in"/>
    <arg type="t" direction="out"/><arg type="ay" direction="out"/>
  </method>
</interface></node>`;

function surface(window, pid, title, width, height) {
    if (Main.sessionMode.isLocked || Main.sessionMode.isGreeter || !window || !pid || !title ||
        title.length > 160 || window.get_title()?.trim() !== title || window.get_pid() !== pid ||
        window.get_client_type() !== Meta.WindowClientType.WAYLAND ||
        window.get_window_type() !== Meta.WindowType.NORMAL || window.minimized ||
        (typeof window.get_exclude_from_capture === 'function' && window.get_exclude_from_capture()) ||
        width < 1 || height < 1 || width > MAX_EDGE || height > MAX_EDGE)
        throw new Error('The requested foreground window could not be verified.');
    const frame = typeof window.get_client_content_rect === 'function'
        ? window.get_client_content_rect() : window.get_frame_rect();
    const buffer = window.get_buffer_rect();
    const actor = window.get_compositor_private();
    const x = frame.x - buffer.x;
    const y = frame.y - buffer.y;
    const id = window.get_id();
    if (!actor || !actor.mapped || actor.get_resource_scale() !== 1 ||
        !Number.isSafeInteger(id) || id < 1 ||
        frame.width !== width || frame.height !== height || x < 0 || y < 0 ||
        x + width > buffer.width || y + height > buffer.height ||
        buffer.width > MAX_EDGE + 256 || buffer.height > MAX_EDGE + 256)
        throw new Error('The requested window geometry is unsupported.');
    return {actor, buffer, id, x, y};
}

export default class QuarkWindowCapture extends Extension {
    enable() {
        this._exported = Gio.DBusExportedObject.wrapJSObject(XML, this);
        this._exported.export(Gio.DBus.session, PATH);
        this._owner = Gio.bus_own_name_on_connection(Gio.DBus.session, BUS,
            Gio.BusNameOwnerFlags.DO_NOT_QUEUE, null, null);
    }

    disable() {
        this._deny?.();
        this._exported?.unexport();
        this._exported = null;
        if (this._owner)
            Gio.bus_unown_name(this._owner);
        this._owner = 0;
    }

    IdentifyAsync(args, request) {
        try {
            const {id} = surface(global.display.focus_window, ...args);
            request.return_value(new GLib.Variant('(t)', [id]));
        } catch (_) {
            request.return_dbus_error(`${BUS}.Unavailable`, 'No matching foreground window.');
        }
    }

    async CaptureAsync([id, pid, title, width, height], request) {
        if (this._busy) {
            request.return_dbus_error(`${BUS}.Busy`, 'Another window capture is pending.');
            return;
        }
        this._busy = true;
        const exported = this._exported;
        try {
            const window = global.display.focus_window;
            const target = [pid, title, width, height];
            if (surface(window, ...target).id !== id)
                throw new Error('The window changed.');
            const approved = await this._confirm(title, pid);
            if (!approved || this._exported !== exported)
                throw new Error('Capture was not approved.');
            if (global.display.focus_window && global.display.focus_window !== window)
                throw new Error('The foreground window changed.');
            const {actor, buffer, id: current, x, y} = surface(window, ...target);
            if (current !== id)
                throw new Error('The window changed.');
            const content = actor.paint_to_content(null);
            const texture = content?.get_texture();
            if (!texture || texture.get_width() !== buffer.width || texture.get_height() !== buffer.height)
                throw new Error('The compositor buffer does not match the selected window.');
            const stream = Gio.MemoryOutputStream.new_resizable();
            await new Promise((resolve, reject) => {
                Shell.Screenshot.composite_to_stream(texture, x, y, width, height, 1, null, 0, 0, 1, stream,
                    (_source, result) => {
                        try {
                            resolve(Shell.Screenshot.composite_to_stream_finish(result));
                        } catch (error) {
                            reject(error);
                        }
                    });
            });
            stream.close(null);
            if (this._exported !== exported || surface(window, ...target).id !== id ||
                stream.get_data_size() > MAX_BYTES)
                throw new Error('The window changed or the capture exceeded its limit.');
            request.return_value(new GLib.Variant('(tay)', [id, stream.steal_as_bytes().get_data()]));
        } catch (_) {
            request.return_dbus_error(`${BUS}.Unavailable`, 'Window capture was declined or could not be verified.');
        } finally {
            this._busy = false;
        }
    }

    _confirm(title, pid) {
        return new Promise(resolve => {
            const dialog = new ModalDialog({shouldFadeIn: false, shouldFadeOut: false});
            const displayTitle = title.replace(/[\p{Cc}\p{Cf}]/gu, ' ');
            dialog.contentLayout.add_child(new MessageDialogContent({
                title: 'Allow one window screenshot?',
                description: `A local application requested a screenshot of:\n${displayTitle}\nWindow process: ${pid}`,
            }));
            let settled = false;
            const finish = approved => {
                if (settled)
                    return;
                settled = true;
                this._deny = null;
                if (timeout)
                    GLib.Source.remove(timeout);
                timeout = 0;
                dialog.close();
                resolve(approved);
            };
            let timeout = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 18, () => {
                timeout = 0;
                finish(false);
                return GLib.SOURCE_REMOVE;
            });
            dialog.setButtons([
                {label: 'Deny', action: () => finish(false), key: Clutter.KEY_Escape, default: true},
                {label: 'Capture window', action: () => finish(true)},
            ]);
            this._deny = () => finish(false);
            if (!dialog.open())
                finish(false);
        });
    }
}
