# 育苗棚膜区通风与共享风机的恢复

fixtures/site.json 登记场地和设备约定，fixtures/shift.ndjson 保存本地合成班次。所有设备、实物和数值用于演练。

## 设备约定

air 给出支路和 L/s，temperature 为摄氏度，humidity 为相对湿度演练百分比。curtain 的百分比是现场膜开度。位置编号按回读代次解释。独立 C 与 AB 不共享风路，风机电控和膜位分别回读。

## 班次回放

Python 3.11 或更新版本即可运行，依赖为标准库。用 `python3 -m unittest -v` 检查输入和 HTTP 读口。`python3 feed.py inspect` 查看记录，`python3 feed.py serve` 监听本机 9065 端口，可用 --port、--trace 和 --outbox 修改参数。

每行都有 cursor、event 和原始位置项 values。cursor 是从 1 起的回放顺序，设备的实际读点在 values 中。GET /observations 的 after 为最后读到的游标，limit 为本次读取上限，返回 items 与供下次继续的 after。POST /outbox 接受包含 device 和 command 的 JSON，用 HTTP 202 确认信封已经记录。本地发件记录不代表现场设备已完成动作。
