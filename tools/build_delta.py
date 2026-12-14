"""构建与校验 apap-delta-v1 增量更新包（参考实现）。

只依赖标准库；`bsdiff4` 可用时用它生成二进制补丁，否则退化为整文件载荷，
两种模式都能重建出逐字节一致的目标树。本脚本离线工作：不联网，不写安装目录，
只读 Release ZIP 与解压后的基线目录，只写本次显式指定的输出路径。

用法::

    python tools/build_delta.py build  --base BASE.zip --target TARGET.zip --out delta.zip
    python tools/build_delta.py verify --bundle delta.zip --base-dir BASETREE --out-dir STAGING
    python tools/build_delta.py inspect --bundle delta.zip

安全边界（与 skibo/github_update.py 的现有约束一致）：
- 所有路径按 POSIX 相对路径逐段校验，拒绝 `..`、盘符、`:`、保留设备名、尾随点/空格；
- 拒绝大小写折叠后重复的路径，避免 Windows 上互相覆盖；
- 构建与安装都拒绝触碰用户数据目录与用户配置文件（robocopy 的 /XD、/XF 同集）；
- 载荷在写入前校验 SHA-256，重建结果再按 manifest 校验 SHA-256，任一不符即失败。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import zipfile
import zlib

BUNDLE_ID = 'apap-delta-v1'
SCHEMA = 1
MANIFEST_NAME = 'apap-delta-v1.json'
PAYLOAD_DIR = 'payloads'

MAX_FILES = 20000
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_MEMBER_BYTES = 1 << 30
MAX_TOTAL_BYTES = 8 << 30

# 与 skibo/github_update.py 更新助手里的 robocopy /XD、/XF 保持同一集合。
EXCLUDED_DIRS = frozenset({
    'downloads', 'logs', 'runs', 'recordings', 'desktop-profile', 'resource_setup',
    'user_data', 'exports', 'configs', 'checkpoints',
})
EXCLUDED_NAMES = frozenset({
    'config.json', 'user_config.json', 'sprout_valley.png', 'felis.png', 'patrol_routes.json',
    'daily_patrol.json', 'persistent_scan_trail.json', 'discovery_reviews.json',
    'egg_vanished.json', 'gather_config.json', 'gather_records.json', 'tp_observations.json',
})

_RESERVED_NAMES = frozenset(
    {f'COM{i}' for i in range(1, 10)} | {f'LPT{i}' for i in range(1, 10)}
    | {'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$'}
)
_BAD_CHARS = re.compile(r'[\x00-\x1f<>:"|?*\\]')

OPS = ('copy_self', 'copy_from', 'patch', 'add', 'delete')


class DeltaError(ValueError):
    """增量包不合法或无法安全重建。"""


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def crc32_bytes(raw: bytes) -> int:
    return zlib.crc32(raw) & 0xFFFFFFFF


def safe_rel(value: str) -> PurePosixPath:
    """校验并返回 POSIX 相对路径；任何可能逃出目标目录的写法都拒绝。"""
    if not isinstance(value, str) or not value:
        raise DeltaError(f'非法路径: {value!r}')
    if value.startswith('/') or value.startswith('//'):
        raise DeltaError(f'拒绝绝对路径: {value!r}')
    if '\\' in value:
        raise DeltaError(f'拒绝反斜杠路径: {value!r}')
    pure = PurePosixPath(value)
    if pure.is_absolute() or pure.anchor:
        raise DeltaError(f'拒绝绝对路径: {value!r}')
    # 用原始字符串切段校验：PurePosixPath 会把 "." 归一化掉，不能依赖它把关。
    for part in value.split('/'):
        if part in ('', '.', '..'):
            raise DeltaError(f'拒绝相对跳转段: {value!r}')
        if _BAD_CHARS.search(part):
            raise DeltaError(f'路径段含非法字符: {value!r}')
        if part != part.rstrip('. '):
            raise DeltaError(f'路径段以点或空格结尾: {value!r}')
        if part.split('.', 1)[0].upper() in _RESERVED_NAMES:
            raise DeltaError(f'保留设备名: {value!r}')
        if len(part) > 200:
            raise DeltaError(f'路径段过长: {value!r}')
    if len(value) > 900:
        raise DeltaError(f'路径过长: {value!r}')
    return pure


def is_protected(rel: str) -> bool:
    """用户数据与大地图文件永不参与增量更新。"""
    parts = PurePosixPath(rel).parts
    if not parts:
        return True
    return parts[0] in EXCLUDED_DIRS or parts[-1] in EXCLUDED_NAMES


def normalise_root(infos) -> tuple[str, dict[str, zipfile.ZipInfo]]:
    """剥掉 ZIP 唯一的顶层目录，返回 (root, {相对路径: ZipInfo})。"""
    files = [i for i in infos if not i.filename.endswith('/')]
    if not files:
        raise DeltaError('压缩包内没有任何文件')
    heads = {i.filename.split('/', 1)[0] for i in files}
    rooted = all('/' in i.filename for i in files)
    root = heads.pop() if rooted and len(heads) == 1 else ''
    table: dict[str, zipfile.ZipInfo] = {}
    folded: dict[str, str] = {}
    for info in files:
        name = info.filename
        rel = name[len(root) + 1:] if root and name.startswith(root + '/') else name
        safe_rel(rel)
        key = rel.casefold()
        if key in folded:
            raise DeltaError(f'大小写折叠后重复的路径: {rel!r} 与 {folded[key]!r}')
        folded[key] = rel
        if info.file_size > MAX_MEMBER_BYTES:
            raise DeltaError(f'单个文件过大: {rel} ({info.file_size} 字节)')
        table[rel] = info
    if len(table) > MAX_FILES:
        raise DeltaError(f'文件数超出上限: {len(table)} > {MAX_FILES}')
    total = sum(i.file_size for i in table.values())
    if total > MAX_TOTAL_BYTES:
        raise DeltaError(f'解压总量超出上限: {total} 字节')
    return root, table


def _read_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    if info.file_size > MAX_MEMBER_BYTES:
        raise DeltaError(f'拒绝读取超大成员: {info.filename}')
    raw = zf.read(info)
    if len(raw) != info.file_size:
        raise DeltaError(f'成员长度与中央目录不符: {info.filename}')
    return raw


def _pack_payload(raw: bytes) -> tuple[bytes, bool]:
    """能压小就压，压不动就原样存；返回 (载荷字节, 是否压缩)。"""
    if not raw:
        return b'', False
    packed = zlib.compress(raw, 9)
    if len(packed) < len(raw) * 0.98:
        return packed, True
    return raw, False


def _unpack_payload(raw: bytes, compressed: bool, expected_size: int) -> bytes:
    data = raw
    if compressed:
        try:
            data = zlib.decompress(raw)
        except zlib.error as exc:
            raise DeltaError(f'载荷解压失败: {exc}') from exc
    if expected_size >= 0 and len(data) != expected_size:
        raise DeltaError(f'载荷长度不符: {len(data)} != {expected_size}')
    return data


class StoreDiffer:
    """无 bsdiff4 时的退化策略：整文件载荷，仍然逐字节可重建。"""

    name = 'store'

    def diff(self, base: bytes, new: bytes) -> bytes:
        return new

    def patch(self, base: bytes, payload: bytes) -> bytes:
        return payload


class Bsdiff4Differ:
    name = 'bsdiff4'

    def __init__(self) -> None:
        try:
            import bsdiff4  # noqa: PLC0415 - 可选依赖，按需加载
        except ImportError as exc:  # pragma: no cover - 取决于运行环境
            raise DeltaError('当前环境缺少 bsdiff4，请先安装或改用 --differ store') from exc
        self._bsdiff4 = bsdiff4

    def diff(self, base: bytes, new: bytes) -> bytes:
        return self._bsdiff4.diff(base, new)

    def patch(self, base: bytes, payload: bytes) -> bytes:
        return self._bsdiff4.patch(base, payload)


def make_differ(mode: str):
    if mode == 'store':
        return StoreDiffer()
    if mode == 'bsdiff4':
        return Bsdiff4Differ()
    if mode == 'auto':
        try:
            return Bsdiff4Differ()
        except DeltaError:
            return StoreDiffer()
    raise DeltaError(f'未知的 differ 模式: {mode!r}')


def _patcher_for(method: str):
    if method == 'bsdiff4':
        return Bsdiff4Differ()
    if method == 'store':
        return StoreDiffer()
    raise DeltaError(f'未知的载荷方法: {method!r}')


def build(base_zip: Path, target_zip: Path, out_zip: Path, *, base_version: str = '',
          target_version: str = '', differ_mode: str = 'auto', max_ratio: float = 0.8) -> dict:
    """生成增量包：只对新增与改动文件产生载荷，其余靠 copy_self/copy_from 复用。"""
    differ = make_differ(differ_mode)
    with zipfile.ZipFile(base_zip) as base_fh, zipfile.ZipFile(target_zip) as target_fh:
        base_root, base_table = normalise_root(base_fh.infolist())
        target_root, target_table = normalise_root(target_fh.infolist())
        base_by_content: dict[tuple[int, int], list[str]] = {}
        for rel, info in base_table.items():
            if is_protected(rel):
                continue
            base_by_content.setdefault((info.CRC, info.file_size), []).append(rel)
        for bucket in base_by_content.values():
            bucket.sort(key=lambda item: (len(item), item))
        ops: list[dict] = []
        payloads: list[tuple[str, bytes]] = []
        for index, rel in enumerate(sorted(target_table)):
            if is_protected(rel):
                raise DeltaError(f'目标包含用户数据路径，拒绝构建增量包: {rel}')
            info = target_table[rel]
            new_raw = None
            base_rel = ''
            op = ''
            method = 'store'
            if rel in base_table and (base_table[rel].CRC, base_table[rel].file_size) == (info.CRC, info.file_size):
                op = 'copy_self'
                base_rel = rel
            elif (info.CRC, info.file_size) in base_by_content:
                op = 'copy_from'
                base_rel = base_by_content[(info.CRC, info.file_size)][0]
            elif rel in base_table:
                if is_protected(rel):
                    raise DeltaError(f'基线包含用户数据路径，拒绝作为补丁源: {rel}')
                new_raw = _read_member(target_fh, info)
                old_raw = _read_member(base_fh, base_table[rel])
                delta = differ.diff(old_raw, new_raw)
                if differ.name == 'bsdiff4' and len(delta) < len(new_raw):
                    op, method, payload_raw = 'patch', 'bsdiff4', delta
                else:
                    op, method, payload_raw = 'add', 'store', new_raw
                base_rel = rel
            else:
                new_raw = _read_member(target_fh, info)
                op, method, payload_raw = 'add', 'store', new_raw
            if new_raw is None:
                new_raw = _read_member(target_fh, info)
            row = {'path': rel, 'size': info.file_size, 'sha256': sha256_bytes(new_raw), 'op': op}
            if op in ('copy_self', 'copy_from', 'patch'):
                row['base_path'] = base_rel
                row['base_size'] = base_table[base_rel].file_size
                row['base_crc32'] = base_table[base_rel].CRC & 0xFFFFFFFF
            if op in ('patch', 'add'):
                packed, compressed = _pack_payload(payload_raw)
                payload_name = f'{PAYLOAD_DIR}/{index:06d}.bin'
                payloads.append((payload_name, packed))
                row.update(method=method, payload=payload_name, payload_size=len(packed),
                           payload_sha256=sha256_bytes(packed), payload_compressed=compressed,
                           payload_raw_size=len(payload_raw))
            ops.append(row)
        deleted = sorted(rel for rel in base_table if rel not in target_table)
        for rel in deleted:
            if is_protected(rel):
                raise DeltaError(f'基线包含用户数据路径，拒绝生成删除操作: {rel}')
            ops.append({'path': rel, 'op': 'delete', 'size': base_table[rel].file_size})
        # sha256 已在上面的循环里随读取补齐，manifest 自洽、无需二次全量读。
    ops.sort(key=lambda row: (row['path'], row['op']))
    manifest = {
        'bundle': BUNDLE_ID,
        'schema': SCHEMA,
        'base_version': base_version,
        'target_version': target_version,
        'base_root': base_root,
        'target_root': target_root,
        'differ': differ.name,
        'file_count': sum(1 for row in ops if row['op'] != 'delete'),
        'delete_count': sum(1 for row in ops if row['op'] == 'delete'),
        'ops': ops,
    }
    body = json.dumps(manifest, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('utf-8')
    if len(body) > MAX_MANIFEST_BYTES:
        raise DeltaError(f'manifest 过大: {len(body)} 字节')
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        bundle.writestr(MANIFEST_NAME, body)
        for name, packed in payloads:
            bundle.writestr(zipfile.ZipInfo(name), packed, compress_type=zipfile.ZIP_STORED)
    bundle_bytes = out_zip.stat().st_size
    target_bytes = target_zip.stat().st_size
    counts = {op: sum(1 for row in ops if row['op'] == op) for op in OPS}
    summary = {
        'ok': True,
        'bundle': str(out_zip),
        'bundle_bytes': bundle_bytes,
        'target_zip_bytes': target_bytes,
        'ratio': round(bundle_bytes / target_bytes, 4) if target_bytes else 0.0,
        'recommend_full': bool(target_bytes and bundle_bytes > target_bytes * max_ratio),
        'differ': differ.name,
        'counts': counts,
        'files': manifest['file_count'],
        'manifest_bytes': len(body),
    }
    return summary


def _load_manifest(bundle: zipfile.ZipFile) -> dict:
    try:
        info = bundle.getinfo(MANIFEST_NAME)
    except KeyError as exc:
        raise DeltaError(f'增量包缺少 {MANIFEST_NAME}') from exc
    if info.file_size > MAX_MANIFEST_BYTES:
        raise DeltaError(f'manifest 过大: {info.file_size} 字节')
    try:
        manifest = json.loads(bundle.read(info).decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeltaError(f'manifest 解析失败: {exc}') from exc
    if not isinstance(manifest, dict) or manifest.get('bundle') != BUNDLE_ID or manifest.get('schema') != SCHEMA:
        raise DeltaError('manifest 版本或结构不受支持')
    ops = manifest.get('ops')
    if not isinstance(ops, list) or not ops:
        raise DeltaError('manifest 缺少操作列表')
    if len(ops) > MAX_FILES * 2:
        raise DeltaError('操作数量超出上限')
    seen: dict[str, str] = {}
    for row in ops:
        if not isinstance(row, dict):
            raise DeltaError('操作项必须是对象')
        op = row.get('op')
        if op not in OPS:
            raise DeltaError(f'未知操作: {op!r}')
        rel = safe_rel(row.get('path'))
        key = str(rel).casefold()
        if key in seen:
            raise DeltaError(f'重复路径: {rel}')
        seen[key] = op
        if op in ('copy_from', 'patch'):
            safe_rel(row.get('base_path'))
        if op in ('patch', 'add'):
            name = row.get('payload')
            if not isinstance(name, str) or not name.startswith(PAYLOAD_DIR + '/'):
                raise DeltaError(f'载荷路径非法: {name!r}')
            safe_rel(name)
            digest = row.get('payload_sha256')
            if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
                raise DeltaError(f'载荷摘要非法: {digest!r}')
        if op != 'delete':
            digest = row.get('sha256')
            if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
                raise DeltaError(f'目标摘要非法: {digest!r}')
    return manifest


def _member_by_path(bundle: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    return {info.filename: info for info in bundle.infolist() if not info.filename.endswith('/')}


def _int_field(row: dict, name: str, default: int = -1) -> int:
    """读取整数型字段；`0` 是合法值，不能被当成缺省。"""
    value = row.get(name, default)
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool):
        raise DeltaError(f'字段 {name} 不是整数: {value!r}')
    return value


def verify(bundle_zip: Path, base_dir: Path, out_dir: Path) -> dict:
    """按 manifest 重建全部目标文件并逐个校验；不触碰受保护路径。"""
    base_dir = Path(base_dir).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    rebuilt: list[str] = []
    skipped_protected: list[str] = []
    deleted: list[str] = []
    mismatched: list[dict] = []
    missing_base: list[str] = []
    with zipfile.ZipFile(bundle_zip) as bundle:
        manifest = _load_manifest(bundle)
        members = _member_by_path(bundle)
        for row in manifest['ops']:
            rel = str(safe_rel(row['path']))
            op = row['op']
            if op == 'delete':
                if is_protected(rel):
                    skipped_protected.append(rel)
                    continue
                target = base_dir / rel
                if target.is_file():
                    deleted.append(rel)
                continue
            if is_protected(rel):
                skipped_protected.append(rel)
                continue
            dest = out_dir / rel
            base_path = str(safe_rel(row.get('base_path'))) if op in ('copy_self', 'copy_from', 'patch') else ''
            if op in ('copy_self', 'copy_from', 'patch'):
                source = base_dir / base_path
                if not source.is_file():
                    missing_base.append(base_path)
                    continue
                source_raw = source.read_bytes()
                if op != 'patch':
                    expected_crc = _int_field(row, 'base_crc32', -1)
                    expected_base = _int_field(row, 'base_size', -1)
                    if expected_crc < 0 or expected_base < 0:
                        mismatched.append({'path': rel, 'reason': 'base_fields_missing'})
                        continue
                    if crc32_bytes(source_raw) != expected_crc or len(source_raw) != expected_base:
                        mismatched.append({'path': rel, 'reason': 'base_mismatch', 'base_path': base_path})
                        continue
            if op in ('patch', 'add'):
                name = row['payload']
                info = members.get(name)
                if info is None:
                    raise DeltaError(f'增量包缺少载荷: {name}')
                payload = bundle.read(info)
                if sha256_bytes(payload) != row['payload_sha256']:
                    raise DeltaError(f'载荷摘要不符: {name}')
                raw = _unpack_payload(payload, bool(row.get('payload_compressed')), _int_field(row, 'payload_raw_size'))
                data = _patcher_for(str(row.get('method') or 'store')).patch(
                    source_raw if op == 'patch' else b'', raw)
            else:
                data = source_raw
            if len(data) != _int_field(row, 'size'):
                mismatched.append({'path': rel, 'reason': 'size', 'expected': row.get('size'), 'actual': len(data)})
                continue
            if sha256_bytes(data) != row['sha256']:
                mismatched.append({'path': rel, 'reason': 'sha256'})
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            rebuilt.append(rel)
    expected = sum(1 for row in manifest['ops'] if row['op'] != 'delete')
    return {
        'ok': not mismatched and not missing_base and len(rebuilt) + len(skipped_protected) >= expected,
        'rebuilt': len(rebuilt),
        'expected': expected,
        'deleted': sorted(deleted),
        'skipped_protected': sorted(skipped_protected),
        'mismatched': mismatched[:50],
        'missing_base': missing_base[:50],
        'base_version': manifest.get('base_version'),
        'target_version': manifest.get('target_version'),
    }


def inspect(bundle_zip: Path) -> dict:
    with zipfile.ZipFile(bundle_zip) as bundle:
        manifest = _load_manifest(bundle)
        size = bundle_zip.stat().st_size
    counts = {op: sum(1 for row in manifest['ops'] if row['op'] == op) for op in OPS}
    payload_bytes = sum(int(row.get('payload_size') or 0) for row in manifest['ops'])
    return {'ok': True, 'bundle': str(bundle_zip), 'bundle_bytes': size, 'bundle_id': manifest['bundle'],
            'schema': manifest['schema'], 'base_version': manifest.get('base_version'),
            'target_version': manifest.get('target_version'), 'counts': counts,
            'payload_bytes': payload_bytes, 'files': manifest.get('file_count'),
            'delete_count': manifest.get('delete_count')}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='APAP 增量更新包构建/校验（离线参考实现）')
    sub = parser.add_subparsers(dest='command', required=True)
    p_build = sub.add_parser('build', help='由基线 ZIP 与目标 ZIP 生成增量包')
    p_build.add_argument('--base', required=True, type=Path)
    p_build.add_argument('--target', required=True, type=Path)
    p_build.add_argument('--out', required=True, type=Path)
    p_build.add_argument('--base-version', default='')
    p_build.add_argument('--target-version', default='')
    p_build.add_argument('--differ', choices=('auto', 'bsdiff4', 'store'), default='auto')
    p_build.add_argument('--max-ratio', type=float, default=0.8)
    p_verify = sub.add_parser('verify', help='从基线目录重建并与 manifest 校验')
    p_verify.add_argument('--bundle', required=True, type=Path)
    p_verify.add_argument('--base-dir', required=True, type=Path)
    p_verify.add_argument('--out-dir', required=True, type=Path)
    p_inspect = sub.add_parser('inspect', help='查看增量包统计，不接触磁盘目录')
    p_inspect.add_argument('--bundle', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'build':
            result = build(args.base, args.target, args.out, base_version=args.base_version,
                           target_version=args.target_version, differ_mode=args.differ,
                           max_ratio=args.max_ratio)
        elif args.command == 'verify':
            result = verify(args.bundle, args.base_dir, args.out_dir)
        else:
            result = inspect(args.bundle)
    except (DeltaError, OSError, zipfile.BadZipFile) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
