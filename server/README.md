# 自建 AI 广告识别服务

用于自己有权处理的 B 站公开视频。协调器在仅转录模式下访问 B 站，开启广告分析后可按配置依次调用 Adaption Labs、Inferaft、七牛云免费模型和 DeepSeek 官方接口。转录节点仅需访问协调器。按需转录无需 GPU，关注投稿的批量转录使用 Kaggle GPU。协调器下载一次音轨并切分，节点主动领取 16 kHz 单声道 PCM。多台机器可以处理同一视频，快的机器会自动多领任务。

## 安装

在协调器和各个转录节点的本目录下运行。推荐 Linux x86-64 或 macOS arm64、Python 3.12。使用普通用户，保留至少 2 GB 临时磁盘。FFmpeg 随 imageio-ffmpeg 安装。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 协调器

```bash
umask 077
cp -n .env.example .env
python -c 'import secrets;print(secrets.token_urlsafe(32));print(secrets.token_urlsafe(32))'
```

将两行随机值分别填入本机 .env 的 CLIENT_TOKEN 和 WORKER_TOKEN。如果只转录，设置 ASR_ONLY=1 并保留密钥为空。使用广告识别时填入 DEEPSEEK_API_KEY。不要提交、截图或把整个文件分发给节点。官方兜底模型默认为 deepseek-flash，可通过 DEEPSEEK_MODEL 切换。真实模型请求可能计费，按 [DeepSeek 官方文档](https://api-docs.deepseek.com/zh-cn/) 核对。模型只接收提示词、编号及语句，不接收音频、BV 号、CID 或客户端令牌。

首选 [Adaption Labs](https://docs.adaptionlabs.ai/inference-stacks/models) 的 `qwen4-35b-a3b`。仅在协调器配置独立的 `ADAPTION_API_KEY`，留空则跳过。使用 Chat Completions，设置 `reasoning_effort=none`、`response_format=json_object` 和 `store=false`。按平台实际套餐与账户余额结算，服务无法判断是否已用完赠送额度。

Adaption 的两个分析线程共享一个 60 秒滚动窗口，合计最多 25 次、25 万 Token。普通批量最多使用 20 次、20 万 Token，保留余量给播放请求。发出前按输入 UTF-8 字节、消息开销及最大输出预留，返回后用实际用量修正。配额不足直接尝试下一家。其他应用共享同一组织额度时，本机无法感知其消耗。

Adaption 返回 429 时冷却 60 秒，401、402、403 时冷却 1 小时，其他网络、响应与区间错误冷却 30 秒。如果 Retry-After 指定更晚的截止时间，以该时间为准。仅实时读取超时则只暂停实时调用 60 秒。共享冷却到期仅放行一个请求探测。限流与冷却状态保存到 `DB_PATH` 追加 `.adaption.limit` 的文件，不保存密钥或转录。不要将该文件分发给节点。

如需使用 [Inferaft](https://inferaft.com/docs)，在协调器的 .env 填入独立的 `INFERAFT_API_KEY` 并重启协调器。留空时跳过这一项。请核对 Inferaft 工作区的免费资格、额度和付费设置。程序无法根据 HTTP 成功响应判断是否扣费。

[Inferaft 免费工作区](https://inferaft.com/docs)的所有密钥合计最多同时处理 2 个请求。协调器用两个线程分析不同分 P，实时播放和批量分析共享这两个名额。每个线程在空闲时领取一项任务，直到结果写入或失败后才释放该分 P。同一分 P 的滚动窗口按顺序执行。调用入口另有并发上限，本地等待不会触发官方接口回退。其他进程或应用占用的额度无法由此进程统计。

音频准备独立运行。每次选择已具备分析条件的任务时，先处理当前播放的分 P，然后是就绪的实时转录、被播放请求复用的 GPU 任务和普通批量任务。没有可分析的播放内容时，两个名额都可处理批量任务。若两路已占满，新的实时任务优先使用下一个空位，已发出的请求继续完成。仅转录模式保持单线程调度。

如需使用 [七牛云 Conatus Free](https://www.qiniu.com/ai/free-models/conatus-2026)，在协调器 .env 的 `QINIU_API_KEY` 填入独立的模型 API Key。仅使用 [官方接口](https://www.qiniu.com/ai/model/qiniu/conatus-free) 的 `qiniu/conatus-free` 模型。按活动页常见问题的日期，未配置密钥或北京时间 2027 年 2 月 1 日 00:00 起跳过该接口。实际可用性以接口返回为准。

七牛云冷却仅作用于该备用接口，不阻塞任务。每分钟请求数超限和未分类的 HTTP 429 冷却 60 秒，活动全局限流冷却 15 分钟，明确的日额度耗尽等到下一个北京时间零点。若 Retry-After 指定更晚的时间，尊重该时间。并发响应保留较晚的截止时间。实时和批量共用此状态，重启后从 `DB_PATH` 后追加 `.qiniu.cooldown` 的文件中恢复。文件仅含到期时间戳。

每个窗口先试 Adaption Labs，再试 Inferaft、七牛云，最后使用 DeepSeek 官方接口。前三家各尝试一次，冷却期间直接跳过，不占用线程等待。按领取分析窗口时的播放状态选择超时，已发出的请求继续执行。

| 任务 | 每个免费接口的连接超时 | 每个免费接口的读取超时 |
| --- | --- | --- |
| 实时播放，含被播放复用的批量视频 | 2 秒 | 5 秒 |
| 普通批量 | 5 秒 | 20 秒 |

Inferaft 返回 HTTP 429 后，实时和批量共用 60 秒冷却。如果 Retry-After 指定了更晚的时间，则采用该时间。并发响应只延长冷却，截止时间以时间戳保存在 `DB_PATH` 追加 `.inferaft.cooldown` 的文件中。到期后只允许一个窗口先尝试恢复，其他并发窗口直接使用备用接口。实时请求读取 Inferaft 超时后，仅在内存中暂停实时调用 60 秒，普通批量仍可使用 Inferaft。

以上连接和读取超时按网络操作分别生效，不是整个分析任务的时限。实时任务可能更频繁地回退到付费接口。网络错误、限流、无效 JSON、响应截断或区间校验失败时再试下一家。有效的无广告结论直接采用。前三家均不可用时，服务会将相同短句发给可能收费的 DeepSeek 官方接口，保留原有重试策略。四家凭证互相独立，不跟随重定向。已有缓存不重跑。修改配置后需重启协调器。

```bash
set -a
source .env
set +a
uvicorn sponsor.api:create_app --factory --workers 1 --host 127.0.0.1 --port 8765 --no-access-log
```

单个 SQLite 文件只启动一个协调进程。远程访问请在前面配置带可信证书的 HTTPS 反向代理，保留 Authorization 请求头，限制请求体和请求频率。建议仅向转录节点网络开放 /internal/。/health 仅用于进程存活检查。不要在代理日志中记录请求体、令牌或租约地址。

### 转录节点

仅在节点上配置下列变量。若使用多台服务器，每台都运行一份，务必使用同一组权重。首次下载约 228 MiB，脚本会校验 SHA-256。下载失败时排查网络，不要跳过校验。

```bash
source .venv/bin/activate
export SERVICE_URL=https://skip.example.com
export WORKER_TOKEN='替换为协调器的节点令牌'
export ASR_THREADS=2
export MODEL_DIR=model
bash download-model.sh
python -m sponsor.worker
```

同机可用 http://127.0.0.1:8765。可将协调器和一个节点放在 ColoCrossing，再在 RackNerd 放一个节点。每台先开一个常驻进程，Altare 若加入可从 1 线程开始。节点运行时不需要模型密钥。节点的音频分片通过网络传输，PCM 每分钟约 1.92 MB。

## Android 单人版

手机端可在「空降助手 · 诊断面板」单独开启播放页右上角的单行状态，查看识别进度、标记来源和段数或失败原因。点按可查看播放状态、视频标识、社区查询和重试详情。再次点按、切换视频或等待 8 秒即可收起。

个人版在配对目录中读取主入口 `mobile.url`、可选的 TCP 备用入口 `mobile-backup.url` 和可选的 HTTPS 中转入口 `mobile-edge.url`。启用 HTTPS 中转时同时提供 `edge.pub`，内容是设备入口 RSA 3072 位公钥的 DER SubjectPublicKeyInfo 标准 Base64 编码。不要把私钥放进客户端。手动配置的其他服务地址不参与选路。

三线路首次优先 Altare，其次 ColoCrossing、RackNerd。面板用 A、C、R 标识，展开可看完整名称。选路只使用进程内近期真实请求的耗时和失败记录。线路故障后避开该线路 5 分钟，所有线路都在冷却时选择最早恢复的线路。每成功 12 次，借下一次正常请求复测最久未使用的可用线路。10 分钟没有更新的样本退回初始估值。没有额外的测速提交。配对只走原来的直连和 TCP 备用入口，设备入口确认的鉴权拒绝不会触发换线。

RackNerd 仅向固定的设备入口转发 TLS 流量，入口证书需覆盖主地址和备用地址。Altare 只向该入口的 `POST /v1/edge` 转发加密的任务提交和查询。三条线路共用配对、任务库和去重逻辑，协调器停机时均不可用。

部署 HTTPS 中转时，在设备入口安装 `requirements-edge.txt`，把 `EDGE_PRIVATE_KEY` 指向仅入口服务可读的独立 RSA 私钥。中转机运行 `sponsor/edge_relay.py`，配置 `RELAY_PORT`，脚本目录下放置设备入口的固定 HTTPS 地址 `origin.url` 和校验证书 `ca.crt`。不需要模型密钥或设备凭证。平台网关需支持原样转发 application/jose、Content-Length 和请求体。中转看到的是密文、流量大小及时间等元数据。请求时间偏差需在 180 秒内。单进程的防重放记录在重启时清空，任务去重仍由协调器数据库保证。

启用内置 AI 服务后，客户端记录每次任务提交、轮询及其重试的线路、发起时间、耗时、切换标记和结果类别。待上报记录存放于应用私有目录，不含 BV 号、设备令牌、请求内容或异常原文。网络不可用时保留到后续补报，关闭 AI 后暂停上报，清除应用数据会丢失未上报记录。该统计不依赖诊断面板开关。

AI 识别请求的连接超时为 12 秒，读取超时为 40 秒。诊断面板分别显示连接超时和读取超时。播放继续时，前两次连续超时分别等待 1 秒和 10 秒再试，第三次停止重试。查询重试保留任务号及已有片段。未收到提交回执时按同一 BV 号和 CID 重发，协调器复用已有任务。

本次单人版使用单独的手机 HTTPS 入口。手机端在「我的 → 设置 → 空降助手 · AI 广告识别」启用并保存，收到连接成功提示后生效。默认关闭。只绑定第一份开启 AI 的应用数据，卸载、清除数据或换机后需要重置服务端绑定。不要转发安装包，未配对时拿到包的人可能先绑定。模块和完整 APK 均不含 DeepSeek 密钥、协调器令牌或节点密钥。

- 手机端在「我的 → 设置」中，点击「空降助手 · AI 广告识别」下方独立的「空降助手 · 诊断面板」设置行或右侧开关即可切换面板。默认关闭，切换立即保存，不重置 AI 识别或设备配对。开启后视频详情页和竖屏播放页会显示播放进度、BV 号、CID、社区标记及 AI 识别状态。点按面板可收起或展开。诊断只读取现有状态，不发送额外请求。
- 使用 BSS_PRIVATE_BUILD=1 构建个人版，Gradle 从已忽略的 server/.cluster/ 读取 mobile.url、ca.crt 和 enroll.token。私有 CA 仅用于该地址，保留系统主机名校验。构建产物含配对码，不得公开发布。未设置此变量的通用包保留手动地址和令牌设置。
- 单人入口使用 sponsor.mobile:create_app 工厂，独立 HTTPS 端口，单进程。手机使用 POST /v1/pair、POST /v1/jobs 和 GET /v1/jobs/{job}。GPU 使用单独的 POST /v1/gpu/start，只能用本批次凭据领取匿名任务清单。ENROLL_HASH 为一次性配对码的 SHA-256 摘要。配对时客户端持久化随机设备令牌，服务端仅在 STATE_DIRECTORY/device 存摘要。使用独立的 mobile.crt、MOBILE_CERT_KEY、ca.crt 和 CLIENT_TOKEN 通过双向 TLS 转发至本机 18765 端口。维护时仅在确认换机需求后重置绑定，泄露时同步更新配对码及个人安装包。
- 可选电视入口与手机共用端口和任务库。默认未启用。个人电视版使用独立的 `tv-enroll.token`，服务端环境变量 `TV_ENROLL_HASH` 为该令牌文本去除首尾空白后的 SHA-256 小写十六进制摘要，不能复用手机配对码。电视在配对、创建和查询任务时发送 `X-BSS-Device: tv`，绑定摘要单独存放在 `STATE_DIRECTORY/device-tv`。未配置时拒绝电视请求。停用该变量不会修改原有手机绑定。
- 协调器启用 COMMUNITY_FIRST=1 时，按需请求先复用已完成或正在执行的任务。未命中的分 P 查询社区，匹配时标为 community 返回，查询失败返回 503，后续客户端会重试。客户端社区查询、提交及投票使用上游设置的社区服务器，默认 bsb.prts.cc。AI 服务地址和绑定凭证与社区服务器配置相互独立。

## 接入 Android 通用版

1. 确认已加载新版 BiliSponsorSkip 模块，进入 B 站“我的 → 设置 → 空降助手 · AI 广告识别”。只在 B 站内配置，独立模块页不持有令牌。
2. 填入协调器 HTTPS 根地址和 CLIENT_TOKEN，开启后保存。更换地址需要重新输入令牌。凭证保存在宿主应用私有偏好中，不经过跨应用设置广播。不要在此填写 DeepSeek 密钥或节点令牌。
3. 保持模块总开关开启，按需设置“赞助/恰饭”模式。推荐先试手动跳过。播放进度触发异步提交，约每 3 秒查询，切换分 P 或关闭功能会使旧回执失效。社区接口失败或 404 不影响 AI 查询。AI 暂不可用时保留社区功能。冷启动时广告可能先于识别结果出现，不能保证跳过片头。

服务端能看到视频标识及网络来源。客户端在提交 AI 请求时可附带视频公开标题、UP 主昵称和 UID，分别使用可选字段 `title`（最多 150 字符）、`author`（最多 60 字符）和 `mid`（数字字符串）。这些信息只用于自建看板，缺失时继续按原来的 BV 号和 CID 提交。不会转发给转录节点、社区或模型。通过鉴权与参数校验的实时 AI 请求在协调器数据库持久记录请求时间、设备类型、视频标识、分 P、关联任务及处理结果，供私人看板统计。请求明细不保存设备令牌、配对码或 IP。任务运行时会暂存音频和转录。广告任务结束或失败后删除分片行，纯转录模式的保留时间见下文。广告结果以视频标识和 CID 为键持久保存，未检出广告也会保存。只要 SQLite 数据库保留，重复播放就直接复用。失败任务 60 秒后可重新提交。删除数据库记录不等同于安全擦除磁盘或备份。AI 查询的隐私影响与社区接口不同。

## 关注投稿批处理（可选，默认关闭）

仅在自己有权处理音频的环境启用。使用单进程广告协调器，保持 DB_PATH 指向持久磁盘。ASR_ONLY=1 时不会启动关注扫描或 Kaggle 调度。按需转录仍由 CPU 节点抢领分片。建议 Altare 配置 ASR_THREADS=1、ASR_PREFETCH=1，ColoCrossing 使用 3 线程，RackNerd 使用 2 线程。预取最多多领一片，分配比例随节点实际完成速度变化。

1. 在运行协调器的账号下安装 Kaggle CLI（实测版本 2.2.6），完成登录，用 `kaggle quota` 确认 GPU 配额。安装 `python -m pip install -r requirements-watch.txt`，保留 server/kaggle/transcribe.py。为每批预留至少 3 GB 临时空间。
2. 在本机 .env 中设置 WATCH_UID 为自己的 B 站数字 UID，WATCH_SESSION_FILE 为专用会话文件路径，WATCH_KAGGLE_OWNER 为已登录的 Kaggle 用户名。保持 WATCH_ENABLED=0，按上文加载环境变量后，在可信终端执行 `python -m sponsor.login`。用 B 站 App 扫码并核对账号。登录工具会替换指定会话文件，权限 600，目录须已存在。请勿将二维码、会话文件或密钥交给转录节点。
3. 仅在允许上传所选音轨至 Kaggle、向已配置的服务商发送转录文本并接受官方 API 计费时，将 WATCH_ENABLED 设为 1，ASR_ONLY 设为 0，重新加载环境并重启协调器。首次立即读取最近 24 小时，此后每 30 分钟按上次成功读取时间扫描，额外回看 5 分钟并去重。重启后从数据库恢复。登录失效需重新扫码，读取失败时 5 分钟后重试，游标不推进。
4. 扫描只对登录账号自己的关注视频动态生效。按关注 UID 过滤和 BV 号去重，动态流未展示的投稿可能遗漏。通过 [Re:BilibiliSponsorBlock 节点列表](https://github.com/BilibiliSponsorBlock/server_list/blob/main/data/servers.json) 中的服务只读查询 BV 哈希前缀，精确匹配 BV、CID、sponsor 和 skip。命中时跳过对应分 P，异常时留在本机重试。扫描器不提交、修改或投票。按需接口沿用客户端的社区与 AI 合并流程。
5. 仅下载公开音轨。每批最多 64 个分 P、合计最多 24 小时、音轨总量最多 1.5 GiB，按先后串行提交私有 Kaggle 数据集与私有 GPU 脚本。每批共享一次排队和模型加载。脚本加载 SenseVoiceSmall，使用 CUDA、8 片一组和词级时间戳。对齐失败的短片使用整片边界，时间精度会下降。没有可用 GPU 时任务失败，不转给 CPU 节点。Kaggle 侧会保留私有音频、脚本、输出和日志，需按自己的保留策略清理。文件使用随机任务号，音频内容自身仍可能暴露观看偏好。
6. 仅协调器接收转录并校验任务号、时长、时间顺序，再按上述顺序调用模型。批量按整 P 一次分析，按需任务按下方的滚动窗口分析。永久保存成功结果，包含空列表。服务仅保存自己的结果，不向社区回写 AI 标记。播放已在 GPU 排队的分 P 时复用任务号，按下方规则优先交给 CPU。登录态只用于 B 站账号接口，Kaggle 不接收关注列表、登录态或模型密钥。

### 排障

社区查询先尝试两个主节点，再尝试三个已核对的备用镜像。仅允许一次白名单内的同路径 HTTPS 跳转。每次请求的读写和连接超时不超过 2 秒，累计 8 秒后不再发起新尝试。有效的空列表或符合预期的无记录 404 会结束查询。实时播放查询无可用结果时继续走已有的 AI 入队与去重流程，可能产生推理费用。扫描任务保留为待重查，不会因社区不可用而提交 Kaggle。B 站视频接口的 404 仍按稿件不可见处理。

只读检查 SQLite 中 jobs 按 status 的计数，watch_state 为成功扫描时间，watch_pending 为待重试视频，gpu_batch 记录当前批次。gpu_wait 等待打包，gpu_running 等待 Kaggle，gpu_analyze 等待本地分析，客户端统一看到 queued。批次状态通常每分钟检查一次。连续异常时依次等待 60、120、240、300 秒，之后最多等待 300 秒，轮询恢复后回到 60 秒。下载失败通常延后 30 分钟，超过一天标为失败。B 站视频接口首次返回 HTTP 404 或业务码 -404 时立即停止重试。分 P 列表不可见时按视频记录，播放地址不可见时只记录对应 CID。记录持久保存，重启、补扫、重播都不会重新请求已标记的资源，已完成的识别结果仍可命中。单个 CDN 链接失效时继续尝试备用链接。社区接口的 404 仍按社区查询规则处理。社区状态不明会在下一次扫描重试。提交回执丢失时仅查询同名脚本版本 1，避免重复消耗额度。若提交明确失败且 Kaggle 中不存在该脚本，停止协调器并核实账号、额度和该批次的私有数据集后，将该批次的 stage 从 submitted 调回 data 才会重新提交。停用定时任务需关闭 WATCH_ENABLED 并重启，已提交到 Kaggle 的任务仍可能继续运行。

## 接口与诊断

```bash
curl -fsS -H "Authorization: Bearer $CLIENT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"videoId":"BV1pXUrzZETB","cid":"44675957702"}' https://skip.example.com/v1/jobs

curl -fsS -H "Authorization: Bearer $CLIENT_TOKEN" \
  "https://skip.example.com/v1/jobs/$JOB_ID"
```

把首次响应的 jobId 赋给 JOB_ID。videoId 接受 BV 号或 av 加数字，CID 传字符串。单 P 可省略 CID；多 P 指定 cid 或从 1 开始的整数 page，否则返回 422 page_required。传入 CID 也会在首次解析时校验归属。仅支持公开 DASH 音轨，不传 B 站 Cookie，不请求登录权限。单个分 P 最长 2 小时，音轨不超过 128 MiB。

- queued 正在排队或获取音频，transcribing 表示转录或分析中。processedMs 为已分析的连续进度，允许先返回部分片段。只有 ready 且 segments 为空才表示分析完毕未找到广告。
- 批量固定整 P 分析。按需转录的分 P 在 5 分钟以内（含）时，转录完成后一次分析。更长的分 P 在首批连续音频达到 90 秒后分析，此后每增加约 240 秒及结束时分析一次，回看前 300 秒处理跨窗口广告。DeepSeek 使用 [JSON 输出](https://api-docs.deepseek.com/zh-cn/guides/json_mode/)，仅选首尾短句编号。程序按词级时间戳换算成 startMs、endMs。无效区间、截断或持续空响应按失败处理。只识别可独立剪除的第三方商业植入，自有课程、商品主题和教程不作为可跳过片段。去重合并后，候选区间累计超过分 P 总时长的一半时，本次返回空区间并记录警告，不截断广告凑阈值。
- CPU 任务最多同时保留两个运行中的视频，待处理与运行合计上限 12 个。分片租约 90 秒，最多领取三次。未收到转录进展超过 5 分钟会失败。失败时查看 error 和服务端对应 job 日志。时间戳依赖识别质量，不识别纯画面广告，不进行视频镜头校正。
- Android 只把 AI 片段合并到播放和进度条，保留最短片段时长、快进设置和重复跳过保护。社区结果重叠时整段忽略对应 AI 结果。

## 离线测试

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
ruff check sponsor tests kaggle
```

测试使用模拟 HTTP 回执和临时 SQLite，不需要真实 API 密钥或模型权重，不产生推理费用。广告识别模式启动时必须配置真实凭证。

## 仅转录模式

协调器设置 `ASR_ONLY=1` 后，不加载 Adaption Labs、Inferaft、七牛云和 DeepSeek 密钥，也不调用模型。此时只需要 CLIENT_TOKEN 和 WORKER_TOKEN 两个不同的随机令牌。独立数据库路径为 DB_PATH 后追加 `.asr.sqlite3`。切换模式需要重启协调器，广告模式与转录模式不共用任务缓存。

沿用 POST /v1/jobs 提交视频，GET /v1/jobs/{jobId} 查询进度。仅转录模式完成后返回 `transcribed`，用相同客户端令牌 GET /v1/jobs/{jobId}/transcript 取回 `lines`。每项的 start 和 end 为对应分 P 起点算起的毫秒数，text 为识别文字。未完成时返回 409，转录完成一小时后不可读并在下次定时清理时删除。节点令牌不能读取转录结果。此模式不向 Android 提供广告判定。

转录节点可用 WORKER_ID 设置日志标识。使用双向 TLS 时，WORKER_CA 指向服务端 CA 证书，WORKER_CERT 和 WORKER_KEY 分别指向本节点的客户端证书和私钥。协调器需配置 Uvicorn 的 `--ssl-keyfile`、`--ssl-certfile`、`--ssl-ca-certs` 和 `--ssl-cert-reqs 2`。不要将私钥和令牌放进 APK、源码或分发压缩包。

### 任务复用

单协调器下，关注批次和手机按需请求共用 SQLite。按视频标识和 CID 唯一，写入前使用 BEGIN IMMEDIATE 串行检查。排队、处理中和成功结果（含无广告）复用同一任务。已被 GPU 领取时等待同一任务完成，尚未领取则按播放优先级转交 CPU。社区直接命中不调用模型。不同 CID、不同标识形式（如 av 和 BV）及失败超过 60 秒的重新提交不保证复用。长视频重叠窗口、请求重试、模型已回复但进程在入库前中断的情况，可能再次消耗推理额度。

### 播放优先级和 GPU 领取

- 协调器使用 GPU_DISPATCH_URL 指定手机入口的 HTTPS 地址，路径为 /v1/gpu/start，GPU_DISPATCH_CA 指定校验服务器的公开 CA 文件。服务证书须有匹配的 SAN 和颁发机构密钥标识。换证时为叶证书设置 `authorityKeyIdentifier=keyid:always` 和 `subjectKeyIdentifier=hash`，对每个入口 IP 执行 `openssl verify -x509_strict -purpose sslserver -verify_ip "$IP" -CAfile "$GPU_DISPATCH_CA" "$ENTRY_CERT"`。域名入口改用 `-verify_hostname`。切换后还需从外部严格校验实际回调地址，避免浏览器能连接而 Kaggle 领取失败。私有脚本只附本批次随机领取票据和公开证书，不包含长期登录令牌或私钥。未配置该 URL 的旧部署只会接管尚未提交的工作。
- 播放请求通过 POST /v1/jobs 提交。当前分 P 优先获得下一个 CPU 空位和空闲节点，已领取的分片继续完成，不撤销租约。播放中按任务号 GET 轮询不会反复提权。达到两条并行转录的上限时仍需等待空位。扫描器只读缓存，不会抢占播放任务。
- 已发往 Kaggle 的私有脚本启动时先向服务端领取清单。播放接管与领取在同一 SQLite 库串行执行。先被 CPU 接管的任务不会进入 GPU 模型，空清单直接退出；先被 GPU 领取的批次不重复转录。已提交的远端作业仍可能排队和启动。遇到临时网络故障时重试领取，同批次再次请求返回同一清单。不能校验时停止执行，避免未授权或重复转录。
- 上传和回收时均校验任务状态，CPU 已接管的条目不会被迟到的成功或失败回执覆盖。若整批启动后仍无法领取，检查入口证书、可达性与批次状态。勿在日志、仓库或报告中公开批次票据。
