# Verifiers AgentENV

`verifiers-agentenv` 是一个 Harbor taskset 和 Verifiers custom runtime。Tinker Cookbook 用
`vf_env_id=verifiers-agentenv` 加载它。仓库只提供沙箱和环境来源，训练与奖励使用原生 Cookbook 和 Harbor。

## 安装

在 qjh000 上，从 Cookbook 目录创建 Python 3.12 客户端环境。先安装共享盘上的
Verifiers，并启用 Harbor 支持，再安装 Cookbook 和 AgentENV 插件。

```bash
cd /mnt/qjh002/models/yzwliam/rl-prj/tinker-cookbook
~/.local/bin/uv venv --python 3.12 .venv-seta
source .venv-seta/bin/activate

~/.local/bin/uv pip install --default-index https://mirrors.aliyun.com/pypi/simple \
  '../verifiers[harbor]'
~/.local/bin/uv pip install --default-index https://mirrors.aliyun.com/pypi/simple \
  --torch-backend cpu -e '.[verifiers]' ../verifiers-agentenv
```

已有客户端环境时，直接激活它并执行上面的安装命令。首次从 Dockerfile 构建模板还需要
配套的 `aenv` 和 `aenv-buildctl`，qjh000 示例配置使用共享盘上的这两个程序。

## SetA 训练

以下配置适用于共享挂载上的 SetA 本地任务。将 `local_tasks_dir` 指向包含 Harbor 题目的目录。
插件递归发现 `task.toml`。需要筛题时可在 `taskset` 增加 `"tasks": ["nl2bash__004"]`。
也可省略 `local_tasks_dir`，使用原生 Harbor 的 `dataset` 和 registry 配置。
运行 rollout 的客户端或 worker 必须能读取同一绝对路径。

可直接使用仓库中的 [qjh000 训练配置](examples/qjh000.json)。当前示例目录有三道原题。只检查题库加载可运行：

```bash
python -c 'import json; from pathlib import Path; from tinker_cookbook.recipes.verifiers_rl.verifiers_env import load_vf_env; env = load_vf_env("verifiers-agentenv", json.loads(Path("../verifiers-agentenv/examples/qjh000.json").read_text())); print(*(t.data.name for t in env.taskset.load()), sep="\n")'
```

在 qjh000 上，现有 SSH 专用配置建立正向隧道。
若主连接还未启动，执行第一行。第二条命令在独立终端维持反向隧道，Ctrl-C 关闭。

```bash
ssh -F ~/.ssh/agentenv-sap3.conf -O check sap3-agentenv || ssh -F ~/.ssh/agentenv-sap3.conf -fNT sap3-agentenv
ssh -F /dev/null -NT -o ExitOnForwardFailure=yes -o IdentitiesOnly=yes -o ServerAliveInterval=20 \
  -i ~/.ssh/agentenv_sap3_ed25519 -p 15013 \
  -R 192.168.200.15:28303:127.0.0.1:28301 yzw@117.74.64.224
```

sap3 的 sshd 实测会将 28303 绑定到所有接口。它转发到 Verifiers 的回调服务。
AgentENV 健康检查为 `curl -i http://127.0.0.1:28300/health`。
训练期间可在 VM 内访问 `http://192.168.200.15:28303/vf/health`。

在 Qwen3 tokenizer 已经可由模型名加载、Miles Gateway 和 Cookbook 客户端已配置好的同一个环境中运行：

```bash
export E2B_API_KEY="$(cat ~/aenv-key)"
export TINKER_BASE_URL=http://127.0.0.1:26917
python -m tinker_cookbook.recipes.verifiers_rl.train \
  model_name=Qwen/Qwen3-8B renderer_name=qwen3_disable_thinking \
  vf_env_id=verifiers-agentenv vf_env_args="$(cat ../verifiers-agentenv/examples/qjh000.json)" \
  groups_per_batch=1 group_size=4 lora_rank=16 eval_every=0 \
  chat_template_kwargs='{"enable_thinking":false}'
```

## 模板与任务语义

- 普通单容器题优先采用题目声明的 OCI 镜像。只有 Dockerfile 时，从完整的 `environment/` 构建。显式的独立评分镜像或 `tests/Dockerfile` 用于独立评分 VM。原生 Harbor 负责指令、测试注入、评分和奖励读取。
- 模板别名取决于构建输入、CPU、内存和启动选项。原始文件、权限或符号链接目标发生变化会得到新别名。OCI 标签与 Dockerfile 的 `FROM` 如需精确复现，应固定 digest。
- 每条 rollout 创建新 VM。默认继承模板的工作目录；显式 Harbor 工作目录优先。默认保留镜像启动约定；`terminal_only=true` 适用于这些交互式 Bash 题，显式禁用构建快照时的应用启动命令。
- CPU 与内存传给模板构建器。warm VM 继承模板磁盘，插件检查容量是否满足任务要求。GPU、Compose 服务以及 AgentENV 无法表达的网络规则会报错。当前支持的题目格式为所安装的 Verifiers 能解析的单步 Harbor 任务。
- 程序默认使用原始 Dockerfile。需要复用现场的 Ubuntu 24.04 下载镜像时，可选设 `ubuntu_image` 和 `ubuntu_apt_mirror`。这些设置只作用于临时构建副本，并参与缓存标识。
- 插件不转换多轮模型轨迹。Cookbook 使用所安装版本的 Verifiers 轨迹转换逻辑。

运行回归测试：

```bash
python -m unittest discover -s ../verifiers-agentenv/tests -v
```
