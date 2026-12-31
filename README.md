# GPUShare Monitor

当一台机器有足够的空闲 GPU 可租时，程序会发邮件，列出型号、地区、机器 ID、空闲数量和控制台入口。可以监控某个型号的全部机器，也可以只盯住已有实例所在的机器。

**默认只读。** 日常监控不会登录、开机或产生租用费用。可选的[一次性开机工具](AUTO_START.md)需要单独安装并在终端或网页输入 `START` 授权，开机后会产生费用。

## 功能一览

| 功能 | 行为 |
|---|---|
| 库存监控 | 默认每 30–40 秒遍历市场分页，检查机器在线状态、按量计费是否可用，以及单机空闲卡数。不同机器的卡数不相加 |
| 多目标与去重 | 每个目标独立提醒。持续有卡只提醒一次，连续两轮完整查询都无符合条件的库存后，再次上架会重新提醒 |
| 开机免打扰 | 指定机器并绑定实例后，发信前先查实例状态。运行中、操作中或状态无法确认时，跳过库存邮件 |
| 关机免打扰 | 结合关机时间和空闲数，过滤自己刚释放的卡。后续新增库存或重新上架仍可提醒 |
| 邮件控制 | 通过 SMTP 发信、IMAP 收取签名指令。暂停后停止库存轮询，保留恢复指令监听 |
| 异常告警 | 认证被拒绝时立即尝试提醒。其他查询连续失败 5 次后告警。相同故障持续期间每 6 小时最多提醒一次，查询失败不算缺货 |
| 后台运行 | systemd 支持开机自启、异常重启和日志。去重、暂停状态和邮件处理进度保存在本机 |
| 可选的一次性开机 | 按北京时间、每小时总费用上限、可租库存、实例状态和存储条件检查。确认开机后授权失效并发邮件 |
| 可选的[网页监控台](WEB.md) | 绑定邮箱验证码登录，查看检测状态、维护实例队列、更新 Token、授权或取消一次性开机、查看开机历史 |

## 快速开始

需要 Linux、Python 3.10+ 和能通过 SMTP 发信的邮箱。命令行监控只使用 Python 标准库，无需 Docker 或新增公网端口。可选网页端另需安装 [Web 依赖](requirements-web.txt)。以下命令在项目根目录运行。

### 1. 选择监控范围

首次使用时，以下命令会创建本地配置。已有配置时 `cp -n` 会跳过已有文件。

```bash
umask 077
cp -n .env.example .env
cp -n config.example.json config.json
mkdir -p state
chmod 600 .env config.json
chmod 700 state
```

默认示例监控任意地区的 `4090-48G`，单台机器至少空闲 1 张就提醒。按需要选择一个模板作为 `config.json`。

| 模板 | 用法 |
|---|---|
| [config.example.json](config.example.json) | 不限机器。换型号时同时修改 `target.gpu_model` 和 `source.url` 中的 `gpuName` |
| [config.my-instance.example.json](config.my-instance.example.json) | 指定机器。填写 `machine_id`，需要免打扰时再加 `instance_id` |
| [config.two-machines.example.json](config.two-machines.example.json) | 多个目标。填写主目标和 `additional_targets`，附加目标的型号查询参数自动生成 |

例如，只监控已有实例所在机器时，将 `config.json` 中的 `target` 替换成下面的对象。两个 ID 均为虚构示例，实际值只填入本机配置。省略 `instance_id` 时只检查库存。

```json
{
  "match_mode": "machine",
  "machine_id": "MACHExample001",
  "instance_id": "IExample001",
  "gpu_model": "4090-48G",
  "gpu_count": 1,
  "console_url": "https://gpushare.com/center/hire"
}
```

**关机免打扰示例**　关机前空闲 0 张，实例占用 1 张。关机后 3 分钟内首次查到空闲 1 张时，程序判断这可能是刚释放的卡，持续空闲也不会补发。若增加到 2 张，或连续两轮无可租库存后重新上架，会正常提醒。平台只提供数量，两次查询之间的等量替换可能无法识别。

### 2. 填写本地凭据

编辑 [.env.example](.env.example) 的本地副本 `.env`。所有示例地址和占位值都需要按自己的账号替换。

- 在自己的浏览器登录 GPUShare，在开发者工具的「网络」中找到市场 `machine/list` 请求。将 `Authorization` 请求头的值填入 `GPUSHARE_READ_AUTHORIZATION`，保留 `Bearer ` 前缀和外层引号。程序不会自动登录或续期。
- 填写 `SMTP_HOST`、`SMTP_PORT`、`SMTP_USER`、`SMTP_PASSWORD`、`SMTP_FROM` 和 `SMTP_TO`。使用邮箱服务商提供的授权码。端口 465 使用 SSL，其他端口使用 STARTTLS。
- 需要邮件控制时，在 `.env` 里启用 IMAP 和 `CONTROL_*` 配置。只收库存提醒可以跳过这一步。

### 3. 验证并运行

```bash
python3 -m unittest discover -s tests -q
set -a
. ./.env
set +a
python3 gpushare_monitor.py check
python3 gpushare_monitor.py test-mail
```

`check` 只读查询，不发库存邮件。核对网页中的型号、机器和可用数量，再确认测试邮件送达。`NOT_LISTED` 表示完整列表中未找到目标。`UNKNOWN` 或 `AUTH_FAILED` 表示查询不可靠，应先排查接口或凭据。

验证通过后，运行 `python3 gpushare_monitor.py monitor` 在前台监控，按 Ctrl+C 退出。`once` 只运行一轮，有符合条件的库存时会发邮件。手动运行前需要重新加载本机可信的 `.env`，systemd 会自动加载。

## 后台部署与日常操作

先退出前台监控。复制[服务模板](systemd/gpushare-monitor.service.example)并编辑副本，将 `YOUR_LINUX_USER`、`YOUR_LINUX_GROUP`、`/path/to/gpushare_monitor` 分别替换为运行用户、组和项目绝对路径。确认模板中的 Python 路径有效。

```bash
cp -n systemd/gpushare-monitor.service.example systemd/gpushare-monitor.service
# 编辑副本，替换上述占位值后继续
systemd-analyze verify "$PWD/systemd/gpushare-monitor.service"
sudo install -m 644 systemd/gpushare-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gpushare-monitor.service
```

| 目的 | 命令 |
|---|---|
| 查看状态 | `systemctl status gpushare-monitor.service` |
| 查看最近的实际查询结果 | `sudo journalctl -u gpushare-monitor.service -n 30 --no-pager` |
| 隐藏输入新 Token | `python3 update_token.py` |
| 修改配置后重启 | `sudo systemctl restart gpushare-monitor.service` |
| 停止 / 启动库存服务 | `sudo systemctl stop gpushare-monitor.service` / `sudo systemctl start gpushare-monitor.service` |
| 停止并取消自启 | `sudo systemctl disable --now gpushare-monitor.service` |

运行 `python3 update_token.py`，看到隐藏输入提示后再粘贴。可输入完整的单行 `Authorization: Bearer …`、请求头的值或纯 Token。保留所有英文句点及后缀。请勿粘贴整组请求头、cURL 命令或把凭据放在命令行参数中。

更新工具会先只读验证每个目标的市场查询。配置了 `instance_id` 时，还会核验该实例。全部通过后才原子替换 `.env` 并尝试重启库存服务。输入格式错误、认证被拒绝、网络或保存失败时会分别提示，旧配置保持不变。停止库存服务会同时停止邮件监听，独立开机任务需另行取消。

## 邮件暂停与恢复

1. 在 `.env` 中填写 `IMAP_HOST`、`IMAP_PORT`、`IMAP_USER` 和 `IMAP_PASSWORD`。`IMAP_USER` 是接收指令的邮箱，`CONTROL_AUTHORIZED_FROM` 填你发送指令时使用的邮箱。
2. 在服务器运行 `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`，把结果保存到 `CONTROL_SECRET`。重启库存监控，等它完成第一轮邮箱检查。
3. 在已加载新配置的终端运行 `python3 gpushare_monitor.py test-control`。点击邮件中的暂停链接，用授权邮箱发送预填邮件，收到确认后可用回执里的恢复链接操作。

签名指令一次有效，48 小时后过期。请保留预填主题，不要转发链接。暂停适用于全部监控目标，也会让未提交的开机任务等待恢复。它不会关闭已运行的实例。

## 可选的一次性开机

先阅读[安装、存储规则与授权说明](AUTO_START.md)。例如，希望从北京时间 07:30 开始等待、每小时总费用不超过 3 元，可运行 `python3 start_monitor.py --detach`，填写已有实例、机器、型号、未来日期和费用上限。输入 `START` 后才提交授权。确认运行后会发邮件并结束授权，断开 SSH 不影响后台任务。

| 目的 | 命令 |
|---|---|
| 只保存计划，不授权 | `python3 start_monitor.py configure` |
| 查看任务状态 | `python3 start_monitor.py status` |
| 跟随任务，认证失效时进入 Token 更新提示 | `python3 start_monitor.py watch` |
| 取消未提交的开机任务 | `python3 start_monitor.py cancel` |

## 可选的网页监控台

按[网页使用和部署说明](WEB.md)配置。首页展示监控状态和实例队列。点击顶部按钮可更新 Token、设置自动开机或查看已结束的授权记录。添加实例后需保存并核验，绑定失败的记录不会阻塞其他有效目标。网页和命令行共享后台状态，关闭网页不影响任务。

**分享项目时**只分享源码和示例模板。`.env`、`.env.web`、`config.json`、`state/`、本地服务文件、日志和邮件可能含有凭据或账户信息。需要打包当前提交时，可运行 `git archive --format=zip --output=../gpushare-monitor.zip HEAD`，避免直接压缩整个工作目录。
