# Docker 部署指南 —— 单租户单工作空间

本文档说明如何用 Docker Compose 部署 QwenPaw-Data，只使用一个租户、一个工作空间、一个 Neo4j 实例。

所有镜像源均指向中国大陆的镜像站（阿里云 PyPI、阿里云 Debian、npmmirror）。

## 架构

两个容器：

| 容器 | 内容 |
| --- | --- |
| `app` | Auth 控制面、Context（DataBridge）、Host 运行时、Console 门户、nginx。 |
| `neo4j` | 默认工作空间的图存储。 |

**五个应用服务放在同一个容器里**，原因有两个：

1. Console 包只接受回环地址的对端（`Loopback only`），跨容器必须走网络，会被拒绝。
2. nginx 是唯一对外发布的监听者，容器只需暴露一个端口。

第二个工作空间需要自己的图存储，provisioner 会按需起一个 Neo4j 容器（见
「工作空间与 Neo4j」一节）。

## 镜像源

| 用途 | 地址 |
| --- | --- |
| PyPI | `https://mirrors.aliyun.com/pypi/simple/` |
| Debian | `mirrors.aliyun.com` |
| Docker CE 静态包 | `https://mirrors.aliyun.com/docker-ce/linux/static/stable/` |
| 前端 npm | `https://registry.npmmirror.com` |

构建用的是 PyPI 上**已发布**的 wheel（`qwenpaw-data-{cli,console,context,auth}`），不编译前端，因此不需要 Node.js。构建时间约 1.5 分钟。

Docker CLI 从阿里云的 Docker CE 镜像站取静态包（约 9 秒 / 84 MB），只用客户端，
daemon 仍在宿主上。

## 快速开始

```bash
# 1. 准备配置（密钥已经生成好了）
cp .env.example .env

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

它也是**修复工具**：租户在但默认工作空间没了时，会补建工作空间再激活租户。

## 账号

`.env` 中保存了首次启动使用的账号：

| 角色 | 用户名 | 密码 | 登录入口 |
| --- | --- | --- | --- |
| 租户管理员 | `root` | 见 `.env` 的 `QWENPAW_DATA_TENANT_ADMIN_PASSWORD` | `/login` |
| 平台管理员 | `platform-admin` | 见 `.env` 的 `QWENPAW_DATA_PLATFORM_ADMIN_PASSWORD` | `/platform/login` |

**首次启动前请修改这两个密码。**

## Agent 执行环境

`QWENPAW_DATA_WORKSPACE_BACKEND=local`：Agent 的分析代码**在本进程内执行**，不需要 Docker daemon，也不需要挂载 `docker.sock`。相应的分析库（pandas、numpy、matplotlib、openpyxl）已经装进同一个虚拟环境。

这样做的好处是容器不再持有宿主机 root 权限。代价是没有沙箱隔离——本部署是单租户自用，这个取舍是合适的。若要改为隔离执行，把该变量改回 `docker` 并挂载 `/var/run/docker.sock`。

## 模型配置：`.env` 只是种子

这是最容易踩的坑：**改了 `.env` 里的模型却不生效。**

原因在代码里写得很明确（`context_manager/openai_client.py`）：

```python
return store.llm_model or CFG.llm_model      # 运行时配置优先，env 兜底
```

```python
"""运行时模型配置（models.json / 前端设置页）是权威来源；env 仅作初始 seed 与兜底。"""
```

也就是说：

| 位置 | 角色 |
| --- | --- |
| Host Provider 记录（`user_providers`） | **权威来源**：凭据和端点 |
| Data Bridge 选择（`cm_user_model_config` 等） | **权威来源**：用哪个模型、指向哪个 Provider |
| 工作空间向量空间约定（`cm_workspace_embedding_space`） | **权威来源**：工作空间绑定的向量空间 |
| `.env` 的 `LLM_MODEL` / `OPENAI_BASE_URL` / `EMBED_MODEL` | **初始 seed 与兜底** |

所以只要在界面上保存过一次模型，之后改 `.env` 就不会生效——数据库里的旧值优先。

### 让 `.env` 生效

```bash
# 先看差异
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-sync-models.py --dry-run

# 应用
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-sync-models.py
docker compose restart app
```

脚本会为**所有租户的所有 active 用户**写入：

1. `user_providers`——`openai` Provider 的凭据（按 Host 用的方式加密）和端点；
2. `cm_user_model_config`——两个通道选用的模型；
3. `cm_model_provider_refs`——两个通道指向哪个 Provider；
4. `user_active_models` / `user_provider_models`——Host 侧的活动模型；
5. `cm_workspace_embedding_space`——**每个工作空间一行**的向量空间约定（缺失时采纳）。

脚本**不会**动已存在的向量空间约定，原因见下一节。

### 新建租户后配置模型

模型配置是**按用户**存的（`cm_user_model_config` 的主键是
`(tenant_id, user_id)`），所以新租户的用户**默认没有任何模型配置**，前端的
Data Bridge 会提示「尚未完成模型配置」，Agent 也无法回答。

界面上的做法：租户管理员登录 → 模型设置 → 填凭据和模型 → 保存。

脚本的做法（一次覆盖所有租户）：

```bash
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-sync-models.py --dry-run
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-sync-models.py
docker compose restart app
```

新租户的用户会得到和 `.env` 一样的配置。脚本会为新工作空间采纳向量空间
约定（每个工作空间一行，各自独立）。

### 向量空间约定

约定存在 `cm_workspace_embedding_space`，**每个工作空间一行**，记录 `(embed_model, embed_base_url, embed_dim)`。指纹是这三者的哈希（`embedding_fingerprint`），**API key 不参与**——换 key 不影响向量空间。

规则是**先到先得**：

1. 工作空间还没有约定 → 第一个保存 embedding 配置的人**自动采纳**他的设置；
2. 已有约定且指纹相同 → 正常保存；
3. 已有约定但指纹不同 → 冲突。

谁能覆盖：只有**租户管理员 / 工作空间管理员**（`can_override_space`）。普通成员保存不同 embedding 会收到 409 `embedding_space_conflict`。运行时每次使用 embedding 也会校验，不只是在保存时。

约定之所以要锁，是因为图谱里的向量必须在同一空间里才能比较。改了就必须重建索引。

覆盖约定并重建索引：

```bash
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-sync-models.py --override-space
docker compose restart app
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-sync-models.py --override-space --rebuild
```

`--rebuild` 会在应用已经用新模型运行的前提下启动重建任务并等待其完成。图谱为空时重建只是重建索引，代价很低。

> **注意 embedding 模型变更**：换 `EMBED_MODEL` 等于换了向量空间。当前图谱是空的，改了没有副作用；一旦有了向量数据，就需要重建索引。`EMBED_DIM` 必须与实际模型维度一致（本例 `qwen/qwen3-embedding-0.6b` = 1024）。

反过来也行：直接在界面的「模型设置」里改，那样不需要重启。

### 枚举采样是什么

探查引擎在拉完表/列元数据后，可以再对**每一列**跑一条
`SELECT DISTINCT`，把列的实际取值样例抓下来。这叫枚举采样
（`input_table_enums_enabled`）。

它不是可有可无的装饰 —— 样例值会进 LLM 的 prompt，影响两处产出：

| 环节 | 用途 |
| --- | --- |
| `DIMENSION_CALIBER` / `METRIC_CALIBER` | 维度侧的 `value_example`（维度绑定带的样例值） |
| `DIMENSION_MANAGE` / `METRIC_MANAGE` | 维度/指标字典的 `enums`（同义词与取值参考） |

没有样例值，LLM 只能靠列名和类型猜这一列是什么；有了样例值，它能认出
`status = 1/2/3` 到底是「待审/通过/驳回」还是别的什么。

**默认关闭**（`False`），因为代价不低。

### 在哪里开

环境变量名就是字段名本身（`AlgoConfig` 没有 `env_prefix`）：

```bash
# .env
INPUT_TABLE_ENUMS_ENABLED=true
```

加上后重建/重启 app 即可生效。

相关的几个旋钮：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `INPUT_TABLE_ENUMS_ENABLED` | `false` | 总开关 |
| `INPUT_TABLE_ENUMS_MAX_DISTINCT` | `101` | 单列 DISTINCT 上限。触到即认为「还有更多」，distinct 数记 `None` |
| `INPUT_TABLE_ENUMS_WORKERS` | `8` | 并发度。每列一条 SQL，宽库是分钟级，不能省 |
| `INPUT_TABLE_ENUMS_BUDGET_SECONDS` | `300` | 总预算。用尽即带着已探到的部分返回，不阻塞整体 |

### 开销有多大

在你的 MySQL 数据源（21 张表 / 220 列）实测：

| | SQL 条数 | 耗时 |
| --- | --- | --- |
| 关闭 | 22 | 1.7s |
| 开启 | 242 | **18.8s** |

SQL 条数从 22 涨到 242（每列一条 DISTINCT），耗时约 11 倍。

### 为什么建议 ODPS 关着

ODPS 按**扫描量**计费。`SELECT DISTINCT` 是全表扫描，一张大表的每一列都要
扫一遍——列越多、重复扫的次数越多，账单越难看。

语义层的自动探查也是这么判的（`semantic_config/services/autoexplore/scope_filter.py`）：

```python
#: ODPS/BigQuery 真金白银扫描成本，默认 off）
SAMPLING_OFF_TYPES = frozenset({"odps", "bigquery"})
```

BigQuery 同理（按扫描量计费）。

PostgreSQL / SQLite / MySQL 是自建机器或固定成本数据库，开着的代价只是时间，
通常值得。

### 折中做法

不想全开的话，可以先只探少数几张表 —— 探查引擎有表名排除模式：

```bash
# .env —— 注意是 JSON 数组，不是逗号分隔
INPUT_TABLE_EXCLUDE_PATTERNS=["tmp%","fact_%","log_%"]
```

被排除的表不会被拉取，也就自然不会被采样。

> pydantic-settings 解析 `tuple` 字段用的是 JSON 解析器，写成
> `tmp%,fact_%` 会在启动时报 `SettingsError`。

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

而唯一约束是 `cm_<label>_key`，作用于 `key` **单列**（标签级全局，不按工作空间划分）。共享数据的 `owner_id` 又统一是 `__global__`。

于是两个工作空间只要描述同一个业务对象，就会算出**完全相同的 key**：

```
工作空间 A: met:__global__:sales:revenue
工作空间 B: met:__global__:sales:revenue    ← 同一个 key
```

写入用的是 `CREATE`（不是 `MERGE`），所以第二个工作空间写同名指标时会直接**撞唯一约束报错**。这正是上游坚持「一个工作空间一个实例」的原因。

> 补充：**关系型数据**（数据源、会话、产物等）确实靠 `workspace_id` 列隔离，共享库是安全的。受影响的只有 Neo4j 图节点。所以「换工作空间后数据源列表互不可见」这类验证会通过，但那只证明关系型隔离，不能用来判断图谱安全性。

### 本部署的处理：按需创建实例

provisioner（`deploy/workspace_provisioner.py`，entrypoint 后台启动）给每个工作空间
**动态创建**一个独立的 Neo4j 容器：

1. 领取队列里的工作空间（原子 UPDATE，多 worker 安全）；
2. `docker run` 起一个 `qwenpaw-data-neo4j-<workspace_id>` 容器；
3. 等它 Bolt 端口就绪；
4. 装图谱 schema；
5. 激活工作空间。

日志长这样：

```
[provisioner] provisioning workspace 944d44d876b84f2e (tenant 369b27ba9bd84c58)
[provisioner] starting qwenpaw-data-neo4j-944d44d876b84f2e on network qwenpaw-data_qwenpaw-data
[provisioner] qwenpaw-data-neo4j-944d44d876b84f2e answers on bolt://qwenpaw-data-neo4j-944d44d876b84f2e:7687
[provisioner] workspace 944d44d876b84f2e ready on bolt://qwenpaw-data-neo4j-944d44d876b84f2e:7687
```

界面上给工作空间点「创建 Neo4j」，就会走到这条路径。

容器和卷的命名：

| | 名字 |
| --- | --- |
| 容器 | `qwenpaw-data-neo4j-<workspace_id>` |
| 数据卷 | `qwenpaw-data-neo4j-<workspace_id>-data` |
| 日志卷 | `qwenpaw-data-neo4j-<workspace_id>-logs` |

### 与上游的两处不同

上游（`scripts/common/provision_workspace_neo4j.py`）的实现是**宿主视角**的：

| | 上游 | 本部署 |
| --- | --- | --- |
| 寻址 | `-p 127.0.0.1::7687` → `bolt://127.0.0.1:<port>` | 加入同一 Docker 网络 → `bolt://<容器名>:7687` |
| 凭据 | 每个容器随机密码，写进 per-workspace 的 secret 文件 | 全部实例共用 `.env` 里的 `NEO4J_SECRET` |
| 数据目录 | 宿主路径（`--data-root` 下） | 具名 Docker 卷 |

第一处是**必须的**：容器里的 `127.0.0.1` 指向容器自己，不是宿主，所以上游那种
「发布宿主端口再用回环访问」在容器内根本走不通。

第二处是简化：实例都留在本部署的网络里，一份 `NEO4J_SECRET` 服务所有实例，
省掉 per-workspace 的 secret 文件。

### 前提条件

容器需要能访问 Docker daemon，所以 compose 里挂了 socket：

```yaml
volumes:
  - /var/run/docker.sock:/var/run/docker.sock
```

镜像里装了 Docker CLI（静态版，从阿里云 Docker CE 镜像站取，约 9 秒 / 84 MB）。

> **安全提醒**：挂 socket 等于把宿主 daemon 的权限给了这个容器 —— 它能启动任何
> 镜像、挂载任何宿主路径。当前只跑一个租户，这是可接受的取舍；多租户环境
> 应当换成上游的「预启动实例池」模式（`DP_NEO4J_POOL_MANIFEST`），那种模式
> 完全不需要 Docker 权限。

### 清理

`qwenpaw-cleanup.py` 会连同图实例一起清理：控制面的行、Neo4j 容器和它的两个卷。

```bash
# 先看会删什么
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-cleanup.py \
  --workspace-id <id> --dry-run

# 实际删除
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-cleanup.py \
  --workspace-id <id>
```

输出长这样：

```
workspace 944d44d876b84f2e  PrefixTest
  endpoint: bolt://qwenpaw-data-neo4j-944d44d876b84f2e:7687

Removed workspace '944d44d876b84f2e' (0 dependent rows).

Graph instance:
  944d44d876b84f2e: removed container qwenpaw-data-neo4j-944d44d876b84f2e
             removed volume qwenpaw-data-neo4j-944d44d876b84f2e-data
             removed volume qwenpaw-data-neo4j-944d44d876b84f2e-logs
```

共享实例（compose 管理的那个 `qwenpaw-data-neo4j`）**不会被误删** —— 脚本按
endpoint 识别它：

```
e6df56c11361401f: uses the shared instance, nothing to remove
```

删除租户时同样会清理它名下所有工作空间的实例：

```bash
docker exec qwenpaw-data-app python /usr/local/bin/qwenpaw-cleanup.py \
  --tenant-name "admin" --keep "Default Tenant" --dry-run
```

### 需要多个工作空间时

按需创建已经覆盖了，不需要预先声明任何东西。另有两条路：

1. **预启动实例池**（上游的多租户做法）：不用 Docker 权限，代价是实例数固定，
   先用先占。
2. **改节点 key 生成规则**：把 `workspace_id` 加进 `KeySpec.parts`，这样单个
   Neo4j 就能安全服务多个工作空间。省内存，但要维护一个偏离上游的补丁，升级
   时需重新应用（当前图谱为空，无迁移负担）。

### 租户也一样

租户同理：每个租户的图也需要独立存储。Neo4j **Community 版只有 `neo4j` 一个逻辑库**（另一个是 `system`），无法「一个实例多逻辑库」，所以多租户同样需要多个实例或 Enterprise 版。

本部署只有一个租户，不受影响。

## 数据库探查：MySQL 与 ODPS 补丁

### 数据集探查的白名单

DATASET 阶段有两个来源：

1. **物理表直通** —— 表名命中 `DATASET_DERIVED_FROM_TABLES_INCLUDE_PATTERNS`
   就直接成为数据集；
2. **SQL 模板解析** —— 从查询日志里挖高频 SQL。

上游默认的白名单是 `("view%", "dataset%")`，只适合「表名本身就叫 view_/dataset_」
的数仓。**MySQL 的日志层没有实现**（只支持 PostgreSQL 和 SQL 文件），所以白名单
是 MySQL 唯一的来源 —— 用默认值的结果就是数据集为空。

本部署的配置（见 `.env`）：

```bash
DATASET_DERIVED_FROM_TABLES_INCLUDE_PATTERNS=["%"]
```

`%` 放行所有表。库变大后可以收窄：

```bash
DATASET_DERIVED_FROM_TABLES_INCLUDE_PATTERNS=["table%","fact_%"]
```

> 这个配置是**全局**的，没有按数据源区分。当前只有一个 MySQL 数据源，所以无妨；
> 接入第二个库时要注意它也会被影响。

白名单匹配的是**不带 schema 的对象名**，所以表名必须是短名 —— MySQL 适配器因此
与 PG 版保持一致：`table_name` 存短名，`table_fullname` 存 `database.table`。

MySQL 的库名可以带 `-`（`new-api.abilities`），`database.table` 因此**不是合法
SQL**。`patches/profiling_dataset_source.py` 在构建时用引号把它改写成合法引用
（`"new-api"."abilities"`，引号按方言生成）再交给探查引擎，所以这类库名不会让
DATASET_FIELDS 失败；本来就能解析的 source 原样透传，快照里不存在的名字仍然
整批原子失败，不会写出半份候选。

### 阶段状态与人工审核

探查不是一把梭。阶段状态机是：

```
NOT_STARTED → RUNNING → REVIEWING → COMPLETED
```

产出候选后停在 `REVIEWING`，**要人工审核确认**（界面上逐行确认/跳过），
确认后阶段才变成 `COMPLETED`，下一个阶段才允许启动。所以「数据集探查完了但
下游还没跑」是正常的，不是失败。

### 上游的缺口

探查引擎（profiling）按 `datasource_type` 分派自己的元数据层，但发布版只带了
PostgreSQL、SQLite、BigQuery 三种适配器。MySQL 和 ODPS 在**其它每一层**都是
支持的（SQL 执行器走 `pymysql_direct` / `odps_akless`，图谱适配器、语义层
自动探查、SQL 方言解析都有），唯独探查引擎的表层没有。

结果就是给 MySQL 数据源点「探查」时直接失败：

```
KeyError: 'mysql'
```

出处是 `profiling/algo/inputs/table_input_base.py` 的分派入口——未注册的类型
直接抛 `KeyError`，不降级。

### 补丁内容

`patches/` 下的文件在镜像构建时（`pip install` 之后）装进已安装的包：

| 文件 | 作用 |
| --- | --- |
| `profiling_mysql_table_input.py` | MySQL 表层适配器 |
| `profiling_odps_table_input.py` | ODPS 表层适配器 |
| `profiling_mysql_odps_executors.py` | 两个方言的自建 SQL 执行器 |
| `profiling_dataset_source.py` | Dataset 物理 source 按名字解析（`new-api.abilities`） |
| `context_manager_sql_catalog.py` | ODPS 目录语句（`SHOW`/`DESC`）在 metadata zone 放行 |
| `profiling_algo_parser_dialect.py` | `parser_dialect` 按数据源类型派生（MySQL→`mysql`、ODPS→`hive`） |
| `install_profiling_adapters.py` | 安装并注册，失败则**中断构建** |

为什么还要执行器：包内有一道结构守卫，要求每个被认领的方言键都有对应的自建
执行器：

```python
_unbacked = {
    key
    for impl in (*_SqlTableInput.__subclasses__(), *QueryLogInput._registry.values())
    ...
}
if _unbacked:
    raise ImportError(f"方言键缺自建执行器: {sorted(_unbacked)}")
```

在线部署走的是**注入路径**（`profiling.sql_executor:execute_read`），本来就
支持这两个方言；执行器是为独立部署和这道守卫准备的。

### 两个适配器的要点

**MySQL**：没有 schema 层，database 就是最接近的对应物，因此表名按两段形态
产出（`database.table`）。元数据走 `information_schema`，主键要单独查
`information_schema.key_column_usage`。标识符用反引号。

**ODPS**：没有 `information_schema`，表清单走 `SHOW TABLES IN <project>`，
列清单走 `DESC <table>`。没有主键、没有外键——分区列才是等价物。project 是
最接近 schema 的对应物，表名按 `project.table` 产出，与语义层自动探查的拼装
口径一致。

这两条都是**目录语句**，不是 `SELECT`：准入层只放行单条只读 Query，`SHOW`
被 sqlglot 解析成 `exp.Command`、`DESC` 成 `exp.Describe`，于是探查在发给
ODPS 之前就被拒了（`SqlAdmissionError: SQL could not be parsed`）。旧版还把
`SHOW TABLES` 套进 `SELECT ... FROM ( SHOW ... ) t` 去过滤，那不是合法 SQL，
任何方言都解析不了。

因此 `context_manager_sql_catalog.py` 只对 **ODPS 后端 + metadata zone**
放行 `SHOW` / `DESC` / `DESCRIBE`，仍然要求单条语句、其余后端与写语句不变；
此时 SQL 原样下发（ODPS 连接器自己 `run_sql`，没有可改写的表达式）。别名、
`is_dir` 过滤、系统表前缀、排除模式、排序与 `table_fullname` 拼装都改在
`shape_tables()` / `shape_columns()` 里做，语义与旧 SQL 等价。

目录语句的**列名由服务端决定**：大小写不固定，有的项目还在 `SHOW TABLES`
里只回一列且没有列名（连接层把它落成 `column_1`）。所以 `shape_tables()` /
`shape_columns()` 按候选名忽略大小写找列（`table_name`/`tbl_name`/`name`、
`col_name`/`column_name`、`type`/`data_type`、`comment`/`description` 等），
只有一列时直接认那一列，空名一律丢弃，一个都对不上就记一条 warning 把服务端
真实列名打出来并返回空契约表。反过来，`DESC ``` `` 这种空标识符不会再发出
去——服务端只会回一句 `empty identifier is not allowed`，看不出是哪一步错的。

**列名对了，值也不一定是干净的**：部分项目的 `SHOW TABLES` 把前缀和表名拼成
`<前缀>:<表名>` 返回（前缀整批共用，形如 `p4_269925329097147193`）。MaxCompute
的标识符不含冒号，所以适配器取冒号后那一段当表名，剥完撞名的行只留一条，
排除模式也改成匹配裸表名——否则 `DESC` 会把整串当表名，服务端回
`Table not found`，一趟探查又是 0 表 0 候选。

**`DESC` 失败不等于表不存在**：`SqlQueryService.execute()` 用
`SqlExecutionError.from_driver()` 包装驱动异常，而它只把认得的驱动异常（psycopg
/ pymysql / sqlite3 / `odps.errors.ODPSError` / BigQuery / duckdb）的文本拼进
消息，其余一律只剩一句 `Relational SQL execution failed`。PyODPS 的实例轮询
会碰上瞬时网络与限流错误，所以单表单次失败很常见。适配器因此：把语句与整条
异常链（`__cause__` / `__context__`）打进 warning；同一条 `DESC` 多试一轮
（`_FETCH_ATTEMPTS = 2`，间隔 0.5s，元数据查询不扫数据）；带前缀的表再按
`` `<前缀>`.`<表>` `` 试一次——前缀可能就是 project / schema；成功后把该表
的引用一并换成两段名，否则后续的抽样与分区裁剪还是会找不到表。仍然失败的
表会在枚举探查开始前集中点名（「ODPS 这 N 张表列结构不可用，后续探查会跳过
它们」），而不是等到 `DATASET_FIELDS` 阶段才以
`物理表缺少列元数据: <project>.<table>` 整批失败。

**一张表缺列元数据，不该拖垮整批 `DATASET_FIELDS`**：上游的
`dataset_source_columns()` 在「表在快照里、`column_meta` 却是空的」时抛
`物理表缺少列元数据: <表>`，而 `probe_datasets_fields()` 是整批原子失败——一条
过期或没权限的表，会让其余几十个 dataset 的字段候选全部丢掉。这与「坏
source」不同：坏 source 是语义层写错了，应该整批失败；缺列元数据是**取数侧**
没读到，属可降级。所以 `profiling_dataset_source.py` 只拦这一种错误：告警并
返回空字段表，其余解析错误（找不到物理表、SQL 解析失败、输出列重复）照旧
抛错。被跳过的 dataset 会落一条 warning，稍后用
`INPUT_TABLE_EXCLUDE_PATTERNS` 排掉对应用表即可。

两者都**不按表名后缀归并分区表**——归并出的基表名在库里并不存在。

枚举采样（`input_table_enums_enabled`）在 ODPS 上走分区裁剪：分区键命中
`dt` / `ds` / `date_id` 时探查 `WHERE part = (SELECT MAX(part) FROM tbl)` 的
最新分区；`MAX()` 子查询若被项目拒绝，适配器会记一条 warning 并退回全列探查
（结果正确，代价是整列扫描）。`LIMIT` 只截断返回值，**不减少扫描量**——ODPS
按扫描字节计费，`SELECT DISTINCT` 仍需读完所选列。

> ODPS 的查询按扫描量计费。枚举采样建议关掉：
> `input_table_enums_enabled=false`；确需采样就调小
> `input_table_enums_max_distinct`（默认 101）与 `input_table_enums_workers`
> （默认 8），并留意每列一条 `DISTINCT` 的乘数。

### 验证

```bash
# 已注册的方言
docker exec qwenpaw-data-app python -c "
from profiling.algo.inputs.table_input_base import TableInput
from profiling.algo.sql import SqlExecutor
print(sorted(TableInput._registry))
print(sorted(SqlExecutor._registry))"

# 准入补丁是否装上（构建期已校验，这里可复核）
docker exec qwenpaw-data-app python -c '
from context_manager.sql.query import SqlQueryService
print(SqlQueryService._prepare.__module__)'
# 期望输出：context_manager.sql.catalog_statements

# 方言补丁是否装上：mysql 数据源应派生 mysql 方言
docker exec qwenpaw-data-app python -c '
from profiling.algo import AlgoConfig
print(AlgoConfig.build(datasource_id="demo", datasource_type="mysql").parser_dialect)'
# 期望输出：mysql
```

实测 MySQL 探查（BIZ_DOMAIN 阶段）：

```
{'task_id': 'PROBE_20261128183100_14A4', 'stage': 'BIZ_DOMAIN',
 'status': 'SUCCESS', 'progress': 100, 'message': '业务域探查完成'}
```

产出了 5 个业务域（`semantic_data_catalog`、`identity_and_access`、
`conversation_and_agent`、`data_ingestion_and_sync`、`platform_operations`），
带中文描述。

### 升级时会怎样

补丁是针对已发布包的**文件级替换**。升级 `PACKAGE_VERSION` 后若上游改了包
结构，`install_profiling_adapters.py` 会在构建时报错（找不到标记字符串），
而不是让运行时悄悄失效。届时需要按新的包结构更新补丁。

## 运维脚本

镜像里带了四个脚本，都在 `/usr/local/bin/`：

| 脚本 | 用途 |
| --- | --- |
| `qwenpaw-bootstrap.py` | 创建平台管理员 + 唯一租户 + 默认工作空间 |
| `qwenpaw-provisioner.py` | 后台队列 worker，给每个工作空间创建 Neo4j 实例（entrypoint 已自动启动） |
| `qwenpaw-sync-models.py` | 把 `.env` 的模型配置同步到运行时配置 |
| `qwenpaw-cleanup.py` | 删除租户或工作空间，连同它的图实例（发布版没有租户删除接口） |

`qwenpaw-cleanup.py` 支持两种用法，都建议先 `--dry-run`：

```bash
# 删一个租户（连同其工作空间、用户和图实例）；拒绝删除最后一个租户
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

`.env` 的完整说明见 `.env.example`。几个关键项：

| 变量 | 说明 |
| --- | --- |
| `PUBLIC_BIND_HOST` | 公开监听地址。默认 `127.0.0.1`（只本机可访问）。 |
| `PUBLIC_PORT` | 公开端口，默认 `8080`。 |
| `QWENPAW_DATA_AUTH_MODE` | `multi-user`（JWT + Cookie）或 `local`（回环免登录）。 |
| `QWENPAW_DATA_WORKSPACE_BACKEND` | `local` 或 `docker`。本部署用 `local`。 |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | Agent 的模型凭据和端点。 |
| `LLM_MODEL` / `EMBED_MODEL` / `EMBED_DIM` | 模型名和向量维度。 |
| `DATASET_DERIVED_FROM_TABLES_INCLUDE_PATTERNS` | 数据集直通白名单（JSON 数组）。 |
| `NEO4J_PASSWORD` / `NEO4J_SECRET` | 图数据库密码，以及给运行时用的 JSON 凭据文档。 |

> **静态 API token 只在 `local` 模式可用。** `multi-user` 模式下
> `QWENPAW_DATA_API_TOKEN` 会被拒绝，报
> `Local identity is disabled in multi-user mode`。它只用于服务间调用。

## 数据卷

| 卷 | 内容 |
| --- | --- |
| `app_data` | 控制面 SQLite 数据库、模型配置、工作空间文件。 |
| `neo4j_data` / `neo4j_logs` | 共享实例的图数据与日志。 |
| `qwenpaw-data-neo4j-<id>-data` / `-logs` | 按需创建的实例各自的图数据与日志。 |

备份控制面：

```bash
docker exec qwenpaw-data-app sqlite3 /data/qwenpaw-data/control_plane.db ".backup '/data/qwenpaw-data/backup.db'"
docker cp qwenpaw-data-app:/data/qwenpaw-data/backup.db ./backup.db
```

## 运维命令

```bash
# 查看状态
docker compose ps

# 查看日志
docker compose logs -f app

# 重启
docker compose restart app

# 重新构建
docker compose build app && docker compose up -d app

# 进入容器
docker exec -it qwenpaw-data-app bash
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
5. **`docker.sock` 是最大的攻击面。** 挂上它之后，应用容器拥有宿主 daemon 的
   权限。多租户部署应换成不需要 Docker 权限的实例池模式。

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

**提示「Data Bridge 尚未完成模型配置」**
`/api/system/model-config/` 的 `configured` 不为 `true`。看响应里的 `errors`：

| 错误 | 原因 |
| --- | --- |
| `configure this Provider in Host before selecting it` | `user_providers` 里没有凭据。跑 `qwenpaw-sync-models.py`。 |
| `Host Provider credential is missing` | 加密后的凭据读不出来，通常是 master key 变了。 |
| `Embedding settings must match the workspace convention` | 选用的 embedding 模型与工作空间约定不符。要么改 `.env` 对齐，要么 `--override-space`。 |

**改了 `.env` 的模型但不生效**
运行时配置是权威来源，env 只是种子。跑 `qwenpaw-sync-models.py` 再重启，详见
「模型配置」一节。

**新建租户后 Agent 无法回答**
新租户的用户没有模型配置（配置是按用户存的）。跑 `qwenpaw-sync-models.py`
或让租户管理员在界面里配。

**探查报 `KeyError: 'mysql'`（或 `'odps'`）**
探查引擎缺该方言的表层适配器。镜像已带 MySQL 与 ODPS 的补丁，重新构建即可：

```bash
docker compose build app && docker compose up -d app
```

补丁说明见「数据库探查：MySQL 与 ODPS 补丁」一节。

**探查路由返回 404**
`{stage}` 路径段用**短横线**形式，不是大写下划线：

| 阶段 | 路径段 |
| --- | --- |
| 业务域 | `biz-domain` |
| 数据集 | `dataset` |
| 数据集字段 | `dataset-fields` |
| 维度口径 | `dimension-caliber` |
| 维度字典 | `dimension-manage` |
| 指标口径 | `metric-caliber` |
| 指标字典 | `metric-manage` |

即 `POST /cm-api/semantic-config/probe/<datasource_id>/biz-domain/start`。

**数据集探查完了但下游阶段跑不了**
阶段要人工审核。产出候选后状态是 `REVIEWING`，在界面上逐行确认/跳过后才会
变成 `COMPLETED`，下一个阶段才允许启动。

**新建第二个工作空间后「创建 Neo4j」失败**
检查日志里的 `[provisioner]` 行。Docker socket 没挂上时会报
`the Docker daemon is unreachable from this container`。

**Agent 提示找不到分析库**
`local` 后端需要 pandas/numpy/matplotlib/openpyxl，镜像里已装好。若自行改过
镜像，确认这些包仍在虚拟环境中。
