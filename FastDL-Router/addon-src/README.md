# Optional File Manager modules

The router discovers the player and editor independently at FastDL startup. The
player uses the `fastdl_file_player.*` and `fastdl_player_*` files. The editor uses
`fastdl_file_editor.*` and `fastdl_editor_code.js`. Place these files beside
`fastdl.py`. Removing one module's files and restarting FastDL removes its
commands from File Manager.

The checked-in assets are ready to run. To rebuild them on a development
computer, run `npm ci` and `node build.mjs` in this directory. The router serves
the compiled assets directly when the user opens a file.

The browser player uses HTTP byte ranges and local decoding. Matched external
`SRT`, `VTT`, `ASS` and `SSA` files appear in the subtitles list. Use the same
stem as the video, optionally followed by a language, such as `film.ar.srt`.
An SRT with the exact same stem is selected automatically. Open **Subtitles**
in the player settings and use **+** to load one or more files from the device.
The browser saves the subtitle font, size, color, and ASS style per FastDL address.
Embedded video and
audio compatibility depends on the device's decoders. Use Download for files
the browser cannot play.
For HEVC Main and Main 10, the `fastdl_player_hevc.js` and `fastdl_hevc_*`
assets provide a software decoder in a browser worker when the normal decoder
fails. The `fastdl_player_aac*.js` files provide a local AAC and HE-AAC fallback
that runs in its own browser worker. Keep those assets beside the player files.
Double-click a video to open the player. On touch screens, double-tap either
side to seek ten seconds. Swipe vertically on the right for the player's
volume and on the left for the video's displayed brightness.
The **Landscape** button requests fullscreen and rotates the video player.

The player also provides `View Image` in File Manager. Copy the
`fastdl_file_images.*` and `fastdl_image_*` assets alongside the player
to enable it. Double-click an image to open it. Wheel zoom follows the pointer
and pinch zoom follows the midpoint between two fingers. The left and right
arrow keys move between images in the same folder. HEIF/HEIC, TIFF and JPEG XL include a
browser-side decoder, with the first image shown from multi-image files.

The editor uses the protected File Manager upload path for saving. Existing
files keep their permission bits and are only replaced if their on-disk
revision still matches. New files use UTF-8 and LF by default.
