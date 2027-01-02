# taffish-index

[English](README.md) | [中文](README.cn.md)

`taffish-index` 是 TAFFISH Hub 的静态包索引仓库。

它会扫描 `taffish` GitHub 组织下的 TAFFISH app 仓库，校验这些仓库中的
`taffish.toml` 元数据和 release tag，生成 JSON 索引文件，并把生成结果提交回
本仓库。

本地 `taf` 命令会把这个仓库作为云端索引来源，用于 app 的发现与安装。

## 目录

- [在 TAFFISH Hub 中的角色](#在-taffish-hub-中的角色)
- [生成文件](#生成文件)
- [索引格式](#索引格式)
- [包发现规则](#包发现规则)
- [可信 Gate](#可信-gate)
- [可选元数据](#可选元数据)
- [GitHub 自动化](#github-自动化)
- [Docker Hub 分发副本](#docker-hub-分发副本)
- [本地测试](#本地测试)
- [配置](#配置)
- [相关仓库](#相关仓库)
- [许可证](#许可证)
- [当前状态](#当前状态)

## 在 TAFFISH Hub 中的角色

TAFFISH Hub 当前是基于 GitHub 的。`taffish-index` 是 GitHub app 仓库与本地
`taf` 包管理器之间的桥梁：

1. app 仓库发布类似 `v0.1.0-r1` 的版本 tag。
2. `taffish-index` 扫描组织并校验 app 元数据。
3. index builder 在 `index/` 下写入静态 JSON 文件。
4. 用户执行 `taf update`，把最新索引缓存到本地。
5. `taf search`、`taf info` 和 `taf install` 从本地缓存索引中解析 package。

官方索引 URL 是：

```text
https://raw.githubusercontent.com/taffish/taffish-index/main/index/index.json
```

TAFFISH `0.2.0` 也可以通过运行时配置读取镜像 index：

```toml
[index]
url = "https://gitee.com/taffish-org/taffish-index/raw/main/index/index.json"

[[source.rewrite]]
from = "https://github.com/taffish/"
to = "https://gitee.com/taffish-org/"
enabled = true
```

`taf update` 读取 `[index].url`；`taf install` 在 clone app 仓库时应用
`source.rewrite`。镜像维护者需要保持兼容仓库、release tag 和相同的 index schema。

这个仓库不负责构建容器镜像。镜像构建属于每个 app 仓库自己的职责。

## 生成文件

index builder 会写入：

```text
index/index.json
index/packages/<package>.json
index/commands/<command>.json
index/gate-state.json
index/default-selection.json
index/interface-state.json
index/reports/latest.json
index/reports/<timestamp>.json
```

`index/index.json` 是完整索引。拆分后的 package 和 command 文件用于更小粒度
的读取场景。

`index/gate-state.json` 是 builder 内部状态。它为新增版本和失败版本保留精确的
逐 backend gate 结果与重试 marker，使后续运行可以复用 identity 匹配的已通过工作。
其中加法增加的 `observations` 账本还会为每个已进入计划的容器 release 冻结首次成功
aggregate 的 source ref、source commit、image 名称和已观测 digest；即使该 release
在 inspect 或 required smoke 阶段失败也一样。包管理器客户端不会消费这个文件。

report 文件会记录扫描 warning、required 可信 gate 失败，以及位于
`advisory_failed` 下的 advisory backend 失败。这个兼容总数会保留当前与已被后继
版本取代的全部已知失败；`latest_advisory_failed` 和
`historical_advisory_failed` 会对同一批证据进行拆分，使维护者可以查看当前 package
健康度，同时不删除不可变历史结果。失败的新版本不会进入主 index；维护者需要查看
report，修复 app 仓库后，该版本才能变成可安装版本。

latest bucket 会保守地 fail closed：它既包含 accepted package latest failure，也包含
尚未 accepted 的当前 candidate，以及 infrastructure 或无法归类的 advisory failure。
因此它表示当前/未解决健康项，并不承诺每个 accepted package 恰好只有一条记录。

staged report 会保留已有的 `failed`、`rejected` 和 `warnings` 字段，并加法写入
`policy`、兼容的 `advisory_failed` 计数/数组，以及 latest/historical 两组新增计数/数组。
始终满足 `advisory_failed = latest_advisory_failed + historical_advisory_failed`。

已确认有问题的不可变 release 可以写入 `rejected-releases.toml`。rejected
版本会在 digest 或 smoke gate 运行前被跳过，不进入主 index，并且会和临时
trust-gate 失败分开报告。

生成文件会被有意提交到仓库中。它们就是发布出来的静态索引，使 `taf` 不需要
自定义 Hub 后端服务器也可以下载和消费索引。

## 索引格式

当前 schema 标识：

```json
"schema_version": "taffish.index/v1"
```

顶层字段包括：

| 字段 | 作用 |
| --- | --- |
| `schema_version` | 索引 schema 标识。 |
| `generated_at` | UTC 生成时间。 |
| `organization` | 被扫描的 GitHub 组织，通常是 `taffish`。 |
| `counts` | packages、versions、commands、repositories、warnings、required failures、advisory failures 总数及 latest/historical 拆分，以及已知 rejected releases 的统计。 |
| `packages` | 以 package name 为 key 的 package 记录。 |
| `commands` | 以基础 command name 为 key 的 command 查询记录。 |
| `repositories` | 以 `owner/repo` 为 key 的 repository 查询记录。 |
| `warnings` | 非致命扫描或校验 warning。 |
| `interface_source`（可选） | 本次验证采用的 help-v1 参数库固定来源，见下文。 |

每个 package 记录中包含一个 `versions` object，以 version id 为 key，例如
`0.1.0-r1`。`latest` 字段表示按下述 Release 策略选择的默认安装推荐版本。
可选的 `recent_at` 和 `recent_version` 字段表示最近成功发布并进入主 index 的
release，用于网页展示和排序。

每个 version record 包含 package 元数据、runtime 标记、dependency 元数据、
platform 约束、可选的人类可读 meta 字段、source ref 信息、可选发布时间
元数据、可选 container 元数据、可选 smoke 元数据、trust 状态和可选 upstream
元数据。

### 每个 App 发行版本只选一份 Interface

Index 仍为 `taffish.index/v1`，旧客户端可忽略新增字段。旧索引可能没有参数库字段，
或只含 `interface_catalog.manifest_url`。首次成功合入 Catalog v2 后替换旧指针，两种格式不会并存。
描述是否可用不影响 App 收录、默认版本、依赖锁定或 smoke。

- 全局 `interface_source` 定位一份 Catalog：`repository`、`schema_version: 2`、
  `profile: "help-v1"`、`ref`、`version`（main 为 null，其他为 Tag 名）、
  `commit`（完整 SHA）、`committed_at`（提交的 UTC 时间）及 `manifest`（`path: "catalog.json"`、`bytes`、`sha256`）。
  Index 生成时间不是 Catalog 版本。
- `packages.<name>.versions.<version_id>.interface` 和对应 package 分片只给一个选择。
  读取分片时使用**同一份 Index 快照**的全局来源。

| 取值 | 含义和获取方式 |
| --- | --- |
| `source: "bundled"` | 用 App 自身 `repository_url` 和 `source.commit` 下的 `docs/interface.cwl`。 |
| `source: "catalog"` | 用全局仓库和 `interface_source.commit`，只取本修订的 `interface.zip`。 |
| `null` | 已确认两个来源都没有。 |
| `{"status":"unknown"}` / `{"status":"conflict"}` | 随包核对未决 / 证据冲突。均无可用绑定；旧索引缺字段也不代表确认缺件。 |

两种有效绑定都有正整数 `revision`、仓库相对路径 `path`、字节数 `bytes` 及小写 `sha256`。
Catalog 绑定还在 `members` 中分别给出 `interface.cwl`、`review.json` 的 `bytes` 和 `sha256`。
按 `https://raw.githubusercontent.com/<owner>/<repo>/<commit>/<path>` 逐段编码路径取件；
先验传输文件，再验两个成员。客户端不跟随浮动分支或标签，无须下载整个参数库或解析 Release。

按仓库、App、完整版本（含 `-rN`）、包装命令和 App 发行提交精确匹配。同一身份下选较高的描述修订号；
同修订仅在 CWL 摘要相同时优先随包，否则不切换至候选快照。未收录的发行版本单独计数，不借给相邻版本。
网络失败不等于缺件。

### Tool 的 README 摘要

单个 Tool 版本可有 `readme`。其中 `commit` 是根 README.md 原件的提交，
`included` 是该版英文 `## What's Included` 正文。放在 Tool 名称、完整包装版
和短目录之后、`## Installation` 之前。只写一次。支持段落、单层短横列表、
有表头和外侧竖线的表格、粗体、行内代码及指向仓内普通文件的相对链接。
原正文和展开链接后各限 12 KiB。文件链接固定到 `source.commit`。

正常计划用 `--readmes` 将观察结果装入现有的带摘要计划产物。新发行版可直接
取发行提交。读取 main 时先按包名和完整版本匹配，用 Git 树核实原件与每次
单父修改，仅允许同模式的根 README.md 内容变化。
[五条已核实的历史提交](scripts/readme_source.py) 仅在仓库、Tool、命令、版本、
发行提交和直接子提交全部匹配，且 README 内容和文件模式均未改变时放行。
之后的每一步仍只允许修改 README 正文，文件链接仍指向原发行提交。
读取或核实失败保留同一发行
身份的上次结果，未核实的小节不展示。新标签读取失败在报告的 `readme_retry`
中留待常规轮次重试。回填和重试任务保留原文案，首收版本留待下一常规轮。
未提供此字段的旧版本及 Flow 保持原展示。文案不参与安装、推荐、镜像或测试判定。

Hub 随版本页显示正文。Docker Hub 只在推荐版的 Overview 写入本节，
位于 Recommended image 之前。原 Release README 仍指向发行提交。
说明按实际渲染结果判变，其他版本或单独的文档提交号变化不触发镜像增量。

### 默认安装推荐

- 明确的 GitHub Release **Latest** 优先于版本号比较，包括维护者有意指定的较低版本；
  该版本必须已通过 Index 收录门，且本轮没有 required gate/source failure。
- GitHub `prerelease=true`、draft 和渠道未知的 Release 不能成为默认版本。已收录的
  预发布仍保留在 `versions` 中供显式安装；不根据 `alpha`、`a.7.10`、`rc` 等名字推断渠道。
- GitHub Latest 尚未收录、被 reject 或本轮验证失败时，只保留身份、渠道和 required 门
  仍有效的上一推荐；没有有效上一推荐时，默认值留空。
- 只有确认 GitHub 没有 Latest 时才自动比较。严格 SemVer 中纯数字标识按数值排序
  （`a.7.10 > a.7.3`），非数字标识遵循 SemVer 字典序；其他 vendor 命名采用自然数字段
  比较，app release 也按数值排序（`r10 > r2`）。仅有 tag 的旧发布可参与兜底，但已知的
  pre/draft 仍排除。回填顺序仍按原有版本排名计算。
- API/网络错误不等于“没有 Latest”，此时只保留可验证的上一推荐。首次迁移时，旧
  `latest` 本身不能证明渠道稳定；若无法验证，则留空并给出 warning。
  若 tags 查询失败，即使 Latest 查询成功，也不能切换推荐。独立取得的 Release 渠道
  仍用于排除不合格的上一推荐。匹配失败记录和上一推荐时忽略仓库名大小写，报告保留原拼写。

同一命令名下，package `latest` 与 command `version` 保持一致；若新版改名，旧命令仍只
指向实际提供它的合格版本，不变成新命令的别名。默认值留空时写为 JSON `null`，package、
command 查询入口和显式版本仍保留；公共 schema 与 version record 字段不变。
`recent_version` 仍表示发布时间的新近程度，独立于安装推荐。

`default-selection.json` 只缓存内部渠道状态，不是客户端 API。选择依据和上一推荐在
plan 中冻结；aggregate 不再次查询 GitHub，并将缓存随 Index 原子发布。仅改变 Release
渠道或 Latest 不使镜像/smoke 缓存失效。健康报告和日常 advisory 重试沿用原有版本排名。
即使 GitHub Latest 指向较低版本，该版本的确定性 advisory smoke 失败仍归入历史，
日常扫描会保留这条记录，维护者可用 `--retry-failed` 显式重试。
发生命令改名时，包的命令名及其版本跟随有效推荐。客户端已安装命令的 alias 选择保持不变。

## 包发现规则

一个仓库会被视为 TAFFISH app，当它满足：

- 根目录存在 `taffish.toml`。
- 必需的 `taffish.toml` section 和字段存在。
- `[package].name` 是合法的 TAFFISH project name。
- `[package].kind` 是 `tool` 或 `flow`。
- `[package].main` 指向一个存在的 `.taf` 文件。
- `docs/help.md` 存在。
- `[repository].url` 是 GitHub 仓库 URL。
- `[repository].url` 与被扫描仓库一致。
- `[command].name` 以 `taf-` 开头。
- release tag 使用 `v<version>-r<release>` 格式。

兼容 builder 优先索引 release tag，也可以为开发场景显式包含默认分支 snapshot。
staged 生产 pipeline 只索引不可变 release tag；分支 snapshot 不会进入它的持久化
多 backend observation ledger。

### 发现异常与身份复用

分阶段扫描每轮查询 tag、Release、Latest，并按固定提交重新读取和校验 TOML。
已收录版本的仓库、提交及路径均匹配时，可复用入口文件、帮助和 Dockerfile 的存在性检查。
`--force-recheck` 会重新探测这些路径。请求设有连接、单次传输及重试时限。
默认分支缺少 TOML 的普通仓库会被跳过。传输失败、HTTP 异常或发布提交缺少 TOML
会留下诊断。若 tag 已改指其他提交，即使新内容无法解析，也会报告来源失败，
保留原快照并排除该版本的默认推荐。

容器缺少 `[smoke]` 时，计划单独记录该版本失败并继续其他任务。镜像平台信息按首次
解析出的 digest 读取，即使平台检查失败也保留已观测的 digest。短暂漏扫保留有观测记录的
重试标记。移除账本记录时，拒绝规则中的可选 ref 必须匹配，报告保留对应的拒绝原因。

## 可信 Gate

对于每个 `repository + version_id`，staged builder 会同时检查已有的
`index/index.json` 和内部的 `index/gate-state.json`：

- 如果该版本已经存在，并且 release tag 仍指向同一个 commit，默认复用已接受记录。
  因此日常运行只关注新增 release、未完成证据、required failure，以及每个 package
  当前已接受 latest release 上的确定性 advisory failure，不会反复执行已经被后继版本
  取代的 advisory failure。尚未被接受的新 release 不会提前取代当前 accepted latest。
- tags API 解析出 release commit 后，manifest 和全部必需文件检查都会通过该 SHA
  寻址，因此扫描过程中即使 tag 移动，也不会把一个 commit identity 与另一个
  commit 的 metadata 混合。缺失或畸形的 release commit SHA 只会产生 warning，
  不会生成 record，也绝不会退回可移动 tag 读取。
- 复用旧记录时会保留已缓存的 container、smoke 和 trust 证据，同时刷新依赖、
  platform 约束、meta、upstream 等可安全更新的解析元数据。
- `--backfill` 会把未变化的历史记录纳入 matrix 计划，但仍复用 identity 匹配的
  已通过 backend 结果；它是补齐缺失 backend 覆盖的受控方式。旧 trust-v1 证据
  不具备完整 v2 identity，因此显式回填旧记录时会真实重跑全部已配置 backend，
  不会把旧 pass 改名冒充新证据。
- `--backfill --backfill-limit N` 只把本轮新选中的 legacy release 限制在 `1-50`
  个；新增 release、持久 retry 和已纳管证据刷新会独立加入任务，不占这个额度。
  选择过程完全确定，并按每个 package 的最新 release 优先、随后依次处理旧版本；
  成功持久化的 v2 证据会让下一批自动向后推进。
- `--force-recheck` 也会纳入未变化记录，但会禁用 gate-result cache 复用，重新运行
  digest 和 smoke；它刻意不是默认行为。
- `--retry-failed` 是手动 retry-only 模式，只计划具有当前精确 `failed` /
  `not_checked` backend 证据或持久 retry marker 的 release，同时排除无关的新 release、
  legacy backfill 和纯 policy refresh。最新的精确 gate-state 结果优先于公开 index 的
  旧证据；已经通过的 backend 仍会分别复用。与日常模式不同，这个显式命令会覆盖
  latest 与 historical release 中所有精确匹配的问题证据。
- 即使使用 `--force-recheck`，release tag 的 commit 发生变化仍会被拒绝；force
  只禁用复用，不会削弱不可变 release 校验。最后一次接受的 commit 会继续保留在
  稳定 index 中，因此移动过的 tag 在后续运行中仍会失败，不会被重新识别成新 release。
- 如果此前已进入 index 的版本在本轮扫描中缺失，builder 会保留旧记录并报告
  warning，直到该版本被显式加入 `rejected-releases.toml`。
- 已接受且 source 未变化的版本进入 backfill 或重试时，会保留最后一次 accepted
  记录作为稳定 fallback，直到替代证据通过全部 required gate。Inspect 或 required
  smoke 失败仍会进入报告；`gate-state.json.retry_tasks` 会把失败带入后续常规更新，
  避免下一份报告遗忘它。required gate 通过后清除 marker；显式 reject 该不可变
  release 时也会移除 marker。
- release 不需要先进入公开 index 才开始受不可变约束。只要一次 aggregate 成功完成，
  `gate-state.json.observations` 就会保留每个已计划容器任务首次看到的 identity。首次
  inspect 尚未获得 digest 时，后续可以补齐空值；但已经存在的 source ref、source
  commit、image 名称或 digest 都不能被替换。损坏、重复或互相冲突的 observation
  状态会 fail closed。显式写入 `rejected-releases.toml` 是受支持的清理路径，即使该
  release 没有出现在当天扫描结果中也会清理。

对于容器化 app，staged gate 会：

1. 校验元数据并创建确定性 plan；
2. 使用 Docker buildx 检查镜像 digest 和平台 manifest，并拒绝同一 release 下
   digest 已变化的镜像 tag；
3. 使用 Docker、Podman 和 Apptainer 运行同一套 version-level smoke contract；
4. 严格校验 plan、manifest 和各 backend result artifact；
5. 所有 required backend 通过后接受该版本，同时单独报告 advisory failure。

初始 `multibackend-1` policy 采用渐进策略：`[smoke].backend` 声明的 backend
是 required；对当前 app 集合而言，它是 Docker。其余已配置 backend（当前为
Podman 和 Apptainer）是 advisory。它们的失败会进入 `advisory_failed` 和逐 backend
证据，但不会移除其他条件已经通过的版本。改变 required/advisory 契约时必须显式
推进 policy generation。日常运行会保留并报告 historical release 上 identity 精确
匹配且 `failure_kind = "smoke"` 的 advisory `failed`，但不会再次执行这个 superseded
release；`prepare`、`runtime`、`not_checked`、identity 变化与 latest release failure
仍会进入日常任务。

Docker/Podman smoke 使用 `--network none`，不会挂载仓库，也不会接收 GitHub token
或 secrets。其镜像 pull 对非超时失败提供一次有界重试；命令诊断在限制长度的同时
保留开头和最终错误。Apptainer 使用干净的 contained 环境和 digest-pinned、只读的
临时 SIF。每条 Apptainer smoke 命令都获得唯一的磁盘 workdir，作为 contained HOME、
`/tmp` 和 `/var/tmp`，并在成功或失败后删除；这不会让镜像可写，也不会增加仓库 bind。
Apptainer 只在 runner 原生平台与计划平台一致时接受结果，不会把跨架构执行静默标记为
已验证。当前 Action policy 在 `linux/amd64` 上运行 smoke；镜像 manifest 同时发布
`linux/arm64`，不等于已经在 arm64 上原生通过 backend smoke。

只有完整 cache identity 一致时，已通过 backend 结果才会被复用：task id
（`repository + version_id`）、source commit、image digest、smoke SHA-256、backend、
platform 和 policy generation。runtime/runner 版本只作为证据记录，不会自动使 cache
失效。失败新版本的部分成功结果会保留在 `gate-state.json`，inspect/required 失败
也会写入内部 `retry_tasks` 数组。所以下一轮既会继续重试已标记 release，又只重跑
identity 缺失或不再匹配的 backend 工作。对于同一 identity，gate-state 中精确匹配的
`failed` 或 `not_checked` 比公开 index 的旧 pass 更新，会否决该 fallback，直到对应
backend 再次真实运行并通过。

observation 账本只由唯一 writer `aggregate` 事务写入。如果 Action、artifact 或
required-backend 基础设施故障使 workflow 在 aggregate 成功完成前中止，本次运行就
无法提交新的 observation；失败的远端 workflow 仍是运维证据，而下一次成功完成的
aggregate 才会建立持久 baseline。这个边界避免部分写入，但无法为从未到达 writer
的运行凭空制造持久状态。

主 index 保留通过检查或此前已经接受的稳定版本。它不是对当前 GitHub 扫描结果的
破坏性镜像，而是一个偏追加的稳定账本：扫描缺失、GitHub raw/API 瞬时失败或仓库
临时不可见时，旧记录会先保留并在 report 中提醒维护者人工审核。Gate 失败会写入
`index/reports/latest.json` 和带时间戳的 report 文件。写入
`rejected-releases.toml` 的已知坏 release 会被跳过，并在 `rejected` 中报告，
不会每次重新运行 smoke。`taf update` 和 `taf install` 只消费稳定主 index，
维护者通过 reports 修复失败的 app release。

此前已经接受的版本可能暂时没有完整的多 backend 证据，直到执行受控的
`--backfill` 或 `--force-recheck`。默认不回填历史，从而保持安装稳定，并控制日常运行时间。
分阶段迁移推荐使用带 limit 的形式；裸 `--backfill` 继续保留无限量兼容语义。

当前 container 元数据形态：

```json
"container": {
  "image": "ghcr.io/taffish/my-tool:0.1.0-r1",
  "dockerfile": "docker/Dockerfile",
  "image_tag": "0.1.0-r1",
  "image_tag_matches_version": true,
  "digest": "sha256:manifest-list-digest",
  "platforms": ["linux/amd64", "linux/arm64"],
  "platform_digests": {
    "linux/amd64": "sha256:...",
    "linux/arm64": "sha256:..."
  }
}
```

当前 smoke 结果形态：

```json
"smoke": {
  "backend": "docker",
  "timeout": 60,
  "exist": ["samtools"],
  "test": ["samtools --help"],
  "status": "passed",
  "checked_at": "2026-05-12T08:00:00Z",
  "backend_used": "docker",
  "policy_generation": "multibackend-1",
  "platform": "linux/amd64",
  "required_backends": ["docker"],
  "advisory_backends": ["podman", "apptainer"],
  "backend_results": {
    "docker": {
      "status": "passed",
      "checked_at": "2026-05-12T08:00:00Z",
      "platform": "linux/amd64",
      "runtime_version": "Docker version ...",
      "runner_image": "ubuntu24/...",
      "policy_generation": "multibackend-1",
      "source_commit": "0123456789abcdef...",
      "image_digest": "sha256:...",
      "smoke_sha256": "...",
      "provenance": "taffish-index",
      "failure_kind": null,
      "message": null
    }
  }
}
```

截至 `backend_used` 的旧字段会继续保留以兼容既有消费者。staged pipeline 加法
写入 policy、platform、required/advisory 列表，以及按 backend key 确定排序的
`backend_results`。没有 staged 证据的旧记录会维持原形，直到被新 pipeline 处理。

## 可选元数据

`taffish.toml` 可以包含依赖、平台约束、人类可读 meta 字段、smoke 元数据和
upstream 来源元数据。

TAFFISH `0.8.1` 已将 `[meta]` 和 `[upstream]` 文档化为可选生态元数据。
新的公开 Hub app 应在有价值时提供它们；已发布且不可变的旧 release 可以通过
`metadata-overrides.toml` 补充展示元数据和已有 upstream 的归属/引用信息。

示例：

```toml
[dependencies]
taf-dep-tool = "0.1.0-r1"
taf-x = ["0.1.0-r1", "0.1.0-r2"]

[platform]
os = "linux,darwin"
arch = "amd64,arm64"
container = "required"       # optional|required|forbidden
min_cpus = 2
min_memory_mb = 4096

[meta]
domain = "bio"
category = "clustering"
keywords = ["sequence", "identity", "cd-hit"]
summary = "Sequence clustering toolkit for reducing redundancy in biological sequence datasets."

[smoke]
backend = "docker"
timeout = 60
exist = ["cd-hit"]
test = ["cd-hit -h"]

[upstream]
name = "CD-HIT"
type = "github"              # official|github|gitlab|archive|docker|apt|conda|other
url = "https://github.com/weizhongli/cdhit"
homepage = "https://github.com/weizhongli/cdhit"
repository = "weizhongli/cdhit"
release_url = "https://github.com/weizhongli/cdhit/releases"
docker_image = "quay.io/biocontainers/cd-hit:4.8.1"
version = "4.8.1"
license = "GPL-2.0"
citation = "Fu et al. 2012"
doi = "10.1093/bioinformatics/bts565"
pmid = "23060610"
```

依赖：

- key 必须是基础 taf command name，例如 `taf-fastqc`。
- value 可以是一个 version id 字符串，也可以是 version id 字符串数组。
- 数组表示列出的每个版本都需要安装，不表示多个备选版本。

平台：

- `os` 和 `arch` 是逗号分隔的 token 列表。
- `container` 默认是 `optional`。
- `min_cpus` 和 `min_memory_mb` 如果存在，必须是正整数。

Meta：

- `domain` 是大的领域 token，例如 `bio`、`ml`、`chem`、`devops` 或 `general`。
- `category` 是用于 Hub 筛选和浏览的主分类 token。
- `keywords` 是经过首尾空白清理和小写归一化、用于增强发现能力的搜索词。
- `category` 和 `categories` 接受由字母、数字、`.`、`_`、`-`、`+` 和 `&`
  组成的简单筛选 token。
- 与 category 标识符不同，`keywords` 接受可打印的 Unicode 文本和标点，因此
  `Moran's I`、`Moran’s I`、`5′ UTR`、`Cα`、`ka/ks`、`cut&run`、
  `multiple sequence alignment` 这类科学名称、别名或短语都是合法搜索词；Tab、
  换行和其他控制字符仍会被拒绝。
- `summary` 是面向用户的简短说明，可用于 Hub 页面和仓库元数据。
- `categories` 和 `description` 是兼容的 Hub 侧别名。index 会把 `category`
  归一化到 `categories`，把 `summary` 归一化到 `description`，并在输出时保留两种形式。
- 新 app release 应优先在 `taffish.toml` 中原生提供 `[meta]`。
- 已经发布且不可变的旧 release 可以通过 `metadata-overrides.toml` 补充。

Upstream：

- 已识别字段包括 `name`、`type`、`url`、`homepage`、`repository`、
  `release_url`、`docker_image`、`version`、`license`、`citation`、`doi` 和 `pmid`。
- `repository` 是正式的上游仓库字段。`repo` 也会作为兼容别名被接受，并在
  JSON 输出中归一化为 `repository`。
- 空字段和未知字段会被忽略。
- 缺失 upstream 元数据时，JSON 中会省略 `upstream`，不会写成 `null`、
  `none` 或 `"not provided"`。
- `metadata-overrides.toml` 可以为已经存在 upstream 的 record 补充 `license`、
  `citation`、`doi` 和 `pmid`，但不会凭空创建新的 upstream object。

Smoke：

- 容器化项目必须定义 `[smoke]`。
- `backend` 如果存在，必须是 `docker`、`podman` 或 `apptainer`；缺省为 `docker`。
- `timeout` 如果存在，必须是正整数；缺省为 `60`。
- `exist` 和 `test` 如果存在，必须是由非空字符串组成的数组。
- `exist` 和 `test` 不能同时为空。
- `exist` 和 `test` 只将整项匹配的 `TODO`、`TODO --help` 视为脚手架占位值
  （忽略大小写和首尾空白）；`autodock4 --help` 等包含相同子串的命令仍然有效。
- smoke 命令由 index 自动化运行，不由本地 `taf check` 运行。
- `test` 条目是 TOML 字符串，并会在 smoke 容器中通过 `sh -c` 执行。index
  支持 `\"` 这类 TOML 转义；但如果命令本身需要嵌套引号，建议在 shell
  片段内部使用单引号，例如 `test = ["python -c 'import vina, rdkit'"]`，可读性更好，也更不容易写错。

## GitHub 自动化

[Build TAFFISH index](.github/workflows/build-index.yml) 计划在**每小时第 17 分钟**触发。
每次定时运行都执行常规 App 更新和参数库校验，即使刚刚手动发布过索引也照常运行。
[GitHub 定时调度](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
可能延迟或漏触发。定时和手动请求均不会取消正在运行的更新，同组待运行请求仍可能被后续请求替换。

定时运行时，`plan` 根据 `main` 上最近一次修改 `index/reports/latest.json` 的提交时间判断发布延迟。
若距上次发布已满 **30 小时**，工作流在任务摘要和注解中告警，更新照常进行。首次发布无需历史记录。
查询失败或时间戳异常时仅提示，手动运行跳过这项检查。未触发的任务无法发出告警。

| 运行方式 | App 索引 | 参数库 |
| --- | --- | --- |
| 定时或手动默认 | 常规更新 | 校验失败时给出警告，App 更新照常进行。 |
| 手动：`catalog_only=true` | 跳过全部 App 任务，不写索引，也不取消正在运行的索引更新。 | 执行同一套校验；校验失败时，**本次运行失败**。 |
| 手动：`backfill_limit` 填 1–50 | 按上限分批回填旧版本证据。 | 跳过。 |
| 手动：`retry_failed=true` | 只重试最新及历史版本中与当前身份精确匹配的 failed/not-checked 记录。 | 跳过。 |

三个手动选项互斥。要单独验参数库，勾选 `catalog_only`（默认不勾选），
让 `backfill_limit` 保持空白、`retry_failed` 保持不勾选。
日常 App 更新不会反复重试已被取代版本上身份未变的建议性 smoke 失败。

App 索引由 `scripts/index-phase.lisp` 分四个阶段构建：

1. `plan` 扫描仓库，应用 override、rejection 和历史保留规则，并上传不可变 plan artifact。
2. `inspect` 验证 plan，检查镜像 digest/platform manifest，并上传 manifest artifact。
3. `smoke` 以三个 matrix job 分别运行 Docker、Podman 和 Apptainer。每个 backend
   使用独立的标准 `ubuntu-24.04` runner，并上传一个 result artifact。
4. `aggregate` 下载 App 流程的 artifact，严格检查 identity 和覆盖度，以事务方式替换
   `index/`，而且它是唯一允许 commit/push 的 job。

计划中没有容器任务时，`plan` 在同一台只读 runner 上生成标准空 manifest 和三份后端结果，
跳过独立的 inspect 和 smoke runner，仍执行同一套聚合与发布检查。部分重跑时按各任务实际生成
产物的尝试编号取件。产物保留一天。若尝试编号缺失、产物过期或 main 已移动，请从 main 重新启动完整更新。

工作流在扫描前用[独立校验器](scripts/check-index-bundle.py) 的 `--preflight` 检查已有生产数据。
仅当独立的观测账本通过校验时，旧快照中的结果或重试缓存格式异常才可告警后跳过。
聚合后用 `--previous` 对照旧快照，新输出严格检查缓存、JSON、计数、包和命令分片、
默认版本、精确依赖、历史报告、来源与镜像身份和参数库指针。公开的 v2 证据须与收录时的
来源、镜像、平台、smoke 输入和 required 后端结果一致。内部重试失败时可保留此前通过的公开证据。
同名归属冲突、重复版本、无明确拒绝依据的移除、已知平台摘要丢失或已拒绝任务残留都会阻止发布。
校验成功后可在聚合任务摘要中查看失败、拒绝、警告、重试及发布结果。

### 发布后通知 Hub

正式仓库的 `main` 成功推送新索引后，独立任务 `notify-hub` 请求
[Hub 工作流](https://github.com/taffish/taffish.github.io/actions/workflows/hub-pages.yml)
检查最新 Index。仅校验参数库、无新提交或推送失败时不通知。没有容器任务但确实发布了
新索引时仍会通知。Hub 自行判断内容是否变化，按原流程校验和部署。
请求成功只表示已受理。通知失败不影响已发布的 Index，Hub 每小时第 43 分钟的检查继续兜底。

维护者只需配置一次，先让 Hub 的 `main` 支持 `index_refresh` 并确认 `HUB_PAGES_ENABLED=true`。

1. 在 `taffish` 组织注册专用私有 [GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app)，
   关闭 Webhook。仓库权限仅需 **Actions → Read and write** 和默认元数据读取。
   选择 **Only select repositories**，仅安装到 `taffish.github.io`。
2. 生成该 App 的私钥。在 **taffish-index → Settings → Secrets and variables → Actions** 中，
   将完整 PEM 存为仓库 **Secret** `HUB_REFRESH_APP_PRIVATE_KEY`。私钥只存入密钥管理处。
3. 在同一页将 App 的 **Client ID** 存为仓库 **Variable** `HUB_REFRESH_APP_CLIENT_ID`。
   留空或移除这个变量即可停用通知。无需个人令牌。

下一次发布可对照 Index 任务摘要、Hub 的 `workflow_dispatch` 运行和
[上线收据](https://taffish.github.io/build-receipt.json)。内容等价时允许沿用旧收据。

### 选择参数库来源

通过 Actions 仓库变量 `TAFFISH_INTERFACE_REF` 或检查脚本的 `--ref` 切换，无须改代码。

| 设置 | 解析方式 |
| --- | --- |
| 未设置、`main` 或 `refs/heads/main` | 跟随参数库 main。 |
| `refs/tags/v1.0`（示例） | 指定一个轻量或附注 Tag。 |
| `latest-release` | 取 GitHub 最新正式 Release 的 Tag，排除草稿和预发布，失败不回退到 main。 |

三种方式都先解析到固定提交。Release 的 Tag 应保留同一套 Catalog v2 仓库布局，
不从 Release 附件取件。切换时可先用 `catalog_only` 核验。
[检查脚本](scripts/check-interface-catalog.py)核对固定的 Schema 和清单、发行身份、
英文 ready help-v1 元数据、审核件身份、原件及 ZIP 内容（ZIP 上限 8 MiB，每个成员上限 32 MiB）。
这是分发检查，不重复作者验收。日常检查只复用清单条目和三份 Git 文件对象均未变的已验结果；
仅校验模式重验所有交付物，不扫描 App。

并行的 plan 任务按 App 提交检查随包描述。内部 `index/interface-state.json` 缓存清单原文和
随包结果（包括确认缺件）；未决项会重试。唯一写入端核对产物摘要、上一份 Index 摘要和
计划身份，在原子替换目录前只给最终收录的版本绑定。容器任务为零也能更新参数库，
仅描述变化不触发 smoke。重试和回填保留原来源。本地分阶段重建若未提供观察文件，
沿用原来源，未观察的新版本标为未决。

获取失败、已固定的同名 Tag 移动、身份冲突、删项、修订回退或同修订改写时，整体保留上一份快照；
首次成功合入前保留旧索引结构。构建产物损坏或基线不匹配会停止写入。检查任务摘要显示候选来源；
最终采用情况以发布的全局来源及 `reports/latest.json` 中的 `interfaces` 为准，
其中有状态（`verified`、`retained`、`unavailable`）与各类数量，包括尚未收录的条目。

配置的有界并发如下：

| 阶段 | 默认值 | 允许上限 |
| --- | ---: | ---: |
| 仓库扫描 | 8 | 8 |
| digest 检查 | 4 | 4 |
| Docker version workers | 2 | 4 |
| Podman version workers | 2 | 4 |
| Apptainer version workers | 1 | 2 |

仓库 worker 仍会串行 GitHub REST 请求，避免放大 API 压力；raw-file 工作可以并行。
digest 和 smoke pool 即使以不同顺序完成，也会按 task 顺序返回结果。Docker、Podman
和 Apptainer 位于独立 runner，因此各自的本地镜像存储、临时文件和资源限制彼此隔离。

每份 plan、manifest 和 result 文档都有从内容派生的 ID。aggregate 会在写入前拒绝
schema、source head、policy、platform、task 覆盖、重复/缺失 backend、result identity
或 observation/digest 不匹配。observation 属于完整性关键账本，因此必须 fail closed；
损坏的 backend-result cache 则可以保守丢弃并重跑。aggregate 先生成 staging 目录并
检查必需文件，再通过带 backup/restore 路径的目录 promotion 完成替换。前序 job 只有
`contents: read`；只有 `aggregate` 拥有 `contents: write`，而且如果 workflow 启动后
`origin/main` 已移动，它会拒绝 push。

以上描述的是仓库中已写入的 workflow 配置和本地验证契约，不代表更新后的 workflow
已经在远端 GitHub Actions 中完整运行成功。

原有 `scripts/build-index.lisp` 入口及其 CLI 继续供本地调用者兼容使用。GitHub Actions
使用分阶段的 `scripts/index-phase.lisp`。兼容入口仍默认输出到 `index`。
若输出目录已有 `gate-state.json` 或分阶段报告，兼容入口会在扫描前停止。
本地试验请显式使用独立的 `--output build/local-index`。已有普通输出目录中的历史报告和无关文件会保留。

## Docker Hub 分发副本

[独立工作流](.github/workflows/dockerhub.yml)默认关闭写入。GHCR 仍是正式来源；
镜像同步不改 Index、App 或原发布工作流。每次只读一个通过原有校验的 main 快照。
用 Python 3.11+ 在仓库根目录预演，无需登录：

```sh
python3 -B scripts/dockerhub.py plan
python3 -B scripts/dockerhub.py audit --scope fastqc
```

`plan` 完全离线；`audit` 需要 Skopeo，公开只读查询镜像清单、必要的配置、
标签及不可变规则。字节数为可运行平台配置与压缩层的去重前估算，不含证明、不是实际流量。
`--report 新文件.json` 保存快照、策略摘要和分项结果。可用如下命令在内存模拟首次接管及重跑；
目录中每个 `仓库.tags.json` 是该旧仓库完整公开标签列表（合并分页的 `results`），
使用与首次基线相符的 Index 和标签快照：

```sh
python3 -B tests/test_dockerhub.py --index index/index.json --tags /path/to/tag-snapshots
```

- 全部带镜像的正式版本按容器仓库名和完整包装版同步，包含非推荐版。校验来源、版本、
  Index 信任与冒烟结果、许可字段和平台；分发许可由维护者确认，不从许可字段自动推定。
  [配置](dockerhub.json)中 `defer` 以短仓名或 `仓名:完整版本` 为键、原因作值。
  无镜像的 Flow、未匹配的旧仓库及历史标签保持原状。
- `origins` 固定现有旧入口的 UTC 推送时间及摘要。第一次先从原摘要留存
  `legacy-YYYYMMDD`；不认识的旧入口先核对并补入配置。`latest_hold` 按仓库和原因
  暂缓别名切换，仍复制正式版本。出现旧入口漂移、同名异摘要或不可变策略冲突时报告并保留现场。
- Docker Hub 总数与标签明细不一致时，依次等待 1 秒、2 秒，从第一页重读。
  仍不一致时，用 Skopeo 匿名查询 Registry，仅当两边的标签名集合完全相同才继续。
  无法核实则停止该仓库的本轮处理；摘要和平台校验照常执行。
- 使用 Skopeo 按摘要复制全部架构且保留原摘要，复核顶层与平台。新建仓库公开；
  [不可变规则](https://docs.docker.com/docker-hub/repos/manage/hub-images/immutable-tags/)
  保护完整包装版、历史留存、旧架构标签和纯数字点分版本，保留 `latest` 可变。
  在 GitHub 托管运行器上，清单复验与复制源端均按公开访问读取，Registry 写凭据只用于目标端。
  先预览匹配结果，设置后回读，已有不同策略交维护者核对。写入结果不明先回读；
  重跑按远端状态续办。每阶段默认每批 20 个仓库或标签操作，`pending` 继续下一批，
  `deferred` 对应待确认条件，`error` 需检查报告。错误不会回写 Index。

**启用顺序（另行授权）**：在 GitHub 配置仅允许 main 的 `dockerhub` Environment。
仓库变量 `DOCKERHUB_SCOPE` 填已核准的短仓名（逗号分隔，全部明确获准才用 `*`），
`DOCKERHUB_LIMIT` 控制每阶段批量（0 不限）。手动 `scope` 只能缩小写入范围。
仓库变量 `DOCKERHUB_USERNAME` 只指定登录用的 Docker ID（小写；未设或为空时用 `taffish`）。
镜像和仓库始终归属 `taffish/`。用组织维护者的个人令牌时，填维护者的 Docker ID，
并按下表配置同一账号的两枚 Environment Secrets。各步骤独立传入对应凭据；预览和公开回读保持匿名。
切换前关闭自动同步和写入，等在途作业结束后一起更换登录名和凭据。
核实权限后设仓库变量 `DOCKERHUB_ENABLED=true` 开放手动写入，先做单仓验证再恢复自动同步。

| 手动阶段 | Secret | 操作 |
| --- | --- | --- |
| `prepare` | `DOCKERHUB_ADMIN_TOKEN` | 建仓和管理不可变规则，需要仓库管理权限 |
| `sync` | `DOCKERHUB_TOKEN` | 读写镜像，先留存旧入口和补齐版本，不切换别名 |
| `promote` | `DOCKERHUB_TOKEN` | 确认历史标签可拉取、兼容性、下游通知和回退后，再同步并切换至核验通过的推荐版 |
| `describe` | `DOCKERHUB_ADMIN_TOKEN` | 依据已同步并核验的推荐版更新短介绍和英文 Overview，仅在说明有变化时写入 |
| `migrate` | 分步骤沿用上述凭据 | 必填明确仓名清单；建仓设锁、补齐版本、首次切换允许的别名、更新说明并公开回读 |
| `incremental`、`daily`、`full` | 仅选中的仓库按步骤使用上述凭据 | 手动运行下面对应的对账模式，需要三个步骤开关全部开启 |

同一时刻只运行一轮写入。GitHub Actions Matrix 按仓库分组，每仓只交给一路，
使用相同的 main 提交。仓库变量 `DOCKERHUB_PARALLEL` 控制并行上限（默认 8，范围 1–16），
每阶段总限额分摊到各路。单路失败不取消其他路。短期限流和网络故障按服务端提示、
指数退避及随机延迟重试；写入结果不明先查远端。对选中的仓库逐版复验 Registry 清单和平台，
不重复上传匹配的镜像。失败仓库留待复验，其他仓库独立继续。
查看 `dockerhub-part-*` 分路报告和 `dockerhub-reconciliation-*` 汇总；
`migrate` 和开启全部自动步骤的对账需选中的仓库全部公开回读通过，限额不足时续跑。

Actions 摘要分阶段统计。核对版本、别名和说明的进度，以及待办和错误；
本批成功仍可能有下一批。手动切换后再运行 `describe`。Overview 建议使用固定版本或摘要，
在 `latest` 缺失或与推荐镜像不同时提示差异，暂缓切换时列出兼容性原因。

单仓操作时，将 `DOCKERHUB_SCOPE` 和手动 `scope` 都设为该仓短名。常规操作保持
`pilot` 关闭：`prepare` 和 `describe` 共用管理凭据，无需第三个 Secret。
仅在测试单仓读写凭据时勾选 `pilot`，此时 `prepare`、`sync`、`describe` 仅用
`DOCKERHUB_TOKEN`，不自动换用管理凭据，不切换 `latest`。

首次切换保留 `onboarding` 勾选；日常手动升级取消勾选，允许从已核验的上一正式版转向新推荐版。
同轮新留存的旧入口留待下轮切换。移除暂缓项前再次核对原入口与迁移条件。
试点和首次切换完成后，仓库变量 `DOCKERHUB_AUTO=true` 启用主分支 Index 成功后
及每日 03:41 UTC 的独立对账。`DOCKERHUB_AUTO_PREPARE`、`DOCKERHUB_FOLLOW_LATEST`、
`DOCKERHUB_AUTO_DESCRIBE` 分别显式设为 `true` 才自动建仓并设锁、跟随推荐版、更新说明。
关闭写入后检查在途作业；回退优先使用已保存的固定历史标签。别名切换期间保持单一写入方。

三个步骤全部开启后：

- **增量**：Index 成功后，按仓核对版本、摘要、平台、分发资格、推荐版、保护策略和实际渲染的说明。
  未变化的仓库不请求 Docker，也不启动写入作业。手动 `describe` 成功后沿用镜像基线，复核涉及仓库的说明。
  仅说明变化时，写前核验推荐版镜像，写后公开回读，跳过全仓版本同步。两类任务共用唯一分片时按完整流程核验。
- **每日轻检**：03:41 UTC 额外核对未变化仓库的公开元数据。发现差异或无法确认时，该仓进入正常复验。
- **每周全验**：周日 03:41 UTC 替代当天轻检，复验全部获准仓库。证据缺失或距上次深检满八天也会复验。

计划作业通过 `actions: read` 只读本镜像工作流 main 的已验证回执。汇总产物包含
`mirror-baseline.json`，跳过或仅核对说明的仓库保留原深查时间。失败轮次不签收，后续重查其选中仓库；
无法确认时复验全部获准范围。手动检查可缩小范围。历史回执不代替写入当轮的核验。
仅启用部分步骤时沿用原来的范围处理方式。

## 本地测试

从本仓库根目录运行。发布延迟告警测试使用 Bash 和 `jq`，模拟 GitHub 响应并固定当前时间，
无需 GitHub 凭据。完整测试需 Git checkout、SBCL、Ruby 和 Python 3.11 或更高版本。
最后一条命令只读核对已有分阶段快照。检查更早的存档时可省略 `--require-staged`。

```sh
python3 -B tests/test_interface_catalog.py
python3 -B tests/test_readme.py
python3 -B -m unittest discover -s tests -p 'test_dockerhub*.py'
python3 -B tests/dockerhub-simulation.py
ruby tests/dockerhub-workflow.rb
ruby tests/catalog-workflow.rb
bash tests/action-plan.sh
sbcl --script tests/project.lisp
sbcl --script tests/version-order.lisp
sbcl --script tests/release-metadata.lisp
sbcl --script tests/default-selection.lisp
sbcl --script tests/concurrency.lisp
sbcl --script tests/pipeline.lisp
sbcl --script tests/reliability.lisp
python3 -B tests/test_index_bundle.py
ruby tests/catalog-workflow.rb --empty-plan
python3 -B scripts/check-index-bundle.py index --require-staged
```

如需从本地 fixture 仓库构建 index：

```sh
sbcl --script scripts/build-index.lisp -- --no-org --local-repo ../../../taffish/test/my-test-tool --output build/local-index
```

也可以扫描多个本地仓库：

```sh
sbcl --script scripts/build-index.lisp -- \
  --no-org \
  --local-repo ../../../taffish/test/my-test-tool \
  --local-repo ../../../taffish/test/my-test-flow \
  --output build/local-index
```

如果要本地扫描 GitHub 组织：

```sh
TAFFISH_BOT_TOKEN=<TOKEN> sbcl --script scripts/build-index.lisp -- --org taffish --jobs 8 --output build/local-index
```

对于公开仓库，未认证请求有时也可以工作，但使用 token 更稳定，因为 GitHub API
存在 rate limit。

默认使用 8 个仓库 worker。需要严格串行扫描时可使用 `--jobs 1`；也可以传入
1 到 8 之间的其他整数来降低本地并发度。

在 staged `index-phase.lisp plan` 路径中，每个显式 `--local-repo` 都必须是独立且
干净的 Git worktree 根目录，并且已有提交过的 `HEAD`；非 Git、借用父 monorepo、
tracked/staged 修改或 untracked 文件都会使 plan 失败。staged record 使用
commit tree 直接读取 `taffish.toml` 并检查所有必需路径是否存在，然后使用
`source.ref = "local"` 和真实 `HEAD` commit；因此只存在于 worktree 的 ignored 文件
也不能绕过不可变 identity。兼容入口 `build-index.lisp` 继续保留原有的本地 fixture
行为。

安装 Docker、Podman 和 Apptainer 后，可以在本地按四阶段复现 staged CLI。
有容器任务时，Action 使用三台独立 runner。下面的示例使用全新工作目录中的索引副本，按顺序执行。

```sh
mkdir -p work/results
cp -R index work/index

# 1. Plan：日常模式检查新增/当前工作与尚未完成的证据。
sbcl --script scripts/index-phase.lisp plan \
  --org taffish \
  --index-dir work/index \
  --output work/plan.json \
  --jobs 8 \
  --backends docker,podman,apptainer \
  --policy-generation multibackend-1 \
  --platform linux/amd64

# 只读获取两份观察结果，使用同一份 Index 副本。
python3 -B scripts/check-interface-catalog.py --index-dir work/index \
  --plan work/plan.json --output work/bundles.json --readmes
python3 -B scripts/check-interface-catalog.py --index-dir work/index \
  --output work/catalog.json

# 2. Inspect：解析不可变镜像 identity。
sbcl --script scripts/index-phase.lisp inspect \
  --plan work/plan.json \
  --output work/manifest.json \
  --jobs 4

# 3. Smoke：生产 Action 中三个 backend 各用独立 runner。
sbcl --script scripts/index-phase.lisp smoke \
  --manifest work/manifest.json --backend docker \
  --output work/results/docker.json --jobs 2
sbcl --script scripts/index-phase.lisp smoke \
  --manifest work/manifest.json --backend podman \
  --output work/results/podman.json --jobs 2
sbcl --script scripts/index-phase.lisp smoke \
  --manifest work/manifest.json --backend apptainer \
  --output work/results/apptainer.json --jobs 1

# 4. Aggregate：验证全部 artifact，并且只执行一次事务聚合。
sbcl --script scripts/index-phase.lisp aggregate \
  --plan work/plan.json \
  --manifest work/manifest.json \
  --result work/results/docker.json \
  --result work/results/podman.json \
  --result work/results/apptainer.json \
  --index-dir work/index \
  --observations work/bundles.json "$(sha256sum work/bundles.json | cut -d' ' -f1)" \
  --catalog work/catalog.json "$(sha256sum work/catalog.json | cut -d' ' -f1)"
python3 -B scripts/check-index-bundle.py work/index --require-staged --previous index
```

## 配置

staged command 提供按 phase 划分的帮助：

```sh
sbcl --script scripts/index-phase.lisp --help
```

重要 staged 选项如下：

```text
plan      --jobs <1-8> --backends <CSV> --policy-generation <ID>
          --platform <OS/ARCH>
          [--backfill [--backfill-limit <1-50>] | --force-recheck |
           --retry-failed]
inspect   --plan <PATH> --output <PATH> --jobs <1-4>
smoke     --manifest <PATH> --backend <NAME> --output <PATH> --jobs <N>
aggregate --plan <PATH> --manifest <PATH> --result <PATH>... --index-dir <DIR>
          [--observations <PATH> <SHA256> [--catalog <PATH> <SHA256> | --catalog-unavailable]]
```

`--backfill` 会纳入未变化的历史记录，同时复用精确匹配的已通过 cache；增加
`--backfill-limit N` 后，每轮最多新选 N 个 legacy release task，但新增版本、retry
和 policy refresh 不受此上限影响。limit 必须与 `--backfill` 同用，也不能与
`--force-recheck` 组合；裸 `--backfill` 保留无限量兼容行为。`--force-recheck`
会纳入历史记录，但忽略匹配的 gate cache。两者都不会削弱 changed-source-commit
rejection，日常 Action 也不会使用这两个模式。

`--retry-failed` 与两种 backfill 形式、`--force-recheck` 均互斥。它只选择与当前 source
commit、image digest、smoke signature、platform 和 policy generation 精确匹配的
问题证据。rejection 和 immutable-source drift 检查始终先执行，不能被该模式绕过。
这个显式模式会覆盖 latest 与 historical release；日常模式只延后 superseded accepted
release 上 `failure_kind = "smoke"` 的确定性 advisory `failed`，同时仍在 report 中保留
它。prepare、runtime、infrastructure 与未完成证据仍保持自动重试。

兼容入口 `scripts/build-index.lisp` 的 CLI 继续保持：

```text
--org <ORG>                  扫描 GitHub 组织
--no-org                     禁用 GitHub 组织扫描
--local-repo <PATH>          添加一个本地 TAFFISH app 仓库
--output <DIR>               输出目录，默认 index
--jobs <N>                   并发仓库 worker 数，1-8，默认 8
--metadata-overrides <PATH>  可选 metadata override TOML，默认 metadata-overrides.toml
--meta-overrides <PATH>      --metadata-overrides 的兼容别名
--rejected-releases <PATH>   可选 rejected release TOML，默认 rejected-releases.toml
--include-default-branch     同时索引默认分支 snapshot
--include-archived           包含 archived GitHub 仓库
--include-forks              包含 fork 仓库
--force-recheck              即使存在缓存 trust 元数据，也重新执行 digest/smoke gate
-h, --help                   显示命令帮助
```

环境变量：

| 变量 | 作用 |
| --- | --- |
| `TAFFISH_ORG` | 未提供 `--org` 时使用的默认组织。默认是 `taffish`。 |
| `TAFFISH_BOT_TOKEN` | builder 使用的 GitHub API token。 |
| `TAFFISH_INDEX_JOBS` | 未提供 `--jobs` 时使用的并发仓库 worker 数。必须是 1 到 8，默认 8。 |
| `TAFFISH_INDEX_INCLUDE_DEFAULT_BRANCH` | 设为 `1`、`true` 或 `yes` 时启用默认分支 snapshot。 |
| `TAFFISH_INDEX_FORCE_RECHECK` | 设为 `1`、`true` 或 `yes` 时重新执行 digest/smoke gate。 |
| `TAFFISH_INDEX_APPTAINER_WORK_ROOT` | 可选绝对磁盘目录；每条 contained Apptainer smoke 会在其下创建并删除唯一 workdir。默认使用系统临时目录。 |
| `TAFFISH_INDEX_POLICY_GENERATION` | staged cache policy generation 默认值。默认是 `multibackend-1`。 |
| `TAFFISH_INDEX_PLATFORM` | 显式 staged smoke platform。默认是 `linux/amd64`。 |
| `TAFFISH_INDEX_METADATA_OVERRIDES` | 可选 metadata override TOML 路径。默认是 `metadata-overrides.toml`。 |
| `TAFFISH_INDEX_META_OVERRIDES` | 旧 override 路径环境变量的兼容回退。 |
| `TAFFISH_INDEX_REJECTED_RELEASES` | 可选 rejected release TOML 路径。存在时默认使用 `rejected-releases.toml`。 |

GitHub Actions workflow 会优先使用 repository secret 中的 `TAFFISH_BOT_TOKEN`，
如果没有配置，则回退到 `GITHUB_TOKEN`。

## Metadata Overrides

`metadata-overrides.toml` 用于给已经发布且不可变的 app release 补充展示/搜索
元数据，以及已经声明的 upstream 仓库的归属/引用信息，避免只为了
description/category/keyword/license/citation/DOI/PMID 这类信息创建新的 `-rN`
release。

每个 override section 必须包含 `repository` 和 `version_id`，然后可以包含任意
支持的 meta 字段。如果要补充已有 upstream 仓库的归属/引用字段，可以使用相邻的
`[<section>.upstream]` 表，写入 `license`、`citation`、`doi`，以及可选的
`pmid`：

```toml
[bcftools-1.23.1-r1]
repository = "taffish/bcftools"
version_id = "1.23.1-r1"
domain = "bio"
categories = ["genomics", "variant-calling", "vcf-bcf"]
keywords = ["vcf", "bcf", "variant", "htslib"]
description = "Toolkit for variant calling and manipulating VCF/BCF genomic variant files."

[bcftools-1.23.1-r1.upstream]
license = "MIT/Expat or GPL"
citation = "Danecek et al. 2021"
doi = "10.1093/gigascience/giab008"
pmid = "33590861"
```

Override 会在从 GitHub 读取 app 元数据之后合并。如果未来某个新 release 已经在
`taffish.toml` 中原生携带 `[meta]` 或 `[upstream]`，对应的精确版本 override
可以删除，也可以保留用于有意调整发布后的展示元数据。Upstream override 会被刻意限制为
归属/引用字段（`license`、`citation`、`doi` 和 `pmid`），并且只合并到已经存在
upstream 的 record 上；它补充的是已有 upstream 仓库的信息，而不是创建新的
upstream object。

## Rejected Releases

`rejected-releases.toml` 用于记录不应再次检查、也不应进入主 index 的不可变 app
release。只有当某个版本已经确认有问题，并且已经由后续 release 替代时，才应该写入这里。
临时网络、registry 或 runner 故障应继续留在 `index/reports/latest.json` 中，不应该加入
rejected 列表。

示例：

```toml
[fastp-1.3.3-r1]
repository = "taffish/fastp"
version_id = "1.3.3-r1"
ref = "v1.3.3-r1"
replacement = "1.3.3-r2"
reason = "Immutable release has invalid smoke commands; fixed by v1.3.3-r2."
```

必需字段是 `repository`、`version_id` 和 `reason`。`ref` 可选但推荐填写，
因为它能让 rejected 目标更明确。`replacement` 可选，只用于维护者侧 report。

## 相关仓库

- [taffish/taffish](https://github.com/taffish/taffish)：CLI/编译器开源源码仓库、安装器、release 载荷和源码树开发文档。
- [taffish/taffish-docs](https://github.com/taffish/taffish-docs)：面向用户、app 作者、Hub/index 维护者、MCP 和安全模型的公共文档仓库。
- [taffish/taffish.github.io](https://github.com/taffish/taffish.github.io)：网页版 Hub。

## 许可证

index builder 源码和仓库自动化使用 [Apache License 2.0](LICENSE) 授权。

`index/` 目录下生成的机器可读索引数据使用 [CC0 1.0 Universal](LICENSE-DATA)
进行公共领域贡献，方便镜像、缓存和第三方包索引消费。

## 当前状态

`taffish-index` 是当前 GitHub-based TAFFISH Hub 设计的一部分。它是静态索引仓库，
不是通用包发布服务，也不是自定义后端服务器。

官方 Hub 当前由 `taffish` 组织维护，暂时不是开放自助发布平台。
