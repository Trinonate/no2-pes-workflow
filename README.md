# NO2 势能面计算工作流

本项目用于在 LSF + Molpro 环境计算 NO2 的 Jacobi 坐标势能面。

当前结构已经简化：

```text
stage1：只计算平衡构型 eq
stage2：根据 lines.yaml 自动生成点表，从平衡点向外找最近已完成点，
        复制其 no2.wfu，并用 LSF 池并行计算
```

当前只保留这两个计算阶段。

---

## 1. 坐标和阶段

```text
r     = O-O 键长，Å
R     = N 到 O2 质心的距离，Å
theta = N 的偏角，degree
```

- `stage1`：只算平衡构型，目录 `runs/stage1/eq`。
- `stage2`：读取 `config/stage2.csv`，目录 `runs/stage2/...`。

`config/stage2.csv` 由 `lines.yaml` 自动生成，不需要手写。

---

## 2. 目录

```text
no2_pes/
├── pesctl
├── template.in
├── config/
│   ├── project.yaml
│   ├── lines.yaml
│   ├── stage2.csv                 # 自动生成
│   └── stage2_bad_points.example.csv
├── tools/
│   ├── collect.py
│   ├── recover_stage2.py
│   └── watch_stage2.py
├── no2pes/
│   ├── cli.py
│   ├── scheduler.py
│   ├── grid.py
│   ├── normalize.py
│   ├── task.py
│   ├── worker.py
│   ├── point_runner.py
│   ├── workqueue.py
│   ├── lsf.py
│   ├── collect.py
│   ├── report.py
│   └── tables.py
└── runs/
    ├── stage1/eq/
    └── stage2/r_2.20_R_0.50_th_90.00/
```

任务目录里的坐标统一保留 **2 位小数**。  
如果两个不同坐标四舍五入后得到同一个目录名，生成任务时会直接报错。

---

## 3. 环境检查

```bash
module load molpro
module load lsf
cd /share/home/yourname/no2_pes
chmod +x pesctl
./pesctl check
```

`check` 应输出：

```text
check: ok
```

如果提示 `molpro`、`bsub`、`bjobs`、`bkill` 找不到，先加载模块或检查 `PATH`。

依赖：

```bash
python3 -m pip install -r requirements.txt
```

---

## 4. 新 stage1：只计算平衡点

编辑 `config/lines.yaml` 中的平衡点（`project.yaml` 中的 equilibrium 作为后备）：

```yaml
equilibrium:
  r: 2.2
  R: 0.5
  theta: 90.0
```

生成并提交：

```bash
./pesctl generate stage1
./pesctl submit stage1
```

`stage1` 只会创建并计算一个任务：

```text
runs/stage1/eq
```

查看：

```bash
./pesctl status stage1
```

完成后应看到：

```text
runs/stage1/eq/DONE
runs/stage1/eq/no2.wfu
```

---

## 5. 新 stage2：从平衡点向外传播

### 5.1 编辑 lines.yaml

`config/lines.yaml` 仍然定义 r/R/theta 扫描值：

```yaml
equilibrium:
  r: 2.2
  R: 0.5
  theta: 90.0

r: [0.8, 1.0, 1.2, 2.0, 2.2, 3.0]
R: [0.0, 0.1, 0.3, 0.5, 1.0, 2.0]
theta: [0.0, 15.0, 45.0, 75.0, 90.0]
```

`generate stage2` 会自动生成：

```text
config/stage2.csv
```

格式：

```csv
r,R,theta
0.8,0.45,90.0
...
```

生成时会：

- 做笛卡尔积；
- `R=0` 时把 theta 规范成平衡点角度；
- 去重；
- 排除任意键长 `< min_bond` 的点。

### 5.2 生成和提交

```bash
./pesctl generate stage2
./pesctl submit stage2 --cores 128
```

`submit stage2` 要求 `stage1/eq` 已经完成，并且存在 `no2.wfu`。

### 5.3 调度逻辑

stage2 不使用固定传播链，而是每个 pending 点：

1. 在所有已完成点中找最近点；
2. 使用归一化坐标距离：
   - r、R、theta 分别线性缩放到 `[0,1]`；
   - 使用数据集 min/max 线性缩放，不做按比例缩放；
3. 选择最近的若干供体；
4. 复制供体的 `no2.wfu`；
5. 用 LSF 池并行计算；
6. 完成后该点加入已完成集合，供后面的点使用。

队列优先选择离平衡点近的点，因此会从平衡位置向外扩散。  
每个点都独立找最近供体，不依赖固定父链，所以单个坏点不会堵住后面一整条链。

### 5.4 查看进度

```bash
./pesctl status
./pesctl status stage2
```

stage2 会显示：

- 总进度条；
- 每个 pool 的 jobid 和状态；
- 每个 pool 正在运行的任务名、提交时间、最近供体。

---

## 6. 坏点快速重算

坏点 CSV 只保留坐标：

```csv
r,R,theta
2.30,0.25,87.0
1.90,5.00,15.0
```

可以复制示例：

```bash
cp config/stage2_bad_points.example.csv config/stage2_bad_points.csv
vi config/stage2_bad_points.csv
```

如果 stage2 正在运行，先停止：

```bash
./pesctl stop stage2 --now
```

先预演：

```bash
./pesctl retry stage2 --file config/stage2_bad_points.csv --dry-run
```

正式清理并自动提交：

```bash
./pesctl retry stage2 --file config/stage2_bad_points.csv
```

它会：

- 按 2 位小数坐标匹配 stage2 任务；
- 删除该点的 `DONE`、`FAILED`、`no2.wfu`、`2ap.tab`、`2app.tab`、`job.out`、`job.err`、`timing.json`、`tmp/`、`archive/` 和失败残留；
- 保留 `task.json`、`point.inp`；
- 重新写 `job.sh`；
- 从其他已完成点重新选择最近供体；
- 自动调用 stage2 池调度，只重算这些坏点。

只清理、不自动提交：

```bash
./pesctl retry stage2 --file bad.csv --no-submit
./pesctl submit stage2 --cores 128
```

单个点也可以：

```bash
./pesctl reset <pid>
./pesctl reset runs/stage2/r_2.20_R_0.50_th_90.00
```

---

## 6.1 扫描并重算终态失败点

新增脚本：

```text
tools/recover_stage2.py
```

### 扫描失败任务

```bash
python3 tools/recover_stage2.py scan
```

它会扫描 stage2 任务目录，把所有 active 且处于失败状态的点追加到
`data/failed_points.csv`，包括：

- `attempt >= max_attempts` 的终态失败；
- `attempt < max_attempts`、仍在等待自动重算的失败点。

记录时会在输出中标出 `attempt=x/max` 以及 `terminal` / `waiting`。
如果 `data/failed_points.csv` 被误删或缺少记录，`scan` 会重新补录；
即使部分 `task.json` 丢失，也会根据 `FAILED` 记录和坐标重建任务信息。

### 按 failed_points.csv 重算

先预演：

```bash
python3 tools/recover_stage2.py recalc --dry-run
```

正式执行：

```bash
python3 tools/recover_stage2.py recalc --cores 128
```

处理逻辑：

- 读取 `data/failed_points.csv`；未显式指定 `--file` 时，还会自动发现
  当前所有失败任务，避免记录文件丢失导致漏掉 failed 点；
- 按坐标匹配 stage2 任务，跳过已经 `DONE` 的点，除非加 `--force`；
- 按重算次数（`attempt`）从多到少排序；已达到 `max_attempts` 的
  `terminal` 失败排在前面，未达到上限的 `waiting` 失败排在后面；
- 同一优先级内再按点到平衡点的归一化距离由近到远排序；
- 对每个点：
  - 删除该点旧的输出：`no2.wfu`、TAB、日志、timing、tmp、archive、DONE/FAILED；
  - 保留 `task.json` 和 `point.inp`；
  - 重新写 `job.sh`；
  - 从其他已完成且仍有 `no2.wfu` 的点中找最近供体；
  - 把供体写入 `task.json` 的 `parent` / `donors`；
  - 重置 `attempt`、`status=pending` 等字段；
- 自动启动 stage2 池，只提交这些点。

只清理重置、不自动提交：

```bash
python3 tools/recover_stage2.py recalc --no-submit
./pesctl submit stage2 --cores 128
```

---

## 7. 失败点记录

只有达到 `max_attempts` 的终态失败任务才会追加写入：

```text
data/failed_points.csv
```

格式：

```csv
time_utc,pid,stage,attempt,max_attempts,r,R,theta,reason
```

例如：

```csv
2026-12-12T03:00:00+00:00,stage2_r2.30_R0.25_th87.00,stage2,2,2,2.3000000000,0.2500000000,87.0000000000,molpro exited with 1
```

行为：

- 只在失败时追加，不会覆盖；
- 调度器重启、`pesctl clear`、重新 `submit` 都不会清空它；
- 只有用户手动删除才会消失；
- 可以直接作为坏点文件使用：

```bash
./pesctl retry stage2 --file data/failed_points.csv --dry-run
```

临时失败（还有机会自动重算的）不会写入该文件。  
终态失败点如果之后通过 retry 重算成功，历史记录仍会保留；重算前建议先 `--dry-run` 检查。

---

## 8. 停止、续算和清理

```bash
./pesctl stop stage2          # 优雅停止
./pesctl stop stage2 --now    # 立即 bkill
./pesctl submit stage2 --cores 128
```

`DONE` 任务不会重算。

查看状态：

```bash
./pesctl status
./pesctl status stage1
./pesctl status stage2
```

清除调度状态和日志（不删除计算结果）：

```bash
./pesctl clear stage2
```

### 8.1 自动监控脚本

如果不想一直手动查看状态，可以运行独立 watchdog：

```bash
python3 tools/watch_stage2.py --interval 120 --cores 128
```

它不会修改项目代码，也不会删除 WFU。每隔 `interval` 秒检查一次：

- `status stage2` 是否还正常；
- 调度器 PID 是否存活；
- queue ready/running 是否为空；
- 是否还有 pending；
- 是否已经全部完成。

如果 stage2 池空但还有 pending，它会执行：

```bash
./pesctl stop stage2 --now
./pesctl submit stage2 --cores <原本的核数>
```

核数优先使用 `--cores`；没有传时从当前 `state/scheduler_stage2.json` 的 `cores` 读取，再退回 `config/project.yaml` 的 `cores`。

日志：

```text
logs/watch_stage2.log
```

手动停止必须通过 `./pesctl stop stage2` / `stop --now`；watchdog 检测到 `stop=yes` 且不是它自己发起的 stop，会记录后自动退出，不再重启。  
watchdog 自己重启时会执行 `stop --now`，确认旧池停止后执行 `clear stage2` 清理旧调度日志/状态，再 `submit`。

- 正常检查记录 `OK ...`；
- 异常记录 `ERROR reason=...` 和重启时间；
- 每次重启记录 `RESTART ... cores=...`；
- 计算完成时记录 `COMPLETE` 并自动退出；
- 出现终态失败时记录 `ERROR terminal failures` 并退出，不会反复重启；
- 用户可 `Ctrl-C` / `kill <watchdog_pid>` 退出；
- 也可以手动创建：

```bash
touch state/watch_stage2.stop
```

建议先试运行：

```bash
python3 tools/watch_stage2.py --interval 120 --dry-run
```

长时间运行建议放在 `tmux` 或 `nohup` 下。watchdog 自己也有 `flock`，不会重复启动。

---

## 9. 汇总能量

```bash
./pesctl collect --format csv
./pesctl collect --format csv --stages stage1
./pesctl collect --format csv --stages stage2
./pesctl collect --format csv --stages all
```

默认输出：

```text
data/pes_energies.csv
data/calculated_points.csv
data/collect_report.txt
```

常用参数：

```bash
./pesctl collect --format csv --unit ev --header
./pesctl collect --format text --header
./pesctl collect --format csv --mirror-theta
./pesctl collect --format csv --fill-nan
./pesctl collect --format csv --dedup stage
```

---

## 10. 配置

`config/project.yaml` 主要字段：

```yaml
template: template.in
stage2: config/stage2.csv
stage2_bad_points: config/stage2_bad_points.csv

queue: mpi
pool_cores: 64
tasks_per_64_cores: 6
task_cores: 8

job_queue: serial
job_cores: 8
cores: 64

runs_dir: runs
data_dir: data
state_dir: state
logs_dir: logs

theta_range: [0.0, 90.0]
min_bond: 0.6
equilibrium:
  r: 2.2
  R: 0.5
  theta: 90.0

donor_candidates: 3
max_attempts: 2
fresh_fallback: false

poll: 15
idle_poll: 10
idle_timeout: 0
stale_running_hours: 2
cleanup_tmp: true
archive_wfu: false
archive_tmp: false

molpro:
  command: molpro
  args:
    - -n
    - "{task_cores}"
    - -s
    - -W
    - ./
    - -d
    - tmp/
    - --no-xml-output
```

- `--cores` 必须是 `pool_cores` 的整数倍。
- `stage2` 池并行，`stage1` 单点使用 `job_queue`。
- `min_bond` 过滤 stage2 点。
- `archive_wfu` / `archive_tmp` 默认 false，重试和 reset 时删除旧 WFU/tmp，避免配额膨胀。

---

## 11. 磁盘配额

配额被吃掉的主要原因：

- 每个 stage2 任务都保留一个 `no2.wfu`，这是最大头；
- 反复重试/reset 可能在 `archive/attempt_*` 里保留旧 WFU/tmp；
- 失败或中断留下 `tmp/`、`*.wfu.failed`、`point.out_*`；
- 旧版本或旧项目目录里的 WFU/TAB 仍占空间。

可以先估算：

```bash
du -sh runs/stage2
find runs/stage2 -name no2.wfu | wc -l
du -sh runs/stage2/*/no2.wfu 2>/dev/null | sort -h | tail
find runs -type d -name archive -prune -exec du -sh {} + 2>/dev/null
find runs -type d -name tmp -prune -exec du -sh {} + 2>/dev/null
```

如果 `no2.wfu` 本身已经超过配额，任何代码都无法凭空消除它：需要减少点数、扩大配额，或把旧结果迁移到别处。

如果出现：

```text
OSError: [Errno 122] Disk quota exceeded
```

先释放空间：

```bash
du -sh runs state logs data
find runs -path '*/archive/attempt_*' -name 'no2.wfu' -delete
find runs -type d -name tmp -prune -exec rm -rf {} +
find runs -name '*.wfu.failed' -delete
find runs -name 'point.out_*' -delete
find runs -name 'point.out.*' -delete
```

不要删除仍要用于后续 nearest 供体的 active `DONE` 任务里的 `no2.wfu`。

清理后：

```bash
./pesctl stop stage2 --now
bjobs
./pesctl submit stage2 --cores 128
```

---

## 12. 常见问题

### `stage2 points file not found`

```bash
./pesctl generate stage2
```

### `stage1 equilibrium is not done`

```bash
./pesctl status stage1
./pesctl submit stage1
```

### 两位小数目录冲突

如果两个不同坐标四舍五入后得到同一个目录名，`generate stage2` 会报错。  
请调整输入点，避免坐标在 0.01 精度内重合。

### `scheduler is running`

```bash
./pesctl status
./pesctl stop stage2
```

确认没有旧进程后再提交。

### 调度池一段时间后不再提交任务

先看 `status stage2` 的这几行：

```text
scheduler[stage2]: status=... alive=... pools=... stop=...
queue: ready=... running=...
pools:
  pool 1 jobid=... state=... running=...
```

根据组合判断：

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| `alive=no` | 后台调度器退出 | 看 `logs/submit_stage2_*.err`，清理后重新 submit |
| `stop=yes` | 收到过 stop 请求 | `./pesctl submit stage2 --cores 128` 会清 stop 标志 |
| `state=UNKNOWN` | `bjobs` 返回异常，调度器可能误判池仍存活 | `bjobs -w` 检查，必要时 `bkill` 后重新 submit |
| `state=RUN running=0` 且 `queue ready=0` | worker 空闲/已 idle timeout，或调度器没有继续入队 | 看 `state/pools/*/pool_*.err` 和 `logs/scheduler.log` |
| `queue ready>0 running=0` | 池没有 worker 领任务 | 看池作业 `pool_*.err`、`bjobs` 和 `state/queue/ready` |
| `queue running>0` 但 done 不涨 | Molpro 卡住或运行时间过长 | 看对应任务 `job.out/job.err`、`bjobs`、`timing.json` |

常用命令：

```bash
./pesctl status stage2
tail -n 200 logs/scheduler.log
ls -t logs/submit_stage2_*.err | head -1
tail -n 120 "$(ls -t logs/submit_stage2_*.err | head -1)"
bjobs -w
find state/queue/ready -name '*.task.json' | wc -l
find state/queue/running -name '*.task.json' | wc -l
ls state/pools
grep -R "idle timeout" state/pools/*/pool_*.err 2>/dev/null
```

如果 `queue: ready=0 running=0`，说明调度器还活着，但队列已经空了，需要检查最近点的归一化表、供体、池日志和 `state/queue`。

恢复时先清理旧调度和池：

```bash
./pesctl stop stage2 --now
bjobs
./pesctl submit stage2 --cores 128
```

如果 `bjobs` 里还有旧池，先 `bkill <jobid>`，否则 `submit` 会认为旧池仍在运行。

### 配额满

见第 10 节。

---

## 13. 测试

```bash
python3 -m compileall -q no2pes tests
python3 -m unittest discover -s tests -q
```

当前测试覆盖：

- 两位小数坐标和目录；
- stage1 只有 eq；
- stage2.csv 自动生成和 min_bond；
- 归一化最近点；
- stage2 池调度；
- 坏点清理和重算；
- collect 和 status；
- 自动存储清理。

二次开发请看 [`skills.md`](skills.md)。
