# 展馆自助办事文案 API

馆员维护一套多语种办事流程文案，自助机按「机型 + 目标语种」取整套文案。
新旧机型能给终端填的参数不同，因此**是否可服务要按机型、按页、按占位符判定**，
而不是看某个语种有没有文案。

访客办到一半换一台自助机时，可凭**续办码**在新机上从首个未确认的页面接着办：
开办按原规则取整套文案并发码，终端按顺序确认读完的页；换机接手仍用开办时的
版号与实际语种，接手机型须已启用且能填齐未确认页的占位符，每个码只准换机一次。

## 规则

- **一套文案（release）** 包含：有序页面 `pages`、目标语种 → 候补语种顺序
  `fallback_order`、页面 → 语种 → 文案 `copy`，以及备注 `note`。
- **机型申报（model）** 包含：`required_languages`（须支持的语种）和
  `page_params`（每页保证能提供的命名参数）。页面未列出即表示该页不提供参数。
- **选语**：对机型的目标语种，先试目标语种，再按 `fallback_order` 依次试候补。
  某个语种只有在
  1. `pages` 中**每一页**都有该语种文案，且
  2. 该语种在**该页**文案里的所有 `{占位符}` 都在机型该页的 `page_params` 中

  时才合格；采用第一个合格语种，**整套流程只用这一种语种**，不逐页混排。
  占位符只支持简单命名参数 `{name}`；`{0}`、`{a.b}`、`{x:>10}`、`{x!r}` 会被拒绝。
- **启用机型**：用当前生效版校验全部 `required_languages`。有不合格语种则
  返回 409 并列出机型与不能服务的语种（含每个候补的失败原因），**不启用**。
- **发布新文案**：用新文案校验**所有已启用机型**的全部语种。任一机型某语种
  无法服务则 409，指出机型与语种，**旧版继续生效**。
- **退回**：可把任一历史已发布版本重新设为生效版，同样对当前已启用机型做整批
  校验，避免退回把机型弄成无文案可用。
- **并发**：启用与发布都在一个 SQLite `BEGIN IMMEDIATE` 事务内完成
  「读取现役机型 → 校验 → 写入」，并有进程内锁；因此不会出现“校验时没冲突、
  提交后冲突”的窗口。数据库中的部分唯一索引保证最多一个 `active` 发布版。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/api/models/{key}` | 申报/修改机型；修改已启用机型会按现役版重校验 |
| GET | `/api/models`、`/api/models/{key}` | 查看机型 |
| POST | `/api/models/{key}/enable` | 启用（失败返回 409 与语种明细） |
| POST | `/api/models/{key}/disable` | 停用 |
| DELETE | `/api/models/{key}` | 删除未启用机型 |
| POST | `/api/releases` | 提交草稿，响应附带能力预览 |
| PUT | `/api/releases/{id}` | 修改草稿（已发布版本不可改） |
| POST | `/api/releases/preview` | 不落库试算一套文案能服务哪些机型/语种 |
| POST | `/api/releases/{id}/publish` | 发布 |
| POST | `/api/releases/{id}/rollback` | 退回到某个已发布版本 |
| GET | `/api/releases`、`/active`、`/{id}` | 查看发布版 |
| GET | `/api/kiosk/{key}/copy?language=fr` | 终端取整套文案与实际语种（不续办） |
| POST | `/api/sessions` | **续办**：开办会话，取整套文案并发续办码 |
| GET | `/api/sessions/{code}` | **续办**：查看进度、下一页与剩余页 |
| POST | `/api/sessions/{code}/confirm` | **续办**：按顺序确认读完一页（同一页重发只记一次） |
| POST | `/api/sessions/{code}/resume` | **续办**：凭码换机接手（限一次），仍用开办时的版号与实际语种 |

终端响应示例：

```json
{
  "model": "kiosk-2024",
  "release": 1,
  "requested_language": "fr",
  "language": "en",
  "fallback_used": true,
  "pages": [
    {"page": "welcome", "index": 1, "text": "Welcome, {visitor_name}! ..."}
  ]
}
```

文案中的 `{...}` 原样返回；取值参数由终端按机型能力填入。

## 续办（访客换机）

访客在自助机上办到一半想换一台机器接着办时：

1. **开办**（`POST /api/sessions`）传 `terminal_id`（终端编号）与 `model`
   （机型），按上面「选语」的原规则返回整套文案，**同时发一个 8 位续办码**
   （`code`；不含易混淆的 0/O/1/I，大小写、空格与连字符都会被规范化）。
   响应另带 `release`、`language`、`fallback_used`、`confirmed_pages`、
   `next_page`、`remaining_pages` 等进度字段。
2. **确认**（`POST /sessions/{code}/confirm`）传终端编号与页标识。只能按发布版
   页序确认，乱序返回 409 `out_of_order` 并指出 `expected_page`；同一页重发
   返回 `duplicate: true, recorded: false`，**只记一次**。
3. **换机接手**（`POST /sessions/{code}/resume`）传新终端编号、新机型与续办码。
   接手判定以**当时**的确认进度为准：接手机型须**已启用**、申报语种含会话实际
   语种，且它的申报要能填齐**尚未确认**页面的占位符；已确认的页不再参与判定。
   缺参返回 409 `missing_parameters`，`pages` 里逐条列出缺参的页与
   `missing_parameters`。语种不被接手机型申报时返回 409 `language_unsupported`。
   接手**失败时原机与续办码都不受影响**，可重试。
4. 接手成功后就沿用**开办时**锁定的 `release` 与**实际语种**，即使其间发布了
   新版本也不换。原机此后的迟到确认被拒（409 `stale_terminal`）；接手终端
   重扫同一续办码可再次取回剩余页（已确认的页不再出现在 `remaining_pages`）。
5. **每个续办码只允许换机一次**。换机判断与写入在同一
   `BEGIN IMMEDIATE` 事务内完成，两台终端同时扫码只会有一台成功，另一台得到
   409 `already_resumed`。
6. 会话、版号、语种与确认记录都在 SQLite 中，**重启后凭码仍可续办**。

错误码（409 响应的 `code`）：`model_disabled`、`language_unsupported`、
`missing_parameters`、`stale_terminal`、`out_of_order`、`unknown_page`、
`already_resumed`。这些 409 响应里的 `resume_code` 字段才是续办码本身，
与错误码 `code` 区分开，不会被误读。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

数据存于 Compose 卷 `copy-data` 的 `/data/copy.db`。本机不带 Docker 时的等价运行：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python run.py        # COPY_DB_PATH 可覆盖数据库路径
```

换机演示的完整接口序列见下一节；在 `/docs` 里按「续办」标签逐项点即可。

## 从 `/docs` 演示

在 `/docs` 里可逐步点：

1. `PUT /api/models/kiosk-2024`、`PUT /api/models/kiosk-2019`（老机型 visit 页无 `floor`）。
2. `POST /api/releases` 提交 v1，看 `preview` 里老机型因 `{floor}` 不可服务。
3. `POST /api/releases/1/publish`，再 `POST /api/models/kiosk-2024/enable`。
4. `POST /api/models/kiosk-2019/enable` → 409，列出 `zh`、`en` 不能服务，保持停用。
5. `GET /api/kiosk/kiosk-2024/copy?language=fr` → `language: en`，整套英文。
6. 提交改稿 v2（示例里给 visit 页加 `{gallery}`）→ `publish` 返回 409，
   指出 `kiosk-2024: zh, en, fr`；`GET /api/releases/active` 仍是 v1。
7. `PUT /api/releases/2` 修好草稿（同时去掉 zh/en 的 `{floor}`）并 `publish`；
   此时 `POST /api/models/kiosk-2019/enable` 成功，老机型可服务。
8. `POST /api/releases/1/rollback` 退回到 v1 → 409，因为 v1 的 zh/en 需要
   `{floor}`，会让已启用的老机型无文案；v2 继续生效，终端仍可取文案。
   先停用老机型再退回则会成功 —— 说明退回同样受整批校验保护。
9. **续办换机演示**：
   - `PUT /api/models/kiosk-mini`（visit 页无 `floor`），先不启用。
   - `POST /api/sessions`，body
     `{"terminal_id": "K-2024-03", "model": "kiosk-2024", "language": "fr"}` →
     201，整套英文并返回 `code`（记下来）。
   - `POST /api/sessions/{code}/confirm`
     `{"terminal_id": "K-2024-03", "page": "welcome"}`；再发一次同一页，
     `duplicate: true`；确认 `visit` 则 409 并指出 `expected_page: "tickets"`。
   - 未启用时 `POST /api/sessions/{code}/resume`
     `{"terminal_id": "K-MINI-01", "model": "kiosk-mini"}` → 409
     `model_disabled`，原机仍可确认。
   - `POST /api/models/kiosk-mini/enable` 成功后再次 resume → 200，
     `language`、`release` 仍是开办时的；原机再确认 → 409 `stale_terminal`。
   - 新终端继续确认 `tickets`、`visit`，`completed: true`；换第三台机器 resume
     → 409 `already_resumed`；同一台 K-MINI-01 重扫可看到剩余页已清空。
   - 若要直接看「缺参」拒绝：在 v1 生效时开办（visit 仍要 `{floor}`），
     再让 kiosk-mini 启用并 resume，会得到 409 `missing_parameters`，
     `pages: [{"page": "visit", "missing_parameters": ["floor"]}]`。

也可以直接跑脚本（需要空库）：

```bash
python demo/seed.py http://127.0.0.1:8000
```

脚本覆盖第 1–8 步原有流程和上面第 9 步的续办流程（含两台终端换机）。

## 测试

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

并发用例在 `tests/test_concurrency.py`：每个线程/进程使用**独立的 Store 与
SQLite 连接**，靠 `BEGIN IMMEDIATE` 互斥（与多副本部署等价），争抢启用、
发布、退回，断言每个已启用机型的每个语种在结束时都能取到文案，且恰好一个
生效版。含多进程（`forkserver`）用例。

续办用例在 `tests/test_resume.py`：开办与原规则取文案、顺序确认与幂等、
成功后锁定版号与语种、缺参拒绝时列出页与参数、失败不动原机、只准换机一次、
两台终端同时扫码只一台成功（各自独立 Store/连接）、重启后凭码续办。

## 设计取舍

- 语种使用规范化的 BCP-47 风格小写标签（`zh`、`zh-hant`、`en`），不做同义词合并；
  需要繁简互通时在 `fallback_order` 里显式声明即可，行为可预测。
- 文案只存模板，占位符在取文案时原样返回，由终端填入它申报过的参数；
  服务端不编造参数值。
- 未启用的机型不能取文案；只要在 `required_languages` 里的语种才允许请求。
- 已发布版本不可改，只能新建草稿或退回，保证历史版本可追溯。
- 续办会话把版号与实际语种在开办时冻结，避免发布新文案让正在办理的访客
  中途换文案；接手只判定**未确认页**能否由接手机型填参，已读过的页不再卡人。
- 续办码只有 8 位、可读抄写；它只用于找回同一访客的办事进度（不含个人信息），
  且每个码只能换机一次。当前终端是唯一可确认的终端，避免两台机器重复推进。
