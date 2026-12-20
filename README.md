# 解套做T系统（反T · T杀解套系统）

一套面向被套 A 股持仓的「反T」辅助系统：**破五下跌环境里，等反抽到位先减一档，回落有价差再等量接回**。不新增资金、不设止损线，学员只填一个加权持仓成本。

> 线上入口：`https://saidao.yanming.site/jietuo/`
> 本仓库为私有仓库，存放系统源码；学员数据、推送 Token、行情 Key 均不在仓库内。

---

## 核心原则（红线，改动前必读）

1. **战法内核不可改**：`engine/signal_engine.py` 与 `watch.py` 的 norm_tlog / 让路闸门 / 去重调度是知远老师方法内核，基线 sha256 前缀 `fbf29dbf`，任何改动前后必须比对哈希。
2. **卖出守卫 fail-closed**：`revert_gate` 默认 `allowed=False`，五道锁（数据可信 / 开盘 / 水下 / 破均价 / 弱反抽）全部通过才放行；异常或缺数据一律「不许减」。写库、读库、推送、扫描末自检共四层拦截。
3. **只做反T**：只有「先减 → 接回」两个动作，没减过不叫接回；闸门优先于接回，禁止正T / 低吸建仓 / 先买后卖。
4. **不设止损线**：学员只填加权均价（页面术语「持仓成本」）。
5. **新浪日线禁接**：前复权偶发被忽略会导致静默不复权；过期数据不发信号。

---

## 目录结构

```
.
├── server.py              # HTTP 服务（ThreadingHTTPServer），/api/* 接口
├── watch.py               # 扫描引擎 + 观察池 + 计划卡生成（t_plan）
├── watch_monitor.py       # 分钟级监测守护 + 微信推送（pushplus）
├── factguard.py           # 文案守卫：复核生成的提示句是否与实际数据一致
├── fact_selfcheck.py      # 文案自检
├── build_pages.py         # 由 static/index.html 生成 static/t.html（勿手改 t.html）
├── engine/
│   ├── signal_engine.py   # ★战法内核（不可改）
│   ├── data_fetch.py      # 多源行情：日线/1/5/15/30 分钟，腾讯/新浪/东财/同花顺/雪球
│   ├── divergence.py      # 背离计算
│   ├── indicators.py      # 均线等指标
│   ├── netguard.py        # 出口 IP 限流 / 令牌桶
│   ├── pool_gate.py       # 两级漏斗入口筛查
│   ├── quote_batch.py     # 批量报价
│   └── module0.py         # 共振分级
├── static/
│   ├── index.html         # 解套页母版
│   ├── t.html             # 页面生成物（由 build_pages.py 生成）
│   ├── guide_t.html       # 使用说明页
│   └── fonts/ lib/        # 字体与 echarts
├── tests/                 # 分区 / 守卫 / 漏斗 / 趋势回归测试
├── deploy_*.sh            # 各历史部署脚本（指向生产服务器，见下）
├── monitor_keepalive.sh   # 监测进程保活（crontab 每 2 分钟）
└── backtest_golden_retrace.py  # 主跌波段 0.5 位回测
```

---

## 本地运行

需要 Python 3.10+（依赖见 `requirements.txt`）：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 启动 HTTP 服务（默认监听 8905 端口，见 server.py 尾部）
python3 server.py

# 浏览器打开
# http://127.0.0.1:8905/
```

> 说明：生产环境通过 Nginx 反代把 `/jietuo/` 路径指到本服务；本地直连用根路径。

## 主要接口（server.py）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/ping` | 健康检查 |
| GET | `/api/search` | 股票代码/名称搜索 |
| GET | `/api/watch/list` | 读取观察池 |
| GET | `/api/bind/status` | 查询微信绑定状态 |
| GET | `/api/tasks` | 分析任务状态 |
| GET | `/api/history` | 历史报告 |
| POST | `/api/analyze` | 提交分析 |
| POST | `/api/watch/add` / `remove` / `scan` / `cost` | 观察池操作 |
| POST | `/api/bind/save` / `test` / `remove` | 微信推送绑定 |

数据源全部由**服务端**拉取（学员浏览器不直连行情，避免缓存去重失效与篡改守卫）；学员端只请求自己的 `/api/*`。

## 服务器部署（已知环境）

生产机：腾讯云轻量 `ubuntu@118.25.46.83`，项目目录 `/home/ubuntu/jietuo/jietuo_dt_system/`。
- 重启**只准**用 `bash restart_all.sh`（ssh nohup 会被会话带走导致 502）。
- 只改静态页时直接覆盖即可，不需要重启。
- `monitor_keepalive.sh` 由 crontab 每 2 分钟调用，保证监测进程自愈。

`deploy_*.sh` 是历史上分模块上线的脚本，保留了目标路径与主机信息，供追溯；不要在当前环境直接执行。

## 测试

```bash
/usr/bin/python3 -m pytest tests/ -q
```

覆盖：卖出守卫、文案守卫、盯盘/观察分区、两级漏斗、趋势读取与对账。改动内核前后务必比对哈希：

```bash
shasum -a 256 engine/signal_engine.py
```

## 安全说明

- 学员观察池 `watchlist.json`、微信推送 Token、同花顺扶摇 Key **均不在本仓库**，由运行环境本地提供。
- Fuyo Key 走环境变量 `FUYAO_KEY_FILE` 或服务器本地文件 `/home/ubuntu/jietuo/.fuyao_key`（代码零明文）。
- 本系统仅做技术信号提示，不构成投资建议。
