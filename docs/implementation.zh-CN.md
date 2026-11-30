# verifiers-agentenv 源码导读：一道 Harbor 题怎样在 AgentENV 里运行

这篇文档对应 qjh002 上的 `/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv`。以你跑过的 `nl2bash__004` 为例，只看插件的 `start()`，会发现它要求已经有 `config.image`；只看题目的 `task.toml`，又找不到任何镜像名。**连接这两端的是两次数据转换**：插件先把题目的 `environment/` 目录写成任务行的 `image`；Verifiers 在启动这次作答时，再把任务行的 `image` 填入该次运行的 `AgentENVConfig`。最后才轮到插件把这个输入兑换成可启动的 AgentENV 模板。

以下行号指向 2026-11-25 从 qjh002 读取的源码。插件提交为 `cbbbd8a`，Verifiers 为 `16cc409e`（运行时版本 `0.4.2.dev65`），Cookbook 工作树的基准提交为 `fa584d9`，E2B Python SDK 为 `2.28.0`。27B 配置和训练入口以服务器上实际使用的工作树为准。`.venv-seta` 从 `site-packages` 导入这份插件；四个 Python 文件与项目源码逐字节一致。下文链接使用共享盘绝对路径，方便在 qjh002 上打开源码。[包声明](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/pyproject.toml:5) · [本次示例配置](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/examples/qwen38-27B.json:1)

**阅读导航**　[1. 插件的四个文件](#part-1) · [2. 任务集和后端如何被发现](#part-2) · [3. 加载 Harbor 题目](#part-3) · [4. 模板构建与并发复用](#part-4) · [5. 创建 VM 和配置字段](#part-5) · [6. 进程、字节流和文件](#part-6) · [7. 网络与模型回调](#part-7) · [8. 运行 harness、评分及回收](#part-8) · [9. 004 实测与可复制命令](#part-9) · [10. 测试、排障和兼容边界](#part-10)

<a id="part-1"></a>

## 1. 四个文件各负责什么

| 文件 | 调用者 | 交付给下一层的东西 |
|---|---|---|
| [__init__.py](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/__init__.py:1) | Verifiers 插件加载器 | 通过 `__all__` 导出唯一的任务集类 `AgentENVTaskset`。 |
| [taskset.py](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/taskset.py:12) | Verifiers 构造、遍历任务集时 | 一组原生 `HarborTask`，其中每道题已经带上自己的镜像或构建目录。 |
| [templates.py](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:265) | `AgentENVBackend.start()` | 一个就绪模板的 `Template(id, status, disk_mb)`。负责算别名、查服务、必要时调用 CLI 构建，以及等待并发构建。 |
| [runtime.py](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:34) | Verifiers 创建或使用 `Runtime` 时 | 一台远端 VM、它的工作目录，以及执行进程、读写文件、调整网络和销毁 VM 的方法。 |

**三个不同生命周期的对象**值得先分清。`HarborTask` 描述一道题，包含题面、资源和评分条件。`Template` 是 AgentENV 服务端可复用的启动模板。`AsyncSandbox` 是从模板新建的某次作答的 VM，里面的文件会被本次作答修改。同一道题做四次，可以读同一份任务定义、复用同一个模板，同时保有四份独立的文件系统。这是组内奖励可以反映四次独立尝试的前提。[模板返回值](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:27) · [创建沙箱](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:167) · [Cookbook 创建多个 slot](/mnt/qjh002/models/yzwliam/rl-prj/tinker-cookbook/tinker_cookbook/recipes/verifiers_rl/train.py:129)

```mermaid
sequenceDiagram
    participant C as Cookbook 客户端
    participant V as Verifiers
    participant P as AgentENV 插件（客户端）
    participant A as AgentENV 服务
    participant G as 沙箱 VM
    C->>V: load_vf_env，选择任务集与 harness
    V->>P: AgentENVTaskset.load()
    P-->>V: HarborTask，image 指向这一题的构建来源
    C->>V: 为同一题创建多个 slot
    V->>P: 为每次作答调用 backend.start()
    P->>A: GET 模板别名与状态
    opt 没有可用模板，需要构建
        P->>A: 通过 aenv build 或 pull 发布模板
    end
    P->>A: AsyncSandbox.create(template=id)
    A-->>P: 此次作答的 sandbox_id
    V->>P: Runtime.write / exec / run
    P->>G: 暂存文件并启动 harness 程序
    G->>V: harness 通过回调地址请求模型
    V->>P: 按 Harbor 规则运行测试，读取 reward
    P->>A: 销毁此次作答的 VM
    V-->>C: 已评分的 episode 和 trace
```

<a id="part-2"></a>

## 2. 从训练命令到 Python 类

### 任务集靠 ID 发现，运行后端靠 import_path 发现

你在命令里写 `vf_env_id=verifiers-agentenv`，再用 `vf_env_args="$(cat …/qwen38-27B.json)"` 把 JSON 文件内容传入 CLI。shell 只负责读取文件。Cookbook 的训练入口执行 `json.loads`；`load_vf_env()` 把得到的字典深度合并到 `{"taskset":{"id":"verifiers-agentenv"}}`，然后调用 `vf.load_environment(vf.resolve_env_config(raw))`。因此 `vf_env_id` 在此处首先确定 **taskset 的 ID**。举例来说，只改这个 ID 并不能替你选择 AgentENV 的运行后端。[训练入口](/mnt/qjh002/models/yzwliam/rl-prj/tinker-cookbook/tinker_cookbook/recipes/verifiers_rl/train.py:84) · [字典合并和环境加载](/mnt/qjh002/models/yzwliam/rl-prj/tinker-cookbook/tinker_cookbook/recipes/verifiers_rl/verifiers_env.py:53)

Verifiers 会把任务集 ID 中的短横线变成下划线，先查内置命名空间，再尝试顶层 Python 模块。这次实际导入 `verifiers_agentenv`。加载器查模块的 `__all__`，从中找出唯一一个 `Taskset` 的子类。插件只导出 `AgentENVTaskset` 就够了，所以你在 `pyproject.toml` 里看不到额外的 entry-point 注册表。插件也没有导出自己的 `Env` 类，框架据此选了 `SingleAgentEnv`。`AgentENVTaskset` 同时声明 `Taskset[HarborTask, AgentENVHarborConfig]`，让框架能从泛型继承关系取到具体的任务类型和配置类型，进而识别 `local_tasks_dir` 字段。[插件导出](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/__init__.py:3) · [按名字导入](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/utils/loaders.py:85) · [按导出类发现插件](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/utils/loaders.py:114) · [环境类选择](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/utils/loaders.py:183) · [任务集配置类型推导](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/utils/loaders.py:294)

`agent.runtime` 有另一条加载路径。`type="custom"` 命中 Verifiers 的 `CustomRuntimeConfig`。它按 `import_path="verifiers_agentenv.runtime.AgentENVBackend"` 导入类，检查该类继承 `RuntimeBackend`，再通过 `AgentENVBackend.config_class = AgentENVConfig` 校验同层的 `api_url`、`aenv` 等字段。后端声明支持任务镜像时，Verifiers 还检查配置类有没有 `image` 和 `workdir`。这是一种由 Verifiers 明确提供的扩展接口。相比之下，后面会看到的 E2B 底层 RPC 更依赖具体 SDK 版本。[自定义运行配置](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/configs/runtime.py:249) · [后端导入与契约检查](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/backends/custom.py:32) · [插件声明](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:120) · [上游源码](https://github.com/PrimeIntellect-ai/verifiers/blob/16cc409ec6c6512da99238598666f83daed20c2c/verifiers/v1/runtimes/backends/custom.py)

### 一份 JSON 实际由谁接收

| 你配置的位置 | 实际接收者 | 对本次训练的影响 |
|---|---|---|
| `taskset.local_tasks_dir`、`taskset.tasks` | `AgentENVHarborConfig` 和 `AgentENVTaskset` | 指定宿主机题库目录和要选的题名。 |
| `agent.runtime.type`、`import_path`、`api_url`、`terminal_only` 等 | Verifiers 的 custom runtime 解析器，随后是 `AgentENVConfig` | 选择 VM 提供方、模板构建选项和访问地址。 |
| `agent.harness.id`、`agent.harness.env` | Verifiers 的 harness 加载器和选中的 harness | 27B 示例选 `terminus-2`。其 `UV_DEFAULT_INDEX` 用于沙箱内准备 harness 的 Python 环境。 |
| `agent.max_turns` | Verifiers 的 `AgentConfig` | 27B 示例为 `16`，限制一条 rollout 的模型轮次。 |
| `interception.tunnel.url` 和 `port` | Verifiers 的 `CustomTunnel` | 给 guest 内的程序一个可达的模型回调地址，同时指定客户端监听端口。 |
| `group_size`、`model_name`、`tokenizer_path`、`lora_rank` | Cookbook 和训练服务 | 分别决定并行作答数、模型、分词和训练适配器。 |

例如，`agent.runtime.terminal_only=true` 和 `agent.harness.id="terminus-2"` 可以同时成立。前者改变模板构建时的启动参数，后者选择在 VM 里执行的代理程序。另一份 `qjh000.json` 则用同一个 Python 后端运行 OpenCode。更换这两个 harness 无需重新实现文件上传、命令执行或沙箱回收。[27B 配置](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/examples/qwen38-27B.json:6) · [OpenCode 配置](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/examples/qjh000.json:6) · [AgentConfig 字段](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/configs/agent.py:41)

<a id="part-3"></a>

## 3. taskset.py 怎样把一道题交给后端

### 从磁盘或 registry 得到标准 HarborTask

`AgentENVHarborConfig` 继承原生 `HarborConfig`，增加可选的 `local_tasks_dir`，并把 `ignore_dockerfile` 固定为 `Literal[True]`。这个名字容易误读。原生 `resolve_image()` 遇到只有 Dockerfile、没有可拉取镜像的普通单容器题，默认会让加载失败。打开这个开关后，原生解析器可以先返回 `image=None`；接下来，插件就在同一次 `load()` 里拿到目录，填回真正要交给 builder 的来源。这两步共同保证题目里的 `RUN`、`COPY` 等指令有机会实际执行。[配置定义](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/taskset.py:12) · [上游镜像选择逻辑](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:716)

设置了 `local_tasks_dir` 时，`_local_tasks()` 先用 `resolve(strict=True)` 得到存在的绝对路径，再递归寻找并排序所有 `task.toml`。它用 TOML 文件的**父目录名**同 `tasks` 列表匹配，按匹配后的顺序从 0 编号；`tasks` 的书写顺序不会改变排序。完全没有匹配项会报错；当一部分能匹配、另一部分写错时，错误里会列出缺失的名字。由此也能解释为什么 `idx=0` 只是当前题单中的序号，以及为什么同名子目录或嵌套的示例 `task.toml` 会影响递归发现结果。没有指定本地目录时，插件调用 `super().load()`，沿用 Harbor 的 dataset/registry 获取流程，再执行同一套镜像处理。[本地发现与过滤](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/taskset.py:19) · [两条加载路径](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/taskset.py:34) · [原生 HarborTaskset](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:1017)

插件把每个目录交给上游 `parse_task(directory, idx, config)`，得到 `HarborData`，然后只包一层原生 `HarborTask`。题面取自 `instruction.md`；CPU、内存、磁盘、执行用户、网络、独立评分环境、超时策略等由上游解析。原生解析器会拒绝 Harbor `steps` 定义的多步骤任务。这里“单步骤”是 Harbor 任务格式的属性；一道这样的题仍然可以让模型进行很多轮终端交互。[上游解析入口](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:774) · [构造 HarborData](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:833) · [资源单位换算](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:602)

### 对每一行到底改了哪些字段

| 题目提供的内容 | 插件实际处理 |
|---|---|
| 已有 `task.data.image`，如 TOML 声明了 OCI 镜像 | 保留上游解析出的镜像，后续按 OCI 路径准备模板。 |
| 没有 `image`，有 `environment/Dockerfile` | 将 `image` 设为整个 `environment/` 的绝对 `file://` URI，并令 `upload_environment=False`。 |
| 声明了独立 verifier、没有 `verifier_image`，有 `tests/Dockerfile` | 将 `verifier_image` 设为整个 `tests/` 的 `file://` URI，让评分环境也能构建自己的模板。 |
| `environment/docker-compose.yaml` 存在；或独立 verifier 的 `tests/docker-compose.yaml` 存在 | 在加载阶段抛出单容器限制错误。检查的是源码中这两个具体路径。 |
| 没有声明镜像，也没有可用的 Dockerfile | 保持行上原值。若解析或最终运行配置也没有提供可用镜像，加载或启动会报错。 |

这里故意传**目录**。Dockerfile 中的 `COPY seed/ /opt/metrics/` 需要相邻文件一起参与构建，只把 Dockerfile 的文字传下去会丢失原题初始状态。`upload_environment=False` 只针对构建用的环境目录：上游 `HarborTask.setup()` 看到它后会跳过把这个目录再次打包、上传、解压。评分时按需上传 `tests/` 是另一件事。最后的 `task.with_data(**changes)` 浅复制任务对象并更新它的数据模型，题面、评分方法和磁盘上的 `task.toml` 都继续取自原题。[插件逐题覆盖字段](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/taskset.py:37) · [with_data 实现](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/task.py:183) · [HarborTask.setup](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:267)

### 为何 runtime JSON 不需要手写每道题的 image

作答开始时 `Agent._rollout_params()` 调用 `resolve_runtime_config(base, task)`。镜像字段有单独的优先级。任务行只要有 `image`，就会覆盖运行配置的 `image`。而 `cpu`、`memory`、`disk` 等资源，仅在运行配置字段仍等于默认值时才采用任务值；`workdir` 也有类似的默认值判断。网络限制由双方策略合并。这个合并过程使一个 `AgentENVBackend` 类能支持几千个不同的题目环境，而训练 JSON 只需写一遍。[作答前的配置解析](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/agent.py:870) · [精确的字段优先级](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/utils/compile.py:20)

<a id="part-4"></a>

## 4. templates.py 怎样决定复用还是构建

`ensure_template()` 的输入是环境来源、AgentENV 地址和凭据、CLI 位置、构建时限及若干选项。返回值只有 `id`、`status`、`disk_mb`。后端随后用 ID 开 VM，用磁盘容量检查这份模板能否承载题目。模板名和真实 VM 的 `sandbox_id` 分属两层，所以日志里看到 `Ready AgentENV template …` 时，只能确定模板可用，还没有证据表明 agent 已经开始答题。[模板模型](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:27) · [模板入口](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:265) · [启动前检查](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:137)

### 本地目录怎样变成稳定的别名

1. 来源以 `file:` 开头时，检查它是无主机名、无查询参数、无片段的本地绝对 URI，解码路径，确认目录存在。否则将来源按允许的字符集当作 OCI 镜像引用处理。于是读取 `file:///mnt/…` 的是运行插件的客户端或 rollout worker；远端 VM 无需挂载 qjh002 的同一路径。
2. 对本地目录，`_context_hash()` 要求存在 Dockerfile，以固定前缀 `seta-context-v2` 开始算 SHA-256。它按路径排序，纳入相对路径、来自 `lstat` 的模式位、普通文件的内容摘要、符号链接的目标字符串；遇到不支持的文件类型抛错。普通文件以 1 MiB 分块读取。隐藏文件也在遍历范围内。只改时间戳不会因为时间戳本身改变摘要，改权限、文件名或内容则可能得到新模板。
3. 对 OCI 镜像，第一层标识是用户给的**引用字符串**。插件没有在本地解析标签背后的 registry digest。若依赖可变 tag，同一名字日后可能指向另一套内容；需要字节级可复现时，应使用带 digest 的引用。Dockerfile 中未固定的 `FROM` 或联网下载也有同样的外部依赖问题。
4. 最后将“目录摘要或镜像引用、是否目录、CLI flags、`ubuntu_image`、`ubuntu_apt_mirror`”序列化，再取 SHA-256 的前 24 个十六进制字符。别名形如 `seta-nl2bash__004-<24位摘要>`。可读标签来自题目父目录名或镜像名，小写、清理字符并最多保留 40 个字符。CPU、内存和 `terminal_only` 会影响 flags，磁盘需求和 VM 生存期不在这个别名里。

因此同一个任务名可能先后有多个模板，而多次跑同一份输入通常复用同一个模板。譬如改了 `environment/seed`，下一轮会计算新别名；只调整 `agent.max_turns`，这个参数没有参与模板计算。反过来，构建输入漏掉某个 seed 文件时，插件会如实处理眼前的目录，它不知道题库原本应该有多少文件。[目录哈希](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:43) · [来源、flags 和别名](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:283)

### HTTP 查询究竟查什么

`_lookup()` 用标准库 `http.client` 发两次请求，每次带 `X-API-Key`。第一次查询 `GET /templates/aliases/{alias}`。这里的 `404` 表示别名不存在；`401`、`403` 或其他异常状态会报错。成功则从 JSON 取 `templateID`。第二次查询 `GET /templates/{templateID}`，从 `builds` 找出 `buildID == templateID` 的条目，读取 `status` 和 `diskSizeMB`。未给磁盘容量时按 0 处理；未知构建状态会报错。这也说明对接另一个 E2B 兼容服务时，需要验证这两个查询端点及响应形状，单有创建沙箱接口还不够。[端点、鉴权和响应解析](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:69)

| 服务端状态或事件 | 当前实现做什么 |
|---|---|
| `ready` | 直接返回模板 ID，跳过构建子进程。 |
| `waiting` / `building` | 在等待预算内每 3 秒重新查一次服务端。 |
| 已有别名为 `error` | 保留这条构建记录，从 `-r2`、`-r3` 等别名查起，直到找到可等待、可用或尚未创建的候选。 |
| 候选别名不存在 | 启动一次 `_build()`。若 CLI 成功，再查询服务端确认确实就绪。 |
| CLI 返回失败，但另一个 worker 已注册相同候选别名 | 再查一次；若对方已在构建或已就绪，采用对方结果。若仍不存在或已错误，保留本次失败。 |

`build_timeout` 会变成传给 CLI 的 `--timeout`；查询等待状态另有一段 `asyncio.timeout(timeout)`，单次 HTTP 连接超时最多 20 秒。目录哈希、构建进程、发布后的轮询和创建 VM 各自耗时，整个准备阶段的实际用时可能长于其中一个配置值。[别名状态机](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:318)

### 为什么四条 rollout 不会主动发起四份相同构建

同一个 Python 进程内用 `_pending` 保存正在进行的请求，键是规范化的 API 地址、API key 的 SHA-256 和模板别名。短暂持有 `threading.Lock` 只为决定谁创建 `Future`；随后发网络请求或等构建时已经释放锁。第一个请求负责构建，其他请求通过 `asyncio.wrap_future` 等待。一个等待者被取消时，`shield` 保住共享 Future；如果负责构建的请求自己失败或被取消，其异常会传给等待者。结束时条目从 `_pending` 删除，下一次请求仍会向 AgentENV 查询。长期可复用的是服务端模板，本地只合并同时在途的请求。不同进程间则依赖后端的别名和上面那次失败重查。[进程内协调](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:298) · [成功、异常和清理](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:345)

### 为什么已有 HTTP API，运行机器上还需要 aenv

实现把三个动作交给了三种已有接口：查模板用 HTTP，**准备缺失模板用 AgentENV 原生 CLI**，从模板开 VM 用 E2B 兼容 SDK。`_build()` 对目录构造 `aenv build <临时快照目录> --progress plain --name <候选别名> --timeout <秒> …`；对 OCI 引用构造 `aenv pull <镜像引用> --name <候选别名> --timeout <秒> …`。这是插件实际采用的路径；由这段代码无法推导 AgentENV 所有版本对 HTTP 构建的支持情况。仓库安装说明还列了构建工具 `aenv-buildctl`，Python 源码本身直接启动的可执行文件是 `aenv`。[构建或拉取的分支](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:167) · [运行子进程](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:225) · [插件安装说明](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/README.md:22)

对目录构建，它先创建临时目录，保留符号链接复制上下文；检查快照里的 Dockerfile 解析后仍位于快照内，并重新计算摘要。若复制时原目录已变化导致摘要不一致，构建终止，以免同一别名指向另一份输入。接着在**快照**上应用可选的 Ubuntu 配置。只有首个 `FROM` 与简单形式 `FROM ubuntu:24.04` 匹配时，才会替换基础镜像，或追加一条修改 Ubuntu `ubuntu.sources` 的 `RUN sed`。`FROM debian:12`、带 `AS builder` 的首行等不满足这个规则。`ubuntu_apt_mirror` 改的是这个构建阶段的 APT 源；`agent.harness.env.UV_DEFAULT_INDEX` 改的是 harness 后续启动时的 Python 包源。[Dockerfile 改写范围](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:123) · [快照复核](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:171)

构建 CLI 从临时 profile 读取地址与密钥。Linux 走 `XDG_CONFIG_HOME`，macOS 按 `HOME/Library/Application Support/aenv` 放置；目录创建权限为 `0700`，凭据文件为 `0600`。子进程只继承代码列出的路径、语言、证书和代理环境变量，再设置临时的 `HOME` 与 `XDG_CONFIG_HOME`。子进程的 stderr 合入 stdout，写临时文件；失败时最多取末尾 12,000 字节做诊断，并替换已知 API key。取消构建时先 terminate，最多等 12 秒，仍未退出则 kill 并回收进程。停止本地 CLI 之后，远端已接收请求的最终状态仍以服务端查询为准。[临时凭据和子进程环境](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:189) · [取消与错误日志](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:239)

<a id="part-5"></a>

## 5. runtime.py 怎样启动每次作答的 VM

### AgentENVConfig 的字段与实际效果

| 字段 | 默认值 | 使用时机和单位 |
|---|---|---|
| `type`、`import_path` | `custom`；由调用方指定类路径 | Verifiers 用它们导入和校验后端。 |
| `aenv` | `Path("aenv")` | 构建缺失模板时启动的 CLI。示例用共享盘绝对路径。 |
| `image` | `None` | 通常由当前任务补入，可为完整本地目录 URI 或 OCI 镜像引用。 |
| `cpu`、`memory` | `None`，设置时必须大于 0 | 模板 CLI 接收向上取整的 vCPU 数、向上取整的 `memory × 1024` MiB。 |
| `disk` | `None`，设置时必须大于 0 | 启动前比较 `template.disk_mb` 与 `ceil(disk × 1024)`。容量不足会失败；本实现没有为这个字段动态扩盘。 |
| `gpu` | `None` | 非空且不等于字符串 `"0"` 的 GPU 请求在创建题目 VM 前被拒绝。Miles 模型推理/训练用卡独立于这个字段。 |
| `terminal_only` | `False` | 为真时给模板 CLI 添加 `--start-cmd "" --ready-cmd true`。依赖镜像自启动服务的题，要核对这组参数的影响。 |
| `workdir` | `None` | 显式设置时须为 guest 中的绝对路径。留空时在已启动 VM 中执行 `pwd -P` 得到实际目录。 |
| `api_url` | `http://127.0.0.1:28300` | 客户端查模板、创建和管理沙箱时的服务入口。 |
| `sandbox_url` | `None` | 给 SDK 的 sandbox 端点；省略时传入与 `api_url` 相同的值。 |
| `ubuntu_image`、`ubuntu_apt_mirror` | `None` | 可选地调整特定 Ubuntu Dockerfile 的临时构建副本，参与别名计算。 |
| `sandbox_timeout` | `1800` 秒，须为正数 | 交给 `AsyncSandbox.create` 的 VM 生存时间；插件没有实现自动续租循环。 |
| `build_timeout` | `1800` 秒，范围 `1…86400` | 模板构建和等待所用的预算。 |
| `allow`、`block` | `["*"]`、`[]` | 从 `NetworkPolicyConfig` 继承，参与求解和评分阶段的网络配置。 |

`AgentENVBackend` 声明 `is_local=False`、`SUPPORTS_TASK_IMAGES=True`、`SUPPORTS_USER_SWITCHING=True`。这使 Verifiers 可以为题目指定镜像，并以 VM 中已有的用户运行进程。基类还有独立的能力标志，例如 Compose、发布端口、确认停止和强制资源上限，插件没有把它们声明为支持。给模板传入内存大小或检查磁盘容量，和向框架承诺能满足所有强制隔离规格，是两类契约。[插件配置](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:34) · [实现声明](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:120) · [基类的能力标志](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/base.py:173)

### 从 start() 到返回可用工作目录

`start()` 检查实例是否已有沙箱或已停止，确认 `image` 和 GPU 条件，从客户端环境取 `E2B_API_KEY`。接着调用 `ensure_template`，通过磁盘检查后再执行 `run_shielded(self._create(template.id, key))`。实际 SDK 调用包含 `template=<服务端模板 ID>`、`secure=True`、显式 API 端点、`timeout=sandbox_timeout` 和 `request_timeout=30`。这里的 30 秒是创建请求的网络时间配置；VM 寿命、模型单轮时限和 Harbor 测试超时都另有设置。[start](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:137) · [SDK 创建参数](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:167)

创建成功后，插件先保存 `AsyncSandbox` 句柄并把 `sandbox_id` 写入 `self.info.id`。若 `workdir` 留空，插件以 root 在 guest 内执行 `pwd -P`，验证返回绝对路径，再更新后端配置和 `self.info.workdir`。这样多阶段镜像也能采用实际的最终工作目录。Verifiers 启动 rollout 时会把运行信息复制到 `trace.agent.runtime`；排查“这是哪个 VM”时，可以到 trace 里找这个 ID。`E2B_API_KEY` 则在运行时从环境读取，没有定义为可序列化的 `AgentENVConfig` 字段。[工作目录探测](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:177) · [记录 rollout 的 runtime 信息](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/rollout.py:329)

为什么特地保护创建操作？如果远端已经接到 create 请求但本地此时收到取消，程序可能来不及记下应当释放的 VM。Verifiers 的 `run_shielded` 会继续等待内部协程结束，再重新抛出取消。正常 rollout 的 `Deployment.own()` 先登记 `stop` 再 `start`，显式借用运行时的 `provision_backend()` 也把 `start` 放在 `try/finally` 中。因此只要拿到了 VM 句柄，中途失败后仍有清理路径。[登记回收的顺序](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/deployment.py:106) · [上下文管理器](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/__init__.py:59) · [run_shielded 的实现](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/utils/aio.py:10)

<a id="part-6"></a>

## 6. 一个沙箱怎样实现 Verifiers 的 Runtime API

`RuntimeBackend` 持有 VM 生命周期；`Runtime` 是绑定到它的一份执行视图，上面可以带用户和环境变量。框架可以先按题目用户运行 harness，再用另一份视图准备评分目录，两者仍可指向同一个后端。`RuntimeProcess` 则代表一个具体的远程进程。区分这三层，可以理解为什么 `AgentENVBackend.exec(self, runtime, argv, env)` 已经有了 `self` 还需要传 `runtime`：本次调用所用的用户与环境属于视图。[Verifiers 后端契约](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/base.py:157) · [Runtime 的用户绑定和环境合并](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/runtime.py:49)

### exec() 如何传递命令，为什么要读底层 RPC

Verifiers 可以传 `["python3", "-c", program, "name with spaces"]` 这样的参数列表。插件创建 envd 的 `StartRequest`，程序是 `/bin/sh`，参数是 `["-c", 'exec "$@"', "sh", *argv]`。这里显式传入的第二个 `"sh"` 占据 shell 的 `$0`，之后的 `"$@"` 会按原边界传递 argv。带空格的参数仍是一个参数。需要真正执行一段 shell 语言时，由调用者显式传 `["sh", "-c", script]`。guest 工作目录取自已解析的 `workdir`，`stdin=True` 让上层后续还能向进程写入数据。[构造进程请求](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:229)

`runtime.process_env(env)` 先放入视图的环境，再放绑定用户的 `HOME`（若有），最后叠加本次调用的变量。因此上层能给一次启动传入模型回调地址或工具配置。插件使用 SDK 的用户认证 header，选 `runtime.user`，缺省用 root；另加 keepalive header，再用 `commands._rpc.astart` 打开事件流。首个事件必须是含正 PID 的 `start`，否则关闭事件流并报错。这个 RPC 开流时传 `timeout=0`；它与单次 HTTP 请求的 `request_timeout` 以及上层 rollout 的截止时间分别控制不同环节。[Runtime.process_env](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/runtime.py:55) · [RPC 开流与首事件验证](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:238)

这里用到 `_rpc`、`_envd_version`、`_connection_config` 等 SDK 内部成员。源码对这样做的解释与事件分块有关。E2B 2.28 的高层命令接口会按块解码成 UTF-8 字符串，而 Verifiers 的 `RuntimeProcess` 要交付原始字节。二进制输出，以及跨两个事件块的多字节字符，都可能在过早解码时损坏。这个依赖也解释了 `pyproject.toml` 为什么精确指定 `e2b==2.28.0`。Verifiers 上层的 `Runtime.run()` 可以在收完 stdout/stderr 后再解码成 `ProgramResult`；下层保留字节，上层仍可按需要读文本。[实现中的选择依据](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:233) · [Verifiers 的 run 实现](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/base.py:293) · [依赖版本](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/pyproject.toml:11)

### AgentENVProcess 如何处理输出、退出和信号

构造 `AgentENVProcess` 时立即启动一个后台协程 `_drain()`。它是 envd 事件流的唯一消费者。收到数据事件就把 stdout 和 stderr 分别写入两个 `asyncio.Queue`；收到 `end` 就以远程退出码结束。`_output()` 把队列包装成 Verifiers 能 `async for` 的字节流，以 `None` 标记末尾。如果连接先断，`_drain` 会把包装后的 `SandboxError` 投给两个队列并抛出，最后关闭流。这样上层能区分“命令退出码为 1”和“根本没拿到退出码”。这两个队列没有显式容量上限；高输出量命令的消费者若长期跟不上，数据会积压在客户端内存里。[进程封装](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:51) · [事件拆分与结束条件](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:69)

| RuntimeProcess 操作 | AgentENV 的实现 |
|---|---|
| `write(bytes)` | `commands.send_stdin(pid, data)` 把输入写入当前 PID。 |
| `wait()` | 等后台任务取得退出码。`asyncio.shield` 保证取消一个等待者不会顺手取消读事件的任务。 |
| `poll()` | 后台未结束返回 `None`，结束则读结果；流错误也会在这里显现。 |
| `terminate()` | 对仍需处理的 PID 发 `SIGTERM`。服务端报告进程已找不到时按已结束处理；其他 RPC 异常往上抛。 |
| `kill()` | 对仍在运行或流以异常告终的进程调用 SDK 的 `commands.kill`。 |

这层是控制 **guest 内的一个进程**。销毁整台 VM 使用另一组 API。这里还涉及两个执行位置。Terminus-2 的 Python 程序本身由 Verifiers 借助 `Runtime.run` 启动；程序进入 VM 后，它自己的 `LocalEnvironment.exec` 在该 VM 里跑 subprocess 并驱动终端。因此轨迹里出现一次 shell 动作，并不意味着宿主机上的插件必然收到一次新的 `AgentENVBackend.exec` 调用。[进程控制实现](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:93) · [Terminus-2 在 guest 中的执行器](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/harnesses/terminus_2/program.py:18)

### write()、read() 与带大小限制的读

`write(runtime, path, data)` 将相对路径按 guest 的 POSIX 工作目录解析，绝对路径直接指向 guest 中的位置。然后用同一用户先 `files.make_dir(target.parent)` 再 `files.write(target, data)`。这正是上层能够写入 `/tmp/tests.tgz` 或暂存一份题面文件的原因。上层提供的是字节；上传失败时补上目标路径并转换成 `SandboxError`。[路径与文件写入](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:266)

`read` 有两条路。普通读取走 `sandbox.files.read(..., format="bytes")`。有限额读取，例如读取奖励文件，委托给 `RuntimeBackend.read`：父类在 VM 中截取字节、做 base64 编码并通过 `Runtime.run` 取回结果。外层 `Runtime.read(path, max_bytes=N)` 请求最多 `N+1` 字节，以便区分“大小刚好 N”和“文件超限”。这里用父类原有实现，就能在源头限制传输，无需先把一份大文件拖到训练客户端。[插件读文件](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:278) · [父类有界读取](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/base.py:328) · [上层溢出判定](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/runtime.py:245)

<a id="part-7"></a>

## 7. 三个网络地址与执行阶段的网络策略

同一份配置里出现了多个端口，因为控制 VM 和让模型回答问题，方向相反。下表中的地址来自当前 27B 示例，换一套部署时应以它实际能互相访问的地址为准。[示例网络配置](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/examples/qwen38-27B.json:8)

| 发起者 | 目的地 | 请求的用途 |
|---|---|---|
| qjh002 上运行的插件、SDK 或 CLI | `agent.runtime.api_url = http://127.0.0.1:28300` | 查询或构建模板、创建和管理 VM。这里的 `127.0.0.1` 指运行客户端的机器。 |
| VM 内的 Terminus-2 程序 | `interception.tunnel.url = http://192.168.200.15:28303` 所暴露的 Verifiers 服务 | 把模型请求送回 interception，由训练客户端接入 Tinker/Miles。 |
| Verifiers 客户端进程 | 本地监听 `interception.tunnel.port = 28301` | 接收已部署转发带回的请求。`CustomTunnel` 对框架返回已配置 URL；转发设施需要部署环境自己提供。 |

`prepare_execution(routes, network)` 处理**沙箱的出站规则**。默认 `allow=["*"]`、`block=[]` 时为开放策略，通常直接返回。当题目和运行环境都有约束时，Verifiers 先合并策略，插件再翻译成 `sandbox.update_network({"allow_out": …, "deny_out": …})`。TCP 转发有没有建立、guest 的网络策略有没有放行、Miles 是否能响应，是三个可以分别验证的问题。[上游策略合并](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/configs/runtime.py:77) · [后端翻译](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:195) · [CustomTunnel](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/interception/tunnel/custom.py:14)

- **允许指定目的地。** 从框架传入的 interception/MCP 路由中取 hostname，加上允许的域名或 IPv4 网络，去重后写入 `allow_out`，同时写 `deny_out=["0.0.0.0/0"]`。举例说，任务 `allow=[]`，路由里只有 `http://192.168.200.15:28303/v1` 时，最终允许项是 `192.168.200.15`。规则的粒度是主机/IP，不会保留这个端口。
- **允许全部，只屏蔽若干目标。** 插件要求每一项能解析为 IPv4 网络，再传给 `deny_out`。具体允许项若含 `:` 或 URL 结构会报错；IPv6、端口或更宽泛的上游规则并非都能映射到这份后端实现。
- **进入可信设置或评分阶段。** 在受限后端上以 `routes=None` 准备执行，会提交空的允许/禁止列表，恢复开放出站。若评分明确要求自己的限制，框架可以传评分策略替换求解策略。题目的测试若需下载安装依赖，应看评分阶段实际采用了什么策略。[阶段切换测试](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/tests/test_plugin.py:92) · [Verifiers Runtime.set_network](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/runtime.py:93) · [Harbor 共享评分时的网络](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:447)

<a id="part-8"></a>

## 8. 谁启动 harness，谁打分，谁回收

**启动 harness。** 以 `terminus-2` 为例，上游 `Terminus2Harness.setup` 通过 `runtime.prepare_uv_script` 准备指定版本的 Harbor 及其程序依赖。`launch` 暂存题面，准备模型地址、临时认证信息、模型名，创建本次 trace 专用的 tmux 目录，再调用 `runtime.run` 启动 guest 里的程序。guest 程序构造 Harbor 的 `Terminus2` 并传入 `interleaved_thinking=True`。模型所看到的命令协议、提示词、thinking 和摘要属于 harness 与模型接入层；插件交付的能力是“这份程序能在正确的 VM、工作目录和用户身份下运行”。[harness 的 setup 和 launch](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/harnesses/terminus_2/harness.py:29) · [guest 中构造 Terminus2](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/harnesses/terminus_2/program.py:69)

**共享 VM 评分。** `nl2bash__004` 的解析结果是 `scoring.mode="shared"`。agent 完成后，评分器能看到同一 VM 里实际留下的 `/opt/metrics/export/`。`HarborTask.stage_tests` 在需要时将原题 `tests/` 打成压缩包、通过 `runtime.write` 上传、解压到 `/tests`，并准备日志目录、清理旧奖励。`run_verifier` 实际用 `runtime.run(["bash", "/tests/test.sh"], …)`。脚本退出码和截断的 stdout/stderr 被记入 `trace.info["scoring_diagnostics"]["harbor"]`。先读 `/logs/verifier/reward.json`；仅当文件不存在时才回退到 `reward.txt`。无有效奖励时由上游报任务错误。**所以即使终端命令正常退出，reward 最终取多少也由题目的测试决定。** [测试注入](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:394) · [执行测试、选奖励键](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:466) · [JSON 优先规则](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:513)

**独立 VM 评分。** 声明使用独立 verifier 的题，框架用 `grading_task` 和 `verifier_box_data` 准备评分环境。若有专用 `verifier_image`，评分器使用它；若由 `tests/Dockerfile` 提供，插件先把 `tests/` URI 放入这个字段，于是评分侧同样可以走模板流程。另一台 VM 不会天然看到求解 VM 的任意写入，依赖框架采集并恢复评分所需的 artifacts。专用评分镜像拥有自带的 `/tests/test.sh` 时，Harbor 检查并使用它；普通共享模式则通常注入题包测试。这解释了为什么插件同时处理 `image` 与 `verifier_image`。[提取评分 VM 参数](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:536) · [共享和独立模式的选择](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:236) · [采集提交产物](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:328)

**回收。** 正常退出时框架调用 `RuntimeBackend.stop()`，基类标记实例已停止并保护 `teardown()`。插件的异步实现对当前 VM 调用 `kill(request_timeout=10)`，成功后清除本地句柄。同步 `cleanup()` 供解释器退出时的后备清理使用：按 sandbox ID、API key 和地址调用 `Sandbox.kill`。两条路径都只针对该 VM，服务端模板仍可被下一轮复用。如果进程遭到强制终止，Python 的退出钩子无法保证执行，服务端 VM 生存时间仍有实际意义。[插件回收实现](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:294) · [stop 的取消保护](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/base.py:239) · [退出时的后备登记](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/runtimes/base.py:116)

**交回训练。** 一组 slot 执行完时，Verifiers 已经完成 episode 和评分。你这份 Cookbook 接入了 `on_complete=save_episode` 来持久化原生轨迹，再把 episodes 转为 RL 的 `TrajectoryGroup`，交给后面的训练逻辑。若要定位“为什么少了一条训练轨迹”，先对比原生 episode 和 Cookbook 转换；要改 GRPO 或 LoRA 也应查看训练层。插件本身能解释的，是 VM 是否成功启动、命令是否正确执行，以及测试实际看到了什么文件系统。[保存与组装 episodes](/mnt/qjh002/models/yzwliam/rl-prj/tinker-cookbook/tinker_cookbook/recipes/verifiers_rl/train.py:99) · [episode 到训练轨迹的转换](/mnt/qjh002/models/yzwliam/rl-prj/tinker-cookbook/tinker_cookbook/recipes/verifiers_rl/verifiers_env.py:73)

<a id="part-9"></a>

## 9. 用 nl2bash__004 把这些对象串起来

下面是按 `examples/qwen38-27B.json` 在 qjh002 实际加载出来的值。这个配置指向你此前跑通的 `seta-repro/tasks/SETA_Synth`。另行下载的 `seta-repro/tasks/SETA-Env/SETA_Synth` 是另一个物理目录；仅当你改了 JSON，插件才会转去读那份文件。`file://` URI 会把具体使用了哪份题库记录得很清楚。[当前配置](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/examples/qwen38-27B.json:2) · [004 的原始 task.toml](/mnt/qjh002/models/yzwliam/rl-prj/seta-repro/tasks/SETA_Synth/nl2bash__004/task.toml:1)

| 检查项 | 本次只读解析结果 |
|---|---|
| 环境 → 任务集 → 任务类 | `SingleAgentEnv → AgentENVTaskset → HarborTask` |
| 题名与本次题单序号 | `nl2bash__004`，`idx=0` |
| 合并后的 runtime 类型 | `AgentENVConfig` |
| `image` | `file:///mnt/qjh002/models/yzwliam/rl-prj/seta-repro/tasks/SETA_Synth/nl2bash__004/environment` |
| `upload_environment` / 评分模式 | `False` / `shared` |
| CPU、内存、最低磁盘 | `1.0`、`2.0`、`10.0`。CLI 资源参数为 `--cpu 1 --memory 2048`，模板至少需要 10,240 MiB 磁盘。 |
| GPU、workdir | 启动 VM 前均为 `None`。当前题目的 Dockerfile 写有 `WORKDIR /app`，实际 VM 工作目录仍由启动后的 `pwd -P` 探测。 |
| 网络规则 | `allow=["*"]`、`block=[]`。 |
| 题目层超时 | `setup/agent/finalize/scoring` 本次均为 `None`。题包虽写有 agent 和 verifier 时限，当前 `HarborConfig.ignore_timeouts` 默认为真。VM 的 `sandbox_timeout=1800` 仍单独生效。 |
| harness 与轮数 | `terminus-2`，每条 rollout 最多 `16` 个模型轮次。 |

把这道题的 `group_size` 设为 4，就可以按下面的顺序理解日志。Cookbook 发起同一道题的 4 次作答。每个后端得到相同的题目目录和模板选项。若同时触发本进程的首次构建，只有负责构建者运行 CLI；其余等待同一个结果。然后每个后端分别调用 `AsyncSandbox.create`。每次作答启动自己的 Terminus-2，修改自己 VM 里的输出目录。框架分别在四台 VM 中运行原题测试，记录四个奖励，最后 Cookbook 才把它们作为一组训练样本处理。[004 的构建说明](/mnt/qjh002/models/yzwliam/rl-prj/seta-repro/tasks/SETA_Synth/nl2bash__004/environment/Dockerfile:16) · [004 的测试入口](/mnt/qjh002/models/yzwliam/rl-prj/seta-repro/tasks/SETA_Synth/nl2bash__004/tests/test.sh:8) · [并发作答和回收 episode](/mnt/qjh002/models/yzwliam/rl-prj/tinker-cookbook/tinker_cookbook/recipes/verifiers_rl/train.py:129)

**可以自己重现上表的只读检查。** 在 qjh002 执行下面的命令。它只读取 JSON 和题包，调用配置合并函数；执行范围到 `resolve_runtime_config` 为止，所以不需要给这条命令提供 AgentENV 密钥，也不会产生模板、VM 或训练任务。

```bash
cd /mnt/qjh002/models/yzwliam/rl-prj/tinker-cookbook
.venv-seta/bin/python - <<'PY'
import json
from pathlib import Path
from tinker_cookbook.recipes.verifiers_rl.verifiers_env import load_vf_env
from verifiers.v1.utils.compile import resolve_runtime_config

args = json.loads(Path("../verifiers-agentenv/examples/qwen38-27B.json").read_text())
env = load_vf_env("verifiers-agentenv", args)
task = next(iter(env.taskset.load()))
runtime = resolve_runtime_config(env.config.agent.runtime, task)

print(type(env).__name__, type(env.taskset).__name__, type(task).__name__)
print(type(runtime).__name__, task.data.name, task.data.idx, task.scoring.mode)
print(runtime.image, task.data.upload_environment)
print(runtime.cpu, runtime.memory, runtime.disk, runtime.gpu, runtime.workdir)
print(runtime.allow, runtime.block, task.data.timeout.model_dump())
print(env.config.agent.harness.id, env.config.agent.max_turns)
PY
```

这也是实际排查的分界点。如果在这里看到的 `task.data.name`、`runtime.image` 或资源值就已出错，可以直接检查题库路径、任务过滤和配置优先级。如果这里正确，往后看模板查询、构建、建 VM、harness、评分这几个阶段，能少追很多无关日志。

<a id="part-10"></a>

## 10. 审阅这份插件时，哪些代码最值得逐行看

| 你要判断的问题 | 最直接的观察点 |
|---|---|
| 题库新增一个 Dockerfile，是否必须手工注册模板？ | 从 `taskset.py` 生成的 `file://` 跟到 `ensure_template`。只有当服务上没有可复用候选时才调用 `aenv build`。构建端本身需要可用。 |
| 只改测试会不会重建求解模板？ | 当前共享评分题的模板摘要只遍历 `environment/`。单独改普通 `tests/test_outputs.py` 不改变这个摘要，但下一次评分会读题包里的新测试。如果用 `tests/Dockerfile` 单独构建评分模板，则 `tests/` 属于该评分模板的构建上下文。 |
| 为什么模板 ready 了，训练还在等待？ | 后面还有建 VM、探测 workdir、harness 安装/启动和模型回调。`Ready AgentENV template` 的日志位置在 `ensure_template` 尾部；不等于第一条模型请求已发出。 |
| sandbox 创建成功、文件请求均为 200，却没有 reward？ | 先看 guest 程序是否已连回 interception、Harbor 是否走到 `run_verifier`，再看 `scoring_diagnostics.harbor` 和奖励文件。文件传输成功只覆盖其中一个步骤。 |
| 该去哪里调整 16 轮、单次回复 token 数或 SSH 回调？ | `agent.max_turns` 属于 Verifiers，`max_tokens` 由 Cookbook 注入采样配置，回调地址由 `interception.tunnel` 控制。这三项均不参与模板别名。 |
| 能否依赖这个插件验证下载的题库完整？ | 它检查构建所需的目录和若干文件，并对实际输入做哈希。它没有官方数据集逐文件清单。例如 004 的测试还要求原始树中的一个隐藏源文件在评分时存在。即便剩余部分足以构建镜像，缺失的种子文件也可能使正确解在评分时失败。 |

[模板就绪日志](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:352) · [采样设置](/mnt/qjh002/models/yzwliam/rl-prj/tinker-cookbook/tinker_cookbook/recipes/verifiers_rl/train.py:116) · [评分诊断](/mnt/qjh002/models/yzwliam/rl-prj/verifiers/verifiers/v1/tasksets/harbor/taskset.py:466) · [004 对隐藏源文件的断言](/mnt/qjh002/models/yzwliam/rl-prj/seta-repro/tasks/SETA_Synth/nl2bash__004/tests/test_outputs.py:113)

### 六项测试实际覆盖到哪里

我在 qjh002 的 `.venv-seta` 中执行了仓库自带的六项测试，结果为 `OK`。运行时出现了 Harbor/Pydantic 对测试夹具旧字段 `memory`、`storage` 的弃用提醒。下面区别对待代码已验证的行为与需要真实 provider 才能验证的行为。

| 用例 | 覆盖的接口或边界 |
|---|---|
| [发现插件与逐题环境](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/tests/test_plugin.py:39) | 真实使用 Verifiers 的加载器和配置合并器，确认 Dockerfile 题得到本地 URI、OCI 优先、独立 verifier 的 URI、资源值和题目过滤均正确。 |
| [registry 路径](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/tests/test_plugin.py:69) | 替换上游 `dataset_dir` 返回临时题库，验证省略本地路径时原生加载流程能接回插件。 |
| [Ubuntu 镜像改写的范围](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/tests/test_plugin.py:82) | 给 Debian Dockerfile 配置 Ubuntu 替换项，确认文件内容保持原样。 |
| [网络阶段切换](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/tests/test_plugin.py:92) | 用模拟的沙箱记录 `update_network` 的准确载荷，核对 agent 回调白名单和随后清空规则的行为。 |
| [并发与缓存失效](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/tests/test_plugin.py:111) | 用模拟服务同时请求五次，只产生一次构建；随后相同输入复用模板，更改 seed 文件或 CPU 会产生新模板。 |
| [别名竞争与认证异常](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/tests/test_plugin.py:155) | 模拟另一个 worker 抢先注册别名，验证采用对方结果；模拟查询 `401`，验证认证错误会直接传播。 |

六项测试使用临时目录或模拟的 provider；没有覆盖真实远端构建器、envd 的长时间字节流、线上网络策略的实际连通性或连续按 Ctrl+C 时服务端的最终回收。文中的真实配置示例来自只读解析，本次核对没有启动新沙箱或训练。服务器上的命令如下。

```bash
cd /mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv
../tinker-cookbook/.venv-seta/bin/python -m unittest discover -s tests -v
```

维护时要区分扩展 API 和版本相关的实现细节。`HarborTaskset`、`task.with_data`、custom `RuntimeBackend` 是 Verifiers 提供的扩展方式；插件也直接导入了上游 Harbor taskset 模块内部的 `parse_task`，并依赖 E2B 的私有 RPC 成员、AgentENV 模板响应里的 `builds` 和 `buildID`。升级 Verifiers 时优先看任务加载和配置合并，升级 E2B 时优先验证进程首事件、字节流和信号，升级 AgentENV 服务时优先验证模板状态与磁盘容量。这些检查都可以单独执行，先定位哪一层的契约发生了变化，再恢复多 GPU 训练。[Harbor 导入位置](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/taskset.py:7) · [RPC 绑定](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/runtime.py:247) · [模板响应解析](/mnt/qjh002/models/yzwliam/rl-prj/verifiers-agentenv/verifiers_agentenv/templates.py:111)
