# 桥跨支承交接与重载通行台账

适用于 Python 3.11 及以上版本，仅依赖标准库。桥梁、读数、份额和额度都是合成样本，输出仅用于检验软件规则，禁止用于实际结构评估、现场指挥或设备控制。

## 启动与演示

在仓库根目录运行。每次演示使用新的临时库。

```sh
work=$(mktemp -d)
ledger() { python3 -B -m bridge_bearing_movement_service --db "$work/ledger.sqlite" "$@"; }
ledger --help
ledger init
ledger demo
ledger observe query --id A-m --at 2030-01-01T00:05:00Z
ledger repair query --id joint-order --at 2030-01-01T00:12:00Z
ledger traffic query --id drive --at 2030-01-01T00:12:00Z
ledger explain --at 2030-01-01T00:02:00Z
python3 -B -m unittest
```

`init` 自动迁移并登记 `fixtures/topology.json`。`init --empty` 只迁移，适合自行 `configure`。`demo` 可从全新库开始，也可接在 `init` 之后，按序提交 `fixtures/normal.json` 和 `fixtures/failure.json`。用 `demo --case normal` 或 `demo --case failure` 在各自的新库中单独运行。每条样本提供 `request`、`command`、`data` 、期望结果码 `expect` 及状态和证据断言 `checks`。

成功案例中，20 度落入第二个温区，`joint-order` 覆盖 A、B 两跨并由独立复核员签收。`drive` 逐段清空 A、B 两条主车道并进入 `exited`，查询中的实际占用为空。失败案例中，同刻异值使 A 主车道变为 `unknown`，测点补证后恢复。错配替件和超额顶升均被拒，B 跨未出现部分支承变化。单轴组超限和重叠预约分别返回 `AXLE_LIMIT`、`WINDOW_CONFLICT`，失败路线尾段没有占用。

## 调用约定

所有业务写命令使用 `--request-id ID`，并使用 `--data 'JSON 对象'` 或 `--file 路径` 传入数据。根级 `--db` 放在业务命令前。查询和帮助使用下列选项，无需请求编号。所有业务时刻均输入带偏移量的 ISO 8601 字符串，入库归一至 UTC。温区、规则有效期、基准业务范围、读数有效期和预约窗口均为左闭右开，带符号工作刻度的上下限均包含边界。温度、刻度、份额、轴组需求和额度使用 JSON 整数。

除 `configure` 外，写命令均须传 `at`，表示动作或登记的业务时刻。`captured` 是实际采集时刻，基准更正的 `start`、`end` 确定其适用于哪段采集时刻。数据库另记入库时刻和提交 `seq`。同一请求编号绑定命令和规范化数据，重放返回原结果，包括业务拒绝。新输入使用新编号。退出码 0 为成功，1 为业务拒绝或请求冲突，2 为参数错误，3 为可重试存储错误。JSON 中 `code` 为稳定结果码，`message` 为中文说明，写结果包含实体 `id`、`before`、`after`、`evidence` 和提交信息。

### 拓扑与规则

`configure --request-id ... --file ...` 接收 `fixtures/topology.json` 所示完整结构。`bridge` 唯一，`version` 唯一，`start`、`end` 形成不重叠的规则版本区间。`span_order` 给出桥跨连接顺序。`spans` 按跨标识组织，指定整数 `total` 和各 `supports` 的初始 `initial` 份额、`capacity`、布尔 `temporary` 和 `traffic` 额度分档。分档为 `[最低份额,通行上限]`，从零起按份额升序，取满足当前份额的最后一档。已确认的实际支承由回执延续，只有适配其支点、总量和份额的版本才能给出资格。

`devices` 以设备为键，每项指定 `type`、`spans` 及必需 `points`。`bearing` 属于单跨，另指定 `seat`、`series`、`interface`、`generation`。`joint` 可关联相邻两跨。`lanes` 各项指定 `span`、依赖 `devices` 和 `supports`、允许的 `directions`（`forward`、`reverse`）、分类轴组额度 `groups`、整车额度 `total`。`zones` 逐项为 `[最低温度,最高温度,工作下限,工作上限]`，`max_age` 是读数有效秒数。

### 观测

| 命令 | `at` 之外的数据 |
| --- | --- |
| `observe baseline` | `point`、`version`、`start`、`end`、温区 `low`、`high`、整数 `offset` |
| `observe correct-baseline` | 同基准登记，另附被替代 `replaces`、`reason`、`witness` |
| `observe record` | `span`、`device`、`point`、唯一 `reading`、`captured`、`temperature`、`raw`、采集时使用的 `baseline`、`source` |
| `observe validity` | `point`、布尔 `valid`、`reason`、`witness`，解决同刻异值时加经核对的 `reading` |
| `observe assess` | 无，发布指定时刻的观测决定 |
| `observe query` | `--id` 可指定测点、读数、设备或桥跨，`--at` 指定业务时刻 |

同刻异值、撤销、超龄或温区未知时，最新组给出失信原因。基准更正可覆盖前版的一个温区与业务区间子集，区间外沿用前版。设备显示 `within`、`exceeded` 或 `insufficient`，施工隔离另外列出。车道显示 `eligible`、`unknown` 或 `blocked`，附依赖证据和阻塞理由。工作刻度等于原始刻度减所选偏移，原记录保留采集基准。

### 维修

| 命令 | `at` 之外的数据 |
| --- | --- |
| `repair open` | 唯一 `order`、`device`、责任工班 `crew` |
| `repair accept-part` | `order`、`part`、`series`、`interface`、`generation`、回执字段 |
| `repair step` | `order`、`action`、回执字段及下表的工序字段 |
| `repair handover` | `order`、签收时复制的 `snapshot`、回执字段，`operator` 为接班组 |
| `repair submit` / `repair accept` | `order`、回执字段，`accept` 操作者为独立复核员 |
| `repair query` | `--id` 工单，`--at` 业务时刻，返回交接快照和回执 |

回执字段为唯一 `receipt`、`operator`、`witness`。见证人与操作者须不同。支座工单的实物顺序为 `lift`、`remove`、`install`、`unload`、`lower`、`release`。同一步可适用多个支点，按实际分次回执。

| `action` | 附加字段 |
| --- | --- |
| `lift`、`unload` | 转出支点 `from`、转入支点 `to`、正整数 `amount` |
| `remove`、`install` | `part`，初装件的标识为 `original:<设备编号>` |
| `lower` | `from`、`to`、`amount`、实际 `position`、`unload_receipt`。卸载已转回目标座位时，可以零转移回执确认位置 |
| `release` | 已归零的临时 `point` |
| `begin` | 无，伸缩装置可先记录开工 |
| `service-joint` | 实际覆盖的 `spans`、非空 `work` |
| `pause` | `reason`，接班须另提交 `handover` |

交接快照签收当前修订、各支点份额、仍占用支点、待做事项、车道和车辆情况。临时支点从首次承托到实际解除始终归本单占用。待验收结论须有可信的完工后测量并已完成全部现场动作。此时本单施工隔离解除，车道仍须分别通过全部依赖核验。证据失效则撤回结论并恢复本单待复核限制，工序、安装及验收历史均保留。其他装置的隔离持续有效。

### 通行

| 命令 | `at` 之外的数据 |
| --- | --- |
| `traffic reserve` | `trip`、`vehicle`、`direction`、有序车道 `route`、`start`、`end`、有序 `groups`（每项 `type`、`demand`） |
| `traffic hold` | 同预约字段，`groups` 只给固定有序的轴组类型，另附 `manifests` 候选整车清单（每份按同序列出各组整数需求），可选 `weigh_budget` |
| `traffic weigh` | `trip`、本次 `weighing` 称量要求、`position`、整数 `value`，附回执字段 |
| `traffic commit` | `trip`，把仍可能且全部合格的清单兑现为正式承诺 |
| `traffic review` | `trip`，改约时可加 `start`、`end` |
| `traffic enter` / `traffic exit` | `trip`、回执字段 |
| `traffic clear-segment` | `trip`、`lane`、回执字段 |
| `traffic cancel` | `trip` |
| `traffic query` | `--id` 车次、`--at` 业务时刻，返回承诺、实际占用、动作和协调事项 |

同一方向的路线按 `span_order` 逐跨前进。预约整个窗口都须有可信证据，每段的逐组限额与整车限额均通过。窗口邻接允许，重叠不允许。受影响的预约失去资格时写入撤回记录并转 `needs_reschedule`，由协调员显式复核恢复。已经驶入的车辆保留其未清空车道；驶入后窗口到期或取消请求都不会改变实体事实。在相关车辆完全离桥前，改变其路线依赖支点的卸载与回落会被拒。车道清空与最终离桥各有回执。

货场一次交来多份候选整车清单时，用 `traffic hold` 办理留窗。每份清单按固定轴组顺序给出各组整数需求，系统以车次为单位保存全部可能性，并让每份完整清单**独立**通过整个预约窗口的路线、冲突、逐组限额与整车容量核验；至少一份通过才受理留窗。留窗车次与正式承诺一样占用冲突时段，其他车不能抢占，但留窗本身不能驶入，也不能由 `traffic review` 转成承诺。系统采用逐组自适应复称：`traffic hold` 和每次 `traffic weigh` 的回执给出下一次应称的位置（`next_position`）以及再读一次是否仍可能改变结论（`another_reading_may_change_decision`）。复称读数只淘汰该位置数值不符的整份清单，下一个称量要求只引用已经确认收到的数据，自动跳到仍能区分剩余清单的最低位。称量回执须引用车次和本次发出的 `weighing` 要求，并沿用独立见证人约定；同一请求重放不重复耗用称量次数，别的车次、未要求位置或已关闭的称量要求都不能改变清单。

复称结束时，仍有可能的清单非空且每份都通过当时对剩余窗口的核验，才可用 `traffic commit` 签发正式承诺；系统核验的始终是一份辆可能出现的完整整车，从不把多份清单逐组取最大值拼成虚构超载车。若预算用完仍无法证明、剩余清单全部不合格，或读数与全部清单矛盾，回执说明缘由（`WEIGH_BUDGET_EXHAUSTED`、`NO_QUALIFIED_MANIFEST`、`WEIGHING_CONTRADICTION`）并释放留窗（车次转 `released`），冲突车辆随后可重新申请。若留窗时每份候选清单本身就都合格，则无需任何复称即可直接兑现。承诺之后观测变化使任一仍可能清单失去资格的，按既有撤回规则转 `needs_reschedule`；已经驶入的车辆只登记协调事项，实体占用保留。

演示后可执行以下两个独立命令。第一个只发布当前给定时刻的判断。第二个返回 `TRIP_STATE` 和退出码 1，原车次依然 `exited`。

```sh
ledger observe assess --request-id assess-example --data '{"at":"2030-01-01T00:13:00Z"}'
ledger traffic cancel --request-id cancel-example --data '{"at":"2030-01-01T00:13:00Z","trip":"drive"}'
```

## 历史与恢复

`explain --at ... --known-at ... --known-seq ...` 并列返回原发布决定和按可见证据重算的条件。业务时刻取有效规则、最新读数组、支承和维修状态，认知切点限制已经入库的事实。`--known-at` 省略时使用库中全部已知证据。`--known-seq` 可指定同刻入库的提交上界。输出保留发布列表、认知可见的发布列表、规则区间及读数、基准和回执引用。仓内测试将偏移从 10 更正为 6，在同一个业务时刻的两个认知切片分别验证工作刻度 2 和 6，并检查待验收和预约的新旧回执。

SQLite 以 WAL 模式运行并启用外键。写事务串行核验全路线或实际支承，业务拒绝保存请求结果，回滚尝试产生的变更。存储失败时重开库并用原编号重试，既有动作继续有效。测试覆盖固定时钟下的更正、交班、实体占用，另用两个连接并发争用共享车道，并注入提交前故障后重开库验证恢复。

首版后续边界包括连续监测流的时钟校准与迟到补传、多温区热滞回模型、跨桥重载路径及改道统筹、多跨顶升组联动与共享支承约束、替件批次召回及已装件追溯处置、多趟在桥车辆的分段跟驰、累计通行负荷与疲劳检修周期、多工地点断网录入后的交接冲突合并。
