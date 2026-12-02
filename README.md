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
| `preview` / `preview`（别名 `plan_preview`, `create_preview`, `forecast`） | `flag, variant, rank, start, end, sdks`；或用 `directive` 引用已登记指令；可选 `at` | 发布前按每台终端**实际安装**的包变体集、应急快照与有效期、本地警戒锁逐段裁决，冻结逐终端预告证据和可兑现窗口，并给出批次全体同开交集。 |
| `preview` / `confirm_preview`（别名 `approve_preview`, `confirm`, `ratify_preview`） | `preview, duty, mode`（`phased`/`joint`）；`windows=[{sdk,start,end}]` 或 `window={start,end}` | 值班确认并签署不可改写的分阶段或全体同开承诺窗口；返回每个窗口签署时的初始可兑现结论。 |
| `preview` / `check_preview`（别名 `review_preview`, `recheck_preview`, `verify_preview`） | `preview, at`；可选 `sdk` | 确认后用终端最新安装副本对**原窗口**重新切片裁决，返回每个承诺是否仍可兑现及观测变化，只追加 `duty_checks`。 |
| `sdk` / `install_local_lock`（别名 `add_local_lock`, `set_lock`, `install_guard_lock`） | `sdk, flag, variant, rank, start, end`；可选 `at, actor` | 为单台终端安装私有的本地警戒锁，按半开 `[start,end)` 区间以与应急指令相同的等级/冲突规则参与裁决。 |

身份字段使用 ASCII 字母数字、点、下划线和连字符，以字母数字开头。开关引用为 `团队/开关`。`at` 是同一合成整数时间轴上的刻度。终端和紧急频道各拒绝其时钟回退；紧急快照在权威频道取证，要求该时刻不早于已有指令或快照。摘要采用规范 JSON 的 SHA-256。业务错误作为 `rejected` 与具体 `code` 留账。命令 ID 的等价重送返回第一次结果，修正操作使用新 ID。格式无法识别或 ID 内容冲突会中止本次加载，之前已提交的记录保留。

## 值班审批预告

发布应急开柜指令前，发布人用 `preview` 对同一批终端求一份**可兑现**的应急生效窗口。预告不查询频道最新指令真值，只读取每台终端自己安装的三类本地状态：包安装及其 `sdk_features` 实际变体集合与硬租期、应急副本（条目、权威代际、`valid_until`）、`sdk_local_locks` 本地警戒锁（只属于该终端，不进频道快照、不同步给其他终端）。拟发指令作为同旗条目并入裁决，时间轴在所有区间端点与租期边界处切成常数活动段，每段复用 `emergency.arbitration` 的最高等级、同级冲突、变体兼容规则，并先走跨团队依赖判断：

- 最高等级集合指定不同值（包括拟发指令与本地警戒锁同级相争）→ 该段 `override_conflict`，预告不为该区间给开柜承诺；
- 最高等级商定同一值，但目标变体不在该终端**已安装**变体集合中 → `override_incompatible`（A 旧包不支持临时变体）；
- 目标变体在某段成为可信的最高等级一致结论，且依赖满足、包与应急租期有效 → 该段 `fulfillable`，相邻同结论段合并为该终端的可兑现窗口；
- 各终端独立求结果，一台的安全值不算另一台成功实施。`joint` 全体同开窗口取所有终端可兑现区间的交集：批次窗口覆盖的每一段都必须在每台终端可兑现。

值班人随后用 `confirm_preview` 签署：`phased` 可逐终端给窗口（例如 B 的同级警戒锁 `[1,8)` 在第 8 刻排他结束后先开，A 的补开窗口等其合法 `sync_bundle` 安装含临时变体的新包）；`joint` 用一个窗口覆盖整批，A 未同步前批次级 `all_initial_fulfillable=false`，两台都不能以本次指令的全体同开窗口承诺开柜。预告的 `forecast` 证据与 `duty_commitments` 窗口一经确认即冻结；之后另一条授权指令合法加入或终端继续 `sync_emergency`/`sync_bundle` 都不改写原证据和原窗口。`check_preview` 用当前安装副本对原窗口重新切片，返回每个承诺的 `redeemable`、当前分段与 `changes`（`emergency_sync`/`bundle_sync`/`directive_joined`/`directive_removed`/`lock_installed` 等），并在 `duty_checks` 留账，据此判断新观测是否仍能兑现原承诺。

端点一律半开排他：警戒锁 `end=8` 在 `at=8` 不再活动，只在边界前出现的冲突不污染边界之后的独立判断。只做 `sync_emergency` 仅刷新应急条目与独立租期，不改变 `sdk_features` 中该终端可支持的变体；只有 `sync_bundle` 安装含新变体的包才能把 A 的 `override_incompatible` 解除。本地警戒锁同时接入 `sdk/evaluate` 的实时裁决（与频道应急条目合并后走同一仲裁），所以预告分段与终端真实执行使用完全相同的裁决语义。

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
