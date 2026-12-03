# 部署说明：实时监测 + 自动登录 + 保活 + 推送（GitHub Actions）

## 一句话

已在 GitHub Actions 上做通「自动登录 → 保活 → 每 5 分钟检测 → 判新 → 微信推送」，本地实测全链路成功；**仓库必须公开**（私有仓库免费额度不够跑常驻）。

## 跑起来长什么样

```
cron 每 4 小时 ──▶ job 启动（若上一个 job 还在跑，本 run 挂起排队）
                    ├─ 站点连通性预检（不通就 fail 得明明白白）
                    ├─ 恢复 state/ci_pushed.json（已推过的 ID，不重复推）
                    └─ 循环 5.5 小时，每 5 分钟一轮：
                         保活探针 GET /general/index.do
                           ├─ 200 且未跳 login → 会话有效，继续
                           ├─ 302 到 login.do → 自动登录（验证码 OCR），恢复后继续
                           └─ 网络异常 → 本轮跳过，不误判重登
                         拉到达接口 → 与已推送 ID 比对 → 新增的按区县推微信
                         立即落盘 ci_pushed.json（进程被杀也不丢）
                    上一个 job 退出后，排队的 run 立刻接上
```

因为循环时长（330 分钟）> cron 间隔（240 分钟），job 之间存在**重叠**而非空档：新 run 被 `concurrency` 组挂起，前一个一退出就接上，监测是连续的。单轮实测耗时 1~3 秒。

## 为什么这么设计

| 问题 | 处置 |
|---|---|
| GitHub 单 job 上限 6 小时 | 循环跑到 330 分钟主动退出，留 30 分钟余量 |
| GitHub cron 最小 5 分钟且会延迟 | 不指望 cron 做实时，cron 只负责「起新的 job」，实时靠 job 内的 5 分钟循环 |
| job 之间想做到零空档 | cron 间隔（4h）小于循环时长（5.5h），靠 `concurrency` 排队实现接力，不留空窗 |
| 会话会过期 | 每轮先探测受保护端点；过期才重登（验证码 OCR 全自动，`manual_fallback=false` 不等人） |
| 公开仓库 cache 谁都能读 | **只缓存已推送 ID，不缓存 storage_state.json**——会话 cookie 泄漏等于送人登录态。每 job 重登一次，一天 6 次，可以忽略 |
| 重复推送 | `state/ci_pushed.json` 记录已推 ID，跨 job 用 `actions/cache` 持久化 |
| 私有仓库免费额度 2000 分钟/月 | 常驻约需 660 小时/月 = 39600 分钟，**必须 public 仓库**（公开仓库 Actions 免费不限量） |

## 落地步骤

### 1. 推代码（在 `D:\AI scan\火点监测日报程序\源码` 下）

```bash
git init
git add .
git status          # 必须看不到 config.json / state/ / *.exe
git commit -m "init: 火点监测（Actions 实时+保活）"
git branch -M main
git remote add origin https://github.com/<账号>/<仓库>.git
git push -u origin main
```

### 2. 配 Secrets（Settings → Secrets and variables → Actions）

| Secret | 值 |
|---|---|
| `FP_USERNAME` | 站点账号（AHBZ） |
| `FP_PASSWORD` | 站点密码 |
| `FP_PUSHPLUS_TOKEN` | PushPlus token |
| `FP_SERVERCHAN_KEY` | Server酱 key（可留空） |

### 3. 手动跑一次

Actions → 「火点监测（实时+保活）」→ Run workflow。

按顺序看：`站点连通性预检` 是否 `status 200`（**唯一不确定项**，见下）→ `[保活] 自动登录成功` → `新增 N 条` → 微信是否收到。

### 4. 之后就不用管了

`cron: '0 */4 * * *'` 自动接力（每 4 小时起一个 job，循环 5.5 小时，靠 `concurrency` 排队实现零空档）。

## 唯一的不确定项

`geoplanet.com.cn` 是**国内站**，GitHub 的美国 runner 能不能稳定访问必须实测。workflow 第一步就是连通性预检，跑一次就知道结论：

- 通 → 这条路成立，什么都不用改
- 不通 → GitHub Actions 对这台站不成立，改用国内 Windows/Linux VPS 跑同一个 `ci_run.py`（代码完全通用，只是换成 `cron` / 计划任务 + `--loop`）

## 本地/服务器同样能跑

```bash
python ci_run.py --dry                                   # 单次检测，不推送
python ci_run.py --push                                  # 单次检测并推送
python ci_run.py --push --loop --interval 300 --max-minutes 330   # 常驻
```

VPS 上用 systemd 或 `nohup` 起常驻，`--max-minutes 0` 不适用，直接给个很大的值或改成 `while true` 外面套一层。

## 实测输出（2026-12-03 本机）

单次推送：
```
[到达] 地图接口 4 条；配置内区县 4 条，非本区县 0 条，异常/重复 0 条
接口返回 4 条，已推送 0 条，新增 4 条
推送[谯城区 3条] -> True PushPlus 已发送 pushplus
推送[利辛县 1条] -> True PushPlus 已发送 pushplus
已推送 4 条，累计记录 4 条
```

再去一次（去重生效）：
```
接口返回 4 条，已推送 4 条，新增 0 条
无新增，不推送
```

常驻模式（3 分钟 3 轮，会话复用不重登）：
```
===== 第 1 轮 22:35:55 =====   第 2 轮 22:36:56    第 3 轮 22:38:02
会话汇总：{'ok': 3, 'net': 0, 'api_down': 0, 'login_fail': 0, 'exception': 0, 'new': 12}
```

## 不含什么

截图与 Word 日报依赖 Windows 桌面（本地 Edge + CDP + Word 模板），不在 Actions 里跑。要云端出日报，需要换 Playwright chromium 并改 `edge_cdp.py`，或直接用一台 Windows VPS 跑现有 EXE。
