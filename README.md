# ProxyDesk v1.5（Tkinter 单文件版）

按给定的视觉规范重做的桌面版代理池工具。**单文件、仅标准库**，双击即可运行，
不依赖 PySide6 / aiohttp。

```bat
python proxydesk_tk.py
:: 或双击 启动.bat
```

首次运行会在本目录生成 `proxydesk_v15.db`（SQLite），删除它即恢复空池。

---

## 一、功能

- **概览**：可用 / 冷却 / 总数三块统计，最近 12 条动态。
- **代理列表**：表格展示启用状态、地址、协议、响应耗时、归属地、状态、失败次数、
  最近错误；支持搜索、多选、检测选中、启用/停用、删除。
- **添加代理**：单条填写（地址/端口/协议，端口可输入、可校验）和批量粘贴
  （每行一条，支持 `socks5://1.2.3.4:1080` 前缀，无前缀按默认协议），
  添加后自动投递检测。
- **设置与日志**：校验地址、超时、并发数可改并持久化；运行日志可查看。
- **右上角「一键检测」**：把池内全部代理投递到后台线程检测。

检测逻辑不是「端口通不通」，而是**真的经过代理访问回显地址**：

| 上游协议 | 实现方式 |
|---|---|
| HTTP / HTTPS | `urllib` + `ProxyHandler`（HTTPS 目标自动走 CONNECT） |
| SOCKS5 | 手写握手（方法协商 → CONNECT → 应答校验），再在 socket 上发 HTTP 请求 |
| SOCKS4 / 4a | 手写 9 字节请求 + 域名扩展，校验 `0x5A` 应答 |

结果写回数据库：成功记耗时与出口 IP；失败记录 `异常类型: 原因`；
连续失败 3 次状态转为「冷却」，避免一直拿坏代理去试。

---

## 二、文件结构

```
proxydesk_v1.5/
├── proxydesk_tk.py   # 单文件程序（约 900 行，含常量、控件、页面、检测、存储）
├── 启动.bat          # 双击运行
├── README.md         # 本文件
└── proxydesk_v15.db  # 首次运行后生成
```

代码分层（同一文件内）：

| 区块 | 内容 |
|---|---|
| 一、设计常量 | 颜色、尺寸、字体、业务默认值 |
| 二、数据与存储 | `ProxyRow` dataclass、`ProxyStore`（SQLite，参数化 SQL） |
| 三、可用性检测 | `ProxyChecker`（HTTP/SOCKS 两种链路） |
| 四、基础控件 | `RoundedCard`、`PrimaryButton`、`NavItem` |
| 五、页面 | `OverviewPage`、`ProxyListPage`、`AddPage`、`SettingsPage` |
| 六、主应用 | `ProxyDeskApp`（布局、导航、线程池、结果回填） |
| 七、工具与入口 | `parse_proxy_lines`、`--smoke` 自检、`main` |

---

## 三、与 v4（PySide6 版）的差异

| 维度 | v4 | v1.5 |
|---|---|---|
| 界面框架 | PySide6（Qt） | tkinter + ttk(clam) |
| 依赖 | aiohttp / aiohttp-socks / PySide6 / ip2region | 仅标准库 |
| 架构 | 引擎线程 + asyncio，SQLite 单写者 | 线程池 + 队列回填，SQLite 加锁 |
| 校验 | 多端点回退 + 总预算 + 归属地 | 单端点 + 超时；归属地暂未接入（显示 `-`） |
| 功能 | 一键启用/检测/关闭、监听服务、打包 | 检测/启停/删除/批量导入；未含本地监听服务 |
| 适合 | 正式使用与打包发布 | 界面方案验证、教学演示、快速上手 |

> 简化说明：v1.5 定位是「外观与交互先落地」的小版本，因此没有移植
> ip2region 归属地、本地 HTTP/SOCKS 监听、打包配置；需要这些能力请用 v4。

---

## 四、自检

```bat
python proxydesk_tk.py --smoke
```

会构建界面、切换页面并打印窗口/卡片/导航尺寸后退出，用于快速确认没有
布局异常（正常输出类似 `window=1280x760 card=1232x712 nav=200x40`）。
