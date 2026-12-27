# 百度网盘分享链接批量转存

面向 **海量百度网盘分享链接（1 万+ 条）** 的串行批量转存工具，提供 **Tkinter 桌面 GUI** 与 **命令行（CLI）** 两种使用方式：逐条验证提取码、递归扫描目录、按目录自动分批转存，并支持中断续跑与失败重试。

核心转存逻辑基于 [mrzhangeh/baidupan-transfer](https://github.com/mrzhangeh/baidupan-transfer)（MIT 许可证），在此基础上扩展为多链接队列、断点状态库、桌面 GUI 与链接失效检测工具集。

## 怎么使用

1. **下载并解压**：前往 [Releases 页面](https://github.com/xuxian-888/baidu-batch-transfer/releases) 下载最新 `.zip` 压缩包，完整解压到任意文件夹（支持中文路径）。
2. **安装 Python 3.10+**：前往 [python.org](https://www.python.org/downloads/) 下载安装 Python 3.10 或更高版本，安装时勾选 **Add python.exe to PATH**（未安装时运行启动脚本也会提示）。
3. **启动程序**：双击 `start_gui.bat`，等待自动检查环境并安装依赖（首次运行下载依赖会稍慢）。
4. **导入链接表**：界面打开后，导入分享链接表（支持 Excel / CSV / TXT）。
5. **登录网盘**：点击「浏览器登录」，在弹出窗口中扫码登录百度网盘。
6. **开始转存**：设置网盘保存目录并点击开始转存，过程中可随时停止，下次打开可断点续跑。

> 以上为 Windows 图形界面快速步骤；Linux / macOS、命令行用法及详细参数见下文。

## 核心功能

- **多格式导入与去重**：支持 CSV / TSV / TXT / XLSX / XLSM，自动规范化并去重同一 `surl`（兼容 `/s/1xxxx` 与 `/share/init?surl=xxxx`），自动提取 URL 或文本中的提取码。
- **递归扫描与自动分批**：突破单个分享链接内文件数上限（默认每批 480 个文件，会员可调高），按源目录分组并分批转存，避免跨目录混乱与重名空目录。
- **断点续跑与状态落盘**：
  - CLI 使用 `.batch-work/state.jsonl` + `.batch-work/progress/<key>.json` + `.batch-work/results.csv`。
  - GUI 使用本地 SQLite（`gui_state.db`）+ `progress/<key>.json`，关闭重启后可继续未完成任务。
- **风控保护与严格判定**：
  - 仅 `errno=0`（及 `errno=4` 且返回“文件已转存”）视为成功；`errno=12` 按失败/部分失败处理，避免只建目录误报成功。
  - `errno=2` 且提示“文件已存在”归类为内容已存在（百度按 MD5 去重），跳过而不无效重试。
  - 命中 `errno=-62`、验证码、HTTP 403/429 等风控信号时自动冷却或停止。
- **配套工具**：内置无需登录的链接失效检测脚本（`check_links.py`、`check_links_page.py`、`merge_check_results.py`）和 Excel 清洗审计脚本（`prepare_links_xlsx.py`）。

## 环境要求与安装

- **Python 3.10+**（使用 GUI 需系统 Python 附带 `tkinter`，Windows/macOS 官方安装包默认包含，Linux Debian/Ubuntu 可安装 `python3-tk`）
- 如需 GUI 的「浏览器登录」功能，需本机已安装 Chrome、Chromium 或 Edge 浏览器

安装依赖：

```bash
# Linux / macOS
python3 -m pip install -r requirements.txt

# Windows（PowerShell / CMD）
py -3 -m pip install -r requirements.txt
```

运行离线单元测试（无需联网与 Cookie）：

```bash
python3 -m unittest discover -s tests -v
```

## GUI 用法

```bash
# Linux / macOS
python3 gui_app.py

# Windows（或直接双击 start_gui.bat）
py -3 gui_app.py
```

界面操作流程：

1. **导入链接**：支持 `.csv` / `.tsv` / `.txt` / `.xlsx` / `.xlsm`，自动去重并展示原表行号。
2. **浏览器登录**：启动隔离的临时浏览器窗口打开 `https://pan.baidu.com/`，用户手动扫码/账号登录后通过本机 CDP 自动获取内存态 Cookie，登录完成后自动关闭临时浏览器并清理临时目录。
3. **配置参数**：
   - `保存根目录`：网盘保存根目录（不能为 `/`），默认 `/批量转存`。
   - `每批链接数`：默认 500（第 1–500 条保存到 `/批量转存`，501–1000 条保存到 `/批量转存2`，以此类推）。
4. **开始 / 继续**：支持「停止」「跳过当前」「重试未完成」「清空导入」「导出结果」。
   - 提取码长度不为 4 位时自动标记为「提取码不完整」并跳过。
   - 遇到密码错误、链接失效自动跳过；遇到 IP 风控或非密码类异常自动停止，方便排查后继续。

## CLI 用法

### 1. 仅解析预览（不联网）

```bash
python3 batch_transfer.py links.example.csv --dry-run
python3 batch_transfer.py links.example.txt --dry-run
```

### 2. 提供登录 Cookie

在浏览器登录 `pan.baidu.com`，按 `F12` → Network → 刷新 → 任选一条发往 `pan.baidu.com` 的请求 → Request Headers → 复制完整 `Cookie` 字符串（必须包含 `BDUSS`）。

**Linux / macOS：**

```bash
export BAIDU_COOKIE='BDUSS=...; STOKEN=...'

# 先试跑 5 条
python3 batch_transfer.py links.csv --limit 5

# 全量运行（中断后重跑同一命令即可自动续传）
python3 batch_transfer.py links.csv --base-dir /批量转存 --batch-size 480
```

**Windows PowerShell：**

```powershell
$env:BAIDU_COOKIE = 'BDUSS=...; STOKEN=...'
py -3 batch_transfer.py links.csv --limit 5
py -3 batch_transfer.py links.csv --base-dir /批量转存 --batch-size 480
```

也可将 Cookie 放入受限权限的本地文件，避免进入 Shell 历史：

```bash
# Linux / macOS（建议 chmod 600）
export BAIDU_COOKIE_FILE="/path/to/cookie.txt"
python3 batch_transfer.py links.csv
```

```powershell
# Windows PowerShell
$env:BAIDU_COOKIE_FILE = 'C:\path\to\cookie.txt'
py -3 batch_transfer.py links.csv
```

### 3. 常用 CLI 参数

```text
--base-dir /批量转存          网盘目标根目录（不能是 /）
--batch-size 480             单批文件数，非会员建议 480，会员最高 2000
--limit 900                  仅处理接下来 N 条未完成链接
--start 0                    从第 N 条未完成链接开始（0-based）
--scan-only                  仅递归扫描统计文件数与体积，不执行转存
--batch-sleep 1.2            每批转存后的等待秒数
--scan-sleep 0.15            列目录间隔秒数
--mkdir-sleep 0.2            建目录间隔秒数
--link-sleep 0.8             每个链接之间的等待秒数
--risk-sleep 300             命中风控/验证码时的冷却秒数
--max-retry 4                单批最大重试次数
--max-depth 30               分享目录最大递归深度
--max-consecutive-failures 8 连续失败达到次数后自动停止
--work-dir .batch-work       状态、断点与结果目录
--dry-run                    只解析输入文件，不联网
--quiet                      减少终端日志输出
```

### 4. 大规模链接（1 万+）建议跑法

1. **先估容量**：执行 `--scan-only --limit 50`，查看 `.batch-work/results.csv` 的 `bytes_total` 估算总空间占用。
2. **分批串行**：单账号避免并发；建议每轮 `--limit 800`～`900`，遇到百度按 IP 频控时更换出口 IP 或等待后直接重跑续传。
3. **自动保护**：连续失败默认达到 8 次会自动停止，避免触发更严格风控。
4. **结果核对**：`status=done` 的链接重跑会自动跳过；`partial` / `failed` 会继续尝试。`files_exists` 表示本账号网盘已有相同 MD5 内容，并非本次新落盘。

## 输入格式

### Excel / CSV / TSV（推荐）

- 支持 `.xlsx` / `.xlsm`（读取第一张工作表）、`.csv`、`.tsv`。
- 列名支持英文及中文别名：
  - 链接：`url` / `link` / `share_url` / `链接`
  - 提取码：`pwd` / `password` / `code` / `extract_code` / `提取码`
  - 名称：`name` / `title` / `备注` / `名称`
  - 目标子目录：`target` / `save_to` / `目录` / `目标目录`
  - 备用提取码（CLI 支持）：`alt_pwd` / `alternate_pwd` / `备用提取码`
- GUI 导入还支持无表头的两列 `.xlsx`（第 1 列链接、第 2 列提取码）。
- 提取码优先级：URL 中 `?pwd=` 参数 > 提取码列 > 文本中显式标注（如 `提取码：xxxx`）。无提取码的公开链接留空即可。
- 示例见 [links.example.csv](links.example.csv)：

```csv
url,pwd,name,target
https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv,abcd,示例资源A,资料/2026/A
https://pan.baidu.com/s/1XyZ_12345-67890,efgh,示例资源B,
```

### TXT 纯文本

每行一条链接（支持 `#` 注释行），示例见 [links.example.txt](links.example.txt)：

```text
资源A https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv?pwd=abcd
https://pan.baidu.com/s/1XyZ_12345-67890 提取码：efgh
https://pan.baidu.com/share/init?surl=1QwErTyUiOpAsDfGhJkLzX 提取码: 1234
```

## 辅助脚本：清洗与失效检测

```bash
# 1. 将 Excel 清洗为 links.cleaned.csv 与 input.audit.csv（识别被 Excel 篡改的提取码）
python3 prepare_links_xlsx.py links.xlsx ./out

# 2. 用 /share/verify 检测链接与提取码（无需登录；高频易触发 -62 风控）
python3 check_links.py links.cleaned.csv --out check_results.csv

# 3. 用分享页 /share/init 检测剩余链接是否存活（404/失效文案即失效）
python3 check_links_page.py links.cleaned.csv --verify-results check_results.csv \
  --out check_page_results.csv --workers 10 --interval 0.06

# 4. 合并两次检测结果并生成报告
python3 merge_check_results.py
```

## 安全说明

- **Cookie 仅存内存 / 环境变量**：
  - CLI 仅从 `BAIDU_COOKIE` 或 `BAIDU_COOKIE_FILE` 读取 Cookie，绝不落盘保存，也不会写入 `state.jsonl`、`results.csv` 或终端日志。
  - GUI 通过本机临时浏览器登录后仅将 Cookie 保存在进程内存中，不写入 `gui_state.db` 或导出 CSV，关闭程序即清空；临时浏览器 profile 在退出时自动删除。
- **网络外联边界**：
  - 全部网络请求仅发往百度网盘官方域名（`pan.baidu.com` / `yun.baidu.com`），以及浏览器登录期间的本机回环调试端口（`127.0.0.1` 随机端口，已限制 `--remote-allow-origins=http://127.0.0.1:<port>`）。
  - 输入 URL 严格校验为百度网盘域名且 `surl` 仅允许字母/数字/`_`/`-`，防止 SSRF 与路径穿越。
  - 异常日志中自动对 `BDUSS`、`STOKEN`、`BDCLND`、`bdstoken`、`sekey` 等敏感凭证做脱敏处理。
- **使用建议**：
  - 强烈建议直接从源码运行，不要运行来源不明的预编译可执行文件。
  - 请勿将包含个人 Cookie、状态数据库（`gui_state.db`、`.batch-work/`）或真实分享清单的文件提交到公共代码仓库（`.gitignore` 已默认忽略常见敏感产物）。
  - 详细安全与代码审查记录见 [REVIEW.md](REVIEW.md) 与 [audit_report.md](audit_report.md)。

## 已知限制

- 仅支持百度网盘个人分享链接（`/s/...` 与 `/share/init?surl=...`），暂未适配企业分享链接（`/e/...`）等格式。
- 依赖百度网盘网页端私有接口，若百度变更接口参数、响应结构或错误码，可能需要相应更新适配。
- 转存速度、单次文件数上限与总容量受账号会员等级、网盘剩余空间及百度风控策略（如 `-62` 验证码、IP 限流）制约。
- 未内置多账号轮换、代理池或自动验证码识别功能。

## 目录结构

- `gui_app.py` / `start_gui.bat`：Tkinter GUI 入口
- `gui_link_loader.py`：CSV / TSV / TXT / XLSX 链接解析与去重
- `gui_state.py`：GUI 的 SQLite 状态库封装
- `gui_transfer.py`：GUI 后台转存线程
- `browser_login.py` / `baidu_login_verify.py`：本机浏览器 CDP 登录与登录态校验
- `batch_transfer.py`：命令行批量转存主程序
- `baidu_core/`：核心转存引擎（客户端、递归扫描、分批转存、对账）
- `prepare_links_xlsx.py`：Excel 链接表清洗与审计脚本
- `check_links.py` / `check_links_page.py` / `merge_check_results.py`：链接失效检测与结果合并脚本
- `tests/test_offline.py`：离线单元测试（不联网、不使用真实 Cookie）
- `links.example.csv` / `links.example.txt`：输入格式示例
- `REVIEW.md` / `audit_report.md`：安全与代码审查报告

## 许可证与上游致谢

- 本项目采用 **MIT License** 开源，详见 [LICENSE](LICENSE)。
- `baidu_core/` 目录核心转存逻辑源自上游项目 [mrzhangeh/baidupan-transfer](https://github.com/mrzhangeh/baidupan-transfer)（MIT License），其原始许可声明保留在 [baidu_core/UPSTREAM_LICENSE](baidu_core/UPSTREAM_LICENSE)，特此致谢。

## 免责声明

本工具仅供个人对合法拥有访问权限的资源进行备份整理与技术学习交流使用。使用本工具时，请自觉遵守《中华人民共和国网络安全法》等相关法律法规以及百度网盘服务协议，不得用于侵犯他人知识产权、传播违规内容或恶意高频请求等不当用途。因使用本工具导致的账号受限、数据异常或其他任何直接/间接损失，均由使用者自行承担责任。
