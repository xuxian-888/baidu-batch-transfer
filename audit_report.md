# 开源项目与病毒审计记录

## 调研结论

没有找到同时满足全部要求的现成项目。最接近的是：

- `hxz393/BaiduPanFilesTransfers`：Tkinter GUI，支持多行链接批量转存，但没有扫码登录、断点续跑和 IP 风控自动停止。
- `qjfoidnh/BaiduPCS-Go`：命令行工具，主分支没有扫码登录；PR #362 增加了网页扫码登录，但不是 GUI。
- `mrzhangeh/baidupan-transfer`：适合单个链接内几千到几万个文件的递归分批转存，自带 Web 界面，不支持多链接队列和扫码登录。

因此本工具采用自写 Tkinter GUI + 已审计的 `mrzhangeh` 转存核心 + 浏览器登录。

## 审计对象

### 1. hxz393/BaiduPanFilesTransfers

源码审计结果：

- 网络请求目标只有 `https://pan.baidu.com`。
- 未发现 `subprocess`、`os.system`、`eval`、`exec`、`socket` 或 PowerShell 调用。
- `base64` 只用于解压内置窗口图标，未用于隐藏代码或可执行文件。
- Cookie 保存在本地 `config.ini`，属于工具自身功能。
- 未使用其预编译 EXE。

### 2. qjfoidnh/BaiduPCS-Go 与 PR #362

- 主分支没有二维码登录代码。
- PR #362 新增 `client/http_client.go` 和 `main.go` 中的扫码登录逻辑。
- 扫码流程只访问 `passport.baidu.com` 与 `pan.baidu.com`。
- 其中的 `otto` JavaScript 引擎只执行固定 `generate_gid()` 片段，用来生成 UUID，没有执行远端脚本。
- 未运行该项目的任何二进制文件；本项目登录改为浏览器登录，不再实现扫码协议。

### 3. mrzhangeh/baidupan-transfer 核心

- `requests` 请求目标只有 `pan.baidu.com`。
- 未发现外部上报地址、混淆代码、动态执行或文件外传逻辑。
- 只复制了 `app/core` 下的转存相关代码，许可证为 MIT，见 `baidu_core/UPSTREAM_LICENSE`。

### 4. 本工具新增代码

- `gui_app.py`：Tkinter 界面，无网络请求。
- `gui_link_loader.py`：本地 CSV/TSV/XLSX/TXT 解析。
- `gui_state.py`：本地 SQLite 状态库。
- `gui_transfer.py`：转存线程，只通过 `baidu_core` 访问 `pan.baidu.com`。
- `baidu_login_verify.py`：浏览器登录后的登录态校验辅助。
- `browser_login.py`：只在本机启动 Chrome/Edge，参数固定为临时 profile 和百度网盘 URL；通过本机 CDP 读取 Cookie，不使用 shell 拼接命令，不向其他域名发送数据。
- 未发现 `eval`、`exec`、`os.system`、PowerShell 或非百度域名请求。
- Cookie 只保存在内存中，不写入 SQLite；退出程序后需要重新浏览器登录。

## 结论

未发现病毒、后门、远程下载执行或非百度域名外传迹象。建议继续从源码运行；不要从第三方网盘下载未经核对的预编译 EXE。
