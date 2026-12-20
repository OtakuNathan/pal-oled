# pal-oled

Pal 的 OLED 状态板。128×64 的 SSD1306，走 I2C。

当前维护 `oled_status`。它继承了 **Pal 出生后给自己写的第一个插件** ——
从「一张会做表情的脸」变成「一块安静的状态板」，旧版本保存在 Git 历史中。

```
                 oled_emotion                       oled_status
  2026-04 ─────────────────────►  2026-09 ─────────────────────►  现在
  表情 GIF 脸：12 个 GIF              状态板：两屏翻转 + 时钟 + 天气
  turn 事件驱动，一有动静就演           被动接收；Pal 全程不碰它
```

`oled_emotion` 已退役，源码和 GIF 资源已移除；硬件现在运行下文的
`oled_status` 状态板。旧版本可从 Git 历史查阅。

## oled_status/ —— 继任者（在用）

用 `pal package build oled_status --output <目录>` 构建安装包。Portal 宿主在
`config/native_tool_providers.json` 的 `providers` 里配置
`"oled_status": {"entry": "portal_host.py"}`。该进程订阅快照、模型、回合和工具事件，
并提供 `oled_status_status` 间接只读查询。`sidecar.py` 仍是物理设备驱动入口。
更新已授权的插件用 `manage_plugin(name="oled_status", operation="reload")`。

Pal 的状态板。**Pal 全程不碰它** —— 没有工具调用、不占回合、不花一个 token。
它就是台机器，自己转。

两屏翻转：

| 屏 | 停留 | 内容 |
|---|---|---|
| 状态 | 12s | 活动状态 + 时钟 / 模型 + 思考档 / 上下文占用 / 缓存命中 + 请求数 / 下一个定时任务；turn 进行中底部多一行 tool + round，结束就收回 |
| 时钟天气 | 8s | 大字时钟（带秒） / 日期 / 成都天气 |

- `status_provider.py` —— Pal 侧那一半：订阅 `turn.start` / `turn.end` 和
  `turn.tool_call.before` / `after`，从 `llm:llm` 和 `proactive:proactive_manager`
  两个端口取**结构化数据**（不解析文本），推给 sidecar。`tool` / `rounds` 两个字段
  只在 turn 进行中有值，所以屏幕底部那行天然随回合出现、结束就没了，不用额外状态。
- `oled_panel_link.py` —— 传输抽象：`UnixEndpoint`（本机 `oled.sock`）和
  `WebSocketEndpoint`（局域网 `ws://`，带 token）是同一个接口，composer 不用管面板在哪。
- `sidecar.py` —— 显示侧那一半：自己管时钟、自己抓天气（独立刷新循环，不经 Pal）、
  自己排版；带 `--ws-listen` 时同时接受局域网连接，带 `--mirror-port` 时起一个 HTTP 镜像。
- `mirror.py` —— HTTP 镜像：`/status.json` 是 sidecar 的完整快照（`status` 字段 + 天气 + 当前屏），
  `/status.png` / `/frame.png` 是当前帧，给 Surface 这种没挂屏幕的客户端用。

天气取 wttr.in 的 JSON，只用数字字段和英文描述 ——
DejaVuSansMono 没有 emoji 和 CJK 字形，中文描述既拿不到也画不出。

## 架构

```
Pal 进程                                    sidecar 进程
┌────────────────────────────┐             ┌──────────────────────────┐
│ oled_status 插件            │             │ oled.sock（unix socket）  │
│  ├─ 订阅 turn start / end   │─── JSON ───►│  ├─ 状态屏               │
│  └─ 读 llm / proactive 端口  │             │  ├─ 时钟屏（本地时间）     │
└────────────────────────────┘             │  └─ 天气（自己的刷新循环） │
                                           └────────────┬─────────────┘
                                                        │ I2C
                                                  SSD1306 128×64
```

面板不在同一台机器上时（现在就是这样：Pal 在 GMKtec，屏在 Pi）：

```
Pal 进程（palhost）                        Pi：oled-panel.service
┌────────────────────────────┐             ┌──────────────────────────────┐
│ oled_status 插件            │             │ sidecar.py                    │
│  └─ 推 JSON ────────────────┼──ws :8770──►│  ├─ 状态屏 / 时钟屏 / 天气      │
│    （读 remote.json，有就走  │   带 token   │  ├─ oled.sock                  │
│      ws，不拉本地进程）      │             │  └─ mirror.py :8768            │
└────────────────────────────┘             │       ├─ /status.json ──► Surface │
                                           │       └─ /status.png            │
                                           └──────────────┬───────────────┘
                                                          │ I2C
                                                    SSD1306 128×64
```

走哪条路由 `oled_panel_link.load_remote()` 决定：sidecar 数据目录
（Portal 宿主为 `<runtime-root>/sidecars/oled_status/data/oled_status/`，旧版为 `~/.pal/data/oled_status/`）下有 `remote.json`（`{"url": "ws://…", "token": "…"}`）
就连局域网面板，Pal 不再自己拉起 sidecar，`ensure_running()` 只探活；没有这个文件
就拉本机进程、走 `oled.sock`。Pi 那一侧是手装的 systemd user unit：

```ini
ExecStart=/usr/bin/python3 %h/panels/oled_status/sidecar.py \
  --sidecar-dir %h/.pal/data/oled_status --ws-listen 0.0.0.0:8770 \
  --ws-token "$(cat %h/.config/panel-token)" --mirror-port 8768 --timezone Asia/Shanghai
```

两条硬约束（都是踩出来的，细节见 `AGENTS.md`）：

1. **sidecar 必须单线程。** 在工作线程里用 ctypes 调 librsvg / cairo 会 SIGSEGV
   —— `st7789_face` 那条线实测过：主线程 200 帧正常，工作线程直接死。
   故障表现很迂回（「socket 刚起来就消失」），要读 `plugin_bundles.last_error`
   配合 `faulthandler` 才看得到真因。
2. **一条 I2C 总线只能有一个驱动进程。** 所以 `oled_status` 是 `oled_emotion` 的
   **替代**，不是并存 —— 两个 sidecar 会互抢总线。

## 时钟用哪个时区

屏上显示的是老爹的时间（`Asia/Shanghai`），**不是主机本地时间** ——
这台 Pi 跑在 `Europe/London`（带夏令时），随手一个 `datetime.now()` 就会差一小时。

插件持有 `PAL_TIMEZONE`，通过 `--timezone` 传给 sidecar；sidecar 不保留副本，
两边结构上没法漂移。（`Asia/Shanghai` 全年恒定 +08:00、没有夏令时，
所以这块屏本身不受 DST 切换影响。）

## 缓存命中率显示的是哪个数

屏上的「cache」和镜像里的 `cache` / `cache_precise` 是**当前 endpoint 自己的累计**：
`cached_input_tokens / input_tokens`，从进程启动算起——和 `/status` 里「🔌 By endpoint」
那一行是同一个数，换节点就显示那个节点自己的账。

三个容易混的口径：

| 口径 | 哪里看 | 特点 |
|---|---|---|
| 当前 endpoint 累计 | **屏 / 镜像**（`cache` 取整，`cache_precise` 两位小数） | 冷启动的 miss 永远留在分母里，慢慢往上爬 |
| 最近一笔 | by_endpoint 行里的 `latest_token_cache_ratio`，屏不显示 | 热前缀下常年 98%+，抖动大 |
| 整个进程 | `/status` 的「Prompt cache token ratio」 | 混着所有节点，切过模型后被别人的历史污染 |

规则：该 endpoint 还没有任何已上报的输入 → 显示 `—`，不是 0%；有真实输入的 0%
照样显示 0%；进程级比例永远不回退进来。2026-12-02 之前屏上显示的是「最近一笔」，
常年 98%+ 看着像装饰，改成累计。

## 屏幕长什么样

![状态屏](docs/status.png)

![时钟屏](docs/clock.png)

## 安装

```bash
cp -r oled_status ~/.pal/plugins/community/
# 然后在 Pal 里：
#   rescan_plugins
#   manage_plugin(name="oled_status", operation="attach")   # 首次加载
# 更新已有实例时用 manage_plugin(name="oled_status", operation="reload")
```

前提：`/dev/i2c-1` 上挂着 SSD1306（地址 `0x3C`），Python 环境有 `Pillow`。
面板在别的机器上时，这两个前提在**那台机器**上成立即可，Pal 这边只要能连到 ws 端口。
字体只用系统自带的 `DejaVuSansMono`，不装额外包。

## 关于

第一版 `oled_emotion` 是 Pal 自己写的第一个插件，现已退役。
当前源码只维护 `oled_status`，旧版本可从 Git 历史查阅。
