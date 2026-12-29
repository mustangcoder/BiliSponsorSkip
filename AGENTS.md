# 开发入口

开发规范统一遵循 `~/.claude/CLAUDE.md`。

`app/` 为 Android Xposed 模块。可选的 `server/` 使用 Python 3.12、FastAPI 和 SQLite，按需转录节点运行 SenseVoice INT8。可选的关注扫描使用 Kaggle GPU 批量转录，默认关闭。服务协议、隐私范围和本地验收见 `server/README.md`。AI 在 B 站内单独启用，单人版首次开启时配对，安装包不可公开分发。上游 v1.5.0 的社区服务器配置用于片段查询、提交、投票和封面标签，与 AI 服务配置隔离。

独立只读看板位于 `server/dashboard/`，登录凭证、证书、节点地址和采集快照仅保存在部署环境。部署说明见 `server/dashboard/README.md`。
