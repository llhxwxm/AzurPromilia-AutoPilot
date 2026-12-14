"""镜像源候选与探测逻辑自检：不联网，全部用桩替换网络调用。"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from skibo import github_update, github_mirrors
from skibo.github_mirrors import candidate_urls, mirror_url, probe_domains
from skibo.github_update import UpdateDownloader

OFFICIAL = ('https://github.com/xeKapw/AzurPromilia-AutoPilot/releases/download/'
            'v0.3.0-89/AzurPromilia-AutoPilot-v0.3.0-89.zip')


class MirrorUrlTests(unittest.TestCase):
    def test_two_forms(self):
        self.assertEqual(mirror_url('gh.noki.icu', OFFICIAL, 'A'), 'https://gh.noki.icu/' + OFFICIAL)
        self.assertEqual(mirror_url('github.chenc.dev', OFFICIAL, 'B'),
                         'https://github.chenc.dev/' + OFFICIAL.split('://', 1)[1])
        self.assertEqual(mirror_url('gh.noki.icu', OFFICIAL), 'https://gh.noki.icu/' + OFFICIAL)

    def test_rejects_bad_input(self):
        for bad in ('', 'a/b', 'host:443'):
            with self.assertRaises(ValueError):
                mirror_url(bad, OFFICIAL)
        with self.assertRaises(ValueError):
            mirror_url('gh.noki.icu', 'not-a-url')

    def test_candidates_keep_official_last(self):
        rows = candidate_urls(OFFICIAL)
        self.assertEqual(rows[-1], (OFFICIAL, 'github'))
        self.assertGreater(len(rows), 2)
        self.assertTrue(all(label != 'github' for _, label in rows[:-1]))
        self.assertTrue(all(url.startswith('https://') for url, _ in rows))

    def test_table_is_sorted_by_speed(self):
        speeds = [row[2] for row in github_mirrors.MIRRORS]
        self.assertEqual(speeds, sorted(speeds, reverse=True))
        self.assertEqual(len({row[0] for row in github_mirrors.MIRRORS}), len(github_mirrors.MIRRORS))


class ProbeTests(unittest.TestCase):
    def test_filters_and_sorts(self):
        fake = {
            'slow.example': {'domain': 'slow.example', 'ok': True, 'response_ms': 900.0},
            'fast.example': {'domain': 'fast.example', 'ok': True, 'response_ms': 100.0},
            'dead.example': {'domain': 'dead.example', 'ok': False, 'response_ms': None},
        }
        with mock.patch.object(github_mirrors, '_probe_one', side_effect=lambda d, *a, **k: fake[d]):
            ranked = probe_domains(['slow.example', 'dead.example', 'fast.example'])
        self.assertEqual([r['domain'] for r in ranked], ['fast.example', 'slow.example'])


class CancelAndCredentialTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.downloader = UpdateDownloader(Path(temporary.name))

    def test_cancel_before_download_short_circuits(self):
        self.downloader._cancel.set()
        with mock.patch.object(github_update, 'probe_domains') as probe:
            self.downloader._run(OFFICIAL, 'a.zip', 'a' * 64)
        self.assertEqual(self.downloader.status()['status'], 'cancelled')
        probe.assert_not_called()

    def test_cancel_during_speed_probe_is_propagated(self):
        rows = [(f'https://m{i}.example/x', f'm{i}.example') for i in range(2)] + [(OFFICIAL, 'github')]
        with mock.patch.object(self.downloader, '_measure_speed', side_effect=InterruptedError('已取消下载')):
            with self.assertRaises(InterruptedError):
                self.downloader._order_by_speed(rows)

    def test_mirror_requests_carry_no_credentials(self):
        captured = []

        class _FakeResponse:
            def __init__(self, req):
                self._req = req

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def geturl(self):
                return self._req.full_url

            def read(self, size=-1):
                return b'x' * (size if size and size > 0 else 1024)

        def fake_urlopen(req, timeout=None):
            captured.append(req)
            return _FakeResponse(req)

        url = mirror_url('gh.noki.icu', OFFICIAL)
        with mock.patch.object(github_update, 'urlopen', fake_urlopen):
            speed = self.downloader._measure_speed(url, 'gh.noki.icu')
        self.assertGreater(speed, 0)
        headers = {key.lower(): value for key, value in captured[0].header_items()}
        self.assertNotIn('authorization', headers)
        self.assertNotIn('cookie', headers)
        self.assertEqual(headers.get('range'), f'bytes=0-{github_update.SPEED_PROBE_BYTES - 1}')


class DownloaderCandidateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.downloader = UpdateDownloader(Path(temporary.name))

    def test_mirrors_first_with_sha(self):
        alive = [{'domain': row[0], 'ok': True, 'response_ms': 100.0}
                 for row in github_mirrors.MIRRORS[:3]]
        with mock.patch.object(github_update, 'probe_domains', return_value=alive) as probe:
            rows = self.downloader._download_candidates(OFFICIAL, 'a' * 64)
        self.assertEqual(rows[-1], (OFFICIAL, 'github'))
        self.assertEqual([label for _, label in rows[:-1]], [r['domain'] for r in alive])
        self.assertLessEqual(len(rows) - 1, github_update.MIRROR_PROBE_LIMIT)
        self.assertEqual(len(probe.call_args.args[0]), github_update.MIRROR_PROBE_LIMIT)

    def test_dead_mirrors_fall_back_to_official(self):
        with mock.patch.object(github_update, 'probe_domains', return_value=[]):
            rows = self.downloader._download_candidates(OFFICIAL, 'a' * 64)
        self.assertEqual(rows, [(OFFICIAL, 'github')])

    def test_probe_failure_falls_back_to_official(self):
        with mock.patch.object(github_update, 'probe_domains', side_effect=RuntimeError('boom')):
            rows = self.downloader._download_candidates(OFFICIAL, 'a' * 64)
        self.assertEqual(rows, [(OFFICIAL, 'github')])

    def test_probe_result_is_cached(self):
        with mock.patch.object(github_update, 'probe_domains', return_value=[]) as probe:
            self.downloader._download_candidates(OFFICIAL, 'a' * 64)
            self.downloader._download_candidates(OFFICIAL, 'a' * 64)
        self.assertEqual(probe.call_count, 1)

    def test_official_only_without_sha(self):
        self.assertEqual(self.downloader._download_candidates(OFFICIAL, ''), [(OFFICIAL, 'github')])

    def test_env_switch_disables_mirrors(self):
        with mock.patch.dict(os.environ, {'APAP_DISABLE_MIRRORS': '1'}):
            rows = self.downloader._download_candidates(OFFICIAL, 'a' * 64)
        self.assertEqual(rows, [(OFFICIAL, 'github')])

    def test_speed_order_prefers_fastest_and_keeps_official(self):
        rows = [(f'https://m{i}.example/x', f'm{i}.example') for i in range(4)] + [(OFFICIAL, 'github')]
        speeds = {'m0.example': 100.0, 'm1.example': 900.0, 'm2.example': 0.0, 'm3.example': 300.0,
                  'github': 500.0}
        with mock.patch.object(self.downloader, '_measure_speed', create=True,
                               side_effect=lambda url, label: speeds[label]):
            ordered = self.downloader._order_by_speed(rows)
        self.assertEqual([label for _, label in ordered],
                         ['m1.example', 'github', 'm3.example', 'm0.example', 'm2.example'])
        self.assertIn((OFFICIAL, 'github'), ordered)

    def test_redirect_validation(self):
        self.downloader._validate_response_url('https://gh.noki.icu/https://github.com/x/y', 'gh.noki.icu')
        with self.assertRaises(ValueError):
            self.downloader._validate_response_url('https://evil.example/x', 'gh.noki.icu')
        with self.assertRaises(ValueError):
            self.downloader._validate_response_url('http://gh.noki.icu/x', 'gh.noki.icu')


if __name__ == '__main__':
    unittest.main()
