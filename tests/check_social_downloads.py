"""Exercise social downloads and gallery playback with locally generated media."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from yt_dlp import YoutubeDL
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import ExtractorError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class QuietServer(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def wait_for_task(client, task_id):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        task = next(task for task in client.get('/api/downloads').json['downloads'] if task['id'] == task_id)
        if task['status'] in {'Completado', 'Error', 'Cancelado'} and task_id not in app.download_manager.running_tasks:
            return task
        time.sleep(.05)
    raise AssertionError(f'Download did not finish: {task_id}')


with tempfile.TemporaryDirectory(prefix='videoflow-social-') as directory:
    root = Path(directory).resolve()
    os.environ['VIDEOFLOW_DATA_DIR'] = str(root / 'data')
    import app

    client = app.app.test_client()
    page = client.get('/').get_data(as_text=True)
    assert all(f'data-source="{site}"' in page for site in ('reddit', 'instagram', 'x', 'twitch'))
    assert 'id="page-gallery"' in page
    assert app.source_for_url('https://redd.it/fixture') == 'Reddit'
    assert app.source_for_url('https://v.redd.it/fixture/HLSPlaylist.m3u8') == 'Reddit'
    assert app.source_for_url('https://www.instagram.com/reel/fixture/') == 'Instagram'
    assert app.source_for_url('https://twitter.com/user/status/123') == 'X'
    assert app.source_for_url('https://www.twitch.tv/user/clip/Example') == 'Twitch'
    for url in ('https://reddit.com.example.org/', 'https://instagram.com@elsewhere.test/',
                'ftp://instagram.com/reel/fixture/', 'https://user@instagram.com/reel/fixture/',
                'https://www.twitch.tv/videos/123', 'https://www.twitch.tv/user',
                'https://clips.twitch.tv.example.org/Clip', 'https://x.com.example.org/user/status/123'):
        assert client.post('/api/analyze', json={'url':url}).status_code == 400

    for name, has_audio in (('silent.mp4', False), ('with-audio.mp4', True)):
        command = [app.find_tool('ffmpeg'), '-v', 'error', '-f', 'lavfi',
                   '-i', 'color=c=black:s=256x454:r=10:d=1']
        if has_audio:
            command += ['-f', 'lavfi', '-i', 'sine=frequency=220:duration=1']
        subprocess.run([*command, '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(root / name)], check=True)

    # An MP4 extension can still contain VP9 and Opus, with variable frame timing.
    for fixture_format in ('mp4', 'webm'):
        subprocess.run([app.find_tool('ffmpeg'), '-v', 'error', '-f', 'lavfi',
                        '-i', 'testsrc2=size=256x454:rate=24:duration=1',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
                        '-vf', 'select=not(eq(mod(n\\,5)\\,2))', '-fps_mode', 'vfr',
                        '-c:v', 'libvpx-vp9', '-c:a', 'libopus', str(root / f'vp9-opus.{fixture_format}')], check=True)
    (root / 'example.es.srt').write_text('1\n00:00:00,100 --> 00:00:00,800\nVideoFlow\n', encoding='utf-8')

    with ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietServer, directory=directory)) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base_url = f'http://127.0.0.1:{server.server_port}'
        reddit = 'https://www.reddit.com/r/example/comments/fixture/'
        reel = 'https://www.instagram.com/reel/fixture/'
        post = 'https://x.com/user/status/123'
        clip = 'https://clips.twitch.tv/Example'
        protected = 'https://www.reddit.com/comments/protected/'
        photo = 'https://www.instagram.com/p/still/'
        calls = []

        class FixtureIE(InfoExtractor):
            _VALID_URL = r'https://(?:www\.(?:reddit\.com|instagram\.com)|x\.com|clips\.twitch\.tv)/.+'

            def _real_extract(self, url):
                if url == protected:
                    self.raise_login_required('Account authentication is required')
                if url == photo:
                    self.raise_no_formats('There is no video in this post', expected=True)
                source = app.source_for_url(url)
                audio = source != 'Reddit'
                incompatible = source in {'Instagram', 'X'}
                ext = 'webm' if source == 'X' else 'mp4'
                name = f'vp9-opus.{ext}' if incompatible else 'with-audio.mp4' if audio else 'silent.mp4'
                info = {
                    'id':'first', 'title':f'{source} fixture', 'duration':1,
                    'formats':[{'url':base_url + '/' + name, 'width':256, 'height':454,
                                'format_id':'original', 'ext':ext, 'vcodec':'vp9' if incompatible else 'h264',
                                'acodec':'opus' if incompatible else 'aac' if audio else 'none'}],
                    'subtitles': {'es': [{'url':base_url + '/example.es.srt', 'ext':'srt'}]},
                }
                return (self.playlist_result([info, dict(info, id='second')], 'carousel')
                        if source in {'Instagram', 'X'} else info)

        def fixture_downloader(options):
            options = options.copy()
            calls.append(dict(options))
            options.pop('cookiesfrombrowser', None)
            downloader = YoutubeDL(options, auto_init=False)
            downloader.add_info_extractor(FixtureIE())
            return downloader

        with patch.object(app.yt_dlp, 'YoutubeDL', side_effect=fixture_downloader):
            rejected = client.post('/api/analyze', json={'url':protected})
            assert rejected.status_code == 422 and 'limitó el acceso' in rejected.json['error']
            rejected = client.post('/api/analyze', json={'url':photo})
            assert rejected.status_code == 422 and 'no contiene un video' in rejected.json['error']

            folders = {key: str(root / key) for key in ('reddit', 'instagram', 'x', 'twitch')}
            assert client.put('/api/settings', json={'platform_folders':folders}).status_code == 200
            sources = ((reddit, 'Reddit', ''), (reel, 'Instagram', 'firefox'), (post, 'X', ''), (clip, 'Twitch', ''))
            for link, source, browser in sources:
                response = client.post('/api/analyze', json={'url':link, 'browser':browser})
                assert response.status_code == 200, response.json
                video = response.json['video']
                assert video['source'] == source and video['id'] == 'first' and video['url'] == link
                assert video['video_options'][0]['value'] == '454'
                options = {
                    'url':video['url'], 'original_url':link, 'browser':video['browser'], 'video_id':video['id'],
                    'title':video['title'], 'quality':'454', 'format':'mp4', 'mode':'video_audio',
                    'folder':folders[source.lower()],
                }
                if source == 'Instagram':
                    options['advanced'] = {'subtitles': 'embed', 'language':'es'}
                if source == 'X':
                    options['save_path'] = str(root / 'x' / 'elegido.mp4')
                response = client.post('/api/downloads', json=options)
                assert response.status_code == 201, response.json
                task = wait_for_task(client, response.json['download']['id'])
                assert task['status'] == 'Completado', task
                streams = subprocess.run([app.find_tool('ffprobe'), '-v', 'error', '-show_streams',
                                          '-show_format', '-of', 'json', task['final_path']], capture_output=True, check=True)
                output = json.loads(streams.stdout)
                by_type = {row['codec_type']: row for row in output['streams']}
                expected = {'video'} if source == 'Reddit' else {'audio','video'}
                if source == 'Instagram':
                    expected.add('subtitle')
                    assert by_type['subtitle']['codec_name'] == 'mov_text'
                assert set(by_type) == expected
                assert 'mp4' in output['format']['format_name'].split(',')
                assert by_type['video']['codec_name'] == 'h264' and by_type['video']['pix_fmt'] == 'yuv420p'
                if 'audio' in by_type:
                    assert by_type['audio']['codec_name'] == 'aac' and by_type['audio']['sample_rate'] == '48000'
                if source in {'Instagram', 'X'}:
                    frames = subprocess.check_output([app.find_tool('ffprobe'), '-v', 'error', '-select_streams', 'v:0',
                                                      '-show_entries', 'frame=best_effort_timestamp', '-of', 'json', task['final_path']])
                    stamps = [frame['best_effort_timestamp'] for frame in json.loads(frames)['frames']]
                    intervals = [end - start for start, end in zip(stamps, stamps[1:])]
                    assert len(intervals) > 5 and max(intervals) - min(intervals) <= 1, intervals
                if source == 'X':
                    assert Path(task['final_path']) == Path(options['save_path'])
                    assert not list(Path(task['folder']).glob('*.webm'))
                assert len(list(Path(task['folder']).glob('*.mp4'))) == 1

            response = client.post('/api/downloads', json={
                'url':clip, 'quality':'0', 'format':'mkv', 'folder':folders['twitch'],
            })
            mkv = wait_for_task(client, response.json['download']['id'])
            assert mkv['status'] == 'Completado', mkv

            response = client.post('/api/downloads', json={
                'url':protected, 'quality':'0', 'format':'mp4', 'folder':folders['reddit'],
            })
            task_id = response.json['download']['id']
            assert wait_for_task(client, task_id)['can_retry']
            assert client.post(f'/api/downloads/{task_id}/retry', json={}).status_code == 200
            assert wait_for_task(client, task_id)['status'] == 'Error'

        assert all(call['playlist_items'] == '1' for call in calls)
        assert len([call for call in calls if call.get('cookiesfrombrowser') == ('firefox',)]) == 2
        assert all(call.get('cookiesfrombrowser') is None for call in calls if call.get('cookiesfrombrowser') != ('firefox',))
        assert {record['source'] for record in client.get('/api/history').json['history']} == {source for _, source, _ in sources}
        gallery = client.get('/api/gallery').json['videos']
        assert {entry['platform'] for entry in gallery} == set(folders)
        twitch, twitch_mp4 = [entry for entry in gallery if entry['platform'] == 'twitch']
        assert twitch['title'] == 'Twitch fixture'
        with client.get(f"/api/gallery/{twitch['id']}/thumbnail") as response:
            assert response.status_code == 200 and response.get_data().startswith(b'\xff\xd8')
        for video in (twitch, twitch_mp4):
            response = client.post(f"/api/gallery/{video['id']}/play")
            assert response.status_code == 200 and response.json['name'] == video['title']
            with client.get(response.json['url'], headers={'Range': 'bytes=0-31'}) as playback:
                assert playback.status_code == 206 and b'ftyp' in playback.get_data()
        assert Path(mkv['final_path']).read_bytes().startswith(b'\x1a\x45\xdf\xa3')
        assert client.post('/api/gallery/9999/play', json={'path':str(root / 'with-audio.mp4')}).status_code == 404
        assert client.delete('/api/history').status_code == 200
        assert client.get('/api/gallery').json['videos'] == gallery
        settings = app.SettingsStore(app.settings_store.path).load()
        assert all(settings['platform_folders'][key] == path for key, path in folders.items())
        server.shutdown()

print('OK: Reddit, Instagram, X y Twitch, destinos, historial, reintento y reproducción desde la galería.')
