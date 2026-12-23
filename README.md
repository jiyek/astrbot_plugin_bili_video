# B站视频搜索

AstrBot 插件：用户给一个视频需求，插件搜索 B 站、计算匹配置信度，选出最匹配的一个视频，下载并合并为 MP4 后直接发送。

## 功能

- 支持关键词搜索，也支持直接给 `BV` 号或 B 站视频链接。
- 按标题、简介/标签、UP 主、B 站结果顺序和播放量综合计算置信度。
- 置信度不足时不会乱发视频，而是列出前 3 个候选让用户补充关键词。
- 自动选择不超过配置上限的最高画质；文件超过大小限制时自动尝试更低画质。
- 优先下载 DASH 视频流和音频流，用 ffmpeg 无损封装为 MP4。
- 完成后的 MP4 保存到插件数据目录，按保留期和容量上限自动淘汰。
- OneBot 先发送文字摘要，再单独发送视频。

## 安装

把整个 `astrbot_plugin_bili_video` 目录放到 AstrBot 的 `data/plugins/` 下，然后在 WebUI 重载插件。

`requirements.txt` 中的 `imageio-ffmpeg` 会在插件加载时由 AstrBot 自动安装。它会提供一个可用的 ffmpeg，无需用户另外配置。

也可以不使用内置版本，手动安装系统 ffmpeg，或在插件配置里填写 `ffmpeg_path`。

## 使用

```text
/b站视频 Bad Apple
/搜视频 初音未来 千本樱
/bvid BV1xx411c7mD
/b站视频 https://www.bilibili.com/video/BV1xx411c7mD
```

视频指令为 `/b站视频`、`/B站视频`、`/搜视频`、`/bvid`。`/b站` 和 `/bili` 由 `bili_whale` 用于浏览和日记管理。

在私聊或 @bot 时，可以用自然语言要求交付视频文件。

```text
帮我把b站上关于鬼畜全明星的视频发过来
搜索b站上猫咪的视频下载发我
把这个视频下载发过来 BV1xx411c7mD
下载 https://www.bilibili.com/video/BV1xx411c7mD
```

前置触发需要 B 站平台名、BV 号或链接，以及明确的下载或发送动作。「去 B 站逛逛」「搜点猫咪视频看看」和分享链接聊内容都留给主模型，由 `bili_whale` 负责自主浏览与日记。单独发送 BV 号或链接默认进入对话。开启 `auto_download_bare_link` 可恢复这类消息的直接下载。

如果当前消息通过上下文指向 B 站视频，例如「把刚才那条下载成 MP4 发我」，主模型可调用 `bilibili_download_video`。工具接单后在后台搜索、下载并发送结果，和视频指令共用队列、用户冷却及并发限制。同一轮只接单一次。

## 配置

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `enable_natural_language` | `true` | 是否在私聊或 @bot 后直接拦截明确的 B 站文件交付请求 |
| `auto_download_bare_link` | `false` | 是否直接下载单独发送的 BV 号或 B 站链接，仅在自然语言前置触发开启时生效 |
| `sessdata` | 空 | 可选，登录 B 站后复制 Cookie 中的 `SESSDATA`，可提高可下载画质 |
| `buvid3` | 空 | 可选，通常留空，插件会自动申请访客标识 |
| `proxy` | 空 | 可选 HTTP 代理，如 `http://127.0.0.1:7890` |
| `max_height` | `1080` | 最大画质高度，`0` 表示不限制 |
| `max_file_mb` | `100` | MP4 大小上限，`0` 表示不限制 |
| `video_upload_limit_mb` | `100` | 发送大小上限；实际画质同时受它和 `max_file_mb` 限制，`0` 表示不额外限制 |
| `min_confidence` | `30` | 最低置信度（%），低于该值只返回候选；填 `0` 表示始终下载最高分结果 |
| `max_concurrent_downloads` | `1` | 同时下载和封装的任务数 |
| `max_queued_downloads` | `4` | 接单总数可比并发下载数多出的名额 |
| `user_cooldown_seconds` | `30` | 同一平台用户两次成功接单的间隔 |
| `download_timeout_seconds` | `180` | 下载、候选重试和封装的总时长上限 |
| `max_videos_mb` | `500` | 成品总容量，超额时优先淘汰最早使用的 MP4 |
| `video_ttl_hours` | `72` | 成品保留期，从保存或最近一次成功发送起算 |
| `request_timeout` | `25` | 网络请求超时（秒） |
| `cache_ttl_hours` | `24` | 缓存清理周期（小时） |
| `ffmpeg_path` | 空 | 指定 ffmpeg 路径，留空自动查找 |

> `SESSDATA` 等同于登录凭据，请勿把配置文件或日志发给别人。

## 工作原理

1. 用 B 站 WBI 签名接口搜索视频；没有登录也会自动申请 `buvid3` 访客身份。
2. 对搜索结果做文本匹配打分，标题完全命中会得到较高置信度，播放量和 B 站原始排序只作为辅助。
3. 读取视频的 `cid` 和播放地址：
   - DASH：分别下载视频流、音频流，再用 ffmpeg `-c copy` 合并成 MP4。
   - 渐进式：直接下载 B 站已经封装好的 MP4。
4. 按画质、编码兼容性（优先 H.264）和估算体积排序，选第一个不超过限制的候选。
5. 合并完成后把 MP4 移动到插件数据目录的 `videos/`，再通过 AstrBot 的 `Comp.Video` 发送。

## 视频保存位置

```text
data/plugin_data/astrbot_plugin_bili_video/videos/
```

文件名格式为 `视频标题_BV号.mp4`。同名文件会追加随机标识。成品在插件启动和任务结束时检查配额与保留期。`cache/` 保存临时分片，任务结束后按五分钟间隔检查过期缓存。

### 清理旧目录

等旧下载和发送任务结束，再重载视频插件。随后可以归档或删除源码目录 `data/plugins/astrbot_plugin_bili_video/videos/` 内的旧 MP4。下面的 PowerShell 命令只预览当前目录下的普通 MP4 文件。

```powershell
$legacy = '<AstrBot目录>\data\plugins\astrbot_plugin_bili_video\videos'
$folder = Get-Item -LiteralPath $legacy -ErrorAction Stop
if ($folder.FullName -ne $legacy -or $folder.LinkType) { throw '请核对旧目录' }
$files = Get-ChildItem -LiteralPath $folder.FullName -File -Filter '*.mp4' |
    Where-Object { -not $_.LinkType }
$files | Select-Object Name, Length, LastWriteTime
```

核对列表后，可在同一 PowerShell 会话中运行 `$files | ForEach-Object { Remove-Item -LiteralPath $_.FullName -Confirm }`，逐个确认删除。保留目录里的说明和其他非 MP4 文件。新版的自动清理使用插件数据目录。

## 稳定性改进

- 搜索接口成功但无结果时，正常尝试备用关键词或提示未找到，避免把空结果误报成接口故障。
- 下载失败时优先尝试不同分辨率，避免三个尝试名额都被同画质的不同编码占满。
- 音轨与视频轨共享文件大小预算，超限时在合并前停止；取消下载会清理临时分片。
- 保存成品使用独占文件名；取消请求时等待已启动的保存操作结束，避免清理仍在读取的源文件。

开源参考：[yt-dlp 的 Bilibili 提取器](https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/bilibili.py)覆盖 DASH、渐进式流和分段源，可作为后续扩展下载能力的参考。本版保留现有异步接口和搜索匹配逻辑，没有新增下载器依赖。

## 注意事项

- 付费课程、地区限制、需要大会员的视频可能拿不到播放地址。
- 清晰度受 B 站账号和视频本身限制；未登录时通常只能拿到 360P/480P/720P。
- QQ 对视频大小和时长有平台限制。插件默认把 `video_upload_limit_mb` 限制为 100 MB，并自动降到更小画质；如果仍发不出去，可继续降低该值。
- 请仅下载你有权保存和使用的内容，并遵守 B 站用户协议和版权要求。
