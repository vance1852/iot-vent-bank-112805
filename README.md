# 育苗棚膜区通风与共享风机的恢复

fixtures/site.json 登记场地和设备约定，fixtures/shift.ndjson 保存本地合成班次。所有设备、实物和数值用于演练。

## 设备约定

air 给出支路和 L/s，temperature 为摄氏度，humidity 为相对湿度演练百分比。curtain 的百分比是现场膜开度。位置编号按回读代次解释。独立 C 与 AB 不共享风路，风机电控和膜位分别回读。

## 班次回放

Python 3.11 或更新版本即可运行，依赖为标准库。用 `python3 -m unittest -v` 检查输入和 HTTP 读口。`python3 feed.py inspect` 查看记录，`python3 feed.py serve` 监听本机 9065 端口，可用 --port、--trace 和 --outbox 修改参数。

每行都有 cursor、event 和原始位置项 values。cursor 是从 1 起的回放顺序，设备的实际读点在 values 中。GET /observations 的 after 为最后读到的游标，limit 为本次读取上限，返回 items 与供下次继续的 after。POST /outbox 接受包含 device 和 command 的 JSON，用 HTTP 202 确认信封已经记录。本地发件记录不代表现场设备已完成动作。

## 通风服务

service.py 按实际膜位、风向和苗层探头安排换气，判定口径一律使用 site.json 的演练假设参数：

- 膜执行器的收到（ack）、走位/离线（offline）、实际开度（readback）分开解释；实际开度达到 50% 视为 AB 共同受风，未明时按可能耦合保守处理，只保留仍可解释的气流范围（外气每单位风速计入上限 0.5 L/s）。
- 温湿读数只计入安装层位，顶部证据不能自动算到下层；重开要求观察窗长度达到 stable_window_s 且覆盖当前时刻。
- 风机 shared_lps 是全部在途执行之和的上限，各区各自合格也不能同时足额开放；独立支路 C 与 AB 不共享风路，制订替代组合时独立排风继续。
- 实际膜位比预计更开导致两区共同受风时，停掉还不能安全执行的请求（挂起待重试），不以加大风量去解除凝露而使冷敏苗越界。
- 班长重新开区前核验实际连续读数与苗盘在位；冷敏品系（cold-sensitive）在 min_c 上另加 1°C 余量，按品系许可独立核验。

`python3 service.py run` 回放班次并打印决策与今班小结（哪些区仍封闭、可先恢复哪些操作）。`python3 service.py serve --once` 接续本机读口，把风机分配、膜位回读/复位和恢复作业指令写入发件口。`python3 service.py audit --next 下一份棚架.json` 复核昨天的封区决定在新配置下是否仍适用。用 `python3 -m unittest -v` 检查全部决策规则。
