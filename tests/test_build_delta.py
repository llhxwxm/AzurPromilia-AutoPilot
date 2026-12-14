"""apap-delta-v1 增量包构建与重建自检：离线、合成夹具、不依赖 bsdiff4。"""
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from tools.build_delta import DeltaError, build, is_protected, inspect, safe_rel, verify

try:  # bsdiff4 是可选依赖；缺失时跳过补丁路径的用例
    import bsdiff4  # noqa: F401
    HAS_BSDIFF = True
except ImportError:  # pragma: no cover - 取决于运行环境
    HAS_BSDIFF = False


def write_zip(path, root, files):
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files.items():
            zf.writestr(f'{root}/{rel}' if root else rel, data)


class BuildDeltaTests(unittest.TestCase):
    BASE_FILES = {
        '_internal/keep.dll': b'keep-bytes-0123456789',
        '_internal/change.pyd': b'old-change-payload' * 40,
        '_internal/moved.js': b'moved-content',
        '_internal/gone.txt': b'delete-me',
        'APAP-实机.exe': b'exe-v1' * 500,
    }
    TARGET_FILES = {
        '_internal/keep.dll': b'keep-bytes-0123456789',
        '_internal/change.pyd': b'new-change-payload' * 40,
        '_internal/renamed.js': b'moved-content',
        'APAP-实机.exe': b'exe-v2' * 500,
        '_internal/new.bin': b'brand-new-file',
    }

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.base_zip = self.root / 'base.zip'
        self.target_zip = self.root / 'target.zip'
        self.bundle = self.root / 'delta.zip'
        self.base_tree = self.root / 'base-tree'
        self.out_dir = self.root / 'out'
        write_zip(self.base_zip, 'App-v1', self.BASE_FILES)
        write_zip(self.target_zip, 'App', self.TARGET_FILES)
        for rel, data in self.BASE_FILES.items():
            path = self.base_tree / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def build(self, **kwargs):
        return build(self.base_zip, self.target_zip, self.bundle, **kwargs)

    def manifest(self):
        with zipfile.ZipFile(self.bundle) as bundle:
            return json.loads(bundle.read('apap-delta-v1.json').decode('utf-8'))

    def ops(self):
        return {row['path']: row for row in self.manifest()['ops']}

    def test_ops_cover_every_case(self):
        self.build(differ_mode='store')
        rows = self.ops()
        self.assertEqual(rows['_internal/keep.dll']['op'], 'copy_self')
        self.assertEqual(rows['_internal/renamed.js']['op'], 'copy_from')
        self.assertEqual(rows['_internal/renamed.js']['base_path'], '_internal/moved.js')
        self.assertEqual(rows['_internal/gone.txt']['op'], 'delete')
        # 改名后旧路径也必须是 delete，否则安装目录会留下陈旧文件。
        self.assertEqual(rows['_internal/moved.js']['op'], 'delete')
        self.assertEqual(rows['_internal/new.bin']['op'], 'add')
        self.assertEqual(rows['_internal/change.pyd']['op'], 'add')
        self.assertEqual(self.manifest()['file_count'], 5)
        self.assertEqual(self.manifest()['delete_count'], 2)
        self.assertEqual(inspect(self.bundle)['counts']['delete'], 2)

    def test_roots_are_normalised(self):
        self.build(differ_mode='store')
        manifest = self.manifest()
        self.assertEqual(manifest['base_root'], 'App-v1')
        self.assertEqual(manifest['target_root'], 'App')
        self.assertNotIn('App/', manifest['ops'][0]['path'])

    def test_rebuild_is_byte_identical(self):
        self.build(differ_mode='store')
        report = verify(self.bundle, self.base_tree, self.out_dir)
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['rebuilt'], 5)
        for rel, data in self.TARGET_FILES.items():
            self.assertEqual((self.out_dir / rel).read_bytes(), data, rel)

    def test_verify_reports_tampered_base(self):
        self.build(differ_mode='store')
        (self.base_tree / '_internal/keep.dll').write_bytes(b'keep-bytes-0123456788')
        report = verify(self.bundle, self.base_tree, self.out_dir)
        self.assertFalse(report['ok'])
        self.assertEqual(report['mismatched'][0]['reason'], 'base_mismatch')

    @unittest.skipUnless(HAS_BSDIFF, '未安装 bsdiff4')
    def test_bsdiff_patch_roundtrip(self):
        summary = self.build(differ_mode='bsdiff4')
        self.assertEqual(summary['differ'], 'bsdiff4')
        rows = self.ops()
        self.assertEqual(rows['_internal/change.pyd']['op'], 'patch')
        self.assertEqual(rows['_internal/change.pyd']['method'], 'bsdiff4')
        self.assertLess(rows['_internal/change.pyd']['payload_size'], rows['_internal/change.pyd']['size'])
        report = verify(self.bundle, self.base_tree, self.out_dir)
        self.assertTrue(report['ok'], report)

    def test_rejects_path_traversal(self):
        bad = self.root / 'bad.zip'
        write_zip(bad, 'App', {'../evil.txt': b'x'})
        with self.assertRaises(DeltaError):
            build(self.base_zip, bad, self.root / 'bad-delta.zip', differ_mode='store')

    def test_rejects_case_collision(self):
        bad = self.root / 'case.zip'
        write_zip(bad, 'App', {'a/B.txt': b'1', 'a/b.txt': b'2'})
        with self.assertRaises(DeltaError):
            build(self.base_zip, bad, self.root / 'case-delta.zip', differ_mode='store')

    def test_rejects_user_data_path(self):
        bad = self.root / 'user.zip'
        write_zip(bad, 'App', {'config.json': b'{}'})
        with self.assertRaises(DeltaError):
            build(self.base_zip, bad, self.root / 'user-delta.zip', differ_mode='store')
        self.assertTrue(is_protected('logs/run.log'))
        self.assertTrue(is_protected('assets/map/felis.png'))

    def test_rejects_duplicate_manifest_paths(self):
        manifest = {'bundle': 'apap-delta-v1', 'schema': 1, 'ops': [
            {'path': 'A.bin', 'op': 'delete', 'size': 1},
            {'path': 'a.bin', 'op': 'delete', 'size': 1},
        ]}
        crafted = self.root / 'crafted.zip'
        with zipfile.ZipFile(crafted, 'w') as bundle:
            bundle.writestr('apap-delta-v1.json', json.dumps(manifest))
        with self.assertRaises(DeltaError):
            verify(crafted, self.base_tree, self.out_dir)

    def test_recommend_full_when_ratio_is_bad(self):
        summary = self.build(differ_mode='store', max_ratio=0.01)
        self.assertTrue(summary['recommend_full'])
        self.assertGreater(summary['ratio'], 0.01)

    def test_safe_rel_and_bundle_id(self):
        self.assertEqual(str(safe_rel('_internal/a/b.dll')), '_internal/a/b.dll')
        for value in ('../a', '/abs', 'C:/x', 'a\\b', 'a.txt:stream', 'CON', 'a/./b', 'a '):
            with self.assertRaises(DeltaError, msg=value):
                safe_rel(value)


if __name__ == '__main__':
    unittest.main()
