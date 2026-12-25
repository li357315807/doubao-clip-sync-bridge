# 豆包剪切板同步（岛仔本地插件 + 本机桥接）

为 [岛仔（Daozai）](https://github.com/Renly1994/xiaotang-daozai) 提供的本地自用独立状态页插件与配套本机回环桥接服务，用于将 Windows 剪贴板（文字、富文本、图片）与豆包输入法「超级互传」双向同步。

> **使用范围说明**：本桥接调用豆包输入法非公开接口，仅限个人学习与本机自用，无官方公开集成/分发授权；协议行为分析参考开源项目 [BrimDeck](https://github.com/MoFeng2223/BrimDeck)（Apache-2.0），代码为纯 Python / JavaScript 独立重写（见 `NOTICE` 与 `LICENSE`）。

## 目录结构

- `plugin/`：岛仔插件本体（`plugin.json`、`main.js`、`cover.png`）
- `bridge/`：本机 Python 回环桥接服务（Python 3.14+ 纯标准库，仅监听 `127.0.0.1:18732`）
- `tests/`：离线回归与插件校验脚本（无需真实豆包账号）

## 快速安装与使用

### 1. 启动本机桥接（默认强制 Bearer 配对凭据）

- **后台常驻 + 开机自启**：双击或运行 `bridge\install_autostart.cmd`（重启后自动保持 Bearer 鉴权模式），窗口会输出配对凭据文件路径（`bridge\token.txt`）及凭据值。
- **前台手动运行**：`python bridge/doubao_bridge.py`（按 `Ctrl+C` 停止）。
- **完全停止并移除开机自启**：双击或运行 `bridge\remove_autostart.cmd`。

### 2. 在岛仔中安装本地插件

1. 打开岛仔「设置 → 插件 → 已安装 → 开发者工具 → 安装本地插件…」，选择 `plugin\plugin.json` 并启用。
2. 在插件详情页点击「授权数据源」：
   - 回环地址：`http://127.0.0.1:18732/status`
   - 配对凭据（Bearer）：填入 `bridge\token.txt` 中的内容并保存。
3. 在岛上打开「豆包剪切板同步」→ 点击右上角「登录豆包」→ 在弹出的独立浏览器窗口扫码登录。
4. 登录成功后，确认将通过豆包云端同步文字/富文本/图片，再主动打开「自动同步」与「本机互传」开关即可开始同步。

## 状态控制的区别

| 操作 | 作用范围 | 是否继续后台同步 |
| --- | --- | --- |
| **暂停同步**（关闭「自动同步」开关） | 仅暂停本机桥接自动收发，不退出豆包登录 | 否（随时再打开即恢复） |
| **退出登录** | 通知豆包服务端下线本机，删除本地加密凭据，并清空最近记录、通知与统计 | 否（需重新扫码登录） |
| **停用插件**（在岛仔设置里关闭插件） | 隐藏岛上功能页并停止岛仔轮询 `/status` | **是**（独立后台桥接进程仍会按当前开关运行） |
| **停止桥接**（运行 `bridge\remove_autostart.cmd`） | 结束本机桥接进程并移除开机自启 | 否（彻底停止一切剪贴板监听与网络通信） |

## 安全与隐私设计

- **本机鉴权**：默认所有 `GET /status` 与 `POST /action` 强制校验 48 位随机 Bearer Token（`bridge/token.txt`），并拒绝带浏览器 `Origin` / `Sec-Fetch-Site` 头及非本机 `Host` 头的跨站请求。
- **默认不自动同步**：登录完成后默认保持 `local_sync=false`，由用户主动开启。
- **默认不回传正文**：`/status` 的最近记录、岛上提醒与系统通知默认只返回时间、方向与类型/字数，不回传剪贴板正文；插件「显示最近收发记录」默认关闭。如需开启正文预览，可在 `%APPDATA%\DaozaiDoubaoSync\config.json` 中手动将 `"show_preview"` 改为 `true`。
- **凭据加密与日志隔离**：扫码使用全新临时浏览器目录，不读取默认浏览器；豆包 Cookie 经 Windows DPAPI（当前用户）加密保存在 `%APPDATA%\DaozaiDoubaoSync\identity.dat`；事件日志绝不记录剪贴板正文，自动跳过带密码管理器隐私标记（`CanIncludeInClipboardHistory=0`）的内容。
- **可靠交互**：`cancel_login` 毫秒级即时中断登录流程；快速动作严格区分 `succeeded` / `pending` / `failed`，手动发送仅在确认成功后清空草稿并支持 `request_id` 幂等防重；设备列表操作绑定稳定设备 ID 与明确目标开关状态（`set_device_sync`），避免刷新重排或连点误操作。

## 离线测试

```powershell
python -I -c "import sys; sys.path.insert(0, 'tests'); import selftest; selftest.run_js_unit_tests(); selftest.run_review_regression_tests()"
& 'D:\Daozai\daozai.exe' --plugin-test plugin\plugin.json
```

## 许可

代码与原创封面按 MIT License 开源（详见 `LICENSE` 与 `NOTICE`）。
