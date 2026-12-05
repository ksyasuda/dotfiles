# subminer-anime (yt-dlp plugin)

yt-dlp extractors ported from Aniyomi extensions, so a show's page URL can be pasted into
mpv (or passed to `yt-dlp`) and played directly.

| Site | URLs | Result |
| --- | --- | --- |
| Re:ANIME (`reanime.cz`, `.bz`, `.wtf`) | `/watch/<slug>?ep=<n>` | one episode |
| | `/anime/<slug>`, `/watch/<slug>` | every episode as a playlist |

Re:ANIME returns the original MKV for each server (sub, dub, hard sub), since the site's HLS
streams use XOR-encrypted segments that mpv can't read without a proxy. The MKV has no
subtitle tracks; subtitles are attached as external files from each server's embed page
(`en`, `en-2`, `en-dub`, ...; untagged tracks count as `en`). Japanese audio with soft subs is picked by default.

## Install

```sh
cp -r plugin/yt-dlp/subminer-anime ~/.config/yt-dlp/plugins/
```

Or, without installing: `yt-dlp --plugin-dirs plugin/yt-dlp ...`, and in mpv
`--ytdl-raw-options-append=plugin-dirs=<repo>/plugin/yt-dlp`.

## Use

```sh
mpv 'https://reanime.cz/watch/<slug>?ep=3'
mpv 'https://reanime.cz/anime/<slug>'                       # whole series
mpv --ytdl-format='best[language=en]' 'https://...'        # dub
yt-dlp -F 'https://reanime.cz/watch/<slug>?ep=3'            # list servers
```

The site builds each MKV on demand. If an episode reports "not ready", wait a minute and retry.
