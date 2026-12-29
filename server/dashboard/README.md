# BiliSponsorSkip 私人看板

独立只读服务。网页分发代码为 `board.py` 和同目录静态文件，登录使用独立的 admin 账号、scrypt 密码摘要和 12 小时的服务端会话。证书和密码不随仓库分发。应用重启后需要重新登录。

- `bss-metrics.timer` 每轮采集完成后等待约 45 秒，`collect.py` 通过只读 SQLite 连接和近八天系统日志生成 `/var/lib/bss-metrics/snapshot.json`。只导出任务标识摘要、视频信息、时间、分片计数、故障类型和广告区间，不输出转录原文。启用中的 Kaggle 批次才需要访问协调器已有的 Kaggle CLI。
- `bss-metadata.timer` 在独立动态用户下运行 `metadata.py`，通过公开接口补充标题。接口限流时保留 BV 号。标题数据位于 `/var/lib/bss-metadata/titles.json`，授权的看板进程只读。
- `bss-board.service` 使用 443 端口。网页进程只使用上述两份数据，不持有业务凭证。服务目录为 `/opt/bss-board`，环境文件位于权限为 700 的 private 目录。board.env 存 BOARD_HOST，peers.env 存 PEER_COLO、PEER_RACK、PEER_ALT 观测地址，以及与协调器一致的 WATCH_KAGGLE_OWNER 用户名。请在部署机的 private/peers.env 中设置，缺少该项时看板无法查询已提交批次的实时状态。节点迁移后需更新对应地址。
- `bss-board-cert.timer` 每天两次检查 IP 证书。独立 Certbot 环境位于 certenv，验证需要临时使用 80 端口。更新成功后 renew.sh 只重启看板。
- 查看单元状态可运行 `systemctl status bss-board bss-metrics.timer bss-metadata.timer bss-board-cert.timer`。如需更换密码，将随机盐和 scrypt 摘要按十六进制以一个冒号分隔保存至 private/login，使用 N=16384、r=8、p=1、dklen=64。仅 root 可读。然后重启 bss-board，使现有会话失效。

## 指标口径

北京时间昨晚为前一日 18 时至当日 6 时。以 ready 的完成时间统计分 P。标记过半为各广告区间之和超过分 P 长度的 50%，仅提示人工复核。转录来源通过日志关联，日志缺失显示未知或可能误判。节点的已连接表示采样时存在匹配 TCP 连接，不保证下一次计算成功。领取时长含重试和纯转录测速。按需任务的滚动分析、社区已有标记、故障事件均不重复计入成功视频数。
