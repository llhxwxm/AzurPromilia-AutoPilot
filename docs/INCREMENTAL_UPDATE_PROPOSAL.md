# 增量更新提案：apap-delta-v1（内容寻址差分）

## 0. 状态与范围

- 本文是**规格 + 参考实现**，本 PR 不含运行时改动：没有动 `skibo/`、没有新增运行时依赖、没有改发布流程。
- 随本文提交的可执行部分只有两个离线文件：
  - `tools/build_delta.py`：构建 / 校验 / 查看增量包，只用标准库，`bsdiff4` 可选；
  - `tests/test_build_delta.py`：11 项自检，合成夹具，离线，可在没有 `bsdiff4` 的机器上跑完。
- 文中所有体积数字都是**用上面这个工具在公开 Release 上跑出来的**，命令见第 3 节，可复现。
- 本文件替换 #46 的初稿（v1）。与 v1 的差异集中在第 9 节：修正 4 处事实错误、补上引导路径、补上 fail-closed 校验要求与删除操作约束。

结论：**方案可行，收益比 v1 报的更好；但真正的风险不在压缩率，而在信任锚与新增的删除能力，第 6 节给出不满足就必须回落整包的硬性条件。**

## 1. 为什么做

当前更新链路是「整包 247 MB → 解压 → robocopy 覆盖 → 自动重启」。v0.3.0-89 的整包里，真正新增的字节主要是两个自训模型（`special_kibo_cnn_v2.bin` 85.7 MB、`special_kibo_cnn_v2_int8.bin` 21.5 MB，合计未压缩 107.2 MB / deflate 后 97.9 MB）。这类新增字节任何差分算法都省不掉；但**代码 / UI 版本**几乎全部是「同名文件小改 + 前端 hashed 资源换名」，用 bsdiff 能省下一个数量级，见第 3 节实测。

另一个必须一并修掉的问题是：现在的 `robocopy /E` 不删陈旧文件。v0.2.6-85 → v0.3.0-89 之间有 113 个文件在目标版本里已经不存在（主要是 `_internal/frontend/dist/assets/*` 的旧 bundle），升级后仍留在安装目录。`delete` 操作因此不是可选项，而是增量方案的一部分。

## 2. 现状（v0.3.0-89 代码事实）

`skibo/github_update.py` 现有保护：

| 项 | 位置 | 说明 |
| --- | --- | --- |
| HTTPS + host 白名单 | `_ALLOWED_DOWNLOAD_HOSTS`、`_validate_download_url()` | `github.com` 额外要求路径前缀为当前仓库的 `releases/download/`；`objects.githubusercontent.com`、`release-assets.githubusercontent.com` **没有路径约束** |
| 资产目录约束 | `UpdateDownloader.start()` | 仅当本轮 `check_github_updates()` 填过目录时才要求 URL 属于该目录；目录为空时任意白名单 URL 都收 |
| 整包 SHA-256 | `_run()` | 取 GitHub API 的 `digest`；**`expected_sha256` 为空时直接跳过校验**，仍落地并把 `sha256_verified` 记为 `false` |
| 暂存解压 + 路径包含 | `apply_downloaded()` | `testzip()` 校验 CRC，逐成员 `resolve().is_relative_to(staging)` |
| 用户数据保护 | 更新助手的 `robocopy /XD`、`/XF` | 目录名 / 文件名黑名单，`downloads`、`logs`、`configs`、`config.json`、`sprout_valley.png` 等 |

需要澄清的三点（v1 把它们写成了「已有保护」）：

1. **没有逐文件 SHA-256**。现有只有整包 digest + ZIP 内 CRC32；「按文件哈希校验」是本次新增能力，不是既有能力。
2. **摘要校验是条件性的**：`digest` 缺失即静默跳过。增量把这个缺口放大——23 MB 的包可以重写 455 MB 程序文件。
3. **版本号有三套写法**：`pyproject.toml` 的 `0.3.0.post89`、Git tag 的 `v0.3.0-89`、`github_update.CURRENT_VERSION` 的 `v0.3.0-89`。`_VERSION_TAG_RE` 只接受 `[-._]\d+` 形式，`0.3.0.post89` 匹配失败会退化为字符串比较。增量按下发版本选基线，必须先统一这一层。

## 3. 实测（可复现）

复现命令（PowerShell，Windows / Python 3.12+，需要 `pip install bsdiff4==1.4.4`）：

```powershell
# 1) 取三个公开 Release
$t = 'v0.2.6-85','v0.2.7-88','v0.3.0-89'
foreach ($v in $t) {
  Invoke-WebRequest "https://github.com/xeKapw/AzurPromilia-AutoPilot/releases/download/$v/AzurPromilia-AutoPilot-$v.zip" -OutFile "$v.zip"
  Expand-Archive "$v.zip" -DestinationPath "tree-$v"
}
# 2) 构建（基线 ZIP → 目标 ZIP → 增量包）
python tools/build_delta.py build --base v0.2.6-85.zip --target v0.2.7-88.zip --out delta.zip `
  --base-version v0.2.6-85 --target-version v0.2.7-88
# 3) 从基线目录重建并逐文件校验
python tools/build_delta.py verify --bundle delta.zip --base-dir tree-v0.2.6-85/AzurPromilia-AutoPilot-v0.2.6-85 --out-dir staging
```

结果（Windows / Python 3.14.7 / `bsdiff4 1.4.4`，本机实测）：

| 版本对 | 基线 ZIP | 目标 ZIP | 增量包 | 比例 | copy_self / copy_from / patch / add / delete | 重建校验 | 构建 | 重建 |
| --- | ---: | ---: | ---: | ---: | --- | --- | ---: | ---: |
| v0.2.6-85 → v0.2.7-88 | 137,954,045 | 146,066,326 | **9,774,413** | **6.7 %** | 758 / 200 / 21 / 42 / 113 | 1021/1021 全字节一致 | 5.7 s | 1.4 s |
| v0.2.7-88 → v0.3.0-89 | 146,066,326 | 247,246,554 | **103,293,386** | 41.8 % | 993 / 4 / 15 / 43 / 11 | 1055/1055 全字节一致 | 7.5 s | 1.8 s |
| v0.2.6-85 → v0.3.0-89 | 137,954,045 | 247,246,554 | **111,163,794** | 45.0 % | 757 / 204 / 22 / 72 / 113 | 1055/1055 全字节一致 | 9.2 s | 1.9 s |

重建产物总量与目标 ZIP 的解压总量逐字节吻合（341,461,286 / 455,804,795 字节），说明 `copy_self`、`copy_from`、`patch`、`add` 四种来源确实拼出了完整安装树。

单文件补丁（`bsdiff4.diff` + 反向验证 `patch(old, Δ) == new`）：

| 文件 | 基线 | 目标 | 补丁 |
| --- | ---: | ---: | ---: |
| `APAP-实机.exe` | 13,727,545 | 14,165,506 | 1,985,681 |
| `APAP-实机.exe` | 14,165,506 | 14,704,609 | **2,114,863** |
| `APAP-实机.exe` | 13,727,545 | 14,704,609 | 2,735,072 |
| `_internal/base_library.zip` | 1,333,717 | 1,333,717 | **914**（0.2.6→0.2.7 为 802） |

对 v1 表格的核对结论：

- 第二行（0.2.7→0.3.0）v1 报 102,998,169 B / 41.7 %，实测 103,293,386 B / 41.8 %，**一致**。
- 第一行与第三行 v1 报 23,226,859 B（15.9 %）与 124,086,649 B（50.2 %），实测 9,774,413 B（6.7 %）与 111,163,794 B（45.0 %）。差额约 12–13 MB，正好等于「主程序走整文件而不是 bsdiff」的差额——即 v1 那两行是在**补丁路径尚未生效**时测的。v1 因此**低估**了收益，不是高估；但它与同文给出的 `APAP-实机.exe` 补丁值互相矛盾，不能作为验收基线。以本表为准。
- v1 另一处口径问题：`Full ZIP` 一列填的是**目标版本**体积。基线体积是 137,954,045（v0.2.6-85）与 146,066,326（v0.2.7-88）。

## 4. 包格式 `apap-delta-v1`

一个增量包就是一个普通 ZIP：

```text
apap-delta-v1.json     # manifest
payloads/000123.bin    # 每个 patch / add 操作一个载荷，ZIP_STORED 存储
```

manifest（`ensure_ascii`、`sort_keys`、无时间戳，保证同一输入产出同一包）：

```json
{
  "bundle": "apap-delta-v1",
  "schema": 1,
  "base_version": "v0.2.6-85",
  "target_version": "v0.2.7-88",
  "base_root": "AzurPromilia-AutoPilot-v0.2.6-85",
  "target_root": "AzurPromilia-AutoPilot",
  "differ": "bsdiff4",
  "file_count": 1021,
  "delete_count": 113,
  "ops": [
    {"path": "_internal/ui.dll", "size": 123456, "sha256": "…", "op": "copy_self",
     "base_path": "_internal/ui.dll", "base_size": 123456, "base_crc32": 305419896},
    {"path": "_internal/frontend/dist/assets/index-xU1JvH4m.js", "size": 843429, "sha256": "…", "op": "copy_from",
     "base_path": "_internal/frontend/dist/assets/index-TTnQwlJn.js", "base_size": 843429, "base_crc32": 2596069104},
    {"path": "APAP-实机.exe", "size": 14704609, "sha256": "…", "op": "patch",
     "base_path": "APAP-实机.exe", "base_size": 14165506, "base_crc32": 3321213956,
     "method": "bsdiff4", "payload": "payloads/000001.bin", "payload_size": 2114863,
     "payload_sha256": "…", "payload_compressed": true, "payload_raw_size": 2114863},
    {"path": "_internal/assets/map/special_kibo_cnn_v2.bin", "size": 85741428, "sha256": "…", "op": "add",
     "method": "store", "payload": "payloads/000002.bin", "payload_size": 79673687,
     "payload_sha256": "…", "payload_compressed": true, "payload_raw_size": 85741428},
    {"path": "_internal/frontend/dist/assets/index-DOIftNOO.css", "op": "delete", "size": 15234}
  ]
}
```

操作语义：

| op | 含义 | 下载量 | 前置校验 |
| --- | --- | --- | --- |
| `copy_self` | 同路径同内容，复用本地文件 | 0 | `base_crc32` + `base_size` |
| `copy_from` | 同内容换了路径（前端 hashed 资源、目录改名） | 0 | `base_crc32` + `base_size` |
| `patch` | 由同名基文件 + bsdiff 补丁重建 | 小补丁 | 载荷 SHA-256 + 目标 SHA-256 |
| `add` | 全新文件（`method: store`，载荷即文件内容） | 压缩后全量 | 同上 |
| `delete` | 基版本独有，安装时删除 | 0 | 只能删基 manifest 内已存在的路径；见第 6.3 节 |

约定：

- 路径一律 POSIX 相对路径，构建与安装两侧都逐段校验：拒绝 `..`、绝对路径、盘符、`:`（含 NTFS 备用数据流）、反斜杠、控制字符、保留设备名（`CON`/`NUL`/`COM1`…）、以点或空格结尾的段；大小写折叠后不得重复（Windows 上会互相覆盖）。
- 载荷默认 zlib 压缩，压不小就原样存（`payload_compressed: false`）；`payload_raw_size` 供安装侧交叉校验，防止畸形的 bsdiff 头触发超大分配。
- 保护集与更新助手的 `robocopy /XD`、`/XF` 完全相同：`tools/build_delta.py` 的 `EXCLUDED_DIRS` / `EXCLUDED_NAMES`。**构建阶段就拒绝**为这些路径生成任何操作，安装侧再拒绝一次。
- 顶层目录必须归一化：v0.2.6-85 的根目录是 `AzurPromilia-AutoPilot-v0.2.6-85`，之后是 `AzurPromilia-AutoPilot`；按路径索引必然对不上，因此基线索引按内容（CRC32+size）而不是路径。
- 名称编码要显式处理：v0.2.6-85 的 892 条里 890 条**没有**置 ZIP 的 UTF-8 标志（内容全是 ASCII），只有 2 条置位。构建与安装两侧都必须约定「有标志 → UTF-8，无标志 → 纯 ASCII」，并拒绝「无标志却含非 ASCII」的条目，否则同一路径在 Python、PowerShell 与资源管理器里会解出不同名字，内容寻址直接失效。

## 5. 构建侧

1. `tools/build_delta.py`（本 PR 提供）
   - `build --base --target --out [--base-version --target-version] [--differ auto|bsdiff4|store] [--max-ratio 0.8]`
     `auto` 在有 `bsdiff4` 时用它，否则退化为 `store`（整文件载荷，仍可逐字节重建）。
     输出 `ratio` 与 `recommend_full`：包体超过目标整包的 `max-ratio` 就建议直接发整包。
   - `verify --bundle --base-dir --out-dir`：从基线目录重建整棵树，逐文件校验 `size` + `sha256`，并列出将被删除的路径与受保护被跳过的路径。
   - `inspect --bundle`：只看 manifest 统计，不接触磁盘目录。
   - 全部失败路径返回非零退出码并打印 `{"ok": false, "error": ...}`。
2. `tools/build_desktop.py`：PyInstaller 之后写 `_internal/install-manifest.json`，内容为 `{path, size, sha256}`（排除用户数据路径），版本取 `skibo/runtime_identity.make_build_info()` 而不是硬编码常量。
3. 发布资产：整包 + 最近 3 个稳定基线的增量包，且**每个资产都要有 SHA-256**。注意 v0.2.6-85、v0.2.7-88 都附了 `SHA256.txt`，v0.3.0-89 没有——这条人工校验链已经断了，需要恢复。
4. 依赖登记（漏一项构建就会红）：
   - `bsdiff4==1.4.4`（BSD-2-Clause，PyPI 有 `cp312-win_amd64` 轮子）→ `pyproject.toml` + `requirements.txt`；
   - `uv.lock` 必须同步：`build_desktop.py` 用的是 `uv sync --locked`，锁文件不动直接失败；
   - `LICENSES/collection-manifest.json` 的 `locks.uv` 是 `uv.lock` 的 SHA-256，且许可正文要求逐条 `bytes` + `sha256` 匹配 → 需重跑 `tools/collect_license_notices.py` 并补 bsdiff4 条目；`NOTICE` 同步；
   - `packaging/desktop.spec` 补 `hiddenimports` / `collect_dynamic_libs`，否则冻结后 `import bsdiff4` 失败。

## 6. 客户端侧（硬性要求）

### 6.1 选路与 fail-closed

1. 增量与整包**都要**强制校验：`sha256` 为空即拒绝下载并提示手动更新，不再「跳过校验照常落地」。
2. 资产必须属于本轮 `check_github_updates()` 返回的目录；目录为空时不得接受任何 URL（现在的 `has_catalog` 分支要反过来）。
3. `target_version` 必须等于 GitHub Releases 的最新非草稿 tag，且严格大于当前版本（防降级重放）。
4. `base_version` 必须等于运行时 `build-info.json` 推导出的版本；不一致直接回落整包。
5. 统一版本归一化：新增 `normalise_version()`（`0.3.0.post89`、`v0.3.0-89`、`0.3.0.89` → 同一元组），check / 选路 / 校验三处共用。

### 6.2 `DeltaApplier`

顺序固定：manifest 结构校验 → 载荷 SHA-256 → 重建到 staging → 逐文件 SHA-256 → 目录包含性 → 才交给现有 robocopy 助手。任一步失败即丢弃 staging 并回落整包。限额：manifest ≤ 8 MB、条目数 ≤ 20000、单文件 ≤ 1 GiB、总解压 ≤ 8 GiB、`payload_raw_size` 与 manifest 的 `size` 必须一致（bsdiff 头声明的输出尺寸绝不允许超过 `size`）。

### 6.3 `delete` 的执行规则（本次新增的破坏性能力）

现状的覆盖流程**从不删除**文件；引入 `delete` 后，一个 manifest 就能让程序自删，必须收紧：

- 只能删除**基 manifest 里登记过的**路径，且不得落在保护集（`/XD`、`/XF` 同集）内；
- 必须在复制阶段全部成功之后才执行删除；
- 删除前把文件移到 `downloads/_trash_update/<时间戳>/` 而不是硬删，更新成功后由下次启动清理，失败可原地回滚；
- 每次删除写 `logs/update-<pid>.log`；目标路径存在重解析点（junction/symlink）时跳过并告警。

### 6.4 其他

- bsdiff4 在 C 扩展里解析不可信补丁（头部含输出尺寸），因此：尺寸交叉校验 + 单文件上限 + 在子进程里跑并设超时，不要在 UI 线程里直接 `patch()`。
- 基线读取范围限定安装目录：`base_path` 只能是安装目录内的相对路径，且最好只能是基 manifest 内出现过的路径（否则等于给外部一个哈希预言机）。
- manifest 里的任何字符串**都不得**拼进更新助手的 PowerShell 脚本文本（现在是可信路径 + 单引号转义，保持这个前提）。

### 6.5 引导：现网用户第一次仍然要走整包

被测量的三个基线**都没有** `_internal/install-manifest.json`。因此：

- 首个带 manifest 的版本必须通过整包升级一次，之后才有增量；
- 更稳的做法是 apply 时对本地安装目录**实测哈希**（用同一套排除集），而不是只信安装目录里自写的 manifest —— 顺带解决「本机 manifest 可被改写」的问题；代价是一次约 455 MB 的顺序读，SSD 上数秒量级；
- 提案与发布说明里要写明这一点，避免把「首次升级没省流量」当成 bug 反复排查。

## 7. 回落与回滚

出现下列任一情况即回落整包，并在 UI 明确告知原因（不要静默降级）：

| 触发条件 | 判定点 |
| --- | --- |
| 最新 Release 没有对应基版本的增量资产 | 选路 |
| `_internal/install-manifest.json` 缺失 / 损坏 | 选路 |
| 本地实测哈希与基 manifest 不一致（用户改过文件） | 重建前 |
| 补丁基底 `base_crc32` / `base_size` 不符 | 每个 patch |
| 重建结果 `size` 或 `sha256` 不符 | 每个文件 |
| 载荷 SHA-256 不符 / 解压长度不符 | 每个载荷 |
| 路径越界、重复路径、非法字符、保护集命中 | manifest 校验 |
| manifest 超过 8 MB / 条目超限 / 未知 op | manifest 校验 |
| 包体 > 目标整包 × 80 % | 选路（`recommend_full`） |
| 下载到的资产 `sha256` 为空 | 下载前 |

失败恢复：删除 staging、保留 `.part` 清理后的下载缓存、日志写 `logs/`，用户可重试或手动下载整包。

## 8. 验收清单

单元（本 PR 已随附，`python -m unittest tests.test_build_delta`，11 项全绿）：

- 五种 op 全覆盖：`copy_self` / `copy_from`（改名）/ `patch` / `add` / `delete`；
- 顶层目录归一化（`App-v1` → `App`）与改名文件同时成为 `delete`；
- 重建结果与目标 ZIP 逐字节一致；
- 基线被篡改时报 `base_mismatch` 并判失败；
- 路径穿越（`../evil.txt`）、大小写重复、保留设备名、NTFS 流、尾随空格全部拒绝；
- 用户数据路径（`config.json`、`logs/`）在构建期即被拒绝；
- 伪造 manifest 的重复路径被拒；
- `ratio` 超阈值时 `recommend_full` 为真；
- 无 `bsdiff4` 时 `store` 模式仍能完成构建 + 重建（有则跑 bsdiff 往返）。

端到端（本 PR 实测，见第 3 节表）：三对真实版本全部 1021/1021、1055/1055 逐字节重建，0 不符，0 缺失；基线目录里预置的 `config.json`、`logs/run.log` 在重建产物中不出现。

实现 PR 还需补的负向与联调：

- 篡改载荷、超大 `payload_raw_size`、超大 manifest、未知 op；
- 下载 `sha256` 为空的资产必须被拒绝（用假资产目录注入）；
- 端到端按钮：增量安装 → 启动 → 版本号正确 → `config.json`、地图 PNG、记录文件保持原样（用 `tools/desktop_fixture.py` 的夹具）；
- 体积门限：`APAP-实机.exe` 补丁 < 3 MB（实测 1.99 / 2.11 / 2.74 MB）、`_internal/base_library.zip` 补丁 < 10 KB（实测 802 / 914 / 913 B）。

## 9. 与 #46 初稿的差异（修订记录）

1. **事实修正**
   - `Full ZIP` 列语义：填的是目标版本体积；基线体积应为 137,954,045 与 146,066,326。
   - `THIRD-PARTY/` 并非「改名为 `LICENSES/`」：v0.2.6-85 只有 `THIRD-PARTY/`（157 项），v0.2.7-88 起 `LICENSES/`（200 项）与 `THIRD-PARTY/`（66 项）**并存**。结论（按内容索引）不变，但描述要改，否则实现会按「纯改名」去处理。
   - 「现有保护包含 per-file SHA-256」不成立：现有只有整包 digest + CRC32。
   - 「v0.3.0-89 新增约 102 MB OpenVINO 模型」不准确：是项目自训的 `special_kibo_cnn_v2.bin`（85.7 MB）与 `_int8.bin`（21.5 MB），不是 OpenVINO 运行时文件。
2. **数字替换**：第 3 节三行改为工具实测值；v1 的第一、三行与其自述的 exe 补丁值互相矛盾（差约 12–13 MB），已说明成因。
3. **补引导路径**（6.5）：现网三个基线都没有 manifest，首次升级必然整包。
4. **补 fail-closed 与删除约束**（6.1–6.3）：v1 只写「保留现有保护」，而这些保护本身是条件性的。
5. **补参考实现与自检**：`tools/build_delta.py` + `tests/test_build_delta.py`，把「可重建」从断言变成可执行。

## 10. 风险与未决

- **信任锚单一**：整条链路最终只依赖 GitHub API 的 asset `digest`。若维护者愿意，可在仓库内附 ed25519 签名的 `SHA256SUMS`，让校验不依赖平台字段；这是可选项，需要维护者决策（含密钥保管）。
- **bsdiff4 是 C 扩展**：不可信输入进 C 代码，即使有上限也建议锁死版本并把 `patch()` 放子进程。
- **发布成本**：每个 Release 多 3 个资产（本次实测 9.8 MB + 103.3 MB + 111.2 MB）。v0.3.0 这类「加模型」的版本仍然省不下流量，靠 `recommend_full` 判断即可；也可只保留最近 2 个基线。
- **资产总量增长**：增量包不能替代整包，长期会让 Release 资产翻倍，需要考虑保留策略。
- **登记到发布策略**：`tools/check_release.py` 的 `EXTRA_ENGINEERING_FILES` 只认白名单 `docs/*.md`，新文档目前不在其中；但 main 上 `tools/check_release.py check` 现在本身就失败（`frontend/dist/sounds/dudu.mp3` 未登记），所以本次不顺手改策略文件，等该门恢复后按同一步骤补：`EXTRA_ENGINEERING_FILES` 加 `docs/INCREMENTAL_UPDATE_PROPOSAL.md`、`release-policy.json` 加一条 `category: engineering` 的 `path/sha256/bytes`。
- **实现陷阱（实测踩到）**：0 字节文件（`_internal/*.dist-info/REQUESTED`，共 13 个）在「`size or -1`」写法下会被误判成不符；`0` 是合法值，字段读必须区分 `None` 与 `0`。CRC32 只能当**快速键**，最终判定必须用 SHA-256。
