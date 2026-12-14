"""GitHub 反代镜像：URL 构造、探测排序、候选源列表。

实测数据来自 2026-12-14 的探测（82 个域名 → 35 个通过固定探测文件的 MD5 校验），
本表只保留能真正拉到 Release 资产的 33 个节点，并按实测吞吐降序排列。
镜像只负责加速，不承担完整性判定：下载到的字节必须由调用方用 GitHub API 给出的
asset digest（SHA-256）校验，校验值为空时不得使用镜像。

用法::

    from skibo.github_mirrors import candidate_urls, probe_domains
    candidates = candidate_urls('https://github.com/eKapw/App/releases/download/v1/app.zip')
    # [(镜像 URL, 域名), ..., (官方 URL, 'github')]
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import time
import urllib.request

PROBE_URL = 'https://raw.githubusercontent.com/moodlehq/moodle-exttests/master/test.html'
PROBE_MD5 = '47250a973d1b88d9445f94db4ef2c97a'
EXCELLENT_KBPS = 500
MIRROR_TIMEOUT = 8.0
MIRROR_TABLE_DATE = '2026-12-14'  # 镜像表实测日期，便于回溯过期

# (域名, 资产写法, 实测 KB/s, 探测响应 ms)，按吞吐降序；写法 'A' = /https://原始URL，'B' = /原始URL 去掉协议。
MIRRORS: tuple[tuple[str, str, float, float], ...] = (
    ('ghfile.geekertao.top', 'A', 1302.4, 1183.3),
    ('github.chenc.dev', 'B', 1247.6, 1039.0),
    ('gh.noki.icu', 'A', 796.6, 819.0),
    ('cdn.gh-proxy.org', 'A', 605.3, 1012.1),
    ('g.blfrp.cn', 'A', 559.6, 1080.6),
    ('gh.chjina.com', 'B', 541.9, 1656.0),
    ('git.669966.xyz', 'A', 532.3, 2398.6),
    ('cdn.gh-proxy.com', 'A', 530.9, 2315.1),
    ('gh.inkchills.cn', 'A', 493.2, 1244.8),
    ('cdn.akaere.online', 'B', 486.7, 813.8),
    ('gh.monlor.com', 'B', 481.4, 1858.3),
    ('gh.idayer.com', 'B', 442.5, 682.1),
    ('ghp.keleyaa.com', 'B', 428.2, 927.1),
    ('jiashu.1win.eu.org', 'A', 346.7, 1661.9),
    ('axisnow.gh-proxy.org', 'A', 337.7, 847.2),
    ('tvv.tw', 'B', 305.4, 2865.1),
    ('gh.catmak.name', 'A', 295.4, 1575.1),
    ('gh.acmsz.top', 'B', 294.6, 1145.0),
    ('gh.sixyin.com', 'A', 274.3, 2115.8),
    ('v6.gh-proxy.org', 'B', 273.8, 897.3),
    ('cdn.crashmc.com', 'A', 262.0, 2101.4),
    ('down.mxw.xx.kg', 'B', 249.3, 1072.2),
    ('github.ednovas.xyz', 'A', 226.5, 1970.5),
    ('fastgit.cc', 'A', 220.7, 1973.6),
    ('gh-proxy.org', 'A', 215.1, 637.9),
    ('ghproxy.vip', 'A', 198.5, 824.6),
    ('v4.gh-proxy.org', 'A', 178.4, 1067.3),
    ('gh.jjj.gv.uy', 'A', 130.9, 883.5),
    ('ghm.078465.xyz', 'B', 109.5, 516.8),
    ('gh.dpik.top', 'A', 93.0, 1181.3),
    ('gitproxy.127731.xyz', 'A', 79.5, 1428.3),
    ('proxy.yaoyaoling.net', 'B', 5.9, 220.4),
    ('ghproxy.net', 'B', 3.3, 12767.9),
)

MIRROR_HOSTS = frozenset(domain for domain, _, _, _ in MIRRORS)


def mirror_url(domain: str, url: str, form: str = 'A') -> str:
    """把官方 URL 改写成镜像 URL。只接受 http(s) 绝对地址。"""
    if not domain or '/' in domain or ':' in domain:
        raise ValueError(f'镜像域名非法: {domain!r}')
    if not (url.startswith('https://') or url.startswith('http://')):
        raise ValueError(f'只能改写绝对 URL: {url!r}')
    if form == 'A':
        return f'https://{domain}/{url}'
    if form == 'B':
        return f'https://{domain}/{url.split("://", 1)[1]}'
    raise ValueError(f'未知的镜像写法: {form!r}')


def candidate_urls(official_url: str, *, include_official: bool = True,
                   table: tuple[tuple[str, str, float, float], ...] | None = None) -> list[tuple[str, str]]:
    """返回按速度排好序的候选源；最后一个永远是官方源（include_official=True 时）。"""
    rows = MIRRORS if table is None else table
    out: list[tuple[str, str]] = []
    for domain, form, _kbps, _ms in rows:
        out.append((mirror_url(domain, official_url, form), domain))
    if include_official:
        out.append((official_url, 'github'))
    return out


def _probe_one(domain: str, probe_url: str, expected_md5: str, timeout: float) -> dict:
    host = domain.strip().strip('/')
    try:
        host = host.encode('idna').decode('ascii')
    except (UnicodeError, UnicodeDecodeError):
        pass
    url = f'https://{host}/{probe_url}'
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    started = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'AzurPromilia-AutoPilot', 'Accept': '*/*'})
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(1 << 20)
        elapsed = (time.perf_counter() - started) * 1000
    except Exception as exc:  # 探测失败即视为不可用
        return {'domain': domain, 'ok': False, 'response_ms': None, 'error': type(exc).__name__}
    digest = hashlib.md5(body).hexdigest()
    return {'domain': domain, 'ok': digest == expected_md5, 'response_ms': round(elapsed, 1),
            'md5': digest, 'error': '' if digest == expected_md5 else 'md5 mismatch'}


def probe_domains(domains, *, probe_url: str = PROBE_URL, expected_md5: str = PROBE_MD5,
                  timeout: float = MIRROR_TIMEOUT, workers: int = 12) -> list[dict]:
    """并发探测，返回通过 MD5 校验的节点，按 response_ms 升序。"""
    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 32))) as pool:
        for row in pool.map(lambda d: _probe_one(d, probe_url, expected_md5, timeout), list(domains)):
            results.append(row)
    passed = [r for r in results if r['ok']]
    passed.sort(key=lambda r: r['response_ms'])
    return passed
