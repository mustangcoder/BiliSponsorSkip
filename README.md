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
- 在视频详情标题、竖屏播放器下方标题和横屏播放器上方标题前显示“赞助/恰饭”和“无偿/自我推广”标签，优先显示赞助标签；支持自定义各类片段颜色。
- 在普通播放器和 Story 播放器的竖屏、横屏进度条中，用分类颜色标出特殊片段区间。
- 检测到已选择的片段时显示 Toast；实际跳过后显示分类和大致时长。
- 默认只自动跳过“赞助/恰饭”，可在模块设置中启用其他分类：
  - 无偿/自我推广、三连/互动提醒、过场/开场动画、鸣谢/结束画面；
  - 回顾/概要、离题闲聊/玩笑、填充内容/前黑/后黑、音乐中的非音乐部分。
- 支持总开关、自动跳过、提示开关、请求失败提示、最短片段时长，以及“快进到片段中间时仍跳过”。
- 片段数据仅缓存在 B 站进程内存中，不收集账号、设备标识或观看历史。
- 可在设置中开启播放器控制栏的提交按钮：
  - 在菜单中记录片段起止点并提交；
  - 对当前分 P 的已有片段赞同或反对；
  - 普通播放器与短视频模式均会按各自控制栏布局注入。
- 首次打开模块设置会生成随机的 36 位提交者 ID，也可自行替换。该 ID 仅用于空降助手 API 的提交和投票。
- 已合并上游 v1.3.5：修复短视频切换后的标签残留，增加同一次进入片段的重复跳过保护；分类颜色可在独立或内嵌设置中修改、预览并恢复默认，两端同步。

### 广告与界面净化

以下功能均提供独立开关，并默认开启：

- 隐藏视频播放器下方带有明确广告标识的横幅；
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
2. 请求以下接口，保留当前分 P、`actionType=skip` 且分类已启用的片段：

   ```text
   https://www.bsbsb.top/api/skipSegments/{SHA256(bvid)[0..4]}
   ```

3. 使用 DexKit 按稳定字符串动态定位播放器的状态、进度、时长和 seek 方法，不依赖易变化的混淆类名。
4. 播放器进入片段范围时调用原生 seek，跳转至片段末尾。
5. 通过资源名、标题文本和播放器控件类型定位详情页、竖屏和横屏播放器中的标题及进度条：
   - 标题标签使用 `CompoundDrawable`；
   - 进度色块使用 `ViewOverlay`；
   - 不拦截宿主触摸事件。
6. 广告与导航过滤优先使用宿主返回的数据标记、业务 ID 和 URI：
   - 首页信息流广告仅过滤带有明确广告字段的卡片，首页推荐直播卡片则按 `goTo/cardGoto` 的直播类型和明确直播 URI 独立过滤；
   - Story 全屏视频列表按 `StoryDetail` 的广告状态、`adInfo` 和广告专用 `goto` 过滤；
   - 详情页相关推荐在组件生成前排除 `RelateCardType.CM`，避免广告卡片占位；
   - 底部导航按结构化 `tabId`、URI 和发布类型移除“会员购”和“＋”发布项，兼容 `bilibili://mall/homepage` 等服务端实验值，并保持内部数据与界面数量一致；
   - 行为统计开关在事件进入 Neuron、InfoEyes 和 Neuron Builder 的统一 Java/Kotlin 入口时丢弃事件，不采用域名阻断，避免误伤业务接口；
   - 视频详情广告横幅和“我的”页游戏中心卡片使用资源名、标题及子入口组合识别，避免依赖会变化的推广文案。

> [!NOTE]
> DexKit 的 native library 必须在 APK 中保持未压缩和页对齐，供 LSPosed 模块 ClassLoader 直接加载。请勿将 `jniLibs.useLegacyPackaging` 改回 `true`。

## 兼容性

| 项目 | 要求或状态 |
| --- | --- |
| Android | 7.0（API 24）及以上 |
| Hook 框架 | LSPosed，Xposed API 82 及以上 |
| 模块包名 | `com.retrsoft.bilisponsorskip` |
| 已验证客户端 | 粉版 `tv.danmaku.bili` 9.4.0、9.5.0；9.15.0、9.18.0（LSPatch 1.2-487） |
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

本项目不会：

- 收集账号信息；
- 收集设备唯一标识；
- 上传观看历史；
- 在后台运行额外服务。

模块运行所需数据仅用于本地功能实现。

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
