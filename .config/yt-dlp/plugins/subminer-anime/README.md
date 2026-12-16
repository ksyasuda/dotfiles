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
mpv 'https://reanime.cz/watch/<slug>?ep=3&lang=sub&server=HD-2'
mpv 'https://reanime.cz/anime/<slug>'                       # whole series
mpv --ytdl-format='best[language=en]' 'https://...'        # dub
yt-dlp -F 'https://reanime.cz/watch/<slug>?ep=3'            # list servers
```

Use `lang=sub` or `lang=dub` to keep playback in that language. The extractor tries the
requested `server` first, then falls back to other servers, including H-SUB for subbed
episodes. A host that times out before responding is skipped for the rest of that
extraction. `yt-dlp -F` still checks all servers regardless of the URL selection.

The site builds each MKV on demand. The first play can take tens of seconds. The extractor
waits up to two minutes while the build progresses and reconnects once if progress stalls.
