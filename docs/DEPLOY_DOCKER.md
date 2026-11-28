# Docker 部署指南（单租户）

本文档说明如何用 Docker Compose 部署 QwenPaw-Data，并只启用一个租户空间。

应用本身是多租户架构（平台管理员 → 租户 → 工作空间 → 用户），但本部署只
创建一个租户。平台管理接口保持可用，平台管理员仍可管理这个租户。

## 架构

只有两个容器：

```
   浏览器 ──8080──▶ ┌─────────────────────────────┐
                     │  app                       │  唯一对外入口
                     │  ├─ nginx      (8080)      │
                     │  ├─ auth       (127.0.0.1:8088)
                     │  ├─ host       (127.0.0.1:8089)
                     │  ├─ context    (127.0.0.1:8765)
                     │  └─ console    (127.0.0.1:8767)
                     └──────────────┬──────────────┘
                                    │ bolt://
                              ┌─────┴─────┐
                              │  neo4j    │
                              └───────────┘
```

| 容器 | 作用 |
| --- | --- |
| `app` | 整个应用：nginx + auth + host + context + console |
| `neo4j` | 图数据库（单租户共享一个实例） |

### 为什么要放在一个容器里

`qwenpaw-data-console` 这个包出于安全设计有两条硬性约束：

* **上游地址必须是回环**（`host_url`、`bridge_url`），否则启动即报错；
* **只接受回环客户端**，而且它的 ASGI 服务器会信任来自回环对端的
  `X-Forwarded-For`。

五个服务放在一个容器里，所有内部跳转都走回环，同时只对外暴露 nginx 一个
端口。

### 请求路由

nginx 按路径把请求分给不同的服务：

| 路径 | 去向 |
| --- | --- |
| `/` 及静态资源 | console（聊天 UI） |
| `/databridge/` | console（DataBridge UI） |
| `/api/auth/*`、`/api/tenants`、`/api/workspaces`、`/api/users`、`/api/roles`、`/api/access-requests`、`/api/platform/*` | auth |
| `/api/v1/*` | host（会话、产物、Chat SSE） |
| `/databridge/api/*`、`/cm-api/*`、`/cm-web/*`、`/mcp/*` | context（DataBridge API / MCP） |

浏览器直接访问 host 和 context，这样用户的会话 Cookie 能原样送达，multi-user
模式下的身份校验才能通过。

### 关于 console 的运行时配置

发布版的 Console 包按**本地单用户**场景设计，它会在运行时配置里标记
`console_protocol`，这会让前端认为「由 console 代用户认证」，于是要求
`/api/auth/status` 返回 `{"required": false}`。但本部署是 multi-user 模式，
浏览器要自己对 Auth 服务登录，Auth 服务返回的是登录状态而非该字段——前端因此
判定「状态无效」并报错。

nginx 在返回 `console-config.js` 时重写了这份配置：去掉 portal 标记，补上
native 登录配置。具体见 `deploy/nginx.docker.conf` 中的 `location =
/console-config.js`。

## 镜像源

所有依赖都从中国大陆镜像下载：

| 类型 | 镜像 | 环境变量 |
| --- | --- | --- |
| Python 包 | `https://mirrors.aliyun.com/pypi/simple/` | `PIP_INDEX_URL` |
| Debian apt | `https://mirrors.aliyun.com/debian` | `APT_MIRROR` |
| Docker 基础镜像 | `python:3.12-slim-bookworm` | `BASE_IMAGE` |

镜像**直接安装 PyPI 上发布的 wheel**（版本由 `PACKAGE_VERSION` 指定，默认
`0.4.1`），不从源码构建，因此不需要 Node.js 来编译前端——发布的 Console 包
已经带好了编译好的浏览器应用。构建时间约 1.5 分钟。

## 快速开始

```bash
# 1. 准备配置（密钥已经生成好了）
cp .env.example .env    # 或者直接使用仓库中已经生成好的 .env

# 2. 构建镜像
docker compose build

# 3. 启动
docker compose up -d

# 4. 创建唯一的租户（只需执行一次，脚本是幂等的）
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-bootstrap.py \
  --auth-url http://127.0.0.1:8088 --neo4j-uri bolt://neo4j:7687

# 5. 打开浏览器
#    http://127.0.0.1:8080
```

### 创建租户

`qwenpaw-bootstrap.py` 会：

1. 用 bootstrap token 创建平台管理员；
2. 创建租户、默认工作空间和第一个租户管理员；
3. 把工作空间指向共享的 Neo4j 并把租户置为 `ready`。

脚本已经装进镜像，直接在 `app` 容器里执行即可（凭据从容器的环境变量读取）。

## 账号

`.env` 中保存了首次启动使用的账号：

| 角色 | 用户名 | 密码 | 登录入口 |
| --- | --- | --- | --- |
| 租户管理员 | `root` | 见 `.env` 的 `QWENPAW_DATA_TENANT_ADMIN_PASSWORD` | `/login` |
| 平台管理员 | `platform-admin` | 见 `.env` 的 `QWENPAW_DATA_PLATFORM_ADMIN_PASSWORD` | `/platform/login` |

**首次启动前请修改这两个密码。**

## Agent 执行环境

`QWENPAW_DATA_WORKSPACE_BACKEND=local`：Agent 的分析代码**在本进程内执行**，
不需要 Docker daemon，也不需要挂载 `docker.sock`。相应的分析库
（pandas、numpy、matplotlib、openpyxl）已经装进同一个虚拟环境。

这样做的好处是容器不再持有宿主机 root 权限。代价是没有沙箱隔离——本部署是
单租户自用，这个取舍是合适的。若要改为隔离执行，把该变量改回 `docker` 并
挂载 `/var/run/docker.sock`。

## 工作空间与 Neo4j

### 为什么一个 Neo4j 只能服务一个工作空间

上游给每个工作空间起一个独立的 Neo4j 实例，这不是偷懒，而是**必需的**：

节点的主键 `key` 由 `KeySpec.parts` 决定，而 **17 种节点里有 14 种不包含
`workspace_id`**：

| 节点 | key 组成部分 |
| --- | --- |
| `DataSource` | `owner_id`, `datasource_id` |
| `Domain` | `owner_id`, `domain_id` |
| `Metric` | `owner_id`, `domain`, `name` |
| `Dataset` | `owner_id`, `domain`, `name` |
| `Table` | `owner_id`, `datasource_id`, `name` |
| `Column` | `owner_id`, `datasource_id`, `table`, `name` |

而唯一约束是 `cm_<label>_key`，作用于 `key` **单列**（标签级全局，不按工作空间
划分）。共享数据的 `owner_id` 又统一是 `__global__`。

于是两个工作空间只要描述同一个业务对象，就会算出**完全相同的 key**：

```
工作空间 A: met:__global__:sales:revenue
工作空间 B: met:__global__:sales:revenue    ← 同一个 key
```

写入用的是 `CREATE`（不是 `MERGE`），所以第二个工作空间写同名指标时会直接
**撞唯一约束报错**。这正是上游坚持「一个工作空间一个实例」的原因。

### 本部署的处理

本部署只有**一个租户、一个工作空间、一个 Neo4j**，因此不需要任何实例分配
逻辑。provisioner（`deploy/workspace_provisioner.py`，entrypoint 后台启动）
只做两件事：

* 对已经登记了 `endpoint_ref` 的工作空间：装 schema + 激活。
* 对没有登记的工作空间：**如果实例已被占用就拒绝**，把原因写进
  `onboarding_error`，而不是悄悄共享——那样以后写入时才会炸。

拒绝信息长这样：

```
[provisioner] workspace <id> failed: RuntimeError:
This deployment serves one Workspace from a single Neo4j instance: node keys
are not scoped by workspace, so a second Workspace in the same database would
collide on write. Give this Workspace its own Neo4j instance and register the
endpoint, or keep using the existing one. Already in use: bolt://neo4j:7687
```

所以界面上给**第二个**工作空间点「创建 Neo4j」会失败——这是有意的，避免数据
损坏。日常使用不需要碰这个按钮：默认工作空间已经就绪。

### 需要多个工作空间时

1. **加 Neo4j 实例**（符合上游设计）：在 `docker-compose.yml` 里复制 `neo4j`
   服务，改 `container_name` / `hostname` / 卷名，然后给新工作空间登记
   `endpoint_ref=bolt://neo4j-2:7687`（用
   `qwenpaw-bootstrap.py --neo4j-uri` 或直接写控制面）。每个实例约 500MB 内存。
2. **改节点 key 生成规则**：把 `workspace_id` 加进 `KeySpec.parts`，这样单个
   Neo4j 就能安全服务多个工作空间。省内存，但要维护一个偏离上游的补丁，升级
   时需重新应用（当前图谱为空，无迁移负担）。

> 补充：**关系型数据**（数据源、会话、产物等）确实靠 `workspace_id` 列隔离，
> 共享库是安全的。受影响的只有 Neo4j 图节点。所以「换工作空间后数据源列表
> 互不可见」这类验证会通过，但那只证明关系型隔离，不能用来判断图谱安全性。

换工作空间必须走 `POST /api/auth/switch-workspace`（重新签发会话），
**不能**靠请求头冒充——这是有意为之的安全设计。

### 租户也一样

租户同理：每个租户的图也需要独立存储。Neo4j **Community 版只有 `neo4j` 一个
逻辑库**（另一个是 `system`），无法「一个实例多逻辑库」，所以多租户同样需要
多个实例或 Enterprise 版。

本部署只有一个租户，不受影响。

## 运维脚本

镜像里带了三个脚本，都在 `/usr/local/bin/`：

| 脚本 | 用途 |
| --- | --- |
| `qwenpaw-bootstrap.py` | 创建平台管理员 + 唯一租户 + 默认工作空间 |
| `qwenpaw-provisioner.py` | 后台队列 worker（entrypoint 已自动启动） |
| `qwenpaw-cleanup.py` | 删除租户或工作空间（发布版没有租户删除接口） |

`qwenpaw-cleanup.py` 支持两种用法，都建议先 `--dry-run`：

```bash
# 删一个租户（连同其工作空间和用户）；拒绝删除最后一个租户
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-cleanup.py \
  --tenant-name "admin" --keep "Default Tenant" --dry-run

# 删一个工作空间
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-cleanup.py \
  --workspace-id <id> --dry-run
```

> 发布版 Auth 的 `DELETE /api/tenants/{id}` 是个桩，永远返回 403
> （"Tenant suspension requires platform control plane"）；工作空间的
> `DELETE` 只是把它标成 `archived`，行仍在库里。所以清理要靠这个脚本。

## 配置项

关键配置都在 `.env` 中：

| 变量 | 说明 |
| --- | --- |
| `PUBLIC_BIND_HOST` / `PUBLIC_PORT` | 对外监听地址和端口，默认 `127.0.0.1:8080` |
| `PACKAGE_VERSION` | 安装的 PyPI 发布版本，默认 `0.4.1` |
| `QWENPAW_DATA_AUTH_SECRET` | 签发访问令牌的密钥 |
| `QWENPAW_DATA_SERVICE_SECRET` | 服务间机器凭据 |
| `QWENPAW_DATA_PLATFORM_BOOTSTRAP_TOKEN` | 创建首个平台管理员的一次性令牌 |
| `QWENPAW_DATA_API_TOKEN` | console 访问 Host / DataBridge 的机器凭据 |
| `NEO4J_PASSWORD` / `NEO4J_SECRET` | 图数据库密码与工作空间密钥引用 |
| `QWENPAW_DATA_WORKSPACE_ENDPOINT_ALLOWED_HOSTS` | 工作空间实例地址允许的主机，需包含 `neo4j` |
| `QWENPAW_DATA_WORKSPACE_BACKEND` | `local`（进程内执行）或 `docker` |
| `OPENAI_API_KEY` | Agent 与 Embedding 使用的模型凭据 |

> `OPENAI_API_KEY` 留空时服务可以正常启动，但 **Agent 无法回答问题**。按
> `.env.example` 中的说明填写阿里云百炼（DashScope）的 OpenAI 兼容凭据。

## 数据卷

| 卷 | 内容 |
| --- | --- |
| `app_data` | 控制面 SQLite 数据库 + Agent 工作区数据 |
| `neo4j_data` | 图数据库数据 |
| `neo4j_logs` | 图数据库日志 |

## 运维命令

```bash
docker compose ps                    # 查看状态
docker compose logs -f app           # 查看日志
docker compose restart app           # 重启应用
docker compose down                  # 停止（保留数据）
docker compose down -v               # 停止并删除数据
```

## 安全提示

1. **默认只监听回环地址。** `PUBLIC_BIND_HOST=127.0.0.1` 表示只有本机能访问。
   要对外暴露请改为 `0.0.0.0`，并在前面加一层做 TLS 终止的反向代理，同时把
   `AUTH_COOKIE_SECURE` 设为 `true`。
2. **`.env` 不要提交到仓库。** 它包含控制面密钥和图数据库密码。
3. **平台管理接口可用。** `/api/platform/*` 需要平台管理员身份，租户管理员
   访问会得到 403。
4. 首次启动后建议轮换 `QWENPAW_DATA_PLATFORM_BOOTSTRAP_TOKEN`，它只用于创建首个
   平台管理员。

## 常见问题

**页面显示「无法确认身份与权限，请刷新后重试」**
前端初始化身份失败。检查 `http://127.0.0.1:8080/console-config.js` 的返回：
其中不应有 `console_protocol`，且应有 `"auth": {"mode": "native", ...}`。若缺失，
说明 nginx 的重写规则没生效——确认 `deploy/nginx.docker.conf` 已挂载并重启了
容器。

**登录后接口返回 401**
会话 Cookie 没送达。确认请求走的是 nginx（`http://127.0.0.1:8080`），而不是
直连容器内的端口。

**控制面里看不到租户**
用 `qwenpaw-bootstrap.py` 执行一次；它同时负责把工作空间指向共享的 Neo4j，
否则租户会一直停在 `onboarding_state=pending`。

**新建第二个工作空间后「创建 Neo4j」失败**
这是**预期行为**。一个 Neo4j 只能服务一个工作空间（原因见上文），provisioner
会明确拒绝：

```
This deployment serves one Workspace from a single Neo4j instance: node keys
are not scoped by workspace... Already in use: bolt://neo4j:7687
```

要启用更多工作空间，按上文「需要多个工作空间时」加 Neo4j 实例。

**新建工作空间后一直卡在「排队中」**
provisioner 没在跑。检查日志：

```bash
docker compose logs app | grep provisioner
```

正常应看到 `workspace provisioner started (one workspace per graph instance)`，
以及每次领取任务时的 `provisioning workspace ...`。若只有启动那一行、没有后续，
通常是 `NEO4J_SECRET` 没设或格式不对（必须是含 `user`、`password` 的 JSON 对象）。

**工作空间状态变成 failed**
`onboarding_error` 字段里有原因。除了上面那条「实例已被占用」，常见原因是
共享 Neo4j 不可达（`NEO4J_URI` 配错）或 `NEO4J_SECRET` 的密码与 Neo4j 实际
密码不一致。修好后把 `instance_status` 重置为 `queued`，provisioner 会重新
领取。

**Agent 提示找不到分析库**
`local` 后端需要 pandas/numpy/matplotlib/openpyxl，镜像里已装好。若自行改过
镜像，确认这些包仍在虚拟环境中。
