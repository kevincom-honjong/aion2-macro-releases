# CONTRACTS_대시보드.md — 다른 영역이 쓰는 인터페이스 중 ★바꾸고 싶지만 안 바꾼 것★

작성: 대시보드 세션, 2026-09-12. 기존 인터페이스는 전부 ★그대로 유지★ 했다.
한 항목 = 대상 영역 / 현재 형태 / 원하는 형태 / 이유.

---

## 1. 매크로 ack 에 상태·사유를 실을 수 있게 (유실·거부를 대시보드에 보이기)
> **처리 완료: 2026-09-12 양쪽 구현(서버 ack_cmd · 매크로 notify_dropped). INTEGRATION_LOG C1**
- 대상 영역: 아이온2 매크로 (`src/lc/report_module.py`, `loot.py`)
- 현재 형태: `POST /command/{pc}/ack/{id}` 본문 없음 → 서버는 무조건 `acked`. WS 는 `{"type":"ack","command_id":N}`.
- 원하는 형태: 본문(또는 WS 프레임)에 선택 필드 `{"status":"acked"|"cancelled"|"rejected", "why":"..."}`. 없으면 지금처럼 `acked`. 서버는 `cancelled`/`rejected` 를 `status` 칼럼에 그대로 적고 이력 방송 → 대시보드가 이미 `cancelled` 를 ⛔ 로 그린다.
- 이유: 매크로가 「이전 명령 처리 중」으로 거부하거나 오버라이드로 큐를 버릴 때 서버·대시보드가 그걸 ★전혀 못 본다★(사고 523·NOW.md 0-Q). 서버 쪽은 하위 호환으로 받을 준비를 할 수 있고, 매크로가 보내기 시작하면 바로 보인다.

## 2. 파섹 주소록 쓰기 인증을 API 키에서 떼기
> **처리 완료: 2026-09-13 세션 로그인만(API 키·토큰 401). 도구 parsec_multi.py 가 비번으로 로그인해 보낸다. INTEGRATION_LOG D5**
- 대상 영역: 관제컴 도구 `src/updater/parsec_multi.py` (대시보드 영역이 아님 — 팜뷰/운영 쪽)
- 현재 형태: `POST /parsec/map` 을 `X-Api-Key`(매크로 공용 키)로 부른다. 서버는 `check_api_key or check_session` 둘 다 허용.
- 원하는 형태: 세션 쿠키(대시보드 로그인) 또는 쓰기 전용 토큰(`X-Parsec-Token`, 서버 env). `GET` 은 그대로.
- 이유: 매크로 API 키는 공개 exe 에 각인돼 유출 전제다. 그 키로 주소록을 덮으면 다음 `switch_launcher` 가 ★남의 호스트★ 로 파섹 접속을 시도한다. 서버가 먼저 바꾸면 이 도구가 깨지므로 도구가 새 인증을 쓰기 시작한 뒤에 서버가 API 키 경로를 닫는다.

## 3. FarmView 일괄 명령의 `pc:"all"` 을 서버가 거부하게
> **처리 완료: 2026-09-12 맨몸 all 400 · 8대↑ `confirm_fleet`(FV_FLEET_N) · 팜뷰 `send_cmd` 가 싣는다. 시험 I4·J2. INTEGRATION_LOG B3**
- 대상 영역: 팜뷰 (`src/farmview/fvdash.py` `/dash/cmd`, `index.html` confirm)
- 현재 형태: `POST /api/fv/command {"cmd":"stop","pc":"all"}` 이면 서버가 카드 목록으로 펼쳐 한 대씩 보낸다. 응답 `ok` 는 이제 ★전부 성공일 때만★ true, 부분 성공은 `partial:true`(2026-09-12 변경, 하위 호환: 키 추가만).
- 원하는 형태: 팜뷰가 목록을 펼쳐 `pc:["PC-01","PC-02",...]` 로 보내고, 서버는 `"all"` 을 400 으로 거부. 대상 수 상한(예: 24)과 `confirm_fleet:true` 필드.
- 이유: A7(함대 전체 명령 금지)이 대시보드 큐에는 걸려 있는데 FV 경로는 토큰 하나로 72장이 나간다. 판정이 서버 한 곳에 있어야 「글자는 지키고 뜻은 어기는」 우회가 없다. 팜뷰 UI 가 confirm 을 두고 있어 지금 당장 위험하진 않다.

## 4. FarmView snapshot 의 `raw` 제거 또는 옵션화
> **처리 완료: 2026-09-12 `?raw=1` 일 때만. FV_API.md 갱신. 시험 I3. INTEGRATION_LOG B4**
- 대상 영역: 팜뷰 (`fvdash.py` — 받자마자 `c.pop("raw")`)
- 현재 형태: 카드마다 `raw`(59필드, 응답의 약 53%, 계정 이메일·전화·peer_id·lan_url 포함)를 항상 보낸다.
- 원하는 형태: 기본에서 빼고 `?raw=1` 로만. 또는 화이트리스트(`last_active`·`acct_nick`·`_rot`).
- 이유: 팜뷰가 받자마자 버리므로 폴링 10초마다 182KB 를 만들고 압축하고 버린다. 정적 토큰 하나로 열리는 경로에 PII 를 실을 이유가 없다. `FV_API.md:166` 의 「안전망」 문장도 같이 고쳐야 한다.

## 5. FarmView 값 뜻 정정 (이번에 서버가 고침 — 팜뷰가 알아야 할 것)
> **처리 완료: 2026-09-12 팜뷰 `pull_events` 가 truncated 를 이어 읽는다(최대 5장, 시험 J3). `slots_today` 재계산은 같은 규칙이라 유지. INTEGRATION_LOG B5**
- 대상 영역: 팜뷰
- 현재 형태(2026-09-12 이후): `today.slots_done` = `completed && today!==false` (대시보드와 같은 규칙, 어제 완주를 오늘로 안 센다). `global.totals.bugs` = ★물리 PC 단위★ 합(카드 합산 3배 부풀림 제거). `/api/fv/events` 는 잘릴 때 경계 초를 통째로 다음 장으로 미룬다(같은 초 유실 없음).
- 원하는 형태: 팜뷰가 자체 재계산(`slots_today`, PC 단위 bugs)을 걷어내고 서버 값을 그대로 써도 된다. `truncated:true` 면 쉬지 말고 다음 장을 부른다(문서 규약인데 지금 안 지킨다).
- 이유: 같은 값을 두 곳에서 다른 규칙으로 세면 답이 갈린다(실제 사고: 던전 탭만 분모 840). 서버가 정본이다.

## 6. 업데이터 큐 + 팜뷰 큐로 같은 재시작이 두 번 (B-CQ5)
> **처리 완료: v4 9f27627 — 서버 혼자 막는다. 팜뷰 계약 변경 없음 (2026-09-24 확인)**
- 대상 영역: 팜뷰 (`/api/fv/command` 업데이트 큐 ↔ 업데이터 `/updater/command`)
- 현재 형태: 대시보드가 업데이터 행(`ucmd_id`)과 팜뷰 큐 항목(`ucmd`, 밖으로는 안 나감)을 짝으로 만든다. ★먼저 집는 쪽만★ 가져간다 — `main._updcmd_take`: 팜뷰가 목록에서 집으면 업데이터 행은 `fv_claimed` 로 빠지고, 업데이터가 먼저 가져가면 팜뷰 큐에서 뺀다(`_fv_q_drop_ucmd`). 재배포 뒤엔 DB 에서 복구(`fv_id`).
- 원하는 형태: 없음(제안 1 «id 공유 + 먼저 받은 쪽만» 을 서버 안에서 했다 — 팜뷰는 따로 claim 을 부르지 않는다).
- 지키는 시험: `server/tests/test_fv_found.py`(R-5 등) · `test_breaker_v2.py` · `test_refute_v2p*`·`v3`.

## 7. 텔레그램 중계 응답 — «처리됨» 과 «실패» 를 가른다 · 음소거 뚫기 (TG7 후속, 2026-09-24 주인님 결정)
> **서버는 코드에 넣음(미배포) — 시험 `server/tests/test_tg_hard.py` 25 · 변이 7/7(hard) + 7/7(차단 reason) + 5/5(은퇴 id, #114). 매크로 쪽 짝은 CONTRACTS_아이온2 C4-b·C4-c(lc 2a448ed)**
- 대상 영역: 아이온2(매크로 `lc/report_module._tg_body_ok` · `lc/config.py` 텍스트·캡차 사진 폴백)
- 응답 뜻 (`POST /telegram/send/{pc}` · `POST /telegram/photo/{pc}`):
  - `200 {ok:true, message_id}` = 보냈다.
  - `200 {ok:false, muted:true, reason:"muted", minutes_left}` = ★처리됨(보내지 않기로 결정됨)★ — 클라이언트는 ★자기 봇으로 직접 보내지 않는다★. 생략은 그 PC 로그에 «[텔레그램] 중계 생략(음소거 N분 남음)».
  - ★`403 {detail:"차단 상태에서는 정지 안내만 전송됩니다", reason:"blocked"}`★ (차단 테넌트 — 만료·킬스위치) = ★처리됨★, 직접 보내지 않는다. 텍스트·사진 ★같은 문구·같은 reason★(2026-09-24 — 예전 사진은 detail 없는 `Forbidden` 이라 키 오류와 못 갈라 매크로가 `/telegram/status` 를 다시 물었다). 차단 테넌트는 ⛔ 로 시작하는 정지 안내 ★텍스트★만 통과(사진은 늘 이 403).
  - ★`429 {detail:"정지 안내 전송 상한", reason:"blocked_cap"}`★ = 차단 테넌트의 ⛔ 정지 안내 시간당 3 초과 — 이것도 차단이다(처리됨). 자기 봇으로 폴백하면 상한이 뚫린다.
  - ★`reason` 글자 셋 = 계약: `"muted"` · `"blocked"` · `"blocked_cap"`★ (lc e32c01f `report_module.TG_MUTED`·`TG_BLOCKED`·`TG_BLOCKED_CAP`) — 매크로는 ★대소문자까지 그대로★ 맞춰 보고, 빈 reason 은 «없음». 서버 정본 `main._TG_REASON_*` · 시험 `tests/test_contracts.py` t_tg_reasons(값을 못 박음, 변이 7/7).
  - ★한국어 `detail` 문구는 그대로 둔다★ — 1.1.1006 이전 판 매크로가 문구로 맞춰 본다(`lc/report_module._TG_BLOCKED_DETAIL`). 새 판은 `reason` 을 먼저 본다.
  - 그냥 `403 {detail:"Forbidden"}`(reason 없음) = ★키 문제★(미등록 키·probe 잠금 IP) — 차단이 아니다 → 직접 전송 폴백. probe 잠금 IP 에는 차단 키라도 reason 을 안 준다(키 추측 오라클 방지, 2026-08-06).
  - ★은퇴 id (2026-09-24 #114 B-TG5)★ — 보통 알림은 `200 {ok:false, muted:true, reason:"muted", retired:true, minutes_left:0}` = ★처리됨★(음소거와 ★같은 reason★ — 새 글자를 만들면 옛·새 매크로가 «그 밖의 ok:false» 로 읽고 직접 보내 은퇴가 뚫린다). 강제 알람(⛔·🚨·`hard`)·캡차 사진은 ★그대로 중계★(살아 도는 기계가 사람을 부르는 중). 어느 쪽이든 카드·이벤트 행은 안 만든다(`/alert` 와 같은 규칙). 시험 `tests/test_tg_hard.py` R-1~R-4.
  - 직접 전송 폴백은 ★그 밖★ 만: 네트워크 오류·타임아웃·reason 없는 403·다른 4xx·`503 {reason:"disabled"}`(중계 꺼짐)·`502 {reason:"send_failed"}`·그 밖의 5xx.
- ★C4-b 문구 (SHARED_ISSUES_아이온2 «TG7 … C4-b 에 넣을 문구» 를 여기 정본으로)★: 매크로는 `send_telegram_text(force=True)` 와 답 기다리는 사진(캡차 `expect_reply=1`)에만 `hard` 를 싣는다(텍스트 본문 `true` / 사진 폼 `"1"`), 그 밖엔 칸 자체가 없다. 매크로가 «처리됨» 으로 보고 폴백하지 않는 응답 = 200 + (`reason:"muted"` 또는 `muted:true`) → «음소거로 생략» · 403 + `reason:"blocked"` / 429 + `reason:"blocked_cap"` (옛 판은 텍스트 403 정지 안내 문구) → «차단으로 생략». 그 밖은 직접 전송 폴백. 서버 판정 한 곳: `main._tg_hard`(음소거 뚫기) · `main._tg_blocked_tenant`·`_tg_blocked_resp`(차단 응답).
- 음소거를 뚫는 것 — 규칙은 서버 `main._tg_hard` 한 곳(두 창구 같이):
  - 본문(사진은 캡션)이 `⛔`·`🚨` 로 시작 (2026-09-11부터).
  - ★`hard:true`★ — 텍스트는 JSON 본문 `"hard": true`(1·"1"·"true"·"yes" 도), 사진은 폼 `hard=1`. 주인님 «음소거라도 올리기» — 매크로 1.1.1006 이 강제 알람(지역차단·재접속 중 캡차·스트리밍 비번 등)에 싣는다. false·0·"0"·"false"·빈 값은 못 뚫는다.
  - ★사진 `expect_reply=1`(캡차) 은 늘★ — 주인님 «항상 올리기». 예전엔 사진 창구에 음소거 확인이 아예 없어 ★우연히★ 나갔다 — 이제 명시 규칙. 대신 ★답을 안 기다리는 사진은 음소거면 텍스트와 같은 200 muted★(2026-09-24 현재 매크로 사진 호출부는 캡차 하나뿐, `lc/config.py:4504`).
- ★차단이 hard 보다 먼저★ (아이온2 권고 채택): 차단 테넌트는 hard·expect_reply 로도 못 뚫는다 — ⛔ 정지 안내만. 사진은 차단이면 늘 403.
- 이유: TG7 — 매크로가 muted 를 「중계 실패」로 읽어 PC 옛 토큰으로 직접 보내 음소거가 뚫렸다(주인님이 끄라신 PC 에서 알림이 계속 옴). 강제 알람은 반대로 음소거에 먹히면 안 된다(사람을 세워놓는 알람).

## 8. 매크로 새 status `surface` (#208, 2026-09-25 주인님 «표층 중인데 대기라고 뜬다»)
> **서버는 코드에 넣음(미배포) — 시험 `server/tests/test_surface_208.py` 15 · 변이 10/10. 매크로 짝은 프로그램 방(`report_status("surface")`, 회랑과 같은 방식)**
- 대상 영역: 아이온2(매크로 `/status`) · 팜뷰(스냅샷 `status`·`by_status`·명령표 `expect_status`)
- 형태: `status: "surface"` = 표층 세션 중. 대시보드 카드 «표층 진입중», 모양은 회랑과 같다(`STATUS_CFG.surface`). 서버 순환은 `ROT_SESSION` — 사냥 확인이 아니라 세션 대기(명령 안 보냄, 90분 상한), 무보고 300초면 박제(회랑과 같다). 순환 말 «표층 진입중»(`ROT_ST_KOR`). 노는 PC 자동진행은 건너뛴다(`AUTO_IDLE_BUSY`). 명령 추적 `start`·`surface` 의 기대 상태에 `surface`.
- 순환 작업(`ROT_TASKS`)이 아니므로 `ROT_TASK_BUSY_ST` 에는 안 넣었다 — 작업 순환 중 표층이면 «딴 일»(20분 대기) 로 읽는 게 맞다.
- 팜뷰가 할 일: 자기 «하는 중» 목록(`farmview/fvdash.py ACT_ST`)에 `surface` 를 `corridor` 옆에(FV_API «알아둘 것»).
- 같이 고친 것: FV 명령표 파서가 줄 끝 `// 주석` 달린 `CMD_TRACK` 줄을 버려 `surface` 명령이 팜뷰 명령 목록에 없었다(S-15 가 키 수를 본다).

## 10. `/bugs/image/{fn}` 보기용 JPEG (2026-09-27 Railway 나가는 바이트 1위 — 한 장 ≈1.1MB PNG)
- **기본은 그대로** — 쿼리 없으면 원본 PNG 바이트(에이전트 `bugpull`·템플릿 수확은 무손실이 필요하다).
- 새 선택: `?fmt=jpg[&q=40..90(기본 80)][&w=160..1280]` → `image/jpeg`. 실측 1280x720: q80 ≈ 1/9, w=640 q=70 ≈ 1/33.
  JPEG 이 원본보다 크거나(작은 단색 크롭) 변환을 못 하면 원본 PNG(못 한 때만 `X-Fmt-Fallback: png`).
- 모든 응답 `Cache-Control: private, max-age=604800, immutable` (파일명에 시각 — 안 바뀐다).
- 대시보드 버그 패널 썸네일은 `?fmt=jpg&q=70&w=640`, 클릭은 원본. **보기만 하는 에이전트(alarmshot·bugshots)는 `?fmt=jpg` 를 붙이면 된다(프로그램 방).**
- 지키는 시험: `tests/test_bugimg_mem.py` B-1..B-14.

## 11. 버그스샷 정리(나이) · 숨은 대시보드엔 안 보낸다 (#271, 2026-09-27 주인님 «쓸모없이 쌓인다» · «라이브 안 쓰는데»)
- **정리** (업로드 때 그 pc_id + 30분마다 전체, 첫 판은 부팅 30분 뒤). ★종류는 매크로와 한 표★ — 정본 `lc/bug_kinds.py`,
  서버 거울 `server/bug_kinds.py`(`tests/test_bug_kinds_mirror.py` 가 표·코드를 대조, 다르면 빨강 → `cp ../../lc/bug_kinds.py bug_kinds.py`).
  tag = 서버 이름 `{pc}_{ts}_{원래이름}` 에서 `{pc}_{ts}_` 를 두 겹까지 벗긴 것. `upload-harvest` = tag 마다 최신 6장 **나이 무관 영구** ·
  `upload-learn`·`local-learn` = 120장 + 7일 · 그 밖(`upload-incident`·표에 없는 옛 파일) = 48시간(최신 6장·40장 상한은 그대로) ·
  이름에서 시각을 못 읽으면 나이로 안 지움.
  ★표를 따른 결과(의도)★: flyout 이 아닌 `lc08`·`lc09`·`switch-pl2` 는 이제 «최신 6장 영구» 가 아니라 48시간 —
  매크로는 실패 없는 `lc08`/`lc09` 를 더는 올리지 않는다(`local`, PC 의 bugs_local 에만).
- 업로드 저장은 임시 이름 `.{이름}.{난수}.part` → fsync → `os.replace` (목록·보기·OCR 훑기는 `.png` 만 본다 — 반쪽 파일이 안 보인다).
  저장 실패(EIO 등)는 **500** 이고 임시 파일도 지운다. 죽은 쓰기의 `.part` 는 한 시간 뒤 훑기가 지운다.
- 메모리: 업로드한 스샷은 fsync 뒤 페이지 캐시에서 내린다(`posix_fadvise DONTNEED`) · 한 시간마다 `malloc_trim(0)`
  (+1h 실측: cg_file 17→83MB · anon +12.6MB 는 trim 으로 전부 회수).
- 핀: `POST /bugs/pin/{fn}?on=1|0` (main 세션) → settings `bug_pins`, 정리가 절대 안 지운다. 핀을 못 읽으면 그 판은 안 지운다.
- 미리보기: `GET /diag/bugs_prune` (main) — 지금 훑으면 지울 수·바이트(종류별). ★배포 직후 30분 안에 읽어 본다.★
- **WS `/ws`**: 접속 주소에 `?h=1|0&e=1|0`(숨김·iframe). 화면은 숨음/보임이 바뀔 때 `{"t":"vis","h":0|1}` 을 보낸다
  (`document.hidden` 또는 창 크기 0). 서버는 25초마다 모든 소켓에 ping(숨어도) — 화면은 보일 때 90초·숨었을 때 180초 무수신이면 다시 붙는다. 숨은 소켓엔 `state`·`state_diff`·`log`·`cmd_history`·`char_info`·`corridor_progress`·`nightmare_progress` 를 안 보내고
  `alert`(소리)·`ping` 만 보낸다. 보이는 소켓이 하나도 없으면 상태를 만들지도 않는다. 보이게 되면 새 판을 만들어 보낸다.
- `/diag/egress` `ws_clients`: 소켓마다 ip(첫 홉)·ua·origin·embedded·hidden·tx·age_s — 누가 붙어 있는지 여기서 본다.
- 지키는 시험: `tests/test_bug_retention_ws.py` R-1..R-22 · W-1..W-13 · `tests/test_bug_kinds_mirror.py` K-1..K-4 · `tests/test_bugimg_mem.py` B-15..B-17 · M-10..M-12 · R-23.

## 12. Banned account slots (#276, 2026-09-27)
- Setting `banned_accts` (server-managed; card ids, account 1 = no suffix). Seeded once with the owner's 10 slots only if never written.
- Card: banned slot → `banned:true`, `status_label:"정지(OUT)"`, account fields emptied; status forced `no_account` unless the macro is live on that slot (then status kept so it can be commanded/switched away). Siblings carry `banned_slots:[n]`. Totals (`_fv_pc_excluded`, JS `isExcludedPc`) exclude it.
- Rotation (`_rot_acct_excluded`) never picks it. `_dispatch_macro_command` (409) and `_rot_send` refuse switch_launcher/switch_account if any of acct_no/label/chrome_label/acct_label targets a banned slot, or if no target on a PC with bans; acct_tour/find_host get `accounts` = non-banned list.
- Macro read: `GET /banned_accts/{pc}` (X-Api-Key) → `{pc, loaded, slots, labels, label}`. `loaded:false` (settings read failed at boot and on the retry) → `slots`/`labels` are `null`, NOT `[]` — the macro keeps its cached list. Admin POST/DELETE answer 503 while not loaded (writing would erase the stored list). Admin: GET/POST `/admin/banned_accts`, DELETE `/admin/banned_accts/{acct}`; `/rotate` GET has `banned`.
- Delivery gate: poll `GET /command/{pc}` and WS reconnect drain call `_drop_undeliverable` (pin_reset version gate + `_drop_banned_cmd`). A queued switch_launcher/switch_account into a banned slot (queued before the ban) is cancelled with a `warning` log line «[명령] #id … 배달 안 함(취소) — … (#276)» on that PC; queued acct_tour/find_host have banned slots stripped at delivery (`enrich_cmd_args`). set_account is not gated (card declaration only).
- Not covered server-side: macro-local switches (acct_tour.json resume, recovery replay, etc.) — the macro must read `GET /banned_accts/{pc}`.

### 12-b. FV proposal (NOT applied — waiting on the FarmView side via 아이온2)
FarmView shows «계정 없음» for a banned slot because `_fv_pc_view` (main.py) builds an explicit field list. Proposed change to `FV_API.md` (canonical) + `farmview/docs/FV_API.md` (copy), pc object:
```
"banned":       bool     # #276 운영정책 이용 제한 슬롯. true 면 status 보다 먼저 「정지(OUT)」로 그린다
"banned_slots": [int]    # 같은 물리 PC 의 정지 계정 번호(1=본계정). 없으면 []
```
- Additive only; `status` values unchanged (banned card: `no_account`, or the real status if the macro is live on that slot).
- Totals: banned slots are already excluded (`_fv_pc_excluded`), so `global.totals` needs no change; the §excluded-cards paragraph (~FV_API.md 642–655) would list 「정지(#276)」 next to 은퇴·계정없음.
- FarmView side (farmview room): `fvdash.py` status label (~471, 519) → «정지(OUT)» when `banned`.
- Server side once agreed: add the two keys in `_fv_pc_view`, update both FV_API.md copies in the same commit, and extend `tests/test_contracts.py` + `farmview/tests/test_integration_contracts.py`.

### 12-c. Dashboard shows OUT slots as disabled (#456, 2026-10-14 owner «정지(out 된거 대시보드에 비활성해놔 햇걸려»)
- UI only. No new server field, no macro change, no FV API change — the existing card keys `banned` / `banned_slots` (§12) already carry everything. FarmView needs nothing new; if it wants the same look it already has the two keys per §12-b.
- Dashboard (`HTML_DASHBOARD`): OUT card = grey (not red) + dashed border + dimmed body + «⛔ 비활성» note, no pulse; account tabs of an OUT slot are struck-through/grey and sorted after the active tabs (only inside one PC's stack — the PC grid order itself is untouched, owner rule 2026-08-20); the account menu button of an OUT slot is `disabled`; `fullAccountSwitch`, multi-select «계정 N 으로» and «전부 1번으로» skip an OUT target with a toast. Server `_ban_check_cmd` stays the authority (409 for switch_launcher/switch_account) — the client guard only explains before the click.
- Single source on the client: `outSlotsOf(base)` (union of `banned_slots` and a banned card's own number) + `outLast(items)`.
- Left as is on purpose: card context menu / selection on a banned card (needed to switch OUT of a slot the macro is still live on, #441) · 카드만(`set_account`) buttons (server allows it deliberately) · header online counts.
- Tests: `tests/test_out_disabled.py` OD-1..OD-17 (18 checks) · `tests/test_banned_accts.py` J-3.

### 12-d. Silent macro shown on the card + `/diag/status_trail` (#457, 2026-10-15 owner «죽엇는데 어비스사냥한다고 떠잇고»)
- Dashboard/server only — no macro change, no new `/status` key, no FV API change (`_fv_pc_view` keeps its explicit list). `_macro_silent_s` was already on every card; it is in `STATE_VOLATILE` so a card that did not change never carried a fresh value to the page, and the page never read it. A crashed macro therefore kept showing its last status (e.g. «어비스 사냥») for up to `MACRO_SILENT_TIMEOUT` = 900 s.
- Rule (server `_silent_minutes` = page `_silM`, pinned equal by `tests/test_silent_457.py` SL-18): card status not in `offline|no_account|other_account`, not a banned slot without `macro_live`, and `_macro_silent_s` > `MACRO_SILENT_WARN_S` = 90 → «⚠ N분째 무보고» chip + «마지막 <상태>» label + no pulse. 90 s = 3 missed heartbeats (30 s; healthy max seen 47 s). The card is re-sent through `_card_key` (`__ms`) only when the minute value changes (same method as the updater «N분전», `__ua`), so healthy fleets add zero diff traffic.
- `GET /diag/status_trail[?pc=PC-01&n=20]` (main session, read-only): server-received status transitions per PC — `at` (UTC, server receive) · `from` · `to` · `via` ws|http · macro `last_active` · slot · map · progress; last 40 per PC, heartbeats not recorded. For «what did the macro actually send and when».
- Tests: `tests/test_silent_457.py` SL-1..SL-19 (20 checks) · `tests/test_push.py` P-3/P-4 unchanged.

### 12-e. Armed rotation on an offline / banned PC (#458, 2026-10-16 owner «11번 정지 out … 정지됐는데 왜 대시보드에 활성화되잇는거야»)
- Dashboard/server only — no macro change, no new `/status` key, no FV API change. Cause: `_rot_step_pc` hunting branch `if not active: return` (사고 611: no clock release) keeps `_ROT[PC].stage=hunting` forever once the macro is gone, and the #276 banned guard needed a live `active` card, so PC-11 stayed armed (41048 s) and drew a purple «🔁 순환» after it was registered 정지(OUT).
- Engine (`_rot_step_pc`, right after the #276 guard): stage hunting|tasking + no active card + EVERY card of the physical PC `banned` → quiet `_rot_stop(routine=True)` (fact-based, not clock-based; multi-account PCs with any non-banned card stay armed; switching untouched). Re-arm = ▶시작 after un-banning.
- Card (`rotChip(pc, silM)`): status offline|no_account|other_account, or banned slot without `macro_live`, or silent minutes `_silM` > 0 → grey «🔁 순환 · 보고 없음» / «· N분째 무보고», no pulse (live armed PCs unchanged, incl. pulsing switching).
- Live data change for this order (not code): `POST /admin/banned_accts {accts:[PC-11]}` + `POST /rotate/PC-11 {on:false}` — server settings only, no macro command.
- Tests: `tests/test_rot_offline_458.py` RO-0..RO-11 (12 checks).

### 12-f. Hero «정지 O / 정지 X» next to «구독 O / 구독 X» (#459, 2026-10-17 owner «여기에 분류중에 정지 X 정지 O 이분류 두개도 추가해줘»)
- Dashboard page only — no server/macro/FV change (`/summary`, `/api/fv/snapshot` untouched; `tests/test_ban_counts_459.py` BC-13). The only O/X «분류» on the dashboard is the hero box `dk-hero-sub` (구독 O : / 구독 X :) — two more rows `dk-h-ban-on` / `dk-h-ban-off` under it, same shape, one size smaller (4 rows).
- Unit = account card (칸), one function `dkBanCount()` over `state` (same population as the 구독 count: fake PCs, retired and 계정없음 cards excluded): **정지 O** = cards with `banned` + banned slots that have no card yet (`outSlotsOf`, #456) · **정지 X** = every other account card. Filled in `dkHero` before its «no non-excluded PC → return» so an all-banned fleet still shows 정지 O.
- Not done (not asked in those words): clicking the rows does not filter the card grid.
- Tests: `tests/test_ban_counts_459.py` BC-1..BC-13 (13 checks, incl. real `/status` rows).

## 13. `/api/fv/kina_adjust` — 고른 카드가 진실 (2026-09-27 아이온2, 더하기만)
거래 #07963787(1억9천)의 매니아 글 계정은 PC-21c 였지만 ★주인님이 팜뷰에서 PC-02b 를 골랐다★(드롭다운 기본값은 PC-10b 였고,
고르기 직전 PC-02 를 세 번 봤다) → 키나는 실제로 PC-02b 에서 나갔다. ★팜뷰가 보낸 `pc_id` = 넘긴 계정의 진실, 글 계정은 계획★.
- 서버는 카드를 고르지 않는다 — 본문 `pc_id` 에서 뺀다.
- **`why.booked_pc`**(선택) = 매니아 글 계정 카드. 달라도 ★막지 않는다★(200, `pc_id` 에서 뺌) — 그 카드 로그에 info 한 줄
  «창고 키나 카드 다름» 만. 「모르면 막기」 스위치는 두지 않는다(지웠다).
- `database.move_kina_adjust(tid, to_pc)` + 부팅 `_kina_fix_moves`(`KINA_MOVES_20260927`) = 장부 줄 한 줄을 다른 카드로 옮기는 길
  (판독이 판매를 모르는 쪽만 고침 · 같은 번호·금액이 두 줄이면 안 옮김 · 멱등). 이 거래는 한 번 PC-21c 로 옮겼다가(boot 053ca0bc)
  주인님 선택이 확인돼 같은 길로 PC-02b 로 되돌렸다. 한 방향 줄만 둔다(둘 다 두면 부팅마다 왔다 갔다).
- 시험: `tests/test_kina_move.py`.

## 14. `/status` 카드 `_kina_adj_tids` (2026-09-27 아이온2 — 매니아 창구가 판매를 두 번 빼지 않게, 더하기만)
- 모든 카드에 ★늘★ 목록(`list[str]`, 없으면 `[]`): 지금 `_total_kina` 에 ★`_kina_read_at` 판독 뒤★ 들어간 `kina_adjust` 차감의 tid, 기록 순.
- 규칙은 서버 차감 규칙(`database._kina_after_read`)과 같다: 기록 시각 > 판독 이고, `why.hand_at`(인계)이 있으면 인계도 > 판독.
  판독 시각 = `kina_read.read_srv`(= `_kina_read_at`), 없는 옛 매크로 카드는 `collected_at`.
- 새 게임 판독이 그 카드를 바꾸면 저절로 빈다. `_kina_read_at` 은 ★움직이지 않는다★(게임 판독 시각 그대로).
- 판매를 옮기면(`move_kina_adjust`) tid 가 카드를 따라간다.
- 창구 쓰는 법: 판독 값에서 내 판매를 뺄 때, 그 tid 가 이 목록에 있으면 이미 빠진 값이다 — 또 빼지 않는다.
- 시험: `tests/test_kina_move.py` KM-27~33.

## 15. 🔭 스카우터 알람 — 서버 안 (주인님 #288, 2026-09-27)
#270 에서 스카우터 프로세스를 폐기하며 끊긴 텔레그램(「🔭 스카우터: PC — 이유」)을 서버가 다시 보낸다. 새 엔드포인트 없음.
- 조건·유예·재알림 = `server/scout_alarm.py`(순수) · 배선 = `main._scout_loop`(60초, 부팅 뒤 120초 대기, `SCOUT_ALARM=off` 로 끔).
- 대상: main 테넌트만. 음소거·은퇴 PC 는 안 알리고 떼죽음 셈에도 안 넣는다. 보내기 성공 때만 카드 로그 `[스카우터] …` + 대시보드 알람 이벤트 + 장부 표시(실패하면 다음 틱에 다시).
- 사망 = offline 또는 (일하는 상태[어비스·던전·회랑 포함] + WS 끊김 + 서버 수신 6분 무소식) — 한 사고(`dead`) 한 번. 시각은 서버 수신 `_updated_at`(매크로 시계 안 씀). 완료 면제는 `daily_progress[].today` 가 거짓이 아닌 슬롯만.
- 3대↑ 15분 안 새로 죽으면 `함대` 이름으로 한 번(쿨다운 30분, 부팅 때 이미 죽은 PC 제외). 버그 스샷은 새 파일 이름으로 감지, PC+종류(마지막 타임스탬프 뒤 꼬리)로 묶는다.
- 장부: 설정 `scout_alerted`(서버 관리 — 일반 POST 금지). 재배포해도 같은 고장을 6시간 안에 다시 안 울린다.
- 시험: `tests/test_scout_alarm.py`(가상 시계).

## 16. 「본인 확인 필요」 보류 — 사고 667 (2026-09-29)
- 매크로 → 서버: 명령 ack 본문 `{"status":"cancelled","why":"… 본인 확인 필요(사고 667) …"}` — 표식 글자 `본인 확인 필요(사고 667)` = lc `loot.IDVERIFY_HOLD_TAG` = main `IDVERIFY_HOLD_TAG`. 둘 중 하나를 바꾸면 이 보류가 조용히 꺼진다.
- 서버: 그 ack 를 받으면 그 ★물리 PC★(`_base_pc`) 에 보류(설정 `idverify_hold`, 서버 관리 — 재배포해도 남음). 순환이 무장돼 있으면 routine 한 줄 「계정N 본인 확인 필요 — 순환 멈춤」 으로 멈춘다(⛔ 7분 알람 없음 — 매크로가 이미 알렸다). 스카우터는 그 PC 의 ★버그스샷 알람만★ 뺀다(구조 실패 등 — 새 이름·유예 둘 다). ★죽음(offline·무보고)·error·errors·재접속·떼죽음 셈은 그대로 운다★(#288 — 조용한 알람 금지).
- 보이게: `/status` 카드(그 물리 PC 카드 전부)에 `idverify_hold: {"since": "<UTC ISO Z>", "acct": N, "pc": "PC-09b"}` · 대시보드 카드에 칩 «🪪 본인 확인 필요 · 계정N». 풀리면 칸이 사라진다.
- 12시간 알림: 보류가 12시간째면 텔레그램 ★한 번★ «PC-XX 계정N 본인 확인 대기 N시간째 …»(보낸 뒤 `reminded` 를 설정에 적음 — 실패·음소거면 다음 틱에 다시, 보낸 뒤로는 재배포해도 안 보냄). 스카우터 틱이 돈다(`SCOUT_ALARM=off` 면 같이 꺼짐).
- 푸는 손잡이: 사람 명령 경로(`_dispatch_macro_command` — 대시보드·FV API·ops)의 `start`·`switch_launcher`·`switch_account`. `stop` 은 안 푼다. `acked` 에 실린 표식·표식 없는 cancelled 는 보류가 아니다.
- 시험: `tests/test_idverify_667.py`.

## 19. `/pkt/*` 패킷 기록기 중계 (2026-12-02 주인님 — 본컴은 내부망 불가, Railway 가 store-and-forward)
- `POST /pkt/up?sid=&seq=&kind=pcap|mark|shot|log&name=` — 본문 = 원 바이트(gzip 이어도 그대로 저장), **X-Api-Key 필수**(403). sid ≤64·name ≤80, 글자 `[A-Za-z0-9_.-]`(점만으로 된 이름 거절) 아니면 400. 본문 > 4MB 413. 같은 (sid,seq) 재업로드 = 200 `{"dup":true}`(덮지 않음). 저장 `/data/pkt/<sid>/<seq:08d>_<kind>_<name>`.
- 총량 500MB 넘으면 가장 오래된 세션부터 통째로 퇴출(로그 한 줄), 가장 새 세션은 안 지움 — 그 세션만으로 넘으면 507.
- `GET /pkt/list?sid=&after=<seq>` → `{"items":[{seq,kind,name,size,t}]}` · sid 생략 시 `{"items":[],"sessions":[{sid,count,size,last_t}]}` · `GET /pkt/get?sid=&seq=` → 바이트(404) · `POST /pkt/del?sid=&upto=<seq>` → `{"deleted":n}`. 세 개는 X-Api-Key **또는** 세션(401).
- 대시보드 화면·OpenAPI·내보내기·백업에 안 나온다. 본문은 로그에 안 남긴다. 구현 `server/pkt_relay.py` · 시험 `server/tests/test_pkt_relay_1202.py`.

## 20. `/pkt/state` — PC 별 마지막 값 하나 (2026-12-02 아이온2·패킷 방, 정본 제안 `src/pktrec/PROPOSAL_pkt_state.md`)
- `POST /pkt/state?pc=<PC>` — 본컴 리더. **X-Api-Key**(403). 본문 = JSON **객체** 한 장(UTF-8), > 64KB 413. `pc` 는 `[A-Za-z0-9_.-]{1,64}`(점만 불가) 아니거나 JSON 객체가 아니면 400. 200 `{"ok":true}`. PC 수 상한 500(새 PC 는 507).
- `GET /pkt/state/<PC>` → `{"pc","received_at":<서버 시계 초>,"state":{올린 것 그대로}}` · 올린 적 없으면 404. `GET /pkt/state` → `{"pcs":[{"pc","received_at","phase","char"}]}`. 둘 다 X-Api-Key 또는 세션(401).
- PC 마다 마지막 값 하나만, **메모리에만**(재배포하면 비고 리더가 10초 안에 다시 올린다). 이력 없음. 본문은 뜯지 않고 그대로 돌려준다(필드가 늘어도 서버 무수정). `received_at` 은 서버 시계 — 읽는 쪽이 `서버 지금 − received_at` 으로 낡음 판단. 대시보드 UI 없음.
- 구현 `server/pkt_relay.py` · 시험 `server/tests/test_pkt_state_1202.py`.

## 21. `/pkt/state/<PC>` v2 · `/pkt/unknowns/<PC>` · `/pkt/reader/version` (2026-12-03 주인님 — 본컴 패킷 리더. 정본 = `src/pktrec/PROPOSAL_pkt_state.md` 맨 위 + `statev2.py`)
- `POST /pkt/state/<PC>` — **X-Api-Key**(403). 본문 JSON 객체 ≤ 64KB(413). 합치는 법은 `statev2.apply` 를 그대로 옮긴 `pkt_relay.apply`(시험 EQ-1 이 정본과 무작위 대조): `full:true`+`state` = 표 통째 교체 · `base`+`set[[경로,값]]`+`del[경로]` = base 가 서버 seq 와 같을 때만(**del 먼저**, 그다음 set) 아니면 **409 `{"seq":<서버 seq|null>}`** · `sum` = 통째 교체 + `sum_at`(서버 시계) · `ev[]` = 사건 뒤에 붙임(`received_at` 더함, PC 당 200개, `png` 는 마지막 하나만). 200 `{"ok":true}`. v≠2·seq/state 빠짐·꼴 오류·JSON 아님·pc 형식 오류 400. 합친 표 > 256KB 413(직전 값 유지). PC 수 상한 500(507). `pc` 는 경로가 정본.
- `GET /pkt/state/<PC>` → `{pc, seq, received_at(서버 시계), t, pkt_age, hb_age, state, sum, sum_at, events[], age_s}` (`age_s` = 서버 지금 − received_at 정수, 모름 10^9 — 덧붙임). 없으면 404. `GET /pkt/state` → `{pcs:[{pc, received_at, age_s, phase, cur, char}]}`. 둘 다 X-Api-Key 또는 세션(401).
- v1 `POST /pkt/state?pc=`(전체 JSON 덮어쓰기)는 옛 리더용으로만 남음 — v2 꼴(seq 0·사건 없음)로 감싸 저장.
- **디스크 보존**: PC 별 최신 cur(표·sum·사건)를 바뀐 때만 3초 간격으로 `/data/pkt_state.json`(원자 쓰기)에 저장, 기동 때 복원. 파일이 없거나 깨졌거나 v2 꼴이 아니면 그 PC 는 비어 시작 → 리더가 409 를 받고 full 을 보낸다. `received_at` 은 저장된 서버 시각 그대로라 재기동 동안 `age_s` 가 자란다.
- `POST /pkt/unknowns/<PC>?name=` — 하루 묶음(바이트 그대로). **X-Api-Key**(403), 본문 ≤ 5MB(413)·빈 본문 400. PC 마다 **최근 5개**만(디스크 `/data/pkt_unknowns/<PC>/unk_<ms>_<name>`) · PC 수 상한 500. `GET /pkt/unknowns/<PC>` → `{pc,items:[{name,size,t}]}` · `?name=` → 바이트(404). GET 은 키 또는 세션.
- `GET /pkt/reader/version` → `{ver,url,sha256,pcs:[…]}` (기본 빈 값). X-Api-Key 또는 세션(401). `POST /pkt/reader/version` — **세션 전용**: `ver`≤40자 · `url` 은 `https://`(≤300) · url 이 있으면 `sha256`(64자리 16진수, 소문자로 저장) 필수 · `pcs` PC 이름 ≤100개, 아니면 400. 저장은 설정 KV `pkt_reader`(서버 관리 키 — 일반 `/setting` 으로는 못 씀).
- 설정 `pkt_info_pcs`(콤마 목록 `PC-01,PC-02`, 기본 빈값): 매크로가 `GET /setting/pkt_info_pcs`(X-Api-Key)로 읽는다(MACRO_READABLE_SETTINGS). 저장은 세션 `POST /setting/pkt_info_pcs`(상한 600자).
- 대시보드 화면·OpenAPI·내보내기·백업에 안 나온다. 구현 `server/pkt_relay.py` · 시험 `server/tests/test_pkt_diff_1203.py`(+ 옛 `test_pkt_state_1202.py`·`test_pkt_relay_1202.py`).
- **리더 무소식 감지(2026-12-04 아이온2)**: 리더 감독이 10분마다 `GET /pkt/reader/version?pc=<PC>&ver=<자기 버전>`(X-Api-Key)을 부르면 서버가 PC 별로 «마지막 호출 시각(서버 시계)·ver» 를 기억한다(세션 조회·pc 없음·나쁜 pc 는 기록 안 함, 응답 모양은 그대로, 디스크 보존에 포함). `POST /pkt/reader/version` 은 `set_at`(ver·url·sha256 이 바뀐 서버 시각 — pcs 만 바꾸면 그대로)을 같이 저장한다.
  - **판정** `GET /pkt/reader/health[?pc=]`(키 또는 세션) → `{target:{ver,pcs,set_at}, pcs:[{pc,ok,alarms[],state_age_s,ver_call_age_s,reader_ver,target_ver,swap}], thresholds}` · `GET /pkt/state/<PC>` 에도 같은 행이 `reader` 로 붙는다. 나이는 정수(모름 10^9).
  - `alarms`(겹칠 수 있음): `child_stalled` = state 2분(120s)+ 없는데 version 호출은 5분(300s) 안에 옴(감독 살아있고 자식 멈춤) · `supervisor_gone` = state 2분+ 없고 version 호출도 5분(300s)+ 없음(한 번도 못 본 PC 포함) · `swap_failed` = 목표 ver 가 정해졌고(`pcs` 가 비면 모든 PC, 아니면 그 목록) 바꾼 지 5분(300s)+ 지났는데(2026-12-04 주인님 «25분이나…» 로 줄임 — 리더 확인 주기 2분 기준, 그 판이 깔리기 전엔 일찍 울 수 있음) 리더가 말한 ver 가 목표와 다름. `swap` = na|pending|ok|failed.
  - 한계: state 가 신선하고 version 호출만 없으면 경보를 내지 않는다(ver_call_age_s 로만 보인다). 시험 `test_pkt_diff_1203.py` HL-1~15.

- **GET `/pkt/state/<PC>` 쿼리(2026-12-12, Railway 나가는 바이트)**: 기본 응답에 `events` 없음(`events_n` 만). `?events=1` 전부(사건마다 `seq`) · `?events=last` 마지막 하나 · `?since=<seq>` — 서버 seq 와 같으면 `{pc,seq,received_at,events_n,age_s,reader,unchanged:true}` 만(events=1 과 같이 쓰면 seq>since 사건만). `?chars=cur` — `state.chars` 에 `state.cur` 항목만(cur 가 chars 에 없으면 `{}`), 나머지 state 는 그대로; 이때 `since` 의 «바뀜» 은 슬림 본문(state·sum·`events=last` 면 마지막 사건)의 해시로 가른다(다른 캐릭·t/pkt_age/hb_age 변화는 안 센다, 신선도는 received_at/age_s). 해시 기록은 서버 메모리 — 재부팅 뒤 첫 요청은 전부 준다.
- 캐릭터 표 «패킷 로스터» 열: `/characters` 의 `pkt_roster` {odd,odd_bonus,kina,at} 통과(매크로 `pkt_publish` 가 싣는 새 char_info 키).