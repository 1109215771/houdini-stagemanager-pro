# Stage Manager Pro for Houdini

An unofficial add-on for the native Stage Manager in Houdini Solaris. It extends the Stage Manager Scene Graph through Python and Qt. It is independently developed and is not affiliated with SideFX.

## Features

- Sync Solaris viewport selection to the Stage Manager tree.
- Copy and paste world-space position, rotation, and scale.
- Reparent assets while preserving their world transform at the current frame.
- Select assets by reference file, optionally matching active variants.
- Reveal the source card in the embedded Asset Catalog.
- Replace assets from the selected Catalog card or by Ctrl-dragging a card.

## Install

1. Clone or extract this repository into a persistent directory.
2. Copy `stage_manager_pro.json.example` to `$HOUDINI_USER_PREF_DIR/packages/stage_manager_pro.json`, or to your existing shared Houdini Packages directory.
3. In the copied JSON, replace both example paths with the repository's absolute directory. Use forward slashes on Windows.
4. Restart Houdini. The plug-in starts in the background. Open a Stage Manager node and use its Scene Graph context menu.

For development, run `import stage_manager_pro as smp; smp.show()` in Houdini's Python Shell after startup to open the reload window.

## Compatibility

Developed and tested with Houdini 22.0.368 (Qt 6). The startup scripts skip Qt 5. Some features depend on Houdini's internal Qt interfaces, so verify behavior on other versions before use in production.
