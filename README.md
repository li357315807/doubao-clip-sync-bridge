# doubao-clip-sync-bridge

岛仔插件「豆包剪切板同步」（`li357315807.doubao-clip-sync`）的配套本机回环桥接服务。

## 功能

- 监听 Windows 剪贴板变化（纯文本、富文本 `CF_HTML`、PNG/DIB 图片）并与豆包输入法「超级互传」云端双向同步；
- 自动跳过密码管理器隐私标记（`CanIncludeInClipboardHistory=0`）与本地/远端回声防循环；
- 通过本机回环 HTTP 接口（`http://127.0.0.1:18732/status` 与 `/action`）供岛仔插件展示设备列表、最近收发记录与执行控制操作；
- 使用独立临时浏览器目录完成豆包扫码登录，登录态经 Windows DPAPI（当前用户）加密持久化。

## 环境要求

- Windows 10 / 11
- Python 3.14+（纯标准库即可运行，可选安装 Pillow 以支持 JPEG 转 PNG）
- 本机已安装 Edge 或 Chrome（用于扫码登录）

## 手动启动与停止

### 前台手动运行

```powershell
python bridge/doubao_bridge.py
```

按 `Ctrl + C` 停止服务。

### 安装后台常驻与开机自启

双击或运行：

```powershell
bridge\install_autostart.cmd
```

### 停止并卸载开机自启

双击或运行：

```powershell
bridge\remove_autostart.cmd
```

## 安全说明

- 仅监听本机回环 `127.0.0.1`，拒绝带浏览器 `Origin` / `Sec-Fetch-Site` 头或非本机 `Host` 头的跨站请求；
- 如需额外 Bearer Token 校验，可使用 `python bridge/doubao_bridge.py --require-token`；
- 事件日志（`%APPDATA%\DaozaiDoubaoSync\events.log`）只记录时间、类型、字节数与错误码，不写入任何剪贴板正文；
- 协议实现参考开源项目 [BrimDeck](https://github.com/MoFeng2223/BrimDeck)，调用豆包输入法非公开接口，仅限个人自用。

## 许可

MIT License
