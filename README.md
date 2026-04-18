# 同人图插件 (Danbooru)

> 适配 MaiBot / 麦麦 Bot。调用 [Danbooru](https://danbooru.donmai.us) API 搜索并发送同人图。
>
> 参考逻辑：[saberlights/lolicon-setu-plugin](https://github.com/saberlights/lolicon-setu-plugin)
> 原插件只能搜色图，本插件目标是通用同人图检索，**默认安全（R18 关闭）**。

## 功能

- `/tongren` 或 `/tr` 命令从 Danbooru 精确搜图
- 同时支持 **英文 tag**（如 `hatsune_miku`、`blue_archive`）与 **中文词条**（如 `初音未来`、`原神` 可莉）
  - 中文会调用 LLM 自动翻译成 Danbooru 英文 tag
- **LLM Action**：让麦麦在对话中自己判断是否搜图（例如群友说 "想看看可莉的图"）
- 三档 rating 开关：`safe` / `questionable` / `explicit`，**默认仅 safe**
- 冷却限速、数量限制、图文发送

## 安装

1. 把 `tongren_plugin` 文件夹放进 MaiBot 的 `plugins/` 目录
2. 首次启动时会自动生成 `config.toml`
3. 依赖：`httpx`（大多数麦麦环境已自带；若缺失，`pip install httpx`）

## 使用

### 命令

```text
/tongren [数量] [tag ...]   （/tr 是短别名）

/tongren hatsune_miku       —— 一张初音图
/tr 3 初音未来               —— 3 张初音图（中文自动翻译）
/tr 原神 可莉                —— 中文组合
/tr miku rating:safe         —— 临时收紧到 safe
/tr 2 blue_archive 1girl     —— 多 tag 组合
/tongren help                —— 查看帮助
```

### 由麦麦自动触发

插件同时注册一个 LLM Action：当你自然地在群里说「来张初音的图」「想看看原神同人」之类的内容时，
麦麦会自己决定是否调用 Danbooru 帮你搜一张。可以在 config 里用 `enable_action = false` 关闭。

## 配置 `config.toml`

```toml
[plugin]
enabled = true
enable_command = true      # /tongren /tr 命令
enable_action  = true      # LLM 自动搜图

[features]
allow_safe         = true   # general + sensitive
allow_questionable = false  # 边缘内容
allow_explicit     = false  # R18（默认关闭 ⚠️）

default_num       = 1       # 未指定数量时默认几张
max_per_request   = 10      # 单次上限
cooldown_seconds  = 10      # 每聊天冷却
api_timeout       = 20.0
prefer_size       = "large" # original / large / preview
show_caption      = true    # 图片前是否附作品信息

[network]
api_base_url = "https://danbooru.donmai.us"  # 可改成镜像
proxy        = ""   # 例：http://127.0.0.1:7890 或 socks5://127.0.0.1:1080
image_proxy  = ""   # 例：cdn.donmai.us；仅替换图片主机

[auth]
login   = ""   # 可选：Danbooru 用户名
api_key = ""   # 可选：Danbooru API Key
```

### 遇到 HTTP 403 怎么办

Danbooru 走 Cloudflare，对部分 IP（尤其是国内运营商 / 云服务器）会直接 403。解决方式有三：

1. **配代理**：在 `[network]` 下把 `proxy` 设为你的本机代理，例如 `http://127.0.0.1:7890`。API 请求与图片下载都会经过它。
2. **换镜像**：如果你有 Danbooru 反向代理站，把 `api_base_url` 改成它即可。
3. **走自己的图片反代**：有些 CDN 只反代图片不反代 API，这时 `api_base_url` 保持官方，但 `image_proxy` 填你自己的图片反代主机（只替换域名，保留原始路径）。


### 关于匿名 vs. 登录

| 模式 | 最多 tag 数 | R18 内容 |
|------|-------------|----------|
| 匿名（默认）   | **2**        | ❌ 不可访问 |
| 填写 login+api_key | 无限制 | 受配置开关控制 |

Danbooru 登录后去 **My Account → API Key** 即可生成 api_key。

### rating 覆盖规则

命令里可临时加 `rating:safe / rating:questionable / rating:explicit`，
**只能收紧，不能突破配置上限**。例如 config 关闭 explicit，命令里写 `rating:explicit` 会被降级到 safe 并附警告。

## 常见问题

- **只返回「没找到匹配…」** ：说明 tag 太严格或 tag 拼写和 Danbooru 不一致，换个更常见的 tag。
- **中文翻译失败** ：说明当前 MaiBot 没有可用 LLM，或冷门词汇 LLM 判断不出 Danbooru tag。请直接用英文 tag。
- **图片发送失败** ：多数是原图过大导致下载超时或超过 QQ 上限。把 `prefer_size` 改成 `"large"` 或 `"preview"`。
- **想完全关掉 R18** ：保持 `allow_questionable = false` 和 `allow_explicit = false` 即可，这也是默认。

## 致谢

- [Danbooru](https://danbooru.donmai.us) —— 世界最大的动漫艺术数据库
- [saberlights/lolicon-setu-plugin](https://github.com/saberlights/lolicon-setu-plugin) —— 提供了命令设计与参数解析思路

## License

MIT
