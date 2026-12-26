# MechVibe

Mechanical keyboard sound synthesizer and native GNOME Shell Quick Settings extension (GNOME 45–50).

## Features

- Native GNOME Quick Settings tile with volume slider, profile switcher, and fine-tuning toggles.
- Procedural mechanical switch synthesis (`numpy` + ALSA PCM via `ctypes`) with zero external audio files.
- Wayland (`evdev`) and X11 (`XRecord`) keyboard listeners via a lightweight D-Bus daemon.

## Installation

1. Copy this directory to your GNOME Shell extensions folder:

   ```bash
   mkdir -p ~/.local/share/gnome-shell/extensions/mechvibe@rashid.local
   cp -r . ~/.local/share/gnome-shell/extensions/mechvibe@rashid.local
   glib-compile-schemas ~/.local/share/gnome-shell/extensions/mechvibe@rashid.local/schemas
   ```

2. Ensure your user has read access to `/dev/input/event*` (e.g. membership in the `input` group) and Python dependencies (`numpy`, `PyGObject`).

3. Log out and back in, then enable the extension:

   ```bash
   gnome-extensions enable mechvibe@rashid.local
   ```
