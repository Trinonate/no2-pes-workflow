# NO2 PES Agent Skills

> 给 AI 编码代理读的项目上下文。人类用户请看 [`README.md`](README.md)。

## 0. 先读这里

- 项目根：`/mnt/d/no2_pes_new`（开发副本，部署路径可能不同）。
- Git 仓库：`git@github.com:Trinonate/no2-pes-workflow.git`，主分支 `main`。
- 不要提交 `runs/`、`data/`、`logs/`、`state/`、`config/stage2.csv`、WFU、缓存或 `.env`。
- 改完运行：

```bash
python3 -m compileall -q no2pes tests
python3 -m unittest discover -s tests -q
```

- 用户可见行为变化同步 `README.md`；内部契约变化同步本文件。

## 1. 当前架构

```text
stage1：只计算平衡点 eq
         目录 runs/stage1/eq

stage2：config/stage2.csv 自动由 config/lines.yaml 生成
         从已完成点中按归一化坐标找最近点，复制 WFU
         使用 LSF 池（workqueue + worker）并行
         目录 runs/stage2/r_<2位>_R_<2位>_th_<2位>
```

当前代码只包含 stage1 和 stage2 两个计算阶段，以及文件队列、LSF 池和坏点重算。

## 2. 文件职责

| 文件 | 责任 |
| --- | --- |
| `no2pes/cli.py` | CLI：check/generate/submit/plan/run/status/stop/clear/reset/retry/report/collect |
| `no2pes/config.py` | 默认配置、路径解析 |
| `no2pes/coordinates.py` | `Coord`、两位小数 `fmt_r/fmt_R/fmt_theta`、`coord_tag` |
| `no2pes/grid.py` | 生成 stage1 eq、stage2 点表、`TaskSpec`、两位小数冲突检测 |
| `no2pes/normalize.py` | min-max 归一化、CSV/JSON 表、`NeighborIndex` |
| `no2pes/scheduler.py` | stage1/stage2 调度、池、status、stop、clear、reset、retry |
| `no2pes/task.py` | 任务目录、task.json、DONE/FAILED、job.sh、purge/archive |
| `no2pes/worker.py` | 池 worker 执行单点 |
| `no2pes/point_runner.py` | 串行点执行器（stage1/手动） |
| `no2pes/workqueue.py` | 文件队列 |
| `no2pes/lsf.py` | bsub/bjobs/bkill 封装 |
| `no2pes/collect.py` | 能量汇总、manifest |
| `no2pes/report.py` | timing/status CSV |
| `no2pes/tables.py` | Molpro TAB 解析 |
| `tools/watch_stage2.py` | 独立 stage2 watchdog：轮询 status，池空时 stop/submit，日志、完成退出、手动退出 |
| `tools/recover_stage2.py` | 扫描所有失败点并记录；自动补录丢失记录；按 attempt 排序（终态在前、等待在后）重置并重算 |

## 3. 硬契约

### stage1

- 只有一个任务：`pid=eq`, `stage=eq`, `dir=runs/stage1/eq`。
- 必须先于 stage2 完成，并有 `no2.wfu`。
- 使用 `stage1` 锁和 `state/stop_stage1.flag`。

### stage2

- 输入 `config/stage2.csv`，由 `lines.yaml` 的 r×R×theta 自动生成。
- `R=0` 规范成 equilibrium theta。
- `min_bond` 过滤。
- task `stage=stage2`。
- PID/目录使用两位小数：
  - PID：`stage2_r2.10_R0.50_th90.00`
  - 目录：`runs/stage2/r_2.10_R_0.50_th_90.00`
- 两位小数导致目录冲突时 `build_stage2_specs` 直接 ValueError。

### 最近点

- 归一化范围：`eq + 所有 stage2 目标点`。
- 三轴各自 min-max 到 `[0,1]`。
- 使用 `NeighborIndex`，不遍历全部坐标。
- 使用数据集 min/max 线性缩放。
- 队列优先按目标点到 eq 的归一化距离排序，再从平衡点向外扩散。
- 每个点独立找最近 done 供体，不依赖固定父链。

### task.json / 状态

- `DONE` 非空 -> done
- `FAILED` 存在 -> failed
- `task.json.status == blocked` -> blocked
- 其他 -> pending
- 元数据必须用 `task.save_task` / `task.update_task` 原子写。

### 停止/队列

- `state/queue/` 是 stage2 文件队列。
- `state/stop.flag` 是 stage2 停止标志。
- stage1 使用 `state/stop_stage1.flag`。
- `lock_stage1` / `lock_stage2` 防止重复调度器。

## 4. 新 stage2 调度流程

```text
cli.generate stage2
 -> scheduler.generate_stage
    -> grid.ensure_stage2_file       # 从 lines.yaml 生成 stage2.csv
    -> grid.build_stage2_specs       # 两位小数 TaskSpec
    -> sync_tasks                    # task.json/point.inp/job.sh
    -> _write_normalized_stage2      # data/normalized_stage2.csv/json
```

```text
cli.submit/run stage2
 -> scheduler.run_stage2
    -> ensure stage2.csv
    -> 检查 runs/stage1/eq DONE + WFU
    -> 归一化 eq + stage2 specs
    -> lock_stage2
    -> _reset_queue
    -> loop:
         _process_notifications
         用 done 构建 NeighborIndex
         _enqueue_stage2_ready
           最近 donor_candidates 个 done
           按到 eq 的距离排序
           队列上限约 2 * concurrent_tasks
         _pool_health / _submit_pool
         worker.run_one
           复制 donor no2.wfu
           运行新 point.inp
           写 DONE/FAILED
```

失败点记录：

- `recover_stage2.py scan` 会把所有 active 失败点追加到 `data/failed_points.csv`：终态失败标记 `terminal`，未达上限等待重算的标记 `waiting`；记录文件或部分 task 文件丢失时可自动补录/重建。
- 调度器在 `_process_notifications` / no-alternative 路径调用 `_record_terminal_failure`，用 `failure_recorded` 防止重复记录。
- 列：`time_utc,pid,stage,attempt,max_attempts,r,R,theta,reason`。
- 文件不因 stop/submit/clear 清空；只有用户手动删除。
- 可以直接传给 `pesctl retry stage2 --file data/failed_points.csv`。

## 5. 坏点重算

命令：

```bash
./pesctl retry stage2 --file bad.csv
```

坏点 CSV 只有：

```csv
r,R,theta
2.30,0.25,87.0
```

处理：

1. `_load_bad_points` 读取坐标。
2. `_coord_folder_tag` 用两位小数匹配 stage2 spec。
3. `task.purge_point(keep=("task.json","point.inp"))` 删除所有输出。
4. 重写 `job.sh`。
5. 清空 attempt/parent/donors，设 pending。
6. 自动调用 `run_stage2(only_pids=...)`，只重算坏点。
7. 重新从其他 done 点找最近供体。

注意：

- 坏点匹配依赖两位小数目录名；同一目录冲突早就在生成阶段禁止。
- `retry` 默认自动提交；`--no-submit` 只清理。
- `--dry-run` 只显示匹配结果，不修改。

## 6. CLI

```text
check
generate stage1|stage2 [--points PATH]
submit stage1|stage2 [--cores N] [--poll N] [--foreground]
plan stage1|stage2 [--cores N]
run stage1|stage2 [--foreground]
status [stage1|stage2]
stop [stage1|stage2] [--now]
clear [stage1|stage2]
reset <pid|dir>
retry stage2 --file bad.csv [--dry-run] [--no-submit]
report
collect ...
```

后台日志：

```text
logs/submit_stage2_*.out/.err
logs/run_stage2_*.out/.err
logs/scheduler.log
```

## 7. 配置默认值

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
equilibrium: {r: 2.2, R: 0.5, theta: 90.0}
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
molpro: ...
```

`cores` 必须是 `pool_cores` 的整数倍。

## 8. status

- `status` 无参数：stage1/stage2 两行进度条。
- `status stage1`：只统计 `eq`。
- `status stage2`：只统计 `stage2`，并显示 pool 任务。
- 进度分子 = done + failed + blocked，分母 = active 任务数。
- 不读 cleared/interrupted marker；stop/续算/clear 不改变 total。
- scheduler PID 死了会显示 `status=stale alive=no`。
- stage2 显示 `queue: ready=N running=N` 和每个 pool 的运行任务。
- 不再显示 donor 列表，只显示 parent。

## 9. 测试地图

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_grid.py` | 两位小数坐标、stage1 eq、stage2.csv、目录冲突、min_bond |
| `tests/test_normalize.py` | min-max 归一化、NeighborIndex |
| `tests/test_task_worker.py` | task.json、DONE/FAILED、archive/purge、worker、日志失败 |
| `tests/test_collect.py` | stage1/stage2 汇总、CSV、manifest、dedup、mirror |
| `tests/test_scheduler_integration.py` | generate、stage1、stage2 池、status、bad retry |

运行：

```bash
python3 -m unittest discover -s tests -q
```

独立 watchdog（不属于项目调度器代码）：

```bash
python3 tools/watch_stage2.py --interval 120 --cores 128
python3 tools/watch_stage2.py --interval 120 --dry-run
```

失败点恢复脚本（按 attempt 从多到少，终态在前、等待在后；默认自动发现当前失败点）：

```bash
python3 tools/recover_stage2.py scan
python3 tools/recover_stage2.py recalc --dry-run
python3 tools/recover_stage2.py recalc --cores 128
```

`idle_timeout=0` 表示 worker 不因空闲退出。日志 `logs/watch_stage2.log`；完成/终态失败自动退出；`state/watch_stage2.stop` 或 SIGTERM 手动退出。手动 `pesctl stop` 后 watchdog 不重启；watchdog 自己重启时 stop -> clear -> submit。

## 10. 已知边界

- 只支持 LSF。
- 无打包，依赖项目根目录。
- stage2 最近点基于 min-max 归一化；如果某个轴所有点相同，该轴归一化为 0。
- 两位小数目录可能合并不同坐标，已在生成时禁止。
- `retry` 按两位小数标签匹配，不支持更细坐标区分。
- `template.in` 必须恰好各有一行 `roo=`、`R=`、`theta=`。
- 日志写失败不会崩调度器，但磁盘满仍会导致任务文件写失败；需要先清理 archive/tmp 或扩大配额。
- 所有 WFU 默认保留；磁盘配额不足时应扩容、减少 stage2 点数或迁移旧结果，不要自动删除 WFU。
