# 部署与守护进程说明

本文档记录本项目的长期后台运行方案，目标是避免 SSH 断开、终端关闭或程序异常退出后服务无人值守地停止。

## 多账号部署与接入

仍只启动一个后端进程（一个 Uvicorn worker）。原始报价批量获取、K线短缓存按股票共享，策略计算和持久化按账号隔离。当前实现面向同一可信部署内的多个账号，不宣称无限并发；大量账号、股票或模型调用上线前应做容量测试。

1. 管理员在页面顶部“管理员：添加 / 管理账号”创建账号，将仅显示一次的登录密钥私下交给本人。
2. 本人使用账号显示名称（微信昵称/备注）或账号ID，加密钥登录，绑定自己的Pushplus token、添加自选股、设置个股规则。名称匹配忽略首尾空格与大小写；若名称重复，必须使用账号ID。固定ID优先于名称，不能通过改名冒充其他账号。
3. 已持仓但没有软件流水的股票用“首次接入”登记；今天实际成交使用原成交录入，不能重复登记。
4. 点击“发送微信测试”，由本人确认收件；接口成功只表示推送平台接受，不是微信已读证明。
5. 停用账号会停止新任务及发送，保留账本；重置密钥会使该账号已有登录失效。

账号管理支持“修改名称”，可用微信昵称或备注识别人。名称映射保存在私有`accounts/registry.json`：管理员使用`owner_name`，成员使用各自的`name`。界面和微信消息的账号标注读取同一份名称映射；改名不更改内部ID、登录密钥、接收凭据、股票或账本，也不会让已有登录失效。个人姓名不写死在程序里。

原单人可信内网模式保持兼容；**首次创建其他账号后永久启用所有业务读写的登录校验**，不能通过停用全部成员退回匿名读取管理员持仓。管理员ID为`owner`，登录密钥沿用服务器写入令牌，可在可信终端运行`./scripts/show-write-token.sh`查看。浏览器使用HttpOnly会话Cookie，12小时过期，服务重启后需重新登录；不把账号ID或凭据放到链接里。

忘记管理员登录密钥时，优先在服务器工程目录运行上述取回脚本，无需重置，也不会影响其他账号。脚本读取当前有效来源（环境变量或私有`runtime/api_write_token`），不要把输出发送到聊天、日志或公开群。登录表单支持回车提交和浏览器密码管理器；昵称不是密码，仍必须验证本人密钥。

自动化API可使用 `Authorization: Bearer <账号ID>:<登录密钥>`；旧`X-API-Key`只代表原管理员，不代表任意账号。公网访问必须在反向代理后配置HTTPS和访问限制；不能因为有登录界面就直接把HTTP服务开放公网。不要共享管理员账号。

### 将原群发的第二个微信拆成独立账号

仅当本人已确认两个微信属于不同人，且`KDJ_PUSHPLUS_TOKEN`明确指向原账号时使用。先备份并停止服务，再运行：

```bash
systemctl --user stop kdj-alert.service
.venv/bin/python scripts/migrate-wechat-accounts.py --apply --account-id demo_user --name '示例账号'
systemctl --user start kdj-alert.service
```

已确认自选股时可额外传`--symbol "$SYMBOL" --symbol-name "$SYMBOL_NAME"`，两个变量分别填写该账号确认的证券代码和名称。迁移仅复制该股票的指标研究阈值和机械参数模板；不复制持仓、成交、成本、历史止损或参考买价。反T模板默认关闭，待本人确认持仓、止损和规则后启用。脚本拒绝重复迁移，并把原配置备份到私有`accounts/migration_backups/`。新账号初始登录密钥仅保存在其私有`onboarding-access-key.txt`，不输出到日志或提交Git。

### 数据与备份边界

- 原账号：`config.yaml`、`runtime/`、`best_params.json`，位置保持不变。
- 其他账号：`accounts/<ID>/config.yaml`及其`runtime/`、研究结果；注册表为`accounts/registry.json`，登录密钥仅存高熵凭据摘要。
- 行情历史缓存可以共用；资金、交易、冷却、每日任务回执、止损锁定、净值和影子研究不能共用。
- 整个`accounts/`均为私有数据，已被Git忽略。备份必须同时包含注册表和各账号目录，不能只备份原`config.yaml`。
- 会话保存在进程内存；配置/账本/发送去重持久化，重启不会把成员切回管理员或重发已经成功的账号任务。
- 代码升级只更新程序，不覆盖`config.yaml`、`.env`、`accounts/`或`runtime/`。多进程共享这些文件目前不受支持。

### 验收

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m unittest discover -s tests -q
```

账号专项测试使用临时目录和模拟推送，不改真实账本、不向真实微信发测试交易。覆盖匿名/越权访问、并发请求身份隔离、同股不同参数、发送失败独立重试、成交重放、迁移保全及行情共享。若安装了Chrome与Node，还会用两个独立浏览器会话验证登录、规则编辑、成交录入和退出。

## Mac 本地运行与网络分流

使用 Mac 迁移包启动时，由用户的 LaunchAgent 运行 `runtime/start_mac.py`。面板仅监听 `127.0.0.1:8311`。使用原账号和登录密钥。迁移包的解密密钥只在导入时使用。交易时段需保持 Mac 唤醒并联网。

可在该 LaunchAgent 的 `EnvironmentVariables` 中设置 `KDJ_DIRECT_INTERFACE`。先用 `networksetup -listallhardwareports` 确认 Wi-Fi 接口名，常见值是 `en0`。重新加载 LaunchAgent 后，服务会为已列出的国内行情和公告接口、PushPlus 以及配置的 SMTP 服务器绑定该接口，并优先使用 Wi-Fi 的 DHCP 域名服务器。HTTPS 和 SMTP 均保留证书校验。其他应用和外部模型请求沿用系统网络。删除该变量后重新加载可恢复默认行为。

实时日线及 5、10 分钟行情在东方财富或新浪超时时会暂时跳过慢源。腾讯备用分钟线按相邻的两根 5 分钟线合成 10 分钟线，不跨午休、日期或缺口拼接。收盘后仍按独立报价核对最后一根 K 线。查看 `logs/local-service.log` 和面板的任务回执可分别核对行情和推送结果。

## 推荐方案：systemd user service

本项目现在推荐使用 **systemd 用户服务**托管，而不是继续使用 `nohup`。

原因：

- `Restart=always`：Python 进程异常退出后自动重启。
- `enable --now`：开机/用户服务启动时自动拉起。
- 统一日志：可用 `journalctl --user -u kdj-alert.service -f` 查看服务 stdout/stderr，同时项目自身仍写 `logs/app.log`。
- 启动脚本会自动加载 `.env`，避免忘记 `source .env` 导致邮件/微信 token 丢失。

## 服务器环境建议

线上建议使用独立虚拟环境，不要直接混用 Anaconda base 环境。Python 3.9 可以运行本项目，但要避免 NumPy 2 与旧二进制包（如 `numexpr`、`bottleneck`）不兼容。

当前 `requirements.txt` 已固定：

```text
numpy<2
pandas<2.2
```

如果日志中出现 `_ARRAY_API not found` 或 `A module that was compiled using NumPy 1.x cannot be run in NumPy 2.x`，说明环境里 NumPy / pandas / numexpr / bottleneck ABI 不匹配，按下面方式修复：

```bash
cd /path/to/quantitative-metrics
python3 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/pip install -r requirements.txt
source .env && nohup .venv/bin/python main.py >> logs/server.log 2>&1 &
```

`nohup: ignoring input` 只是 nohup 的提示，不是错误；真正导致服务退出的是后面的 Python Traceback。

如果必须继续使用现有 Anaconda 环境，则执行：

```bash
python3 -m pip install -U --force-reinstall "numpy<2" "pandas<2.2" numexpr bottleneck
```

## 一键安装

先确认依赖和私有配置已准备好：

```bash
cd /path/to/quantitative-metrics
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.yaml config.yaml
# 编辑 config.yaml，并创建 .env 写入 KDJ_EMAIL_PASSWORD / KDJ_PUSHPLUS_TOKEN
```

安装并启动用户服务：

```bash
chmod +x scripts/*.sh
./scripts/install-systemd-user.sh
```

如果希望退出 SSH 后用户服务仍继续运行，请执行一次：

```bash
sudo loginctl enable-linger "$USER"
```

实际访问端口以 `config.yaml` 的 `web.port` 为准；排查端口占用时不要写死端口号。

## 常用运维命令

```bash
# 查看状态
systemctl --user status kdj-alert.service

# 实时查看 systemd 日志
journalctl --user -u kdj-alert.service -f

# 修改代码或配置后重启
systemctl --user restart kdj-alert.service

# 停止服务
systemctl --user stop kdj-alert.service

# 禁用开机/用户服务启动自动拉起
systemctl --user disable kdj-alert.service
```

查看Web/API写入令牌（只在可信终端执行，不要发送到聊天或截图）：

```bash
./scripts/show-write-token.sh
```

也可以在`.env`中设置`KDJ_API_WRITE_TOKEN`后重启服务。只有尚未启用多账号的旧单人模式允许匿名查询；是否保护写操作由`web.require_write_token`决定。多账号模式下查询和写入都须登录，登录后可直接使用全部本人功能，不必逐项填写写入令牌。

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `deploy/systemd/kdj-alert.service` | systemd 用户服务单元，配置自动重启、工作目录和日志输出。 |
| `scripts/start-kdj-alert.sh` | 统一启动入口：进入项目目录、创建 `logs/`、加载 `.env`、优先使用 `.venv/bin/python` 启动 `main.py`。 |
| `scripts/install-systemd-user.sh` | 安装服务单元到 `~/.config/systemd/user/` 并执行 `enable --now`。 |

## 注意事项

- 修改代码后必须执行 `systemctl --user restart kdj-alert.service`，旧进程不会自动加载新代码。
- `.env` 不提交 git，但生产服务依赖它提供 `KDJ_EMAIL_PASSWORD`、`KDJ_PUSHPLUS_TOKEN` / `KDJ_PUSHPLUS_TOKENS`。
- `config.yaml`、`best_params.json`、`cache/`、`logs/`、`runtime/` 都是本地运行产物，不应提交。`config.yaml`和`runtime/`共同构成成交与策略状态，建议定期做受控备份。
- 如果服务反复重启，先看：

```bash
journalctl --user -u kdj-alert.service -n 100 --no-pager
```

常见原因是 `.venv` 依赖未安装、`config.yaml` 缺失、`.env` 缺失或 `web.port` 配置的端口已被旧进程占用。

## 当前运行态注意事项

- KDJ和K线仍在进程内存中并在重启后自动回填；提醒、冷却和每日发送结果已保存在`runtime/app_state.json`。
- 当前交易所休市日历覆盖2026年。跨到新年份前必须依据交易所年度公告更新`src/trading_calendar.py`；未知年份会保守停止定时任务，可从`/api/runtime-status`检查。
- LLM 次日指引可能经历多次长超时。排障时查看 `logs/app.log` 中的 `LLM API retry`，不要仅根据服务仍处于 `active` 判断任务成功。
- 服务可能监听`0.0.0.0`；单人模式查询API可能不鉴权，多账号模式会鉴权，但都不自带HTTPS。只应放在可信局域网或防火墙/HTTPS反向代理后，不要直接暴露公网。
- 本地迁移压缩包可能包含 `.env`/私有配置，不要上传到 Git、网盘或开放目录。
