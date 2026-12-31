<p align="center">
  <img src="icon.png" width="128" alt="BiliSponsorSkip 图标">
</p>

<h1 align="center">BiliSponsorSkip</h1>
<p align="center">在 Android 版哔哩哔哩中提示并自动跳过社区标记的特殊片段，并提供可配置的广告与界面净化功能。</p>
<div align="center">
<img src="https://count.getloli.com/get/@bilisponsorskip?theme=moebooru" alt="访问统计" />
</div>

<div align="center">
<img alt="GitHub release" src="https://img.shields.io/github/v/release/makabaka11/BiliSponsorSkip?style=flat-square&color=blue">
&nbsp;
<img alt="main repo downloads" src="https://img.shields.io/github/downloads/makabaka11/BiliSponsorSkip/total?style=flat-square&color=green&label=Github%20Repo%20Downloads">
&nbsp;
<img alt="Xposed repo downloads" src="https://img.shields.io/github/downloads/Xposed-Modules-Repo/io.github.makabaka11.bilisponsorskip/total?style=flat-square&color=yellow&label=Xposed%20Repo%20Downloads">
&nbsp;
<img alt="License" src="https://img.shields.io/github/license/makabaka11/BiliSponsorSkip?style=flat-square">
</div>


> [!IMPORTANT]
> 本项目基于 Xposed/LSPosed Hook 技术实现，目标应用更新可能导致 Hook 点变化，从而出现功能异常或无法加载。
>
> 如果遇到版本不兼容问题，请提交 Issue，并提供对应版本的 B 站客户端安装包（APK）、Android 版本、Hook 框架信息以及相关日志，方便进行适配测试。

## 功能

- 打开视频后查询“小电视空降助手 / BilibiliSponsorBlock”的公开片段数据。
- 在视频详情标题、竖屏播放器下方标题和横屏播放器上方标题前显示分类标签，并以网页端分类颜色标识。
- 对照上游在首页推荐与视频详情推荐卡片的封面左上角显示整片分类标签：只对进入可视区域的卡片解析 BVID，并通过 `POST /api/videoLabels/batch` 每批最多 100 个查询；使用独立 1 小时持久缓存，徽标挂在封面 View 自己的 Overlay 上随滚动移动，并在复用绘制前校验清理。可在设置中关闭“在推荐封面显示整片标签”。
- 在普通播放器和 Story 播放器的竖屏、横屏进度条中，用分类颜色标出特殊片段区间。
- 检测到已选择的片段时显示 Toast；实际跳过后显示分类和大致时长。
- 支持十二类片段并可按类别设置行为：赞助/恰饭、无偿/自我推广、独家访问/抢先体验、三连/互动提醒、精彩时刻/重点、过场/开场动画、鸣谢/结束画面、回顾/概要、离题闲聊/玩笑、填充内容/前黑/后黑、音乐中的非音乐部分、惊吓。
  - “独家访问/抢先体验”（`exclusive_access`）对照上游作为**整片标签**：`actionType=full`，默认仅显示整片标签，只提供“禁用 / 显示整片标签”两种行为，不参与区间跳过；进度条主色 `#008A5C`。
  - “精彩时刻/重点”（`poi_highlight`）对照上游作为**点跳转**：`actionType=poi`，默认手动询问（进入视频后在可交互播放器气泡中提供“跳转”），可切换为自动跳至位置、仅在进度条显示或禁用；主色 `#FF1684`，预览色 `#9B044C`。
- 支持总开关、自动跳过、提示开关、请求失败提示、最短片段时长、“快进到片段中间时仍跳过”，以及隐藏桌面图标（保留从 B 站内嵌模块设置重新显示入口）。
- 可选的 AI 服务默认关闭，按视频与分 P 持久保存识别结果。
- 在 B 站“我的 → 设置 → 空降助手 · AI 广告识别”中，单人版直接启用并保存即可配对，通用版填写自建 HTTPS 服务地址和客户端令牌。开启后按“赞助/恰饭”分类的显示、手动跳过或自动跳过策略处理，建议先用手动模式。重叠区间优先使用社区片段，AI 结果不参与社区投票。参见[服务端部署及隐私说明](server/README.md)。
- 开启标题标签和进度条标记后，AI 识别的赞助片段会在标题显示「AI 标记 · 赞助/恰饭」，同一分 P 同时有独立的社区和 AI 赞助片段时显示「社区 + AI · 赞助/恰饭」。进度条沿用分类颜色，AI 色块带点纹，社区色块为实心。手动和自动跳过提示按当前片段标注来源。无广告、AI 片段被社区结果覆盖或已关闭 AI 时不显示 AI 标识。
- 可在设置中开启播放器控制栏的提交按钮：
  - 在菜单中记录片段起止点并提交；
  - 提交草稿的开始、结束与精彩时刻时间显示到毫秒（`分:秒.毫秒`）；点击记录时直接读取当前宿主播放器的毫秒进度，提交时按上游协议发送三位小数的秒值；
  - 按分类使用上游支持的动作类型：“惊吓”以 `mute` 提交，“独家访问/抢先体验”以整片 `full`（时间段 `[0,0]`）提交，“精彩时刻/重点”以点 `poi`（起止时间相同）提交；
  - 对当前分 P 的已有片段赞同或反对；
  - 普通播放器与短视频模式均会按各自控制栏布局注入。
- 首次打开模块设置会生成随机的 36 位提交者 ID，也可自行替换。该 ID 仅用于空降助手 API 的提交和投票。
- 已合并上游 v1.5.0。短视频标签清理、重复跳过保护、分类颜色设置与定制过滤功能一并保留。整片标签和精彩时刻可以与 AI 广告区间同时显示。

### 广告与界面净化

以下功能均提供独立开关，并默认开启：

- 隐藏视频播放器下方的广告横幅（包括“直达优惠”卡片），收起横幅占用的空间；
- 隐藏视频暂停时出现的暂停页广告面板；
- 跳过冷启动开屏广告；
- 跳过从后台切回应用时出现的恢复广告；
- 过滤首页各频道中带有明确广告数据标记的信息流卡片；
- 过滤首页“推荐”频道中 `goTo`、`cardGoto` 或直播 URI 明确标记的直播卡片；
- 跳过全屏连续刷视频列表中带有 `isAd`、`adInfo` 或广告 `goto` 标记的视频；
- 隐藏视频详情页相关推荐中类型明确为 `CM` 的商业推广卡片；
- 移除底部导航中的“会员购”入口；
- 移除底部导航中间的“＋”发布按钮；
- 隐藏“我的”页面中的“游戏中心”卡片，并收起原卡片占用的空间。

同时隐藏“会员购”和“＋”发布按钮后，底部导航保留“首页、关注、我的”三个入口并自动均分。设置入口位于哔哩哔哩客户端的“哔哩空降助手设置”中；关闭模块总开关也会停用上述过滤功能。

推荐广告过滤只依据客户端返回的结构化广告字段，不匹配标题或简介中的“广告”“推广”等文字；未被客户端标记的软广、UP 主推广和视频内容植入不在此功能范围内。首页直播卡片过滤使用独立开关，只匹配 `goTo/cardGoto` 的 `live`、`live_rcmd` 或明确直播 URI，不影响直播分区、关注页、搜索结果或详情页推荐。

### 隐私与行为统计

“禁用行为统计上报”开关默认关闭。开启后会阻止 B 站通用 `Neuron`、旧版 `InfoEyes` 以及新式 Neuron Builder 产生的点击、曝光、页面浏览和播放器行为埋点。播放历史、视频与直播心跳、支付、账号、上传等业务接口不会被拦截。

该功能当前作用于宿主主进程，不承诺覆盖 Native/KMP 引擎、WebView JavaScript、其他进程、动态加载模块或业务接口附带的统计字段，也不会阻止 B 站下发远程配置。崩溃、网络、启动和图片诊断的五个已确认事件在共享入口与 Builder 中均会放行。

在客户端“我的 → 设置 → 哔哩空降助手”中开启“禁用行为统计上报”并保存，可对后续命中的事件生效；验证冷启动时建议强制停止 B 站再打开。诊断日志中的 `analytics blocking source installed` 表示该来源已安装，`analytics event blocked` 表示实际拦截到事件；每个来源每进程只记录首次拦截，不写入事件参数。该开关不清理开启前已缓存的统计事件。

## 工作原理

1. Hook `PlayerMoss` 请求/响应，读取当前分 P 的 `bvid` 和 `cid`。
2. 请求以下接口，优先读取本地 TTL 缓存；没有命中时再访问网络。保留当前分 P、分类已启用且受支持的四种动作：`skip` 区间跳过、受“允许片段静音而不是跳过”控制的 `mute` 静音区间、`full` 整片标签、`poi` 空降重点。上游的整片标签与点跳转不会当作普通区间跳过：

   ```text
   https://bsb.prts.cc/api/skipSegments/{SHA256(bvid)[0..4]}
   ```

3. 使用 DexKit 按稳定字符串动态定位播放器的状态、进度、时长和 seek 方法，不依赖易变化的混淆类名；首次定位成功后按宿主版本缓存方法签名，后续启动直接复用，不再重新扫描 dex。
4. 播放器进入片段范围时调用原生 seek，跳转至片段末尾。
5. 对于 `mute` 片段，进入范围时通过播放器公开的音量接口保存左右声道音量并设为 0，离开片段、切换视频、关闭设置或用户自行改音量时按上游语义恢复或放弃接管；不会跳转进度，也不计入跳过片段统计。
6. 对于 `poi` 重点，手动模式在尚未到达时显示“要跳到精彩时刻/重点吗？”交互气泡，点击后跳到该时间点；自动模式在播放到重点前直接跳到目标位置；仅在进度条显示时以高亮色点标记，不改变播放进度。
7. 对于 `full` 整片标签，仅在视频标题前显示对应分类标签，不绘制进度条区间，也不会因为分类行为设置触发跳过或静音。
8. 通过资源名、标题文本和播放器控件类型定位详情页、竖屏和横屏播放器中的标题及进度条：
   - 标题标签使用 `CompoundDrawable`；
   - 进度色块使用 `ViewOverlay`；
   - 不拦截宿主触摸事件。
9. 各安装阶段通过 `HookHealthTracker` 记录真实结果；宿主在全部检查结束后上报最终快照，独立设置页也会在打开时向正在运行的宿主主动查询。内嵌菜单直接订阅当前宿主进程的实时状态。
10. 广告与导航过滤优先使用宿主返回的数据标记、业务 ID 和 URI：
   - 首页信息流广告仅过滤带有明确广告字段的卡片，首页推荐直播卡片则按 `goTo/cardGoto` 的直播类型和明确直播 URI 独立过滤；
   - Story 全屏视频列表按 `StoryDetail` 的广告状态、`adInfo` 和广告专用 `goto` 过滤；
   - 详情页相关推荐在组件生成前排除 `RelateCardType.CM`，避免广告卡片占位；
   - 底部导航按结构化 `tabId`、URI 和发布类型移除“会员购”和“＋”发布项，兼容 `bilibili://mall/homepage` 等服务端实验值，并保持内部数据与界面数量一致；
   - 行为统计开关在事件进入 Neuron、InfoEyes 和 Neuron Builder 的统一 Java/Kotlin 入口时丢弃事件，不采用域名阻断，避免误伤业务接口；
   - 视频详情广告横幅和“我的”页游戏中心卡片使用资源名、标题及子入口组合识别，避免依赖会变化的推广文案。

> [!NOTE]
> DexKit 的 native library 必须在 APK 中保持未压缩和页对齐，供 LSPosed 模块 ClassLoader 直接加载。请勿将 `jniLibs.useLegacyPackaging` 改回 `true`。

## AI 广告识别架构

手机和电视根据近期请求的耗时与失败记录选择线路。三条线路共用一个任务库，切换线路时继续查询原任务。经 Altare 转发的请求由客户端加密，在 ColoCrossing 设备入口解密。

[查看架构图](docs/architecture/BiliSponsorSkip-architecture.png) · [矢量图](docs/architecture/BiliSponsorSkip-architecture.svg) · [PDF](docs/architecture/BiliSponsorSkip-architecture.pdf) · [draw.io 源文件](docs/architecture/BiliSponsorSkip-architecture.drawio)

## 兼容性

| 项目 | 要求或状态 |
| --- | --- |
| Android | 7.0（API 24）及以上 |
| Hook 框架 | LSPosed，Xposed API 82 及以上 |
| 模块包名 | `com.retrsoft.bilisponsorskip` |
| 定制版历史验证 | 粉版 `tv.danmaku.bili` 9.4.0、9.5.0；9.15.0、9.18.0（LSPatch 1.2-487） |
| 上游真机验证 | 粉版 `tv.danmaku.bili` 9.4.0、9.5.0、9.25.0（9.25.0 现代详情身份 Hook 率 12/12）；国际版 `com.bilibili.app.in` 6.11.0（Hook 率 12/12，现代详情身份与通知桥） |
| 声明作用域 | 粉版、概念版、Play 版、HD 版 |

9.18.0 已在蓝叠中验证安装、启动、视频播放、首页广告与直播卡片过滤、底栏隐藏、游戏中心隐藏、详情相关推荐广告过滤，以及 Neurons、InfoEyes、Neuron Builder 行为统计拦截。新旧首页解析、底栏状态和 Neuron Builder 均按接口结构识别；真机、社区片段自动跳过和其他实验版详情页路径尚未完成本轮验证。

其他版本虽然包含在作用域内，但播放器实现可能随客户端更新而变化。遇到问题请附带下方诊断日志。

## 安装与使用

本项目支持三种运行方式。

### 方式一：LSPosed 框架加载（需要 Root）

适用于已经安装 Magisk、KernelSU 等 Root 环境，并配置 LSPosed 框架的设备。

1. 从 [Releases](https://github.com/makabaka11/BiliSponsorSkip/releases) 下载模块 APK 并安装。
2. 打开 LSPosed 管理器。
3. 在“模块”列表中启用 BiliSponsorSkip。
4. 在作用域（Scope）中选择需要支持的 B 站客户端：
   - 粉版；
   - 概念版；
   - Play 版；
   - HD 版。
5. 强制停止 B 站客户端并重新打开。

首次启动后，可以点击桌面上的“哔哩空降助手”图标进入设置。

在“服务器连接”中可选择预置地址 A（默认，`https://bsb.prts.cc`）、地址 B（`https://bsb.mugendaimewtype.com`），或填写自定义 HTTP/HTTPS 服务器根地址。点击“测试连通性与延迟”会实际读取片段 API 响应，显示完整 HTTP 请求耗时；保存后片段查询、提交、投票、用户名和贡献统计均使用所选地址。内嵌设置中需再点击外层“保存”。

服务器连接弹窗采用无滚动视图的紧凑布局：说明文案精简为两至三行，预置地址与操作按钮保持单行并按可用宽度自动调整字号，“恢复默认”和“测试连通性与延迟”并排，底部仅保留“取消 / 保存”；测试状态显示后全部控件仍完整位于同一屏内。独立 MD3 与内嵌宿主样式均已应用该布局。

### 方式二：LSPatch 加载（无需 Root）

适用于没有 Root 权限，但希望使用 Xposed 模块功能的设备。

1. 安装 LSPatch。
2. 准备 BiliSponsorSkip 模块 APK 和对应版本的 B 站客户端 APK。
3. 使用 LSPatch 修补 B 站客户端：
   - 添加本项目作为模块；
   - 完成重新打包。
4. 安装生成后的 APK。
5. 启动 B 站客户端。

> [!NOTE]
> LSPatch 兼容性可能受到目标应用签名校验、完整性检测影响。部分 B 站版本可能需要关闭应用自动更新。如果重新打包失败，请确认 LSPatch 版本与 Android 系统版本兼容。

### 方式三：内嵌模块版本（无需 Root）

适用于没有 Root、不希望安装 LSPatch，或希望直接安装使用的用户。内嵌版本与 LSPatch 方式原理一致，仅提前完成模块注入。

获取方式：

1. 自行使用 LSPatch 将模块嵌入目标版本的 B 站客户端；
2. 从项目 [Telegram 发布频道](https://t.me/bilisponsorskip) 获取已经打包好的版本。

> [!TIP]
> 默认仅启用“赞助/恰饭”。建议首次使用时保持默认设置，确认跳过行为正常后再开启其他分类。

## 日志与排错

手机版意外退回桌面后，重新打开应用，在「我的 → 设置 → 哔哩空降助手 → 退出诊断」查看。Android 11 起列出最近 5 条主进程退出记录，包括崩溃、无响应、内存不足和更新等原因。请按时间对应，不能仅凭退出记录判断故障归属。旧系统可查看最近一次捕获到的 Java 异常。

模块在应用私有目录保留最近一次未捕获 Java 异常的时间、异常类型与部分栈帧，不保存异常消息，不自动上传。原生崩溃、系统强制结束或宿主自行处理的异常可能没有 Java 记录。需要协助时点「复制诊断」，附上发生时间和当时的操作即可。

模块同时输出 LSPosed 日志和一份持久诊断文件。粉版日志路径为：

```text
/sdcard/Android/data/tv.danmaku.bili/files/BiliSponsorSkip.log
```

通过 ADB 查看最新日志：

```shell
adb shell tail -n 200 /sdcard/Android/data/tv.danmaku.bili/files/BiliSponsorSkip.log
```

其他客户端请将路径中的包名替换为对应作用域包名。

日志可能包含：

- BVID；
- CID；
- 播放器混淆类名；
- 异常堆栈。

日志不会包含：

- 登录凭据；
- Cookie；
- 账号信息。

### 常见问题

#### 只有“检测到片段”但不跳过

检查日志中是否出现：

```text
player hook installed
first player position received
skipped
```

#### 出现 `couldn't find libdexkit.so`

请确认：

- APK 未被二次打包；
- native library 未被压缩。

#### 设置没有变化

依次尝试：

1. 重新打开视频；
2. 强制停止 B 站；
3. 重新启动应用。

#### 标题有标签但进度条没有色块

展开播放控制栏，并检查日志中是否出现：

```text
progress marker attached
```

## 本地构建

构建环境要求：

- JDK 17；
- Android SDK 35。

执行测试和 Debug 构建：

```shell
./gradlew testDebugUnitTest assembleDebug
```

产物位于 `app/build/outputs/apk/debug/app-debug.apk`。Release 构建若未提供签名参数，会生成未签名 APK。

工具用途、环境配置、原包分析、LSPatch 打包和设备验证步骤见[安卓补丁工具与交接指南](docs/安卓补丁工具与交接指南.md)。

## 开发与贡献

提交改动前请运行：

```shell
./gradlew testDebugUnitTest
```

并完成 Debug 构建。请避免提交：

- `local.properties`；
- 签名文件；
- 构建产物。

详细约定见 [CONTRIBUTING.md](CONTRIBUTING.md)，版本记录见 [CHANGELOG.md](CHANGELOG.md)。

## 来源、隐私与许可

- 广告跳过流程和 BV/AV 转换代码提取、改写自 [BiliRoaming](https://github.com/yujincheng08/BiliRoaming)。
- API 行为和分类参考 [BilibiliSponsorBlock](https://github.com/hanydd/BilibiliSponsorBlock)。
- 片段数据由第三方公共服务提供，本项目不保证其准确性、可用性或持续运营。
- 本项目与哔哩哔哩、SponsorBlock 官方均无隶属关系。

### 安全性声明

本项目遵循 GNU General Public License v3.0（GPL-3.0）。为了保证项目透明性与可验证性：

- 项目完整源代码公开；
- 所有构建流程通过 CI 自动完成；
- Release 发布版本由 CI 自动构建生成；
- 不包含隐藏代码、闭源模块或无法审计的第三方组件。

用户可以自由查看、修改、编译和分发本项目代码，但必须遵守 GPL-3.0 协议要求。

请注意：

- 请尽量从项目官方 Release 或可信渠道获取 APK；
- 不建议安装来源不明的二次修改版本；
- 第三方重新打包版本的安全性由发布者自行负责。

可选的服务端关注扫描与客户端开关独立，默认关闭。启用后由协调器访问本人关注和视频动态，筛选缺少商业广告标记的分 P 并使用私有 Kaggle GPU 批处理音轨。详见[批处理及数据保留说明](server/README.md)。

模块不创建 Android 后台服务。AI 功能默认关闭。启用后会将播放中的 BV 号和当前分 P 的 CID 发给配置的服务，服务端可据此推知观看内容。服务端读取公开音轨，转录节点处理音频，协调器将分句文字发送给 DeepSeek。此流程无需 B 站账号、Cookie、社区提交者 ID 或设备标识。只使用自己信任的服务，DeepSeek API 密钥仅在服务端配置。关闭开关后不再提交或轮询，已经提交的任务仍可能在服务端完成。

## 版本适配反馈

B 站客户端持续更新，其内部类结构、资源名称和播放器实现均可能发生变化。

如果出现模块无法加载、视频播放无效果、自动跳过异常或进度条标记消失等问题，请[提交 Issue](https://github.com/makabaka11/BiliSponsorSkip/issues)，并附带：

- B 站客户端版本；
- 对应 APK 文件；
- Android 系统版本；
- LSPosed / LSPatch 版本；
- LSPosed 日志；
- 模块诊断文件。

如果条件允许，请直接提供出现问题版本的安装包，方便进行本地适配测试。

上述项目与本项目均采用 GPL-3.0 协议，详见 [LICENSE](LICENSE)。DexKit 使用其自身的 Apache-2.0 / LGPL-3.0 双许可证。
