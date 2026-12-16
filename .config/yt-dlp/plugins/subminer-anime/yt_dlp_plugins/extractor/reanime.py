"""yt-dlp extractors for Re:ANIME (reanime.cz / .bz / .wtf).

Ported from the Aniyomi extension (yuzono/anime-extensions, src/en/reanime). The site's
HLS streams cannot be played directly: segments are XOR-encrypted behind a fake PNG/WebP
header and the master playlist is decrypted through a third-party service. Each server
also offers the original MKV as a direct download, so these extractors return those files.
The MKV has no subtitle tracks; subtitles come from the server's embed page as external files.

Install: put the directory that contains `yt_dlp_plugins/` on yt-dlp's plugin path,
i.e. `--plugin-dirs plugin/yt-dlp`, or copy `plugin/yt-dlp/subminer-anime` into
`~/.config/yt-dlp/plugins/`.
"""

import json
import re
import struct
import time
import urllib.parse

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import TransportError
from yt_dlp.utils import (
    ExtractorError,
    determine_ext,
    float_or_none,
    int_or_none,
    js_to_json,
    traverse_obj,
    unified_timestamp,
    url_or_none,
)

FLIXCLOUD_URL = 'https://flixcloud.cc'
DDL_HEADERS = {'Accept': '*/*', 'Referer': f'{FLIXCLOUD_URL}/'}

_HOST_RE = r'https?://(?:www\.)?(?P<host>reanime\.(?:cz|bz|wtf))'
_FILE_ID_RE = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
_JWT_RE = r'eyJ[\w-]+\.[\w-]+\.[\w-]+'
_FETCH_BASE_RE = r'https://fetch\d*\.flixcloud\.cc'
_RESOLUTION_RE = r'(\d{3,4})p(?![a-zA-Z])'
_PROGRESS_STATUS_RE = r'"status":\s*"(\w+)"'
_PROGRESS_PERCENT_RE = r'"percent":\s*"?(\d+(?:\.\d+)?)'
# SvelteKit inlines the embed page's load() result as a JS object literal
_EMBED_DATA_RE = r'type:\s*"data",\s*data:\s*(\{.*?\})\s*,\s*uses:'
_LANGUAGE_CODES = {
    'arabic': 'ar', 'chinese': 'zh', 'english': 'en', 'french': 'fr', 'german': 'de',
    'indonesian': 'id', 'italian': 'it', 'japanese': 'ja', 'korean': 'ko', 'malay': 'ms',
    'polish': 'pl', 'portuguese': 'pt', 'russian': 'ru', 'spanish': 'es', 'thai': 'th',
    'turkish': 'tr', 'vietnamese': 'vi',
}

# Limit silence from a host separately from the time allowed for a running build.
_PROGRESS_SOCKET_TIMEOUT = 3
_PROGRESS_STALL_TIMEOUT = 10
_PROGRESS_MAX_WAIT = 120
_PROGRESS_ATTEMPTS = 2

# Matroska puts Segment > Info (with Duration) before the first Cluster, in the first few KB
_MKV_HEAD_BYTES = 64 * 1024
_MKV_SEGMENT, _MKV_INFO, _MKV_CLUSTER = 0x18538067, 0x1549A966, 0x1F43B675
_MKV_TIMESTAMP_SCALE, _MKV_DURATION = 0x2AD7B1, 0x4489


def ddl_data_url(data_link):
    """Map an embed link (`/e/<aid>...`) to its download metadata (`/d/<aid>.../__data.json`)."""
    parts = urllib.parse.urlsplit(data_link)
    segments = parts.path.strip('/').split('/')
    if len(segments) < 2 or segments[0] != 'e':
        return None
    path = '/' + '/'.join(['d', *segments[1:], '__data.json'])
    return urllib.parse.urlunsplit(parts._replace(path=path))


def parse_ddl_data(body):
    """Pull the file id, JWT and fetch host out of a `__data.json` body (SvelteKit's devalue
    format, so fields are positional; regexes are what the Aniyomi extension uses too)."""
    file_id = re.search(_FILE_ID_RE, body)
    token = re.search(_JWT_RE, body)
    if not file_id or not token:
        return None
    base = re.search(_FETCH_BASE_RE, body)
    height = re.search(_RESOLUTION_RE, body)
    return {
        'base': base.group(0) if base else FLIXCLOUD_URL,
        'file_id': file_id.group(0),
        'token': token.group(0),
        'height': int_or_none(height.group(1)) if height else None,
    }


def language_code(name):
    """'English' / 'Spanish (Latin America)' / 'en' -> a short code for the subtitle key.
    Re:ANIME is an English site, and its untagged tracks ('Unknown (Track 2 (UND))') are the
    English fansubs, so they count as English; otherwise only the AI dubtitles would."""
    word = re.split(r'[^a-z]+', name.lower().strip())[0] if name else ''
    if word in ('', 'unknown', 'und'):
        return 'en'
    if re.fullmatch(r'[a-z]{2,3}', word):
        return word
    return _LANGUAGE_CODES.get(word, word)


def parse_embed_subtitles(html):
    """Subtitle tracks ({url, language}) from a flixcloud embed page's inline data."""
    match = re.search(_EMBED_DATA_RE, html, re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(js_to_json(match.group(1)))
    except ValueError:
        return []
    return traverse_obj(data, ('subtitles', lambda _, v: url_or_none(v['url'])))


def _ebml_vint(data, pos, keep_marker):
    """EBML variable-length int at `pos`: (value, next_pos), or None when it runs past `data`."""
    if pos >= len(data) or data[pos] == 0:
        return None
    length = 8 - data[pos].bit_length() + 1
    if pos + length > len(data):
        return None
    value = int.from_bytes(data[pos:pos + length], 'big')
    if not keep_marker:
        value &= (1 << (7 * length)) - 1
    return value, pos + length


def mkv_duration(head):
    """Seconds from a Matroska file's leading bytes (Segment > Info > Duration), or None."""
    pos, end, scale, duration = 0, len(head), 1_000_000, None
    while pos < end:
        element_id = _ebml_vint(head, pos, keep_marker=True)
        size = element_id and _ebml_vint(head, element_id[1], keep_marker=False)
        if not size:
            return None
        (element_id, _), (size, pos) = element_id, size
        if element_id == _MKV_CLUSTER:
            return None
        if element_id == _MKV_SEGMENT:
            continue  # descend; its size may be "unknown" in a streamed file
        if element_id == _MKV_INFO:
            end = min(end, pos + size)
            continue
        payload = head[pos:pos + size]
        if element_id == _MKV_TIMESTAMP_SCALE:
            scale = int.from_bytes(payload, 'big') or scale
        elif element_id == _MKV_DURATION and size in (4, 8):
            duration = struct.unpack('>f' if size == 4 else '>d', payload)[0]
        pos += size
    return duration * scale / 1e9 if duration else None


def episode_str(number):
    """1.0 -> '1', 12.5 -> '12.5' (the form the site uses in `?ep=`)."""
    return str(int(number)) if float(number).is_integer() else str(number)


class ReAnimeBaseIE(InfoExtractor):
    _VALID_URL = False  # shared helpers only
    _API_HEADERS = {
        'Accept': 'application/json, text/plain, */*',
        'Sec-Fetch-Dest': 'empty',
        'Sec-Fetch-Mode': 'cors',
        'Sec-Fetch-Site': 'same-origin',
    }

    def _call_api(self, base, path, referer, video_id, note, query=None, fatal=True):
        return self._download_json(
            f'{base}/api/{path}', video_id, note, query=query, fatal=fatal,
            headers={**self._API_HEADERS, 'Referer': referer})

    def _anime_details(self, base, slug):
        return self._call_api(
            base, f'v1/anime/{slug}', f'{base}/anime/{slug}', slug, 'Downloading anime details')

    @staticmethod
    def _series_title(details):
        return traverse_obj(details, ('title', ('romaji', 'english', 'native'), {str}), get_all=False)


class ReAnimeIE(ReAnimeBaseIE):
    IE_NAME = 'reanime'
    _VALID_URL = _HOST_RE + r'/watch/(?P<id>[\w-]+)/?\?(?:[^#]*&)?ep=(?P<ep>[\d.]+)'
    _TESTS = [{
        'url': 'https://reanime.cz/watch/sousou-no-frieren?ep=3',
        'only_matching': True,
    }, {
        'url': 'https://reanime.wtf/watch/some-show?lang=sub&ep=12.5',
        'only_matching': True,
    }]

    def _real_extract(self, url):
        host, slug, ep = self._match_valid_url(url).group('host', 'id', 'ep')
        base = f'https://{host}'
        video_id = f'{slug}-ep{ep}'

        details = self._anime_details(base, slug)
        anilist_id = int_or_none(details.get('anilist_id')) or 0
        mal_id = int_or_none(details.get('mal_id')) or 0
        tmdb_id = int_or_none(details.get('themoviedb_id')) or 0
        if not (anilist_id or mal_id or tmdb_id):
            raise ExtractorError('This anime has no AniList, MAL or TMDB id to look up streams with', expected=True)

        query = {}
        if mal_id:
            query['mal'] = mal_id
        if not anilist_id and tmdb_id:
            is_movie = (details.get('format') or '').upper() == 'MOVIE'
            query['tmdb'] = tmdb_id
            query['season'] = 0 if is_movie else (traverse_obj(details, ('external_seasons', 'tmdb', {int})) or 1)

        servers = self._call_api(
            base, f'flix/{anilist_id}/{ep}', f'{base}/watch/{slug}?ep={ep}', video_id,
            'Downloading server list', query=query)
        if not servers.get('success') or not servers.get('servers'):
            raise ExtractorError('No servers are available for this episode', expected=True)

        candidates = servers['servers']
        params = {} if self.get_param('listformats') else urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        lang = params.get('lang', [''])[0].lower()
        if lang in ('sub', 'dub'):
            candidates = [s for s in candidates if s.get('dataType') == lang]
            if not candidates:
                raise ExtractorError(f'No {lang} servers are available for this episode', expected=True)
        preferred = params.get('server', [None])[0]
        if preferred:
            candidates = sorted(candidates, key=lambda s: (
                s.get('serverName') != preferred, s.get('dataType') == 'dub'))

        formats, unreachable = [], set()
        for server in candidates:
            fmt = self._extract_server_format(server, video_id, unreachable)
            if fmt:
                formats.append(fmt)
                if preferred and server.get('serverName') == preferred:
                    break
        if not formats:
            raise ExtractorError(
                'No playable file yet. Servers may be unreachable or still preparing this episode. '
                'Try again in a minute', expected=True)

        series = self._series_title(details)
        episode = self._episode_entry(base, slug, ep, video_id)
        episode_title = (episode or {}).get('title')
        if episode_title and 'episode' in episode_title.lower():
            episode_title = None

        return {
            'id': video_id,
            'title': ' - '.join(filter(None, [series, f'Episode {ep}', episode_title])),
            'formats': formats,
            # mpv's ytdl_hook delay-opens every format and takes the timeline length from here
            'duration': self._probe_duration(formats[0], video_id) or (
                int_or_none(details.get('duration'), invscale=60)),
            'subtitles': self._extract_subtitles(candidates, video_id),
            'series': series,
            'season_number': traverse_obj(details, ('external_seasons', 'tmdb', {int})) or None,
            'episode': episode_title or f'Episode {ep}',
            'episode_number': int(float(ep)) if float(ep).is_integer() else None,
            'description': (episode or {}).get('description'),
            'timestamp': unified_timestamp((episode or {}).get('aired')),
            'thumbnail': traverse_obj(details, ('cover_image', ('extra_large', 'large', 'medium'), {url_or_none}), get_all=False),
            'webpage_url': f'{base}/watch/{slug}?ep={ep}',
        }

    def _episode_entry(self, base, slug, ep, video_id):
        """The episode's list entry, for its title and air date. Failures only cost metadata."""
        episodes = self._call_api(
            base, f'v1/anime/{slug}/episodes', f'{base}/anime/{slug}', video_id,
            'Downloading episode list', query={'limit': 2000}, fatal=False) or {}
        return traverse_obj(episodes, (
            'data', lambda _, v: episode_str(v['episode_number']) == episode_str(ep)), get_all=False)

    def _probe_duration(self, fmt, video_id):
        """Exact length from the MKV header, read with a single small range request."""
        response = self._request_webpage(
            Request(fmt['url'], headers={**DDL_HEADERS, 'Range': f'bytes=0-{_MKV_HEAD_BYTES - 1}'}),
            video_id, 'Reading file duration', fatal=False)
        if not response:
            return None
        with response:
            return mkv_duration(response.read(_MKV_HEAD_BYTES))

    def _extract_subtitles(self, servers, video_id):
        """External subtitle files from each server's embed page, keyed `en`, `en-2`, `en-dub`...
        Burned-in servers have none; sub servers go first so they get the plain language keys."""
        subtitles, seen = {}, set()
        candidates = sorted(
            (s for s in servers
             if not s.get('hardsub') and url_or_none(s.get('dataLink')) and ddl_data_url(s['dataLink'])),
            key=lambda s: s.get('dataType') == 'dub')
        for server in candidates:
            html = self._download_webpage(
                server['dataLink'], video_id, f"Downloading {server.get('serverName') or 'server'} embed page",
                headers={**DDL_HEADERS, 'Origin': FLIXCLOUD_URL}, fatal=False)
            for track in parse_embed_subtitles(html or ''):
                # Servers hand out the same file from different fetchN hosts; one copy is enough
                file_path = urllib.parse.urlsplit(track['url']).path
                if file_path in seen:
                    continue
                seen.add(file_path)
                name = track.get('language') or 'Unknown'
                key = language_code(track.get('language'))
                if server.get('dataType') == 'dub':
                    name += ' (dub)'
                    key += '-dub'
                # yt-dlp keeps one file per key, so every track needs its own to reach mpv
                unique_key, n = key, 1
                while unique_key in subtitles:
                    n += 1
                    unique_key = f'{key}-{n}'
                subtitles[unique_key] = [{
                    'url': track['url'],
                    'name': name,
                    'ext': determine_ext(track['url'], None),
                    'http_headers': DDL_HEADERS,
                }]
        return subtitles

    def _extract_server_format(self, server, video_id, unreachable):
        data_link = url_or_none(server.get('dataLink'))
        data_url = data_link and ddl_data_url(data_link)
        if not data_url:
            return None

        hardsub = bool(server.get('hardsub'))
        softsub = bool(server.get('softsub'))
        data_type = server.get('dataType') or ''
        name = 'H-SUB' if hardsub else (server.get('serverName') or 'server')
        audio = 'hardsub' if hardsub else data_type
        label = ' '.join(filter(None, [
            '[Hard Sub]' if hardsub else (f'[{data_type.title()}]' if data_type else None),
            name, '[Softsub]' if softsub else None]))

        body = self._download_webpage(
            data_url, video_id, f'Downloading {label} file metadata', headers=DDL_HEADERS, fatal=False)
        ddl = body and parse_ddl_data(body)
        if not ddl:
            self.report_warning(f'{label}: no download metadata, skipping')
            return None
        if ddl['base'] in unreachable:
            return None
        try:
            ready = self._wait_until_ready(ddl, label, video_id)
        except ExtractorError as err:
            # Several server names can share one host. Only skip it on connection
            # failures, since an HTTP error or a pending build can be file-specific.
            if isinstance(err.cause, TransportError):
                unreachable.add(ddl['base'])
            self.report_warning(f"{label}: progress request to {ddl['base']} failed ({err.cause or err})")
            return None
        if not ready:
            self.report_warning(f'{label}: file is not ready yet, skipping')
            return None

        return {
            'format_id': re.sub(r'[^\w]+', '-', f'{name}-{audio}'.lower()).strip('-'),
            'format_note': label,
            'url': f"{ddl['base']}/download/{ddl['file_id']}?token={ddl['token']}",
            'ext': 'mkv',
            'height': ddl['height'],
            'language': 'en' if data_type == 'dub' else 'ja',
            # Japanese audio first; among those, soft subs beat plain beat burned-in
            'language_preference': 0 if data_type == 'dub' else 10,
            'quality': 2 if softsub else 0 if hardsub else 1,
            'http_headers': DDL_HEADERS,
        }

    def _wait_until_ready(self, ddl, label, video_id):
        """The download endpoint builds the MKV on demand and reports progress over SSE.
        Read it until it says ready or failed."""
        url = f"{ddl['base']}/download/{ddl['file_id']}/progress?token={ddl['token']}"
        deadline = time.monotonic() + _PROGRESS_MAX_WAIT
        best_percent = 0
        for attempt in range(1, _PROGRESS_ATTEMPTS + 1):
            if time.monotonic() >= deadline:
                break
            self.to_screen(f'{video_id}: Waiting for {label} file (attempt {attempt}/{_PROGRESS_ATTEMPTS})')
            response = self._request_webpage(
                Request(url, headers=DDL_HEADERS, extensions={'timeout': _PROGRESS_SOCKET_TIMEOUT}),
                video_id, note=False)
            try:
                with response:
                    stall_at = time.monotonic() + _PROGRESS_STALL_TIMEOUT
                    while time.monotonic() < min(stall_at, deadline):
                        line = response.readline().decode('utf-8', 'replace')
                        if not line:
                            break
                        status = re.search(_PROGRESS_STATUS_RE, line)
                        if status and status.group(1) == 'ready':
                            return True
                        if status and status.group(1) == 'failed':
                            return False
                        # A cold MKV can take tens of seconds. Heartbeats alone don't count.
                        percent = re.search(_PROGRESS_PERCENT_RE, line)
                        if percent and float(percent.group(1)) > best_percent:
                            best_percent = float(percent.group(1))
                            stall_at = time.monotonic() + _PROGRESS_STALL_TIMEOUT
            except Exception as e:  # read timeout while the server is still building the file
                self.write_debug(f'{label}: progress read stopped: {e}')
        return False


class ReAnimePlaylistIE(ReAnimeBaseIE):
    IE_NAME = 'reanime:playlist'
    _VALID_URL = _HOST_RE + r'/(?:anime|watch)/(?P<id>[\w-]+)'
    _TESTS = [{
        'url': 'https://reanime.cz/anime/sousou-no-frieren',
        'only_matching': True,
    }, {
        'url': 'https://reanime.bz/watch/sousou-no-frieren',
        'only_matching': True,
    }]

    @classmethod
    def suitable(cls, url):
        return not ReAnimeIE.suitable(url) and super().suitable(url)

    def _real_extract(self, url):
        host, slug = self._match_valid_url(url).group('host', 'id')
        base = f'https://{host}'
        details = self._anime_details(base, slug)
        series = self._series_title(details)
        episodes = self._call_api(
            base, f'v1/anime/{slug}/episodes', f'{base}/anime/{slug}', slug,
            'Downloading episode list', query={'limit': 2000})

        def entries():
            numbers = traverse_obj(episodes, ('data', ..., 'episode_number', {float_or_none}))
            for number in sorted(set(numbers)):
                ep = episode_str(number)
                yield self.url_result(
                    f'{base}/watch/{slug}?ep={ep}', ReAnimeIE, f'{slug}-ep{ep}',
                    ' - '.join(filter(None, [series, f'Episode {ep}'])))

        return self.playlist_result(entries(), slug, series, details.get('description'))
