import io
import unittest
from unittest.mock import Mock, patch

from yt_dlp import YoutubeDL
from yt_dlp.networking.exceptions import TransportError

from yt_dlp_plugins.extractor.reanime import ReAnimeIE


class ReAnimeTest(unittest.TestCase):
    def test_active_build_outlasts_initial_wait(self):
        ie = ReAnimeIE(YoutubeDL({'quiet': True, 'no_warnings': True}))
        ddl = {'base': 'https://fetch11.flixcloud.cc', 'file_id': 'episode', 'token': 'test'}

        class Progress(io.BytesIO):
            def readline(self):
                now.return_value += 1
                return super().readline()

        events = b''.join(
            f'data: {{"status":"building","percent":{percent}}}\n'.encode()
            for percent in range(0, 100, 5))
        ie._request_webpage = Mock(return_value=Progress(events + b'data: {"status":"ready"}\n'))

        with patch('time.monotonic', return_value=0) as now:
            self.assertTrue(ie._wait_until_ready(ddl, 'H-SUB', 'ep20'))
        ie._request_webpage.assert_called_once()

    def test_unreachable_host_is_tried_once_before_sub_fallback(self):
        servers = [
            {'serverName': name, 'dataType': lang, 'hardsub': name == 'H-SUB',
             'dataLink': f'https://flixcloud.cc/e/{name}/{lang}'}
            for name, lang in [('HD-1', 'dub'), ('HD-1', 'sub'), ('HD-2', 'sub'), ('H-SUB', 'sub')]
        ]
        ie = ReAnimeIE(YoutubeDL({'quiet': True, 'no_warnings': True}))
        ie._anime_details = Mock(return_value={'anilist_id': 1})
        ie._call_api = Mock(return_value={'success': True, 'servers': servers})
        ie._episode_entry = Mock(return_value=None)
        ie._probe_duration = Mock(return_value=1200)
        ie._extract_subtitles = Mock(return_value={})

        def metadata(url, *args, **kwargs):
            host = 'fetch11' if 'H-SUB' in url else 'fetch8'
            return f'https://{host}.flixcloud.cc 00000000-0000-0000-0000-000000000001 eyJtest.test.test'

        def progress(request):
            if 'fetch8.' in request.url:
                raise TransportError('Read timed out')
            return io.BytesIO(b'data: {"status":"ready"}\n')

        ie._download_webpage = Mock(side_effect=metadata)
        ie._downloader.urlopen = Mock(side_effect=progress)
        result = ie._real_extract('https://reanime.cz/watch/show?ep=19&lang=sub&server=HD-2')

        self.assertIn('/HD-2/sub/', ie._download_webpage.call_args_list[0].args[0])
        self.assertEqual(ie._downloader.urlopen.call_count, 2)
        self.assertEqual([f['format_id'] for f in result['formats']], ['h-sub-hardsub'])
