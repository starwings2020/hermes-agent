# 2026-04-27 execute_code 本地子进程 OOM 事故复盘

## 一句话结论

Hermes 的本地 `execute_code` 路径在事故前**没有任何子进程内存上限**。一旦脚本在本机 Python 里把大文本/大对象整块读进内存，内存会直接顶到宿主机，最后不是脚本自己失败，而是 **`hermes-gateway.service` 被内核 OOM killer 直接杀掉**。

这次已做的止血是：给本地 `execute_code` 子进程加默认 **512MB** 地址空间上限，可通过 `code_execution.max_memory_mb` 调整，设为 `0` 可关闭。

---

## 事故概览

- **事故时间**：2026-04-27 10:31:00（内核日志时间）
- **影响对象**：`hermes-gateway.service`
- **影响范围**：当前 Hermes 会话中断；网关进程被系统杀死，需要重启恢复
- **触发面**：本地 `execute_code` 路径（UDS / `subprocess.Popen` 子进程）

---

## 已确认事实

### 1）内核已明确记录 OOM kill

来自 `journalctl -k`：

```text
Apr 27 10:31:00 hep kernel: oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=packagekit.service,mems_allowed=0,global_oom,task_memcg=/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service,task=python,pid=3071947,uid=1000
Apr 27 10:31:00 hep kernel: Out of memory: Killed process 3071947 (python) total-vm:12232484kB, anon-rss:10633964kB, file-rss:1844kB, shmem-rss:0kB, UID:1000 pgtables:20948kB oom_score_adj:0
```

关键信息：
- 被杀的是 `hermes-gateway.service` 里的 `python`
- 进程被杀时匿名 RSS 约 **10.1GB**
- 这是宿主机级 OOM，不是普通 Python `MemoryError`

### 2）事故前代码确实没有本地内存闸门

事故前 `tools/code_execution_tool.py` 的本地执行路径里：

- 本地 `execute_code()` 读取 `timeout` / `max_tool_calls`
- 但 `subprocess.Popen(... preexec_fn=...)` 只做了 `os.setsid`
- **没有 `resource.setrlimit()`，没有 `RLIMIT_AS`，没有本地脚本内存上限**

也就是说：
- 超时能拦住跑太久
- 工具调用数能拦住 RPC 乱调
- **但脚本自己在 Python 里吃爆内存，没人拦**

### 3）相关文档目标本身体量不小

本机实测：

```python
{
  'exists': True,
  'bytes': 268616,
  'lines': 5508,
  'chars': 175385,
}
```

对象文件：
`/home/joviji/.openclaw/workspace/openmoss/docs/novel-factory/review-correction-notes.md`

这份文件本身不算“系统级超大文件”，但它已经足够大，若配合：
- `execute_code` 中整文件读入
- 再做多份拷贝 / 正则扫描 / 大列表聚合 / 全量上下文拼接
- 或叠加其它仓库文件一起吃进内存

就很容易把 Python 子进程推高。

---

## 高置信判断（但不是 100% 已证实）

### 疑似触发链

高置信推断是：

1. 会话里在处理 `review-correction-notes.md` 这类长文档审查/抽样任务
2. 模型选择了 `execute_code` 做本地 Python 处理
3. 子进程在没有内存限制的情况下读入过多文本/中间对象
4. 内存不断膨胀
5. 最终不是脚本抛 `MemoryError`，而是整个 `hermes-gateway.service` 被内核直接 OOM kill

### 为什么这里只写“高置信”

因为当前能稳定取到的是：
- 内核 OOM 记录
- 当时相关工作目标确实长期围绕 `review-correction-notes.md`
- 事故前代码确实缺内存闸门

但**没拿到 10:31 当刻那一个子脚本的完整 payload / stdout / heap 画像**，所以我不把“就是它、就是哪一行代码”包装成已证实结论。

---

## 根因

### 直接根因

`execute_code` 本地子进程没有内存上限。

### 结构性根因

Hermes 当前对 `execute_code` 的防护偏向：
- 时间
- 工具调用次数
- 输出大小

但缺一块最关键的宿主机保护：
- **子进程内存预算**

这导致 `execute_code` 一旦被用来做“本地 Python 扫长文 / 聚合大文本 / 构造大中间对象”，风险不是单次脚本失败，而是直接把整个 gateway 带走。

---

## 本次止血改动

### 代码改动

1. `tools/code_execution_tool.py`
   - 新增 `DEFAULT_MAX_MEMORY_MB = 512`
   - 新增 `_memory_limit_bytes_from_config(cfg)`
   - 新增 `_build_child_preexec_fn(memory_limit_bytes)`
   - 本地 `execute_code()` 在 `subprocess.Popen()` 前读取 `code_execution.max_memory_mb`
   - 用 `resource.setrlimit(resource.RLIMIT_AS, ...)` 给本地子进程加地址空间上限
   - `MemoryError` 失败时，自动追加退路提示：改用 `read_file()/search_files()` 分块处理
   - `execute_code` schema 描述新增大文件警告，提前劝退“一次性整文件吞进 Python 内存”的读法

2. `cli.py`
   - 默认配置新增：

```yaml
code_execution:
  timeout: 300
  max_tool_calls: 50
  max_memory_mb: 512
```

### 行为变化

- **默认**：本地 `execute_code` 子进程最多 512MB 地址空间
- **可调**：用户可在配置里改大 / 改小
- **可禁用**：设 `max_memory_mb: 0`
- **适用范围**：
  - 本地路径：`RLIMIT_AS` 地址空间上限
  - 远端 env-backed 路径：在脚本启动命令前追加 `ulimit -v`（同样读取 `code_execution.max_memory_mb`）
  - 两条路径的 `MemoryError` / 内存失败返回都会追加分块处理退路提示

---

## 回归验证

### 新增测试

`tests/tools/test_code_execution.py`

新增 `TestMemoryLimitHelpers`：
- 缺省配置会落到默认 512MB
- `max_memory_mb: 0` 会关闭限制
- 非法值不会炸调用
- `preexec_fn` 会对本地子进程施加 `RLIMIT_AS`

新增大文件 / `MemoryError` 退路测试：
- schema 描述会明确提示大文件优先 `read_file` / `search_files`
- `MemoryError` 返回会带分块处理提示

### 已跑回归

命令：

```bash
python -m pytest tests/tools/test_code_execution.py tests/tools/test_code_execution_modes.py -q
```

结果：

```text
107 passed in 38.83s
```

### 真机烟雾验证

统一验证方法：
- 用同一段脚本申请 `200MB bytearray`
- 对同一 backend 分别跑两次：
  - `max_memory_mb: 0`
  - `max_memory_mb: 64`

#### 本地路径

- `max_memory_mb: 64` 时，子脚本直接返回 `MemoryError`
- 宿主机没有再被 OOM killer 抬走

这说明新的本地内存闸门已经先把风险拦在脚本进程内。

#### Docker backend（已实测通过）

- `max_memory_mb: 0`：成功分配 `209715200` 字节
- `max_memory_mb: 64`：返回 `MemoryError`，并附带 `read_file()/search_files()` 分块提示

这说明远端 `ulimit -v` 在 Docker 路径上已实际生效，不是纸面改动。

#### SSH backend（已实测通过）

验证目标：`localhost` / 用户 `joviji`

- `max_memory_mb: 0`：成功分配 `209715200` 字节
- `max_memory_mb: 64`：返回 `MemoryError`，并附带 `read_file()/search_files()` 分块提示

这说明远端 `ulimit -v` 在 SSH 路径上也已实际生效。

#### Modal / Daytona（本机当前未完成实测）

这轮没法给出真烟雾结论，原因不是代码先挂，而是当前环境缺凭据：

- Modal：`modal config show` 中 `token_id/token_secret` 为 `null`，直连 backend 初始化时报 `no direct Modal credentials/config was found`
- Daytona：SDK 直接报 `DaytonaAuthenticationError: API key or JWT token is required`

所以这两个 backend 当前只能记为**环境阻塞**，不是“已验证通过”。

### 配套修复：避免 `_load_config()` 懒导入时把 backend 偷偷改回本地

在做远端烟雾时还暴露出一个次级问题：

- `tools/code_execution_tool.py::_load_config()` 之前通过 `from cli import CLI_CONFIG` 取配置
- 但 `cli.py` 模块导入时会立即执行 `load_cli_config()`
- `load_cli_config()` 又会把 `terminal.*` 桥接回环境变量，导致 ad-hoc 脚本里先设好的 `TERMINAL_ENV=docker/ssh/...` 可能被配置里的默认值重新覆盖成 `local`

这次一起修了：

- 若 `cli` 已在当前进程里加载，直接复用现成 `CLI_CONFIG`
- 若 `cli` 尚未加载，则改为直接读 `hermes_cli.config.load_config()`
- **不再为了拿 `code_execution` 配置主动 import `cli.py`**

实测修复后：

```text
before import: docker
after import: docker
```

说明 `tools.code_execution_tool` 的懒导入不会再把当前 smoke/backend 上下文悄悄打回本地。

---

## 还没覆盖的残留风险

### 1）远端 execute_code 现在有第一层闸门，但仍是 best-effort

这次远端 env-backed 路径已经补了 `ulimit -v`，会随 `code_execution.max_memory_mb` 一起下发。

但它和本地 `RLIMIT_AS` 还是有差别：
- 依赖远端 shell / backend 对 `ulimit` 的支持与执行方式
- 不能替代 Docker / Modal / SSH 宿主环境自己的 cgroup / 容器级资源治理
- 某些后端若底层直接把进程杀掉，返回形态可能仍是非 `MemoryError` 型

### 2）512MB 是止血值，不是“万能正确值”

它适合当前 `execute_code` 的定位：
- 小脚本
- 工具编排
- 文本处理
- 结果过滤

但如果有人真拿它做：
- pandas 大表
- 大量 embedding / tokenizer 中间对象
- 一次性读很多大文件

会提前撞上 `MemoryError`。这对宿主机是好事，但对具体任务可能需要调参。

### 3）模型仍可能选择不经济的读法

即使有内存帽，模型仍可能写出：
- `open(...).read()` 整文件吞入
- 一次把多份长文全塞列表
- 多轮字符串拼接 / 重复副本

所以内存帽是止血，不是替代更好的工具选择。

---

## 后续建议

### 已完成的补强

1. 在 `execute_code` schema 描述里明确提示：
   - 大文件优先 `read_file` / `search_files`
   - 不要把整仓大文本一次性读进 Python 内存

2. 给 `MemoryError` 返回补了明确退路：
   - 告诉模型改回 `read_file/search_files` 分块处理

### P1

3. 若后续要补齐云端验证，需要先把 Modal / Daytona 凭据配实，再各跑一轮同样的 `0MB/64MB` A/B 烟雾
4. 视需要再叠加 backend 级资源治理（如 cgroup / 容器 memory limit），别只靠 shell 级 `ulimit`

---

## 最终结论

这次不是“某个脚本刚好写得差”，而是 **Hermes 本地 execute_code 缺少资源隔离**。

之前的实现默认相信脚本会自觉省内存；现实里只要模型在长文任务上走偏一次，就可能直接把 gateway 一起拖死。

现在这版修复把最危险的口子先堵上了：
- **宿主机先活**
- 脚本不行就让脚本先死
- 不再让整个 Hermes 因为一次本地 Python 大内存操作被 OOM killer 抬走
