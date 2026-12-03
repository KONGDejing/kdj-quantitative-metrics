# Pushplus 微信推送开通与多微信配置

本文档说明如何开通 Pushplus，并把多个微信接入本项目的 KDJ 提醒。

## 独立用户应使用账号绑定，不再追加到群发列表

每个人登录自己的软件账号后，在页面顶部“微信绑定与个人设置”填写本人的Pushplus token并保存，点击“发送微信测试”验证。自选股、规则、持仓和每天的通知只归该账号。管理员通过账号管理创建/停用账号，不能用增加群发token来替代独立账号。

原账号通过环境变量注入的通知凭据只对`owner`可见，其他账号绝不回退使用这些凭据。某个账号没有绑定或发送失败，不会改投管理员微信。已显式绑定的账号设置`pushplus.use_environment: false`，以自己的配置为准，不与旧环境群发列表合并。凭据不会在设置查询中回显。

下方多token方式仅适合**同一人希望多个微信接收完全相同的私人内容**，不是多用户功能。已有群发接收者属于不同人时，按[部署说明](DEPLOYMENT.md)迁移，不继续共享个人账本消息。

## 一、Pushplus 开通流程

1. 打开 Pushplus 官网：<https://www.pushplus.plus/>
2. 使用微信扫码登录。
3. 关注 Pushplus 公众号（消息最终通过这个公众号推送到微信）。
4. 登录后进入「一对一消息」页面，复制自己的 `token`。
5. 在服务器项目目录的 `.env` 中配置 token。
6. 重启后端服务，让新环境变量生效。

## 二、单个微信配置

`.env` 示例：

```bash
export KDJ_PUSHPLUS_TOKEN=你的PushplusToken
```

## 三、多个微信配置

如果要把提醒同时发给多个微信账号，每个微信账号都需要：

1. 自己扫码登录 Pushplus。
2. 关注 Pushplus 公众号。
3. 复制自己的 token。
4. 把 token 加到服务器 `.env`。

仅原账号确需同步相同消息时使用 `KDJ_PUSHPLUS_TOKENS`，多个 token 用英文逗号分隔：

```bash
export KDJ_PUSHPLUS_TOKENS=token_微信A,token_微信B,token_微信C
```

兼容旧配置：如果只配置了 `KDJ_PUSHPLUS_TOKEN`，系统仍会正常发送给一个微信。
如果同时配置 `KDJ_PUSHPLUS_TOKEN` 和 `KDJ_PUSHPLUS_TOKENS`，系统会合并去重后逐个发送。

## 四、重启后端

临时 nohup 运行方式：

```bash
pkill -f "python.*main.py" || true
source .env && nohup python3 main.py >> logs/server.log 2>&1 &
```

systemd 用户服务方式：

```bash
systemctl --user restart kdj-alert.service
journalctl --user -u kdj-alert.service -f
```

## 五、注意事项

- token 属于私密信息，只写入 `.env`，不要提交到 git。
- 新增微信后必须重启后端，否则运行中的旧进程读取不到新的 token。
- Pushplus 的免费额度、频率限制以官网当前规则为准。
- `nohup: ignoring input` 只是 nohup 提示，不是错误；真正错误要看后面的 Traceback 或 `logs/server.log`。
- 发送函数会合并并去重单 token 和多 token；任意一个接收者失败时，整体发送结果记为失败，其余接收者仍会继续尝试。
- 每日发送结果、提醒冷却和止损状态按账号持久化；一个账号已发送不会抑制其他账号，失败账号重试不会重发其他账号已成功的日报。平台返回成功仍不代表本人已读。
- Pushplus 使用外部服务，交易和持仓内容会离开本机；不要在消息正文中加入不必要的账户、身份证或资金账户信息。
