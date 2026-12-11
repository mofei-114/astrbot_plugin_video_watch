# 我会陪你刷视频

<div align="center">
  <img src="./logo.png" alt="我会陪你刷视频" width="180">
</div>

<div align="center">
  <p><strong><code>astrbot_plugin_video_watch</code> · 深度为 <a href="https://github.com/menglimi/astrbot_plugin_private_companion"><code>astrbot_plugin_private_companion</code></a> 私人陪伴插件量身定制的抖音 + 哔哩哔哩（B站）双平台多模态视频陪伴扩展</strong></p>
  <p>
    <a href="https://github.com/AstrBotDevs/AstrBot"><img src="https://img.shields.io/badge/AstrBot-%3E%3D4.27.2-blue" alt="AstrBot"></a>
    <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.10%2B-3776AB" alt="Python"></a>
    <a href="./metadata.yaml"><img src="https://img.shields.io/badge/Version-1.4.0-f472b6" alt="Version"></a>
    <a href="https://github.com/menglimi/astrbot_plugin_private_companion"><img src="https://img.shields.io/badge/Tailored%20for-private__companion-4a7c50" alt="Tailored for private_companion"></a>
    <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License: MIT"></a>
  </p>
</div>

让你的陪伴角色真的看得懂视频、记得住看过的内容、按自己的作息与心情刷片，并自然地把好视频分享给你。

> **定位亮点**：`我会陪你刷视频`（`astrbot_plugin_video_watch`）并非普通的链接解析工具，而是**深度为 [`astrbot_plugin_private_companion`](https://github.com/menglimi/astrbot_plugin_private_companion)（「我会永远陪着你」）私人陪伴插件量身打造的视频陪伴扩展**——从角色作息门禁、W1/W2/W3 记忆分层隔离到控制台 6 套同款主题全面对齐；同时**未安装 `private_companion` 时也能优雅独立运行**，开箱即用。

---

## 为 `private_companion` 量身定制的深度联动

如果你正在使用 [**`astrbot_plugin_private_companion`**](https://github.com/menglimi/astrbot_plugin_private_companion) 私人陪伴插件，本插件会在运行时零侵入自动发现并深度融合进同一套陪伴生命节奏中：

1. **以角色当前状态、作息与陪伴节奏为主控（`RoleBrowseGate`）**
   - 不做生硬的定时机械刷屏：每次自主刷片与 B 站评论区 `@`/回复互动前，都会先经过 `RoleBrowseGate` 读取 `private_companion` 中的角色实时状态、作息时间、当下心情与近期互动节奏，由角色自己判断「此刻合不合适刷视频」「要不要只静默看一会」「合不合适去 B 站评论区回 `@`」。
2. **严格遵守 `private_companion` 的记忆分层与隔离（W1 / W2 / W3）**
   - 全程只通过官方桥接 API 与陪伴插件通信，绝不越权改写内部数据库；静默看片内容需达到晋升分（或开启软模式低权重记录）才会受控写回 W2/W3 陪伴记忆与日程，并严格执行每日写回上限（`daily_activity_cap`），杜绝低质刷片污染角色核心记忆。
3. **控制台深度对齐 `private_companion` 的 6 套同款主题与大白话体验**
   - 内置「我会陪你刷视频」可视化面板直接对齐 `private_companion` 的 **6 套同款主题**：日间 **庭院 / 晨雾 / 暮色 / 高对比** 与夜间 **夜读 / 深林**（支持顶栏一键切换、跟随系统，并在 AstrBot 沙箱内通过服务端持久化保存），保持一致的温暖排版与零技术术语的引导式大白话配置体验。
4. **未安装 `private_companion` 亦可优雅独立运行**
   - 如果你尚未安装 `private_companion`，插件的所有被动看片注入、6 个对话工具（含全文记忆检索与片段回看）、可视化控制台以及独立兜底主动分享模式均可完整流畅运行，零报错、零强制依赖。

### `v1.4.0` 重点更新

- **B 站评论区真 `@` 分享与双视角防吞评**：支持在 B 站视频评论区直接 `@` 绑定主人分享好片，内置单次无重试防重复发评与「游客 + 登录双视角」评论可见性回检，精准识别并记录吞评状态。
- **B 站收藏夹投喂池与可编辑人设兴趣画像**：支持填写 B 站收藏夹作为自主刷片投喂源，并在控制台直接编辑、AI 辅助生成角色兴趣画像，与主动挑片软调序协同生效。
- **视频封面卡片墙与防 SSRF 封面代理**：历史已看记录升级为可视化封面卡片墙（含历史存量封面静默补齐）；内置严格官方 CDN 域名白名单 + 公网 DNS / 非公网 IP（含 CGNAT / IPv4-mapped）校验 + 真实光栅魔数嗅探的安全封面代理。
- **抖音评论区 `@` / 回复互动与联网搜索复用**：基于单例共享浏览器新增抖音评论区通知监听与楼中楼回复（严格默认关闭、默认仅回复主人、独立日限额与最小回复间隔、验证码即熔断绝不绕过），与 B 站共享同一套评论区联网搜索与角色状态门禁。
- **抖音三合一便捷登录、防复活退出与私信白名单**：支持网页扫码、一键推送二维码到 QQ 与应急凭证导入三种登录方式，退出登录彻底清理残留会话防自动复活，启动与状态面板支持在线验活；抖音私信同步支持三合一好友白名单与轮询失败指数退避降噪。
- **首轮 VLM 喜好搭便车减半调用与关键帧 `_no_save`**：当品味复评模型与首轮看片模型一致且首轮已输出人格喜好与打分时，自动跳过冗余二轮复评调用；关键帧与临时视觉分片统一标记 `_no_save` 避免污染宿主持久化目录。
- **长视频独立解析通道与 `-1` 无上限配额**：超阈值长视频可自动路由至专属低成本多模态模型通道；18 项每日/单轮配额上限统一支持填 `-1` 表示不设上限。
- **评论 `@` / 待看免占每日额度与「主人推荐」低权重加权**：主人评论区 `@` 与待看清单观看默认不消耗每日刷片额度（仍准确统计 token），同步补齐口味表与陪伴记忆，并在自主挑片时以可配置温和权重留意主人推荐方向而不绑架角色本味。
- **W3 活动回执精简防 `private_companion` 记忆污染**：拆分 W3 活动回执与 W2 观看记忆内容，W3 `checkpoint` 仅保留平台、标题、作者与来源元信息、严禁写入视频剧情摘要，W2 同步强化「第三方视频观看记录，非角色亲身经历」边界标识。
- **B 站 RSA-OAEP 静默续期与国内接口代理隔离**：支持凭 `ac_time_value` 自动执行 RSA-OAEP Cookie 静默续期，同时确保国内视频接口与代理配置清晰隔离，避免代理异常拖垮直连体验。

### `v1.3.3` / `v1.3.2` / `v1.3.1` 重点更新

- **6 分区清晰配置页、向量语义检索模型可选配置与全非流式 LLM 请求（`v1.3.3`）**：控制台设置页重构为「通用配置 / 高级通用 / B 站配置 / 高级 B 站 / 抖音配置 / 高级抖音」6 个作用域清晰的子页（跨子页修改统一原子保存），在「高级通用」中支持直接下拉选择 AstrBot 宿主向量模型；全插件所有 LLM 请求统一走非流式并由 `understanding_timeout_s` 统一控制总超时。

- **暖纸编辑风引导向导与 AstrBot 市场安全合规（`v1.3.2`）**：4 步引导配置向导全面精修（顶部身份与对话主模型卡、当前配置 4 格快照防误覆盖、第 3 步 B 站 `@` 白名单快捷绑定、第 4 步 6 套主题一键试色与 2×2 生态自检卡），全量代码严格对齐 AstrBot 插件市场安全规范（纯 `astrbot.api.logger` 与 `data/plugin_data/` 规范路径）。

- **B 站评论 `@` 白名单与 `private_companion` 私聊用户绑定**：在控制台直接粘贴 B 站 UID 或个人空间主页链接绑定到对应的私聊陪伴对象；回复评论默认自动跟随 AstrBot 当前对话主模型（告别廉价任务模型）、读取完整人设并校验第三方视频归属避免误读，同时将互动记忆精准写回该私聊作用域（彻底消除 `unknown/bot_self`）。
- **统一 8 槽智能模型分工**：视觉理解、语音转写、角色状态门禁、人格喜好复评、评论回复、自主挑片、QQ 分享文案与跨视频主题汇总 8 个模型槽位在控制台集中管理；默认零额外调用，按需指定 `__chat__` 或专属模型即可进一步提升陪伴细腻度。
- **人格化视频喜好评价**：看片时默认同轮注入当前生效角色的安全人格品味（零私聊隐私、0 额外开销），在保持画面/台词严格客观的前提下输出 `超爱 / 喜欢 / 一般 / 不感冒` 与贴合人设的打分及理由，并联动主动分享筛选与低契合 UP 暂避。
- **AstrBot 沙箱主题持久化**：控制台所选主题自动保存到插件本地 SQLite 偏好表，在受限 iframe 沙箱或重新打开页面后稳定保持。

---

## 核心特性

1. **内置「我会陪你刷视频」可视化引导面板（零术语、6 套同款主题、三步开箱）**
   - 直接在 AstrBot 后台侧边栏打开 **我会陪你刷视频** 页面，全程图形化点选完成配置，**无需手找或手填任何登录凭证、密钥或数字 ID**。
   - **三步引导向导**：
     1. 页内手机扫码登录 B 站 / 抖音专用小号（实时状态轮询、过期一键刷新）；
     2. 卡片点选视频理解模型、备用视觉模型、语音转写模型与可选抖音私信白名单好友；
     3. 一键套用陪伴场景预设，并当场粘贴一条视频链接试看验收。
   - **长期记忆工作台**：在面板内直接搜索已看视频库、置顶收藏与冷归档、浏览/生成跨视频主题整理、查看双门禁审计并一键恢复误杀视频、管理待看备忘录以及试测角色状态门禁。

2. **抖音 + B 站双平台多模态视频理解与精准片段回看**
   - 自动识别聊天中的抖音短链/长链/分享口令/QQ 卡片/转发卡片，以及 B 站 `BV` / `av` / `b23.tv` / `bili2233.cn` / `/opus/` 图文动态与 QQ 小程序卡片。
   - **B 站 100% 纯 HTTP 栈（无需浏览器）**：自动维护设备指纹并获取低码率 MP4、官方 **AI / CC 字幕**、高信噪比 **提纯弹幕**、精选热评、首页推荐、分区热门与搜索；内置字幕商业广告段过滤与广告识别。
   - **四级自适应多模态理解（全非流式统一超时）**：
     1. 非流式原生 MP4 直传（所有模型请求统一走非流式，由 `understanding_timeout_s` 统一控制单次理解总超时）
     2. 场景切换优先关键帧 + 音频联合理解 / STT 语音转写
     3. 纯关键帧 JPEG + AI 字幕 / 提纯弹幕 / 元信息 / 热评（内置 AstrBot 静默删图守卫）
     4. 字幕 / 弹幕 / 元信息 + 热评诚实兜底（绝不脑补）
   - **精准片段回看（`rewatch_video_segment`）**：当对方追问视频某一段的具体画面或台词时，可按秒数或 `MM:SS`（单次上限 180 秒）定向精查并给出客观核实结论。

3. **长期观看记忆与知识管理（v1.3.0 新增）**
   - **全文 + 可选语义检索（`search_watched`）**：基于 SQLite FTS5 中文分词索引（零额外依赖、缺失自动降级）检索过往看过的视频标题、摘要、标签与热评；可选开启宿主 Embedding 向量混合检索，并自动关联已生成的跨视频主题总结。
   - **跨视频主题整理（`topic_digest`，默认关闭按需开启）**：按分区或共同标签聚合多条同类已看视频，周期性或手动综合提炼跨视频共识、分歧与各自亮点。
   - **双门禁审计与误杀恢复**：对入库过滤、角色状态门禁、晋升分门禁记录结构化审计日志；可选保留被拦视频摘要（`keep_rejected_digests`），支持在面板中查看拦截原因并一键恢复。
   - **摘要新鲜度刷新、重要度评分、置顶与冷归档**：支持对历史低置信度 / 纯元信息摘要发起手动或后台刷新（递增版本并保留原观看时间）；按自评分、分享次数与置顶状态计算重要度，支持重要视频一键置顶与超期低重要度视频安全冷归档（独立归档表，不丢历史）。
   - **自然口味理由（`taste_reason`）**：记录为什么喜欢或不太合胃口的一句话原因，让后续对话聊起口味与偏好时更自然真实。

4. **多源有机刷片、可配置待看备忘录与可选评论互动**
   - **多源发现与轮换探索**：融合 B 站首页推荐（WBI `rcmd`）、常看 UP 近 3 天新作、中文分区热门与抖音发现流，配合来源轮换、20% 跨圈探索、自刷低分 UP 自动跳过与单轮请求预算护栏。
   - **待看备忘录（Watchlist / `save_to_watchlist`）**：对方安利的视频链接、BV 号、UP 主或主题会自动记入待看清单并在有空刷片时优先观看；v1.3.0 支持自定义有效期（设为 `0` 即**永不过期**）、临期主动提醒（避免过期遗忘）与可选过期软降权保留。
   - **角色门禁保护的 B 站评论区 `@` / 回复互动（默认关闭按需开启）**：与 `RoleBrowseGate` 协同判断回复时机、范围与每日限额。

5. **B 站默认 QQ 智能三级分享 & 可选抖音私信陪伴**
   - **B 站 → QQ 默认智能三级降级**：所有 B 站视频分享默认直接在 QQ 中完成，按以下顺序智能降级，零孤儿投递、零重复链接、零生硬体积提示：
     1. 短小 H.264 MP4 直发 + 角色自然感想消息
     2. NapCat 官方签名 B 站 QQ 小程序卡片 + 角色感想消息
     3. 纯净 B 站链接 + 角色感想消息
   - **可选抖音私信陪伴（`@register_platform_adapter("douyin")`）**：全插件共享唯一隐身 Edge / Patchright 进程，支持在抖音私信中与白名单好友收发文本、图片及转发视频卡片，并可通过 `cross_channel_context_hint` 与 QQ 聊天自然衔接语境。
   - **从旧版 `astrbot_plugin_douyin_watch` 无缝自动迁移**：首次启动自动检测并安全迁移旧版浏览器配置、私信好友映射表与 SQLite 观看记录。

---

## 环境要求与安装

- **AstrBot**：`>= 4.27.2`（推荐 `4.29+` 以获得完整的内置「我会陪你刷视频」可视化面板与模型卡片选择器）
- **Python**：`>= 3.10`
- **推荐搭配**：[`astrbot_plugin_private_companion`](https://github.com/menglimi/astrbot_plugin_private_companion)（非强制，未安装也可独立完整使用）
- **FFmpeg / ffprobe**：建议安装并加入 `PATH`，用于关键帧与音频抽取（缺失时自动降级到字幕/元信息路径）
- **可选抖音浏览器后端**（仅抖音推荐流 / 抖音私信需要；**B 站全部功能纯 HTTP 无需浏览器**）：
  - `patchright>=1.50.0` + 系统已安装的 Microsoft Edge（默认 `msedge`）或 Chrome，无需额外下载 Chromium

### 安装方式

1. **AstrBot 后台安装（推荐）**
   - 在 AstrBot 插件市场搜索 **我会陪你刷视频**，或在 **插件管理 → 安装插件 → 从 Git 安装** 填入：
     ```text
     https://github.com/mofei-114/astrbot_plugin_video_watch
     ```
2. **手动安装**
   ```bash
   cd <AstrBot根目录>/data/plugins
   git clone https://github.com/mofei-114/astrbot_plugin_video_watch.git
   pip install -r astrbot_plugin_video_watch/requirements.txt
   ```
3. 重载 AstrBot 后，点击左侧菜单 **插件页面 → 我会陪你刷视频**，按三步引导扫码与点选即可完成全部配置。

---

## 指令与对话工具

绝大多数操作都可以在「我会陪你刷视频」可视化页面完成；同时保留完整聊天指令（`/video` 主指令组，及 `/douyin`、`/bili` 快捷别名）：

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/video watch <链接、BV号或作品ID>` | 所有用户 | 手动观看并输出抖音/B站多模态解读摘要 |
| `/video hot [all\|douyin\|bilibili] [条数]` | 所有用户 | 纯 HTTP 拉取抖音热搜与 B 站热门榜 |
| `/video browse [关键词]` | 所有用户 | 手动执行一次跨平台自主刷片发现 |
| `/video share <链接或关键词> [all\|qq\|douyin]` | 管理员 | 按 QQ / 抖音通道测试推送 |
| `/video douyin_login` / `/douyin dm_login` | 管理员 | 截取抖音登录二维码发到聊天扫码登录 |
| `/video bili_login` / `/bili login` | 管理员 | 生成 B 站登录二维码发到聊天扫码登录 |
| `/video dm_status` | 所有用户 | 查看抖音与 B 站账号登录态及 QQ 智能分享策略 |
| `/video selftest` | 所有用户 | 运行双平台全链路非破坏性自检 |
| `/video status` | 所有用户 | 查看今日观看/分享计数、角色门禁、熔断器与陪伴联动状态 |
| `/video reset_breaker` | 管理员 | 人工核验后手动解除验证码/限流熔断冷却 |

### 对话工具（LLM Tools）

| 工具名 | 说明 |
| --- | --- |
| `video_watch(url, depth="standard")` | 观看并解读抖音或 B 站链接、分享文案、BV 号或作品 ID |
| `video_hot(platform="all", limit=10)` | 获取抖音实时热搜与/或 B 站热门视频榜 |
| `video_browse(keyword="", platform="all", limit=5)` | 浏览推荐流、热门榜或按关键词跨平台搜索视频候选 |
| `rewatch_video_segment(target, start_s, end_s, question)` | 回看并精查视频指定时间片段（单次最多 180 秒） |
| `save_to_watchlist(target, note="")` | 将对方安利的视频、BV 号、UP 主或主题存入待看备忘录（支持可配置 TTL / 永不过期） |
| `search_watched(query, platform="all", top_k=5)` | 从本地长期观看记忆（FTS5 全文 + 可选向量 + 跨视频主题整理）中检索以前看过的视频 |

> 注：双平台全链路自检可通过 `/video selftest` 指令或 WebUI 仪表盘「一键全链路自检」按钮随时运行，不占用常驻对话工具配额。

---

## 致谢与生态

- 特别致谢 [**`astrbot_plugin_private_companion`（「我会永远陪着你」）**](https://github.com/menglimi/astrbot_plugin_private_companion) 带来的温暖陪伴生态、记忆分层理念与 6 套疗愈主题设计；`我会陪你刷视频` 正是围绕这套私人陪伴体验从底层到界面深度量身定制的视频扩展。

---

## 安全边界与免责声明

- **默认保守、所有进阶特性均按需开启**：后台自主刷片（`auto_browse_enabled`）、B 站评论区 `@` 互动以及 v1.3.0 的全部长期记忆进阶功能（语义向量检索、跨视频主题整理、定时摘要刷新、冷归档、拦截保留等）默认均关闭，由用户按需启用。
- **绝不绕过验证码与反爬挑战**：一旦检测到验证码、滑块、登录失效或风控限流，立即中止并进入熔断冷却，绝不自动绕过或重复刷屏。
- **专号隔离**：登录抖音或 B 站账号时，强烈建议使用**专用小号**并在私信白名单中仅勾选本人账号。
- **免责声明**：本项目仅供个人学习研究与个人陪伴辅助使用，请严格遵守各平台服务条款与相关法律法规。

---

## 开发测试

```bash
pip install httpx aiosqlite Pillow cryptography qrcode pytest pytest-asyncio
node --check views/dashboard/app.js
pytest -p no:cacheprovider -v tests/
```

基于 [MIT License](./LICENSE) 开源。
