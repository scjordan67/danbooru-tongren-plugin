# Changelog

本项目遵循 [Semantic Versioning](https://semver.org/)。

## [1.1.0] - 2026-04-18

### Added

- 新增 `[network]` 配置段：
  - `api_base_url`：可切到 Danbooru 反代 / 镜像
  - `proxy`：HTTP / SOCKS 代理（API + 图片下载都经此）
  - `image_proxy`：仅替换图片 URL 的主机，保留路径
- HTTP 403 / 422 / 429 错误时给出针对性排障提示
- User-Agent 改为遵循 Danbooru 推荐格式（Mozilla/5.0 + 项目链接）

### Fixed

- 国内用户被 Cloudflare 阻断导致 HTTP 403 的常见场景，现可通过配置代理或镜像绕过

## [1.0.0] - 2026-04-18

### Added

- `/tongren` 与 `/tr` 命令：从 Danbooru 搜索并发送同人图
- 支持英文 tag 直接检索与中文词条自动 LLM 翻译
- LLM `TongrenAction`：由麦麦在对话中自主判断是否搜图
- 三档 rating 开关：`allow_safe` / `allow_questionable` / `allow_explicit`
  - 默认仅 `allow_safe = true`，R18 默认关闭
- 命令级 `rating:` 覆盖（仅能收紧）
- 可选 Danbooru `login` + `api_key` 配置（突破匿名 2-tag 限制，访问 R18）
- 每聊天冷却限速、单次数量上限、图文发送
- 三档全关时拒绝检索（避免退化为无过滤）

### Security

- 匿名模式下 Danbooru 默认屏蔽 questionable / explicit，可保证 R18 不会泄漏
- `allow_explicit` 必须显式置为 `true` 才可返回 R18 内容
