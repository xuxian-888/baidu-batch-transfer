# 代码与安全审查报告（REVIEW.md）

- **审查对象**：`/data/workspace/baidu-batch-transfer-review` 全部源码（含 `baidu_core/`、CLI、GUI 及辅助脚本）
- **审查方式**：全量源码静态审查 + 缺陷修复 + 离线编译/CLI/单元测试（全程不联网、不使用真实 Cookie、不执行真实转存）

---

## 一、安全审查结论

**总体结论**：**未发现后门、恶意代码、凭证硬编码或向非百度域名外传数据的行为**；审计发现 **4 处中低危安全隐患**（路径穿越、CDP Origin 过宽、百度域名子串误判、异常日志可能带出 `sekey`/`bdstoken`），**均已在本轮修复并通过离线测试验证**。

### 逐项审计证据

| 检查项 | 结论 | 代码证据（文件:行） | 说明 / 加固情况 |
|---|---|---|---|
| 凭证 / 密钥 / Cookie 硬编码 | 通过 | [baidu_core/client.py](baidu_core/client.py#L319)（仅公开 `app_id=250528`）、[batch_transfer.py](batch_transfer.py#L417-L424)、[gui_app.py](gui_app.py#L86)、[links.example.csv](links.example.csv#L1-L3) | 无真实 `BDUSS`/`STOKEN`/账号密钥硬编码；CLI 仅从环境变量读取，GUI 仅存内存。 |
| 后门 / `eval` / `exec` / `os.system` | 通过 | 全库未出现 `eval`、`exec`、`os.system`、`os.popen`、`pickle` 或混淆载荷 | 唯一外部进程调用位于 [browser_login.py](browser_login.py#L130-L134) 的 `subprocess.Popen(args)`，采用参数列表（`shell=False`），固定可执行文件探测路径与目标 URL `https://pan.baidu.com/`。 |
| 本机 CDP 安全边界 | **已加固** | [browser_login.py](browser_login.py#L117-L129)、[browser_login.py](browser_login.py#L77-L84)、[browser_login.py](browser_login.py#L156-L159) | 原代码使用 `--remote-allow-origins=*`，本机其他浏览器页面可能跨源连入临时 CDP 端口读取 Cookie；已收紧为 `--remote-allow-origins=http://127.0.0.1:{port}` 并在 WebSocket 握手时传递对应 `origin`。 |
| 非百度域名外传 | 通过（已加固域名校验） | [baidu_core/client.py](baidu_core/client.py#L230-L600)、[baidu_login_verify.py](baidu_login_verify.py#L26)、[check_links.py](check_links.py#L33)、[check_links_page.py](check_links_page.py#L31)、[browser_login.py](browser_login.py#L39-L41) | 全部外联目标均为 `pan.baidu.com` 或本机 `127.0.0.1` CDP；原 [browser_login.py](browser_login.py#L82) 使用 `"baidu.com" not in domain` 子串匹配（可被 `evil-baidu.com` 绕过），已改为严格后缀匹配 `_is_baidu_domain()`。 |
| 路径穿越 | **已修复** | [gui_link_loader.py](gui_link_loader.py#L20-L34)、[gui_transfer.py](gui_transfer.py#L172-L176)、[baidu_core/crawler.py](baidu_core/crawler.py#L118-L128)、[batch_transfer.py](batch_transfer.py#L72-L82) | 原 `gui_link_loader.extract_surl()` 未校验 `?surl=` 字符集，恶意 CSV 中的 `?surl=../../evil` 会被直接拼接进 `progress_dir / f"{key}.json"` 导致路径穿越；已对 `extract_surl` 与 `TransferWorker._process` 增加 `^[A-Za-z0-9_-]+$` 白名单校验，同时在 `crawler.py` 过滤 `..` 路径段。 |
| SSRF / URL 参数注入 | **已修复** | [baidu_core/client.py](baidu_core/client.py#L94-L108)、[baidu_core/client.py](baidu_core/client.py#L294-L300)、[batch_transfer.py](batch_transfer.py#L85-L103)、[check_links.py](check_links.py#L48-L65)、[check_links_page.py](check_links_page.py#L49-L64) | 统一校验输入链接域名仅允许 `pan.baidu.com` / `yun.baidu.com`，并校验 `surl` 字符集为 `^[A-Za-z0-9_-]+$`，防止参数注入与非百度 URL 误解析。 |
| 日志 / 数据库泄露 Cookie | **已加固** | [baidu_core/client.py](baidu_core/client.py#L209-L218)、[baidu_core/client.py](baidu_core/client.py#L321)、[baidu_core/client.py](baidu_core/client.py#L477)、[baidu_core/client.py](baidu_core/client.py#L604) | 未发现主动打印或持久化 Cookie；但原 `transfer_batch` / `_mkdir_once` 在请求异常时直接拼接 `str(exc)`，若 `requests` 异常包含完整 URL 可能带出 `bdstoken` 或 `sekey`。已扩展 `_secrets` 并使用 `redact()` 脱敏异常文本。 |
| SQL 注入防护 | 已加固 | [gui_state.py](gui_state.py#L80-L95) | 原 `update_item` 动态拼接 `**fields` 列名，已增加 `ALLOWED_UPDATE_COLUMNS` 白名单校验。 |

---

## 二、发现的 Bug 与修复清单

| # | 严重度 | 位置（文件:行） | 问题描述 | 修复方式 |
|---|---|---|---|---|
| 1 | **严重（Critical）** | [batch_transfer.py](batch_transfer.py#L324)、[baidu_core/client.py](baidu_core/client.py#L294-L300) | `batch_transfer.open_share_client()` 将完整 URL `item.url`（`https://pan.baidu.com/s/1...`）传给 `client.init_share()`，而 `init_share` 直接拼接 `?surl={cand}`，导致 CLI 实际转存请求变成 `?surl=https://pan.baidu.com/s/...` 必然失败。 | `open_share_client` 改为传 `item.key`，同时让 `BaiduClient.init_share()` 兼容接收完整 URL 或纯 `surl` 并做合法性校验。 |
| 2 | **高（High）** | [gui_link_loader.py](gui_link_loader.py#L20-L34)、[gui_transfer.py](gui_transfer.py#L172-L176) | `?surl=` 未校验合法字符集，构造 `?surl=../../xxx` 可在 `progress_dir / f"{key}.json"` 触发路径穿越；且未校验百度域名。 | `extract_surl` 增加百度域名与 `^[A-Za-z0-9_-]+$` 白名单校验；`TransferWorker._process` 落盘前二次校验 `key`。 |
| 3 | **高（High）** | [gui_link_loader.py](gui_link_loader.py#L186-L234) | `load_links()` 解析 XLSX/CSV/TSV/TXT 时未捕获单行 `ValueError`，任意一条脏链接会导致整份导入直接崩溃，而函数原本定义的 `errors` 列表未被使用。 | 逐行捕获 `ValueError` 并记入 `errors`，其余有效链接正常导入。 |
| 4 | **高（High）** | [gui_transfer.py](gui_transfer.py#L129-L170) | `TransferWorker.run()` 未用 `try...finally` 保护，若初始化或运行期抛出未捕获异常，会泄露 SQLite 连接且永不发送 `finished` 事件，导致 GUI 永久卡死在运行态（开始按钮不可点）。 | 用 `try...except...finally` 包裹 `run()`，确保任何退出路径都发送 `finished` 事件并关闭连接。 |
| 5 | **高（High）** | [gui_transfer.py](gui_transfer.py#L194-L195)、[gui_transfer.py](gui_transfer.py#L214-L215) | 状态更新竞态：先 `emit(type="item")` 后调用 `gui_state.update_item()`，GUI 主线程收到事件后立即查 SQLite，读到的仍是旧状态，导致「检测中」状态丢失。 | 调整顺序，先 `gui_state.update_item()` 提交 SQLite，再 `emit(type="item")`。 |
| 6 | **高（High）** | [gui_transfer.py](gui_transfer.py#L216-L227) | 调用 `walk_share()` 未传入 `should_stop` 且未检查 `stop_event`，大分享扫描目录期间点击「停止/跳过」无法中断，甚至可能把中断后的不完整结果误判为「空分享」或继续转存。 | 为 `walk_share()` 传入 `should_stop`，并在 `init_share`、`ensure_session`、`walk_share` 后检查 `stop_event` 抛出 `TaskCancelled`。 |
| 7 | **中（Medium）** | [batch_transfer.py](batch_transfer.py#L100-L103)、[batch_transfer.py](batch_transfer.py#L152-L157)、[gui_link_loader.py](gui_link_loader.py#L64-L69) | 1）`batch_transfer.parse_share_url` 未规范化 20+ 位 `surl` 的前导 `1`，导致 `/s/1xxxx` 与 `/share/init?surl=xxxx` 无法去重；2）表格行 `pwd` 为空时兜底调用 `extract_pwd` 命中末尾 4 字符规则，会把 `target`/`name` 末尾的 `2026`、`docs` 等误当提取码；3）`PWD_TEXT_RE` 的 `code` 无词边界，会误匹配 `vscode`、`unicode`。 | 统一前导 `1` 规范化；为 `extract_pwd` 增加 `allow_trailing` 开关并在表格行兜底时禁用；为 ASCII 关键字增加 `\b` 词边界。 |
| 8 | **中（Medium）** | [baidu_core/client.py](baidu_core/client.py#L58-L90)、[baidu_core/transfer.py](baidu_core/transfer.py#L218-L234) | `TRANSFER_RETRY_ERRNO` 包含永久失效码 `105`/`110`，且 `transfer.py` 未把 `-1/-7/-9/-21/-62/105/110/115` 视为不可重试错误（遇到 `-62` 风控或 `105` 不存在仍反复重试 4 次）；重试退避 `time.sleep(10..30)` 不响应停止信号。 | 新增 `TRANSFER_FATAL_ERRNO` 立即跳出重试，补全 `TRANSFER_ERRNO_DESC` 与 `verify_pwd` 提示，退避等待改为可中断的 0.5s 分段休眠。 |
| 9 | **中（Medium）** | [baidu_core/client.py](baidu_core/client.py#L220-L228)、[baidu_core/client.py](baidu_core/client.py#L379-L398) | `set_bdclnd` / `verify_pwd` 写回 `BDCLND` 时未清理其他 domain（如 `pan.baidu.com` / `.baidu.com`）上的同名旧值，可能导致 jar 中存在多个 `BDCLND` 触发 `errno=200025`；非 JSON/403/429 响应报错未包含 `HTTP 状态码`，导致 GUI 的 `HTTP 403`/`HTTP 429` 风控检测失效。 | 写入前遍历清空两会话所有 domain 下的 `BDCLND`；在 `init_share`/`verify_pwd`/`list_dir`/`transfer_batch` 错误信息中保留 `HTTP {status_code}`。 |
| 10 | **中（Medium）** | [baidu_core/crawler.py](baidu_core/crawler.py#L101-L128) | 1）条目缺 `path` 时 `posixpath.commonpath` 抛 `ValueError`；2）`full[len(share_root):]` 未校验前缀匹配；3）缺 `fs_id` 时 `int(None)` 抛 `TypeError`；4）未过滤 `..` 路径段。 | 过滤空 `path` 与空 `fs_id`，改为严格前缀匹配并剔除 `.` / `..` 路径段。 |
| 11 | **中（Medium）** | [merge_check_results.py](merge_check_results.py#L72-L81)、[merge_check_results.py](merge_check_results.py#L148) | `check_links_page.py` 产生的 `risk` / `error` 状态被误归类为 `valid_unverified`（把风控/报错当存活）；报告文案硬编码 `19,336 条`；脚本无 `main()` 保护导致导入即执行。 | 仅将 `valid`/`valid_need_pwd` 归为 `valid_unverified`，其余归为 `unknown`；改为动态总数 `{len(merged):,}`；封装 `main()` 与 `argparse`。 |
| 12 | **中（Medium）** | [browser_login.py](browser_login.py#L39-L41)、[browser_login.py](browser_login.py#L117-L169) | 1）`--remote-allow-origins=*` 放宽了本地 CDP 跨源访问；2）`"baidu.com" not in domain` 子串匹配过宽；3）用户手动关闭浏览器窗口后轮询死循环不退出；4）`"BDUSS=" in cookie` 会匹配空值。 | 收紧 Origin 为 `http://127.0.0.1:{port}`；改为严格域名后缀校验；检测 `process.poll() is not None` 退出；正则校验非空 `BDUSS`；补充 `shutil.which` 跨平台探测。 |
| 13 | **低（Low）** | [gui_app.py](gui_app.py#L225-L315)、[gui_transfer.py](gui_transfer.py#L96-L98)、[gui_transfer.py](gui_transfer.py#L160) | 1）GUI 进度显示 0-based（`0/N`）；2）`base_dir` 输入 `/` 会导致双斜杠路径；3）Spinbox 清空后点开始抛未捕获 `TclError`；4）运行中可重复导入或重复弹出多个浏览器登录窗口。 | 改为 1-based 进度；校验 `base_dir != "/"` 与 `batch_size` 范围；运行中禁止导入；复用已打开的登录对话框。 |
| 14 | **低（Low）** | [baidu_core/client.py](baidu_core/client.py#L517-L563)、[batch_transfer.py](batch_transfer.py#L194-L200)、[prepare_links_xlsx.py](prepare_links_xlsx.py#L1-L170)、[check_links.py](check_links.py#L144-L280)、[check_links_page.py](check_links_page.py#L186-L195) | 1）`list_own` 无翻页（>1000 项会截断）；2）`batch_transfer` 读 CSV 用 `.splitlines()` 破坏多行单元格；3）`prepare_links_xlsx.py` 导入即执行、未关闭 workbook、使用 `sys.modules` 注入 hack；4）`check_links.py` 存在未关闭句柄路径及无用锁，`check_links_page.py` 异常回落丢 `key`。 | 补齐 `list_own` 翻页；CSV 直接传文件流；为 `prepare_links_xlsx.py` 封装 `main()` / `argparse` / `wb.close()`；`check_links.py` 用 `with` 管理文件；`check_links_page.py` 用 dict 映射 future 到 row。 |

---

## 三、实测命令与结果

测试环境：`Linux`，`Python 3.13.5`（`/usr/bin/python3`），无外部联网操作，不使用任何真实 Cookie。

| # | 实测项目 | 执行命令 | 结果 |
|---|---|---|---|
| 1 | 全量字节码编译 | `python3 -m compileall -q .` | **通过**（退出码 0，无语法错误） |
| 2 | CLI `--help` 检查 | `python3 batch_transfer.py --help`、`check_links.py --help`、`check_links_page.py --help`、`prepare_links_xlsx.py --help`、`merge_check_results.py --help` | **全部通过**（均正常输出帮助并退出 0） |
| 3 | `--dry-run` 离线解析 | `python3 batch_transfer.py links.example.csv --dry-run`（2 条有效、0 错误）<br>`python3 batch_transfer.py links.example.txt --dry-run`（3 条有效、0 错误） | **全部通过**（正确提取 key、pwd、name、target） |
| 4 | 离线单元测试 | `python3 -m unittest discover -s tests -v`（[tests/test_offline.py](tests/test_offline.py)） | **17/17 全部通过**（覆盖 CSV/TXT/XLSX 解析与去重、提取码解析防误判、SSRF/路径穿越拒绝、SQLite 状态库、JSONL/断点读写、mock 网络下的 `BaiduClient`/`TransferEngine`/`walk_share`/`reconcile`/`TransferWorker`、`errno` 分类、`browser_login` 域名与 Cookie 过滤、`check_links`/`merge_check_results`） |
| 5 | `gui_app.py` 静态语法检查 | `python3 -c "import ast; ast.parse(open('gui_app.py', encoding='utf-8').read())"` + `compileall` | **语法/AST 通过** |

---

## 四、未验证项（诚实声明）

以下项目受当前离线无图形环境及依赖限制，**尚未实测**，不应视为已验证通过：

1. **Tkinter GUI 实际运行与导入**：当前系统 Python 3.13 未安装 `tkinter` 模块（`import tkinter` 报 `ModuleNotFoundError: No module named 'tkinter'`），因此 `gui_app.py` 仅完成了 AST/字节码编译级检查，**未验证**实际弹窗、表格渲染、按钮交互与 `start_gui.bat`。
2. **第三方依赖真实安装环境**：当前容器未安装 `requests`、`openpyxl`、`websocket-client`，离线单元测试通过轻量 stub 对网络层进行 mock；`prepare_links_xlsx.py`（依赖 `openpyxl`）和 `batch_transfer.py` 的 `.xlsx` 分支（依赖 `openpyxl`）未用真实 `openpyxl` 库运行（`gui_link_loader.py` 自带标准库 `zipfile` + `ElementTree` XLSX 解析器已实测通过）。
3. **本机 Chrome/Edge CDP 登录实测**：未实际启动 Chrome/Edge 验证 `browser_login.py` 与 `baidu_login_verify.py` 的端到端登录流程。
4. **百度网盘真实联网接口**：按任务要求严禁联网转存与使用真实 Cookie，所有 `pan.baidu.com` 接口调用均仅在 mock 下验证，真实线上接口返回值与风控行为需在实际环境中使用小批量（如 `--limit 3`）验收。
