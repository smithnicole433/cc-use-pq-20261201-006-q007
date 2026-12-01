# 阅读点身份服务

几个阅读点共用编号卡和数字键盘。工作人员在本站受理学员开户或补发申请，由另一位有权限的工作人员复核。复核员把一次领用码交给现场学员，学员在指定终端自己设置数字口令。之后学员用卡号和口令登录，系统给这台设备一个限时席位。学员退出或长时间不操作后，下一位才可登录。

## 启动

需要带 OpenSSL 的 Python 3.11 或以上版本和 SQLite 3.37 或以上版本。依赖来自 Python 标准库。数据库、密钥与备份请存放在受操作系统权限保护的目录。

```sh
python3 -m lessonpass --db ./lessons.sqlite --key ./service.pepper init --owner local-admin --name 值班运维
python3 -m lessonpass --db ./lessons.sqlite --key ./service.pepper serve --port 8080
python3 -m lessonpass.staff_tool --port 8080 --username local-admin
```

值班员控制台的 `help` 列出操作和请求字段。管理员先增设教学点和账号，分别赋予经办员 `clerk` 和复核员 `reviewer`，再部署设备。设备密钥仅在部署或轮换时返回。使用受限文件保存设备密钥，或由管理员到终端输入。

```sh
python3 -m lessonpass.kiosk --port 8080
```

终端以单人方式使用。数字口令输入不回显。卡号是十位数字，保留前导零，重名者各持自己的卡号。领用后终端回到登录菜单。工作人员控制台可确认席位是否占用，复核员确认上位学员离场后可结束该席位。交接时用查询返回的席位编号，重复请求不会退出继任学员。

## 操作流程

1. 管理员用 `sites/create`、`staff/create`、`staff/assign` 和 `terminals/provision` 准备教室。某位工作人员可以在不同点承担不同职责。管理员增设多点名册时可用 `roster/link` 关联已经确认的学员编号。
2. 复核员用 `roster/create` 报名，也可用 `intake/import` 批量登记，提交教学点及含 `reference`、`name` 的列表。同站相同来源编号和姓名可以重试。冲突批次原样退回，先向名册提供者确认权威记录。学员卡号和本站资格可以通过 `roster/list` 查询。
3. 经办员用 `permits/create` 提交学员编号、站点、指定终端和原因，首次设置选 `initial`，补发选 `recovery`。复核员在 `permits/list` 查待办，用 `permits/approve` 批准。取码输错卡号五次后申请会取消，代码丢失可取消原申请后重新办理。经办员可撤销本人申请，本站复核员可撤销本站申请。
4. 学员领用成功时新口令生效，原有席位立刻结束。仅提交和复核补发申请时，原席位可以继续使用。确知凭据遗失或需要立即保护时，复核员可用 `roster/hold` 暂停该凭据及其跨点席位，随后通过新的补发流程解除。停用教学点或一条名册资格只影响对应位置。
5. 教室需要交接时用 `terminals/status` 确认席位，再由复核员用 `terminals/release` 提交同一个席位编号。通过 `sites/workload` 查看本站名册和待办数量。复核员可查本站审计，管理员可查各站和全局事件。
6. 难以独立输入六位口令的学员仍本人到场、凭自己的卡号办理短时协助登录：复核员用 `assist/enroll` 登记其在本站接受协助；值班员用 `assist/request` 凭本人卡号和指定终端发起第一次确认；另一名复核员用 `assist/approve` 独立核验同一个人与该终端后完成第二次确认；学员随后只能在指定终端用 `assist/confirm` 凭本人卡号完成最终确认，进入属于本人的阅读席位。详见下文“短时协助登录”。

申请待复核期限 30 分钟，复核后领用码有效 10 分钟。学员席位最多 40 分钟，连续空闲 4 分钟到期。工作人员会话有效 8 小时。管理员可按批次调用 `maintenance/sweep`，线上受理在每次核验时也会自行判断期限与当前权限。

## 短时协助登录

有些学员很难独立完成六位口令输入，但可以持本人卡号到场请工作人员核验。系统因此提供“本人到场的短时协助登录”：全程不要求学员输入口令，也不允许旁人代输；协助是一次性、绑定学员与指定终端的短时授权，学员仍获得与普通登录相同的本人限时席位。

办理顺序与接口（工作人员接口带 `Authorization: Bearer …`，终端确认带 `X-Terminal-Secret`）：

1. **本站登记**：复核员用 `assist/enroll` 提交 `site`、`member_id`、`reason`，登记该学员在本站接受协助；`assist/availability`（`site`、`member_id`、`enabled`）可停用或重新登记，每次状态变化递增 `revision`。没有有效协助登记的人不能发起协助。
2. **第一次人工确认（值班员）**：经办员请学员出示本人卡号，用 `assist/request` 提交 `site`、`badge`（十位卡号；也接受 `member_id`）、`terminal_id`、`reason`。服务当场核验：学员在本站名册启用、未持挂失标识（`held=0`）、已设置个人口令、协助登记有效、终端属于本站且启用、该学员没有未完成的协助单。记录快照（名册/登记/终端修订号与学员 epoch），单据为 `requested`，待复核期限 30 分钟。
3. **第二次人工确认（另一名复核员）**：复核员在 `assist/list` 查待办，用 `assist/approve`（`site`、`assist_id`，也接受 `case_id`/`request_id`/`id`）批准。经办与复核必须是不同人员；批准时服务按当前数据重新独立核验同一个学员、卡号、三类修订号与终端状态，并确认该复核员仍有本站复核职责。单据转为 `approved`，终端确认窗口 10 分钟；批准本身不建立席位。
4. **终端最终就座（学员本人）**：学员在指定终端选择菜单“3 协助登录（输入本人卡号确认）”，输入本人卡号，终端调用 `assist/confirm`（`badge`）。服务只查找绑定到本终端、该卡号对应学员且处于 `approved` 的协助单，再次核验全部资格快照与复核授权；通过后复用普通席位签发（最多 40 分钟、空闲 4 分钟），单据转为 `confirmed` 并记录席位回执。确认一次性：签退、超时或任何失效后，同一次确认不能再等待下一场，再次进入必须重新走 1–4。
5. **可查的办理结果**：`assist/list`（`site`、`after`、`limit`、`state` 取 `requested/approved/confirmed/cancelled/expired`）与 `assist/get` 返回单据全貌；`confirmed` 记录附带 `seat`（`receipt`、`occupied`、`end_reason`、`expires_at`），可与 `terminals/status` 的回执核对。审计按学员 `subject` 用 `audit/list` 增量读取，动作包括 `assist_enrolled`、`assist_enrollment_changed`、`assist_requested`、`assist_approved`、`assist_confirmed`、`assist_cancelled`、`assist_expired` 与拒绝事件 `assist_confirm_rejected`；原因只进业务字段与审计 `detail.cause`，不记录任何口令、领用码或设备密钥。

撤回与失效按**实际生效阶段**处理：

- 待复核或待终端确认超过期限：单据到期 `expired`；`maintenance/sweep` 的 `assist_cases` 计数会批量收口，线上各核验点也会即时判期。
- 名册停用（`roster/availability`）或挂失（`roster/hold`）：未完成协助单立即 `cancelled`；已建立的协助席位随名册/挂失范围由席位回收逻辑结束（名册停用只影响本站，挂失跨点）。
- 教学点停用：本站协助单与全部席位、挑战一并收回，重新启用后旧单不复活。
- 现场复核员在本站的职责被撤销（`staff/unassign` 或改任经办）、账号被停用或口令被管理员重置：其批准且仍在等待确认的单据取消；其已批准且仍占用的协助席位通过 `assist_case.seat_receipt` 与 `member_session.receipt` 精确对接后结束，按终端收口时不会误杀同一终端上继任学员的普通席位。
- 终端退役或密钥轮换：绑定该终端的待确认单取消、终端席位与挑战结束，旧设备密钥立即失效；用新设备密钥或旧席位凭据都不能复活旧席位。
- 站点主动撤回：经办员可 `assist/cancel` 本人提交的单据，本站复核员可取消本站任一待办；已 `confirmed` 的单据不能直接取消（返回 `assist_already_confirmed`），结束席位仍须 `terminals/status` 核对当前回执后由复核员 `terminals/release`，重复或旧回执不会退出继任学员。
- 备份恢复会隔离所有未完成协助单与协助席位（与未领用申请同等待遇），保留协助登记与审计历史；恢复后逐点启用、重新部署终端再办理。

两人同用一台终端的并发边界：席位表对每个终端只有一个活席位唯一索引。后一位学员的普通登录走独立的 `member/begin` 挑战与卡号口令校验，不读取、不消耗前一位的协助确认；若后一位已先就座，前一位的 `assist/confirm` 在席位占用闸门收到 `terminal_occupied`（409），后一位席位不受影响、前一位待确认资格保留，待后一位签退后前一位仍可完成本人确认；若前一位先确认就座，后一位的 `member/begin`/`member/login` 同样被占用闸门拒绝。终端确认的任何身份类失败统一返回 `identity_unavailable`（401）并计入终端/账号节流，不透露协助单是否存在或属于谁。工作人员接口只接受工作人员凭据，终端确认只接受设备凭据；请求中夹带其他方案凭据返回 `invalid_request`。终端控制台是单人界面，只显示当前就座者本人的姓名，任何学员界面都不列出他人的协助登记或协助状态。

同一组接口也可用 `assists/*` 或 `assistance/*` 前缀调用（`confirm` 为设备鉴权，其余为工作人员鉴权），字段与状态完全相同。`sites/workload` 的 `assists` 字段返回本站 `requested` 与 `approved`（等待终端确认）数量。

## 本地接口

服务只绑定 IPv4 回环地址，使用 JSON POST 请求。路径为 `/v1/<操作>`，空请求传 `{}`。工作人员用 `Authorization: Bearer …`，设备用 `X-Terminal-Secret`，席位操作同时带设备头和 `X-Member-Session`。状态错误返回 `error.code` 与 `error.message`，凭据失败统一用 `identity_unavailable`。接口响应禁止缓存。跨主机部署需要独立受信任的加密接入层。读取资料只能通过当前已验证席位，前端须在退席时清除先前显示的信息。

对网络中断导致的未确认领用，先确认申请状态；若已领用，请用新口令登录。领取码和设备密钥不会再次返回。工作人员不得把口令、领用码或设备密钥写入申请原因、诊断日志或共享文件。审计按序号增量读取，同一次分页可沿用第一页的 `through` 以获得稳定的上限。

## 备份与恢复

在原库上运行 `backup --output ./snapshot.sqlite` 创建一致性备份，以 `--db ./snapshot.sqlite` 运行 `inspect` 检查。原密钥应另行备份。运行 `restore --output ./recovered.sqlite` 可将备份恢复到新文件，并设置新的管理员口令。恢复会隔离旧教学点、设备、工作人员口令、席位、未领用的申请和未完成的协助办理，保存名册、协助登记及历史。对照有效名册和人员授权后逐点启用，再设置工作人员的新口令、部署新终端和发放学员凭据。备份和恢复都拒绝覆盖已存在的文件。

## 本地检查

```sh
python3 -B -m unittest discover -s tests -v
python3 -m compileall -q lessonpass
PYTHONPATH=. python3 -B tests/acceptance.py
PYTHONPATH=. python3 -B tests/acceptance_assist.py
```

最后两条用临时数据库启动真正的本地服务：`acceptance.py` 领取新凭据、在两站验证席位变化、结束席位并查询审计；`acceptance_assist.py` 验证协助登录全流程，重点复现两名学员先后同用一台终端时终端核验到的身份，以及工作人员先确认后变更/撤回资格时的收回与重新办理。夹具均为虚构。`tests/test_assist.py` 覆盖登记、两次人工确认、终端就座、结果查询、三类资格闸门、各类撤销联动、并发确认与终端控制台。
