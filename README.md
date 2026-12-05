# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 安装验收单批量申报与首轮采集发行

传感器注册支持按**整张安装验收单**一次申报同桥段的整组设备（不再逐台提交），采集计划随后按单中逐条核对后的设备发行首轮计划，发行回执关联原安装单。领域实现位于 `backend/app/install_feature.py`（独立 SQLite，路径由 `INSTALL_BATCH_DB` 覆盖），契约测试见 `backend/tests/test_install_batch.py`。

场景预置：验收单 `IA-B1-007`（桥段 `B1`）已登记传感器 `S4`（活动安装关系）；`B2` 新装 `S4`、`S5`，其中 `S5` 可用；另有夜班计划 `PERI-NIGHT-B2` 已可能领取该安装单。同一传感器编号只允许一个活动安装关系。

```sh
# 1) 施工员一次提交 B2 整单（S4 与 S5，采样频率逐台给出；中文键同样接受）
curl -X POST http://127.0.0.1:8000/api/install/sheets -H 'Content-Type: application/json' -d '{
  "sheet_no": "IA-B2-001", "segment": "B2", "constructor": "施工员-李工",
  "devices": [
    {"sensor_no": "S4", "measure_type": "应变", "frequency": "100Hz"},
    {"sensor_no": "S5", "measure_type": "振动", "frequency": "50Hz"}
  ]}'
# 响应逐条给出结果：S5=registered；S4=conflict，并回传原安装单号
# original_sheet_no="IA-B1-007"、original_segment="B1" 与补正说明。

# 2) 采集计划逐条核对安装批验收结果后办理首轮发行
curl -X POST http://127.0.0.1:8000/api/install/issues -H 'Content-Type: application/json' \
  -d '{"sheet_no": "IA-B2-001", "operator": "采集班长"}'
# 回执 round=1、receipt.linked_install_sheet_no="IA-B2-001"；
# included_sensors=["S5"]；S4 为 excluded_conflict，原因指名 IA-B1-007 需补正；
# 缺采样频率的设备判 excluded_frequency，绝不混入首轮计划。
# 重复办理且核对结果不变时返回同一回执（replayed=true），不重复发行。

# 3) 补正 S4：释放 IA-B1-007 下 S4 的旧活动安装关系（旧传感器登记同步撤回）
curl -X POST http://127.0.0.1:8000/api/install/relations/1/release \
  -H 'Content-Type: application/json' \
  -d '{"reason": "S4 实际安装于 B2，原 B1 验收单登记有误", "operator": "王监理"}'

# 4) 重交原验收申请（同一 sheet_no；不带 devices 时沿用最近一次设备清单）
curl -X POST http://127.0.0.1:8000/api/install/sheets/IA-B2-001/resubmit -H 'Content-Type: application/json' -d '{}'
# 记为 kind=correction（补正重交）：S5=already_registered 幂等跳过、不复制，
# S4=registered 落入 B2；原提交与每次补正均可查：
curl http://127.0.0.1:8000/api/install/sheets/IA-B2-001
curl http://127.0.0.1:8000/api/install/submissions/<submission_no>

# 5) 再次发行生成第 2 轮修订回执（based_on_issue_no 指向前轮），
#    首轮回执与已生成的 periodic 采集计划原样保留，绝不被默默改写
curl -X POST http://127.0.0.1:8000/api/install/issues -H 'Content-Type: application/json' \
  -d '{"sheet_no": "IA-B2-001", "revision_reason": "S4 冲突已补正"}'
curl http://127.0.0.1:8000/api/install/issues/<issue_no>
```

主要端点（同一套用例另挂载 `/api/acceptance`、`/api/install_acceptance`、`/api/install-batch` 前缀；也可经通用契约 `POST /api/install_sheet`（`{"values": {...}}`）与 `POST /api/install_sheet/{id}/actions`（动作 `重交验收单`、`首轮发行`）访问）：

| 方法与路径 | 作用 |
| --- | --- |
| `POST /api/install/sheets` | 整张验收单批量申报；同单号重交即补正重交，按设备幂等核对 |
| `GET /api/install/sheets` / `GET /api/install/sheets/{sheet_no}` | 单据列表 / 详情（含原始+补正提交历史、各轮回执） |
| `POST /api/install/sheets/{sheet_no}/resubmit` | 重交原验收申请（可带修正后的设备明细） |
| `POST /api/install/sheets/{sheet_no}/issue` | 为该单办理首轮/修订发行 |
| `GET /api/install/submissions` / `GET /api/install/submissions/{no}` | 申报记录与单次逐条结果（原提交、补正均可查） |
| `GET /api/install/relations` | 活动安装关系（可按 sensor_no/sheet_no/segment/status 过滤） |
| `POST /api/install/relations/{id}/release` | 补正释放旧安装关系 |
| `POST /api/install/sheets/{sheet_no}/items/{sensor_no}/release` | 按单+设备补正释放 |
| `POST /api/install/issues` / `GET /api/install/issues[/{no}]` | 逐条核对后发行 / 回执查询 |
| `GET /api/install/overview` | 单据、提交、关系、各轮发行计数 |

请求字段同时接受英文键（`sheet_no`、`segment`、`devices[].sensor_no/frequency` …）与中文契约键（`验收单号`、`安装桥段`、`设备列表`、`传感器编号`、`采样频率` …），并兼容 `{"values": {...}}` 包装。
