# 运行与部署说明

本文档记录 `cf-proxyip-us` 当前真实运行方式，方便后续排障和维护。

## 1. 自动化流程

GitHub Actions workflow：

```text
.github/workflows/proxyip-auto-update.yml
```

触发方式：

- 定时：`17 */3 * * *` UTC，设计上每 3 小时一次；GitHub 定时任务经常延迟或跳过，实测平均约 6–7 小时一轮。
- 手动：Actions 页面执行 `ProxyIP Auto Update`。

主要步骤：

1. Checkout 仓库完整历史。
2. 安装 Node 24、Python 3.12。
3. `npm ci` 按 `package-lock.json` 安装 wrangler（要求 Node ≥ 22.12）。
4. Python / Worker 语法检查。
5. `build_dataset.py` 生成 ProxyIP 数据（四阶段探测排序，见 README「排序与测速：四个阶段」）。
6. 校验 `docs/` 输出。
7. 运行单元测试。
8. 执行 `scripts/auto_update.py`（job env 带 `PROXYIP_SKIP_GENERATE=1`，跳过第 5 步已做过的生成）。
9. 部署 Worker（放在写线上数据之前，失败时 KV / DNS 不动）。
10. 同步 KV（bulk 一次写全部 key，瞬时错误退避重试）。
11. 同步 DNS-only A 记录。
12. 如数据变化，按白名单提交 `docs/` 快照。KV / DNS 任一同步失败不连坐另一步和这一步，汇总后以非零退出码报降级并跳过第 13 步，下一轮全量重同步。KV / DNS 双双失败且双双确认没写上线上（退出码 3）时不提交快照，未确认的切换不推进 state；任一路可能已部分写入时照常提交对账。
13. 线上验证 + `audit.py`。

job 超时 45 分钟。Node 版本必须满足 `package.json` 的 `engines`；`ci.yml` 用 `engines` 下限 Node 22.12.0 和生产用的 Node 24 各跑一遍 `wrangler deploy --dry-run`，Dependabot 升级 wrangler 后引擎要求提高会在 PR 上暴露（同时要改 `engines` 和矩阵）。

手动触发与跟踪：

```bash
gh workflow run proxyip-auto-update.yml -R LeilaoMi/cf-proxyip-us --ref main
gh run list -R LeilaoMi/cf-proxyip-us --limit 5
gh run watch <run-id> -R LeilaoMi/cf-proxyip-us --interval 15 --exit-status
```

## 2. KV 同步

当前 KV 同步脚本：

```text
scripts/sync_kv.py
```

同步方式：Cloudflare REST API bulk 接口，一次请求写全部 13 个 key（值 base64 编码保字节原样）。

接口格式：

```text
PUT /client/v4/accounts/{account_id}/storage/kv/namespaces/{namespace_id}/bulk
```

重试分类：408 / 429（非额度）/ 全部 5xx（可重试状态带 `Retry-After` 时等满窗口、上限 60s）（含 Cloudflare 自家 520/522/524）/ 网络错误退避重试 3 次（2s/5s/15s），响应报 `unsuccessful_keys` 时只重试失败的 key，成功计数与失败名单对不上时整批重试不宣称成功；429 且错误码 10048 是当日免费额度用满（00:00 UTC 重置），不重试；其余 4xx 立即失败。bulk 不省额度，每个 key-value 对各算一次写；整批重试最坏单轮 4×13=52 次写尝试。`success` 不是布尔 true 或缺 result 证据的响应按畸形处理整批重试，不宣称成功。

配置来源：

| 配置 | 来源 |
|---|---|
| Account ID | `CLOUDFLARE_ACCOUNT_ID` |
| API Token | `CLOUDFLARE_API_TOKEN` |
| KV Namespace ID | `wrangler.toml` |
| KV key 列表 | `docs/kv-manifest.json` |

`docs/kv-manifest.json` 里 `result_json` 指向 `docs/full.json`，`sync_kv.py` 直接上传该文件（生成时已剔除 `all_results` 和 `throughput_by_ip`，不再另存瘦身版）。

不要再改回 `wrangler kv key put`，否则可能再次触发 Wrangler 在 CI 中访问 `/memberships`、`/accounts` 导致认证失败。

## 3. DNS 同步

当前 DNS 同步脚本：

```text
scripts/sync_dns.py
```

默认同步目标：

```text
proxyip.leilaomi.cc.cd
```

要求：

- 只保留 1 条 A 记录。
- 必须是 DNS-only / 灰云。
- 内容来自 `docs/dns-records.json`。

## 4. Worker 部署

Worker 部署仍使用：

```bash
wrangler deploy
```

因此 Cloudflare API Token 仍需要具备 Workers Scripts 编辑权限。

## 5. 必需权限

Cloudflare API Token 至少需要：

- Account / Workers Scripts：编辑。
- Account / Workers KV Storage：编辑。
- Zone / DNS：编辑。
- Zone / Zone：读取。

实际权限名称以 Cloudflare 控制台为准。

## 6. 常见失败处理

### KV 同步失败

先看报错分类：

- `HTTP 502` 等瞬时错误重试耗尽：Cloudflare 网关抖动，下一轮全量重同步自愈，DNS 和 `docs/` 提交不受影响。
- `HTTP 429` 错误码 `10048`：同账号当日 KV 免费写额度用满，00:00 UTC 重置；本仓每轮只写 13 个 key，先查同账号其他 Worker 的 KV 写入。
- `401/403`：按下面清单查配置和权限。

检查：

- `CLOUDFLARE_ACCOUNT_ID` 是否传入。
- `CLOUDFLARE_API_TOKEN` Secret 是否存在。
- Token 是否具备 Workers KV Storage 编辑权限。
- `wrangler.toml` 中 KV namespace ID 是否正确。

### DNS 同步失败

检查：

- Token 是否具备 Zone DNS 编辑权限。
- `PROXYIP_ZONE_NAME` 是否正确。
- `PROXYIP_RECORD_NAME` 是否属于该 Zone。

### Worker 部署失败

检查：

- Token 是否具备 Workers Scripts 编辑权限。
- `wrangler.toml` 中 Worker name、KV binding、route 是否正确。
- `npm ci` 是否成功，日志里是否有 `Wrangler requires at least Node.js`（Node 版本低于 `engines`）。

### 线上 Token 认证失败

检查：

- GitHub Secret `PROXYIP_HMAC_SECRET` 是否存在。
- Cloudflare Worker Secret `PROXYIP_SECRET` 是否存在。
- 两者是否一致。

## 7. 验证方式

看最新一次运行，不要依赖固定的 run 编号：

- https://github.com/LeilaoMi/cf-proxyip-us/actions

一次 success 的运行意味着：

- 数据生成成功。
- 输出校验成功。
- 单元测试成功。
- KV 同步成功。
- DNS 同步成功。
- Worker 部署成功。
- 线上 `current.txt` 与 `docs/` 一致。

部署后也可直接看线上状态（数据域名才有 HTTP 页面，ProxyIP 域名是 DNS-only 记录，没有页面）：

```text
https://list.leilaomi.cc.cd/health
https://list.leilaomi.cc.cd/health/strict
```

`/health/strict` 与 `/health` 响应体相同，但 `ok=false` 时返回 503，适合只看状态码的监控探针。

## 8. Fork 部署清单

只想直接用作者域名的人不需要部署。想用自己的域名和账号维护一份，按顺序做完下面每一项；漏任何一项，第一次运行都会卡在对应步骤。

前置：一个托管在 Cloudflare 的域名、一个 GitHub 账号、Cloudflare Workers 和 KV 可用。先规划两个子域名：一个 DNS-only（灰云）给 ProxyIP 本体，一个绑 Worker 给数据分发，两个不能混。

- [ ] Fork 本仓库，然后在 Fork 的 Actions 页启用 workflow。Fork 的定时任务默认不跑，不启用就永远不会自动更新；长期不活跃的公开仓库 schedule 也会被 GitHub 停掉，停了回 Actions 页重新启用。
- [ ] 在自己的 Cloudflare 账号创建 KV 命名空间，记下 Namespace ID。
- [ ] 改 `wrangler.toml`：`[[kv_namespaces]] id` 换成自己的 KV ID，`[vars] PROXYIP_RECORD_NAME` 换成自己的 ProxyIP 记录名。Worker 名 `name` 可以保留，也可以改成自己的。
- [ ] 改 `.github/workflows/proxyip-auto-update.yml` 的 job env：`CLOUDFLARE_ACCOUNT_ID` 换成自己的账号 ID（workflow 里写的是作者的），并新增三行自己的域名：`PROXYIP_ZONE_NAME`（Zone 名）、`PROXYIP_RECORD_NAME`（ProxyIP 记录名）、`PROXYIP_LIST_DOMAIN`（数据域名，带 `https://`）。不加这三行，脚本会用代码里作者域名的默认值。
- [ ] 生成一对 deploy key：公钥加到 Fork 的 Settings → Deploy keys 并勾选写权限，私钥存为 GitHub Secret `DEPLOY_KEY`。定时任务靠它把 `docs/` 数据快照直推 main，缺了它推送会失败、failover 计数不会被提交。
- [ ] 在 Fork 的 Settings → Secrets and variables → Actions 配置 Secret：`CLOUDFLARE_API_TOKEN`（权限：Workers Scripts 编辑、Workers KV Storage 编辑、Zone DNS 编辑、Zone 读取）、`PROXYIP_HMAC_SECRET`（自己生成一串随机字符）。可选 Secret `CHECK_APIS` 不设就用默认检测接口。不需要 Zone ID Secret，脚本按 Zone 名查 ID。
- [ ] 确认 ProxyIP 记录名下没有冲突的 CNAME 或 AAAA 记录。同步脚本只管理 A 记录，会自动创建/更新为单条灰云 A 记录（TTL 300），但不会删 CNAME/AAAA，留着会让解析结果不对。
- [ ] 手动触发一次 `ProxyIP Auto Update`。这一轮会部署 Worker、同步 KV 和 DNS、提交数据快照。Worker 是这一步才创建的，所以自定义域名绑定和 Worker Secret 都要等它跑完才能设置；这一轮末尾的线上验证和审计可能因为数据域名还没绑 Worker 而失败，这是预期内的，看日志确认部署、KV、DNS 三步本身成功即可。
- [ ] 在 Cloudflare 控制台把数据域名绑定为该 Worker 的自定义域名（不在 `wrangler.toml` 里，部署不会自动绑），并给 Worker 加 Secret `PROXYIP_SECRET`，值与 GitHub Secret `PROXYIP_HMAC_SECRET` 完全相同。两边名字不同是历史原因，值不同则 Cookie 和 Token 全部失效。
- [ ] 再手动触发一次 `ProxyIP Auto Update`，这一轮应整轮 success，含线上验证和审计。
- [ ] 打开 `https://你的数据域名/health`，确认 `ok=true`；监控探针用 `/health/strict`，不健康时返回 503。注意数据超过 6 小时 `stale=true` 是常态（实际约 6–7 小时一轮）；`ok=false` 出现在数据超过 12 小时，或 `checked_at` 缺失、无效、超前当前时间 5 分钟以上时。
- [ ] 查 ProxyIP 域名的 DNS，确认只有 1 条灰云 A 记录、TTL 300。想和 `/current.txt` 对照的话，这个接口要认证，先访问数据域名首页拿 Cookie，或带 HMAC Token 请求，不要裸打开。
- [ ] 在 edgetunnel / VLESS Worker 的 ProxyIP 字段填你的 ProxyIP 域名（不是数据域名），实测访问一个托管在 Cloudflare 的站点。非 CF 站点本来就不走 ProxyIP，测不出效果不代表部署失败。

维护：定期看 `/health` 的 `checked_at`，别等用户反馈才发现停更。Token 和 HMAC 密钥怀疑泄露立刻轮换，轮换后手动触发一轮确认还能跑；`PROXYIP_SECRET` 与 `PROXYIP_HMAC_SECRET` 要一起换、保持同值。
