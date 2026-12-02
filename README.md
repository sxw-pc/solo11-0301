# 特性开关联邦求值台

一个野外实验站的离线终端要决定这次夜班请求能否开启器材柜。设备组维护柜位开关，培训组独立维护清场资格。联邦发布者固定两组版次及它们的依赖。值班方和安全方可以在授权时间内发应急指令，已断网的终端只依据已安装规则、应急副本和本地已分配人群工作。

每次请求携带自己的主体和属性。同一终端、同一政策包和同一时刻下，夜班和日班请求可以得到不同开关值。比例用于匹配人群的新分配，部署制品、服务副本或放量波次在程序的数据模型之外。

## 运行

在项目根目录直接运行。需要 Python 3.11+，运行期和测试全部使用标准库与内置 SQLite。

```text
python -B -m flagfederation --db demo.sqlite demo
python -B -m flagfederation --db demo.sqlite state
python -B -m flagfederation --db demo.sqlite audit
python -B -m unittest discover -s tests -v
```

演示先为夜班 `jo` 签发 `open`，然后把新分配放量降到零。`jo` 继续使用原分配，新主体 `fay` 得到 `locked`。两条同级紧急指令分别要求开和关，终端同步冲突后进入安全值。单方撤回后，终端要重新同步才恢复。培训资格改版将本来会开启的请求锁住，最终离线租期到期也返回安全值。演示给出收据和逐旗求值证据。

| 入口 | 持久对象 | 正常与失败样例 |
| --- | --- | --- |
| `catalog` | 团队空间、团队版次、开关世代、发布频道、规则包和依赖图 | `catalog-normal.jsonl` 发布合法双团队包。`catalog-failure.jsonl` 首次缺前置团队，保留拒绝后重提。 |
| `emergency` | 委托令、紧急指令、撤回及权威代际 | `emergency-normal.jsonl` 发令后撤回。`emergency-failure.jsonl` 伪报授权人时被拒。 |
| `sdk` | 注册终端、两种本地副本、分配及求值收据 | `sdk-normal.jsonl` 夜班开、日班锁。`sdk-failure.jsonl` 拒绝错误摘要，原包继续生效直到过期。 |

每次使用不同的新数据库运行独立组合。`setup` 提供该入口所需上游凭据，动作通过专用入口执行。

```text
python -B -m flagfederation --db local-sdk.sqlite apply flagfederation/fixtures/sdk-setup.jsonl
python -B -m flagfederation --db local-sdk.sqlite sdk flagfederation/fixtures/sdk-failure.jsonl
python -B -m flagfederation --db local-sdk.sqlite audit
```

## 命令

一个 JSON 对象一行，文件按行提交。示例 `{"id":"night-test","op":"evaluate","args":{"sdk":"deck","subject":"jo","flag":"lab/after-hours","at":1,"attributes":{"shift":"night"}}}`。

| 入口 / 操作 | `args` | 持久效果 |
| --- | --- | --- |
| `catalog` / `space`, `channel` | `name, owner` | 登记独立发布归属。频道归属另用于签发终端和紧急委托。 |
| `catalog` / `revise` | `space, owner, expect, revision, flags` | 团队版次连续推进，完整替换该团队 manifest。保留旧版和每旗世代。 |
| `catalog` / `seal` | `channel, owner, expect, revision, releases` | 将 `{团队: 版次}` 固定成整包。检查所有依赖引用及所需变体、图中环路和历史团队版本栅栏。返回包摘要。 |
| `emergency` / `grant` | `channel, owner, issuer, flag, rank, variants, max_duration` | 对某频道及单一开关委托授权。命令 ID 成为委托身份。 |
| `emergency` / `issue` | `grant, issuer, flag, variant, at, start, end` | 注册 `[start,end)` 生效的指令。提交时间不得超过开始时间，活动区间长度受授权。 |
| `emergency` / `withdraw` | `directive, actor, at` | 委托签发者或频道归属方可以从该时刻撤回指定指令。 |
| `sdk` / `enroll` | `sdk, channel, registrar, lease, grace, emergency_lease`；可选 `grace_authority` | 拿频道授权初始注册并固定离线许可。 |
| `sdk` / `sync_bundle` | `sdk, revision, digest, at` | 查当前频道头及完整内容摘要，安装自己的不可变规则副本。成功才更新本地指针与时间。 |
| `sdk` / `sync_emergency` | `sdk, at` | 安装该频道有效和计划中的紧急指令及权威代际副本，独立计时。 |
| `sdk` / `evaluate` | `sdk, subject, flag, at, attributes` | 用已安装的两份副本与持久分配求值。保存实际变体、是否可信、使用的包、副本代际、依赖证据、规则或紧急证据。 |

身份字段使用 ASCII 字母数字、点、下划线和连字符，以字母数字开头。开关引用为 `团队/开关`。`at` 是同一合成整数时间轴上的刻度。终端和紧急频道各拒绝其时钟回退；紧急快照在权威频道取证，要求该时刻不早于已有指令或快照。摘要采用规范 JSON 的 SHA-256。业务错误作为 `rejected` 与具体 `code` 留账。命令 ID 的等价重送返回第一次结果，修正操作使用新 ID。格式无法识别或 ID 内容冲突会中止本次加载，之前已提交的记录保留。

## 规则与求值

每项 `flags` 键是开关的团队本地名。夜班开关的定义如下。

```json
{
  "variants": ["locked", "open"],
  "safe": "locked",
  "default": "locked",
  "epoch": 1,
  "prerequisites": {"training/cleared": "yes"},
  "rules": [
    {
      "id": "night",
      "when": [{"key": "shift", "op": "eq", "value": "night"}],
      "allocation": {"locked": 0, "open": 10000}
    }
  ]
}
```

具体求值顺序有以下约束。

1. **判断本地权利。** 包未安装或开关不存在时返回空值和不可信原因。安装时刻为 `t`，普通租期到 `t + lease`。`grace > 0` 可继续使用至 `t + lease + grace`。应急副本必须存在且有未过期的独立租期。所有结束边界均为排他。有定义而租期不允许时使用定义中的 `safe`。
2. **求值跨团队依赖。** 使用当前终端包内同一组固定版次，递归求值每个依赖一次。依赖的结果需同时可信且等于所需变体。即使冲突降级值恰好等于它，仍不可据此授权下游。下游紧急指令也不能越过这个判断。
3. **处理活动应急消息。** 同旗按授权等级取最高等级集合。该集合指定不同值时，返回安全值和冲突收据。最高等级商定同一值时共同生效，低等级写入抑制证据。旧包不认识的应急变体降级到安全值。应急和降级结果均不写常规分配。
4. **匹配请求。** 第一条全部条件成立的规则获选，未命中采用 `default`。`eq`、`one_of` 按值和类型比较，`range` 接受闭区间中的整数，`present` 接受显式 `null`。缺字段对全部谓词为假。请求属性为字符串、整数、布尔或 `null`。
5. **分配或续用。** BLAKE2b 散列频道、开关、世代、规则 ID、主体，映射为 0–9999。按变体名有序遍历整数份额。所有变体都必须列出，含零份额，合为 10000。终端、主体、开关、规则 ID 与世代一致时续用旧分配，即使该变体的新分配权重现在为零。开关变体集合变化或移除后复出必须增加世代。新世代重算，同一包下更换规则只切到该规则自己的队列。
6. **执行离线授权。** `grace=0` 时普通租期结束立即安全降级。`grace_authority=retain` 在宽限中只允许沿用该规则同世代已分配的主体。这条规则同时约束依赖。没有匹配规则的显式默认值和已授权的应急仍按其各自规则求值。`allocate` 许可在应急副本仍新鲜时用原包为符合现有规则的新主体分配。连接刷新后终端才能获得新包或更新紧急副本。

`eligible` 表示该变体可作为前置资格的可信结论。正常路由选择 `locked` 也可以是可信的。业务方根据 `variant` 执行动作，使用 `reason` 和 `trace` 区分正常锁、授权要求未满足和证据过期。

## 一致性与验证

- `catalog.py` 提供团队修订、历史版本栅栏和完整依赖图验证，`rules.py` 校验并求值请求条件与整数份额。
- `emergency.py` 管理有限委托与时间轴，`cache.py` 从权威状态建立独立的 SDK 副本。`evaluation.py` 只读取安装副本和本地分配，不查询频道最新版本或指令真值。
- 命令、相关实体与裁决在 `BEGIN IMMEDIATE` 中提交。测试覆盖同步写入及分配写入在提交前中断、进程重开、同条请求重试、两个连接争抢首次分配，以及旧终端遇到新指令变体时的安全恢复。
- `audit` 从原始 UTF-8 命令行在一个全新的磁盘库重新执行所有动作，对比每个收据和所有业务表。手工绕过命令改表会体现为投影或裁决差异。
- 本地用同一个 SQLite 文件承载权威账和隔离的 SDK 副本。时钟、发布人和委托身份由合成输入声明。摘要做完整性核验，身份认证与网络传输由调用环境提供。分配黏性以终端为范围。单频道包支持最多 256 个开关和 32 个团队版次。

## 现场试机记录

`inspection` 子系统的 `plan_inspection` 登记终端、旗位、检查员、半开时间窗与期待的物理结果（`sdk, flag, owner, opens, closes, expected`）。`file_inspection` 将窗口内该终端的历史 `evaluate` 收据与现场观察一次性对应（`order, owner, evaluation, observed`）。明确可信的求值和可观测的柜位符合预期时记 `matched`，有差异则记 `mismatch`，不可观察或求值不可信时记 `inconclusive`。现场观察不会修改终端规则或写分配。目录中的 `inspection-setup.jsonl` 和 `inspection-normal.jsonl` 可用来离线走一遍。

## 异常交接与维修复测

现场试机给出 `mismatch`（柜位物理状态与终端结论不一致）后，维修班用 `repair` 入口把异常接成可办理的交接单。交接单从那条 mismatch 报告及其历史求值生成，冻结原求值的变体、`reason`、可信标记、当时实际安装的规则包版次与摘要、应急副本代际和完整 trace；此后后台合法同步新版、终端进程重开都只移动设备指针，交接单上的旧异常与原终端求值理由仍可经 `repair_ticket` 与 `sdk` 组的 `evaluation_receipt` 核查。

| 入口 / 操作 | `args` | 持久效果 |
| --- | --- | --- |
| `repair` / `handoff_exception` | `report, assignee, assigned_sdk, at` | 由一条 `mismatch` 报告开立交接单（命令 ID 即单号），冻结原求值与实际安装；原 `(sdk, flag)` 试机服务置 `suspended` 停用待查。非 mismatch、重复交接或设备不存在分别拒绝。 |
| `repair` / `record_repair` | `ticket, assignee, at`；可选 `installation, change` | 登记本次维修的指定变更边界：`installation` 必须属于接手人被分配的设备且不早于安装时刻；纯物理维修用 `change` 描述。 |
| `repair` / `reroute_trial` | `ticket, to_sdk, actor, at` | 把该项服务临时路由到另一台已安装规则包的柜机（接手人或频道归属方可操作），并记录目标柜已有的相符观察；原柜服务仍为 `suspended`，新柜凭据不能销旧异常。 |
| `inspection` / `file_retest` | `order, owner, evaluation, observed` | 对同一巡检单的一条**新**求值重做现场观察（可记 `unobserved`，但不能据此结案）；求值设备与旗位必须与原单一致，新求值不得被其他复测复用。 |
| `repair` / `conclude_handoff` | `ticket, retest, at`；可选 `boundary` | 校验合格复测后关闭交接单并把原 `(sdk, flag)` 服务重新置 `active`；任一条件不满足返回具体 `code`，交接单保持 `open`。 |
| `repair` / `repair_ticket` | `ticket` | 只读返回交接单、冻结证据、变更边界、路由历史与当前服务状态。 |

结案规则（全部满足才记 `reopened`）：

1. 复测记录属于原异常的同一张巡检单；新求值的 `(sdk, flag)` 与原异常范围一致，且求值设备就是交接单上接手人被分配的设备。
2. 交接单已登记指定变更边界；复测求值时刻不早于边界时刻；边界指定了安装时，复测求值使用的安装必须正是该边界安装——复测只证明变更边界之后的那个对象。
3. 复测引用不同于原异常求值的新求值；上一版的成功记录或更早的独立相符观察不能抵消后来一份独立异常，也不能充当本次复测。
4. 重做观察为 `open`/`locked` 而非 `unobserved`，新求值 `eligible` 且变体与观察一致；无法复视或维修后仍不一致都不得写为已修复。

验收剧本 `repair-setup.jsonl` 准备了物理仍 `locked` 而策略给 `open` 的原柜 mismatch、晚班新版在测试柜上的真实相符观察、原柜新版安装与边界后复测求值；`repair-normal.jsonl` 走通「交接 → 临时路由测试柜（原柜仍停用）→ 登记原柜变更边界 → 重做观察 → 合格复测 → 重新开放原柜」；`repair-failure.jsonl` 覆盖非 mismatch 交接、错归属设备、跨柜凭据、未复视、复用原求值等拒绝路径。

```text
python -B -m flagfederation --db repair.sqlite apply flagfederation/fixtures/repair-setup.jsonl
python -B -m flagfederation --db repair.sqlite repair flagfederation/fixtures/repair-normal.jsonl
python -B -m flagfederation --db repair.sqlite audit
python -B -m unittest discover -s tests
```

回归在 `tests/test_repair.py`：`test_new_and_old_versions_are_attributed_independently` 覆盖新旧版本并发归责（测试柜新版相符不能销原柜异常、旧版成功不能抵消后来的独立 mismatch、合法同步与重开不抹掉交接证据），`test_missing_observation_or_unrepaired_reading_never_closes` 覆盖缺失观察与维修后仍不一致不得结案。
