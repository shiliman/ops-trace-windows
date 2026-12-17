# 操作纪要 · Ops Trace

把一段时间里电脑上实际发生的事整理成**可搜索的时间线**：窗口切换、前台窗口停留、鼠标点击、键盘活动区间、输入控件提交的文字变化、程序启动/退出及运行时长、文件创建/修改/移动/删除。

只记录事实。**没有相机或屏幕录像，不生成逐字键盘记录，也不推测未记录的内容。**

> 这是给 Windows 用的本机小工具，不是审计/取证级产品。源码公开、数据只写在本机；不上传任何地方，也没有云端。

---

## 先用一分钟看：默认值里有哪里是作者个人化的？怎么改？

程序首次启动会把默认配置写到程序目录的 `config.json`。公开版已经删掉了作者本机专用的条目，但仍有三类**默认值带倾向性**，建议按自己的情况检查：

| 默认项 | 默认值 | 为什么这么设 | 怎么改 |
|---|---|---|---|
| `privacy.excluded_processes` | KeePass / KeePassXC / 1Password / Bitwarden / KeeperSecurity / Dashlane / LogMeIn | 密码管理器一律不碰 | 在你常用的密码管理器可执行文件名前后保持一致（如 `Bitwarden.exe`），直接加进数组 |
| `privacy.excluded_title_keywords` | 密码、password、支付、银行、密钥 | 标题带这些词就整窗跳过 | 想多排除（如 `余额宝`）往数组里加；想少排除就删掉对应词 |
| `privacy.excluded_path_keywords` | `\AppData\`、`\node_modules\`、`\.venv\`、`\site-packages\`、`\Program Files\`、`\Windows\`、`\操作纪要\` | 过滤系统/依赖目录，以及程序自己的数据目录 | 你的工作区在 `D:\mywork\` 且想少记，就加 `D:\mywork\`；最后一项 `\操作纪要\` 是防止自己记自己，建议保留 |
| `capture.*` | 全部 `true` | 九类采集默认全开 | 想把「终端历史」或「文件句柄」关掉就改成 `false` |
| `files.max_polled_handles` / `max_polled_pids` | 450 / 3 | 控制轮询开销，默认值是在 16 逻辑核的 Windows 机器上调的 | 更在意 CPU 就调小，更在意不漏文件就调大（代价是空闲占用上升） |

改完配置需重启采集（界面里点「停止记录」→「开始记录」）。

## 这套东西做不到什么（局限与判据）

- **只在 Windows 上能跑。** 大量依赖 `win32gui`、UIAutomation、USN 日志与 Win32 句柄枚举，Linux/macOS 上无法运行。
- **不是逐字键盘记录器。** 键盘只记「有输入活动的区间」；文字只在控件提交时记快照。密码框不采集；即使如此，UIAutomation 对不同应用的识别差异可能导致**某些应用的文本没记到**——判据：整理后的「输入」类动作里有没有你要的那一条，没有就是没记到。
- **普通权限进程读不到管理员程序的 UI 文本。** 遇到以管理员身份运行的应用，可能只留下坐标点击与窗口记录。判据：详情里 `status` 是「已定位界面控件」还是只有坐标。
- **快速操作会漏。** `uia_poll_ms` 默认 800ms 且有慢态退避；「打开控件 → 输入 → 切走」特别快时可能漏提交快照。想更稳就调小 `uia_poll_ms`，代价是 CPU 上升。
- **文件打开状态可能滞后或缺失。** 句柄轮询限制为前台进程 + 最多 2 个子进程、每轮最多 `max_polled_handles` 个句柄；有大量文件句柄的应用（IDE、浏览器）可能记不全。判据：时间线的「文件」类动作里是否出现你实际打开的那个文件。
- **不保证 100% 覆盖，也不保证实时。** 空载轮询时平均 CPU 约 3.8%（单逻辑核为 100%，作者本机实测，见下）；持续打字/频繁切窗/大量文件变动的负载没有做同等对照。
- **数据是本地明文。** `data\spool\` 的 JSONL 与 `data\diary.sqlite3` 没有加密，能读你磁盘的人就能读到纪要；敏感目录请写进 `privacy.excluded_path_keywords`。
- **不做跨机同步、不上传、无账号体系。** 换机器请自行拷 `data\` 目录。

---

## 直接用（免安装绿色版）

1. 安装 Python 3.10 及以上（作者在 3.12 上构建/测试），或直接使用 Release 里的打包 exe。
2. 运行：

```powershell
python -m pip install -r requirements.txt
python run_app.py
```

或双击打包好的 `操作纪要.exe`。首次启动会在程序旁生成 `config.json` 和 `data\`。

主界面按钮：

- **开始记录**：启动后台采集 `ops_trace.collector`；状态栏显示正在记录及经过时间。
- **暂停记录**：暂时不采集，进程保留；再次点击可继续。
- **停止记录**：正常结束后台采集，证据写入 `data\spool\`。
- **整理并刷新**：把新的采集片段去重、归类并写入 `data\diary.sqlite3`，然后刷新当前视图。
- **退出应用**：结束记录并关闭。

左侧按日期显示动作，点一行看详情；顶部可按搜索词、类型筛选，勾选「活动统计」后包含键盘/鼠标活动区间。双击标题栏可复制选中记录的详情，右下可导出 HTML。

## 记录口径

- 采集端：`src\ops_trace\collector.py`，事件落盘为按天/会话分的 JSONL spool。
- 整理端：`src\ops_trace\compiler.py`，合并重复事件、关联异步命中的 UI 控件，生成动作表与文件表。整理是增量的，不会重复导入同一事件。
- 文字输入：只记录控件提交的文本快照；普通单行输入框记本次控件文本，多行富文本编辑器只记相对上次基线的变化段，不把原有全文反复当作新输入。密码框不采集内容。
- 隐私过滤：`config.json` 的 `privacy` 可改排除的进程名、标题关键词、路径关键词。过滤发生在写入 spool 之前，不只是界面隐藏。
- 只采集有窗口/用户交互的应用文件变化，系统目录与配置中的排除路径不进入纪要。

## 配置项与性能

`config.json` 的 `timing`、`files` 是调优后的默认值，仍可在设置面板或配置里调。调大 `uia_poll_ms`、`window_poll_ms` 可进一步省 CPU，但会更慢发现窗口/界面变化。

作者本机、同一采集器、空载轮询的对照（`docs\perf_evidence.json`，剔除启动和退出；单逻辑核为 100%）：

| 版本 | 窗口时长 | 逐秒样本 | 平均 CPU | 最低–最高 |
|---|---:|---:|---:|---:|
| 优化前首版 | 7.10–38.37 s | 32 | 8.278% | 1.538–26.562% |
| 当前 | 3.03–30.19 s | 28 | 3.776% | 0–10.938% |

平均 CPU 下降约 **54.4%**。这个数字是**空载空闲轮询**口径，不等于持续打字、频繁切窗、大量文件变动时的占用；高负载场景尚未做同等对照。

## 验证

```powershell
python -m unittest discover -s tests -v
```

- 仓库自带 7 项离线回归（配置合并、进程快照原生结构、句柄关闭、失败回退、文档增量、进程枚举回退）。Windows 上 `FrozenDesktopEvidence` 那组需要作者本机的 `docs\e2e_evidence.json`（含真实操作记录，未随仓库公开），在别人的 checkout 里会自动跳过。
- 在作者机器上完成过：记事本新建/输入/保存/改名/删除并核对整理结果；打包 exe 的冻结冒烟测试（状态到过 `recording`、停止后 `stopped`、SQLite `integrity_check=ok`、截图核对界面）。

## 打包（PyInstaller）

```powershell
python -m pip install -r requirements-build.txt
pyinstaller --noconfirm --clean --onefile --windowed --name 操作纪要 `
  --icon assets\app.ico --paths src `
  --distpath dist --workpath build --specpath build `
  --runtime-tmpdir "$env:LOCALAPPDATA\Temp\OpsTraceRuntime" `
  --add-data "<Python安装目录>\tcl\tcl8.6;_tcl_data" `
  --add-data "<Python安装目录>\tcl\tk8.6;_tk_data" `
  --exclude-module torch --exclude-module numpy --exclude-module pandas --exclude-module matplotlib `
  run_app.py
```

`<Python安装目录>` 换成你本机 Python 的安装路径（`import sys; print(sys.base_prefix)` 可以看到）。`--runtime-tmpdir` 建议指向当前用户可写的临时目录；若机器默认 `TEMP` 指向不可写的系统目录，不指定它会在启动时解包失败。

## 目录结构

```
run_app.py                  入口
src/ops_trace/
  app.py                    Tk 主界面 + 后台采集进程管理 + 托盘
  collector.py              采集进程入口（命令行可独立运行）
  monitors.py               输入活动、窗口、进程、终端历史等监视器
  winobs.py                 Win32 / UIAutomation 原生观察
  filetrack.py              文件句柄轮询与元数据哈希
  winfiles.py               Win32 句柄/FRN 相关
  compiler.py               spool → SQLite 时间线整理
  viewer.py                 时间线界面与 HTML 导出
  config.py / common.py     默认配置与公共工具
assets/app.ico              图标
tests/test_regression.py    离线回归测试
docs/perf_evidence.json     本机空载性能对照数据
```
