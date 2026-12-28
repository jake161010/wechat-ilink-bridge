# wechat-ilink-bridge（微信 iLink 桥）

自研微信 ClawBot / iLink 桥，基于 iLink 协议从零实现。MIT 开源。

前提：微信已开通 ClawBot（微信「我 → 设置 → 插件 → 微信 ClawBot」有入口），Python 3.10+。

## 安装
```bash
git clone https://github.com/hongxf-lucky/wechat-ilink-bridge.git
cd wechat-ilink-bridge
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python ilink_own.py qrcode   # 生成 bind-qr.png，微信扫一扫
venv/bin/python ilink_own.py login    # 等扫码确认，凭证存 data/session.json
venv/bin/python ilink_own.py health --probe
```

## 结构
- `ilink_own.py` — 极简客户端（标准库 + cryptography + qrcode）
- `watch.sh` — hook 监督脚本（参照 QQ 桥：保活 poll + 输出 pending 数）
- `data/session.json` — 登录凭证（0o600，勿外传）
- `data/inbox.jsonl` — 入站消息（status: pending/done，白名单只认绑定主人）
- `data/attachments/` — 入站媒体解密落盘
- `data/gateway.log` / `data/gateway.pid`

## 外联域名
仅腾讯官方：`ilinkai.weixin.qq.com`（及登录后服务端返回的 baseurl/redirect_host）、
`novac2c.cdn.weixin.qq.com`（媒体 CDN）。无遥测、无自更新。

## 用法
```bash
venv/bin/python ilink_own.py qrcode        # 生成 bind-qr.png
venv/bin/python ilink_own.py login 600     # 轮询扫码，confirmed 存 session
venv/bin/python ilink_own.py poll          # 长轮询收消息（watch.sh 保活）
venv/bin/python ilink_own.py send --text "你好" [--context-token <t>]
echo "长文本走 stdin，自动按 1500 字分段" | venv/bin/python ilink_own.py send
venv/bin/python ilink_own.py send-file --file <path>
venv/bin/python ilink_own.py typing [--off]
venv/bin/python ilink_own.py health [--probe]   # --probe 主动探测 token，过期报 TOKEN_EXPIRED
```
回复消息时带上 inbox 记录里的 `contextToken`；主动推送不带。
入站消息按 msgId 去重（崩溃重拉不重复入队）；`inbox.jsonl` 超 5MB 自动归档。

## hook 接入（参照 QQ 桥）
hook 每 5 秒运行 `watch.sh`；输出 `pending>0` 时唤醒 agent：
读 `data/inbox.jsonl` 中 pending 记录 → 处理 → 用 `send --context-token` 回复 →
把该行 status 改为 done。另设 30 分钟看门狗 cron 检查 poll 存活与 pending 积压。

## 回滚 / 卸载
1. 停 hook 与 poll 进程（`kill $(cat data/gateway.pid)`）
2. 删除整个 `~/workspace/wechat-bridge-own/` 目录（含凭证）
3. 微信「我 → 设置 → 插件 → 微信 ClawBot」里解除绑定
