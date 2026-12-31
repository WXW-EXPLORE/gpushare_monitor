# 一次性有条件开机

这是 [GPUShare Monitor](README.md) 的可选功能。适用于已经创建好的单卡、按量计费 Docker 实例。开机会产生费用。只需要空闲提醒时，安装库存监控即可。

## 安装后台服务

先按 README 配好 `.env`、`config.json` 和邮件，完成只读检查。监控目标必须使用 `machine` 模式，机器、型号和卡数与开机计划一致。如果目标配置了 `instance_id`，开机计划也必须使用该实例 ID。同一台机器上的其他实例不会通过开机检查。

复制[开机服务模板](systemd/gpushare-one-time-start.service.example)，与库存服务一样替换用户、组、项目目录和 Python 路径。两项服务共用本地配置和 `state/` 目录。

```bash
cp -n systemd/gpushare-one-time-start.service.example systemd/gpushare-one-time-start.service
# 编辑副本，替换占位值后继续
systemd-analyze verify "$PWD/systemd/gpushare-one-time-start.service"
sudo install -m 644 systemd/gpushare-one-time-start.service /etc/systemd/system/
sudo systemctl daemon-reload
python3 start_monitor.py status
```

首次使用时，`status` 应显示尚无任务。无需额外安装 timer，授权后脚本会启动专用服务并设置开机自启。服务管理需要相应的 sudo 权限。

## 创建一个任务

在项目根目录的交互终端运行 `python3 start_monitor.py --detach`。以下使用虚构 ID。把日期替换为未来的北京时间，也可输入 `now` 立即开始。

| 提示 | 示例输入 |
|---|---|
| 已有实例 ID | `IExample001` |
| 机器 ID | `MACHExample001` |
| GPU 型号 | `4090-48G` |
| 开始时间 | `2030-01-01 07:30:00` |
| 每小时总费用上限，单位元 | `3.00` |

脚本会回显计划并只读核验实例。核对费用和下方存储规则后，输入大写 `START` 才会授权。其他输入会退出确认，保留原有任务。交互时间格式为 `YYYY-MM-DD HH:MM[:SS]`。计划文件格式见 [start-plan.example.json](start-plan.example.json)。

看到任务已交给 systemd 后即可关闭终端。省略 `--detach` 时会留在跟随模式，Ctrl+C 只退出跟随。服务器重启后可继续未完成的任务。

## 执行条件

- 到达开始时间后，执行器每轮核对目标、可租卡数、实例关机状态和待处理操作。默认每 30–40 秒检查一次，异常时延长间隔。库存邮件服务按自己的周期运行。
- 费用上限包含 GPU 和临时存储，按原配额保守估算。价格超限、无法核实条件或存储检查未通过时，不提交开机请求。
- **存储规则**　优先保留原临时存储配额。原配额无法分配时，输入 `START` 也代表允许在开机请求中接受较小的 `tmpQuota`。只有两次检查的用量及拟申请配额一致、取整后仍能覆盖当前已用字节且关机未满 24 小时，才允许这样做。若不能接受此规则，请只使用只读监控。
- 脚本检查平台返回的数据保留窗口和系统盘使用率，不修改保留期限，不清理或迁移数据。平台只提供汇总用量，无法逐个验证文件完整性。使用较小配额开机后会回读用量并在邮件中提示异常。
- 确认运行后先将本次授权标记为失效，再发送成功邮件。邮件失败会重试通知。开机请求结果不明确时只读核实，不盲目重发，请在控制台确认实际状态。
- 如果在授权时间和计划开始时间之后手动开机，执行器检测到符合条件的稳定运行状态时，会结束授权并发邮件。暂停、认证失败或两次查询之间很快又关机时，可能无法识别该次手动开机。可用 `status` 核实。

## 查看和管理

| 命令 | 用途 |
|---|---|
| `python3 start_monitor.py configure` | 只保存计划，不改变正在执行的任务 |
| `python3 start_monitor.py arm` | 读取保存的计划，确认后授权。已有有效任务时拒绝覆盖 |
| `python3 start_monitor.py status` | 显示当前阶段、最近检查时间、请求次数和授权状态 |
| `python3 start_monitor.py watch` | 跟随原任务，认证失效时提示更新 Token |
| `python3 start_monitor.py cancel` | 取消未提交的本地授权，不关闭云端实例 |
| `sudo journalctl -u gpushare-one-time-start.service -n 30 --no-pager` | 查看执行器日志 |

更换未使用的授权时，先用 `configure` 保存新计划，再运行 `python3 start_monitor.py arm --replace` 并核对确认。有请求尚未确认时，程序拒绝取消或覆盖。不要手工改写或删除 `state/` 中的授权记录。

邮件暂停会让未提交的任务等待恢复，停止库存 systemd 服务本身不会取消开机任务。Token 过期时，后台会尝试发邮件。运行 `python3 update_token.py` 后，执行器会重新读取本机配置，无需重新授权。
