---
topic: model-configuration
authority: canonical
version: 2
updated_at: 2026-12-15
expires_at: 2027-12-15
---
# 项目接口约定

本项目（agent-mvp）所有真实模型调用走 OpenAI 兼容接口。
- 默认供应商：DeepSeek 官方，base url = https://api.deepseek.com
- 默认对话模型名：deepseek-chat（工具调用稳定）
- 进程基础配置来自环境变量/.env；前端保存的模型配置写入本机
  `config/model_config.local.json` 并覆盖模型字段，Key 不写死在源码或回显到响应。
- `.env.example` 只放字段名和占位符，不放真实密钥。
- 测试与离线演示一律使用 MockLLM，不依赖网络与 token。
