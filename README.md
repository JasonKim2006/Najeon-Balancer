# 내전메이커 · 롤 내전 팀 밸런서

리그 오브 레전드 내전(커스텀 게임) 10명을 가장 공정한 5:5로 나눠주는 디스코드 봇 + 웹사이트.

## 기능

- **디스코드 봇**
  - `/등록` — Riot ID + 주/부라인 연결 (서버 자동 감지, PUUID로 저장해서 닉변해도 유지)
  - `/내전` — 라인별 참가 버튼 (라인당 2명 선착순) → 같은 라인 두 명은 서로 다른 팀으로
  - `/팀나누기` — 지금 음성 채널 10명으로 팀 나누기 + 주/부라인 기준 라인 자동 배정
  - `/내정보`, `/라인설정`, `/티어설정`(부캐 보정), `/등록해제`
  - 결과에서 조합 넘기기, 진영 바꾸기, 블루/레드 음성 채널로 자동 이동
- **웹사이트** (봇 실행 시 같이 켜짐, `http://127.0.0.1:8000`)
  - 디스코드 모집 현황 실시간 표시 (누가 어느 라인으로 참가했는지, 5초마다 갱신)
  - 라인별 맞대결: 탑~서폿 각 라인에서 블루/레드 중 누가 우세한지
  - 참가자별 라인 고정 또는 자동 배정 (주/부라인 기준)
  - 로비 채팅 붙여넣기, 디코 등록 플레이어 클릭 추가, 봇 결과를 웹에서 보기
  - 웹에서 나눈 결과를 디스코드 채널로 보내기 (조합 넘기기·진영 바꾸기·음성 이동 버튼 포함)

## 점수 계산

| 요소 | 방식 |
|---|---|
| 티어 | LP 환산 (디비전 1칸 = 100, 마스터 0LP = 2800) |
| 승률 | 판수가 적으면 50% 쪽으로 당겨서 보정 (가상 20판 추가) |
| 최근 활동 | 마지막 솔랭 2주 이후 하루 1점 감점, 최대 150점 |
| 자랭만 있음 | −100 |
| 라인 | 부라인 −50, 주/부라인이 아닌 라인 −150 |

모집글은 같은 라인 두 명을 양 팀에 나누는 16가지, 음성 채널은 126가지 조합 × 라인 배정을 전부 비교해서 팀 점수 차이가 가장 작은 3개를 추천합니다.

## 실행

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 값 채우기
python bot.py
```

`.env`:

```
DISCORD_TOKEN=디스코드_봇_토큰
RIOT_API_KEY=RGAPI-...
GUILD_ID=서버ID            # 여러 서버: 111,222 / 비우면 모든 서버(전역 등록)
# DEFAULT_SERVER=kr
```

- Discord 토큰: [Developer Portal](https://discord.com/developers/applications) → Bot → Reset Token
- Riot API 키: [Riot Developer Portal](https://developer.riotgames.com)
- 봇 초대 권한: `bot`, `applications.commands` / View Channels, Send Messages, Embed Links, Move Members

## 파일

| 파일 | 설명 |
|---|---|
| `bot.py` | 디스코드 봇 + 웹 서버 |
| `lol_balancer.py` | Riot API 조회, 점수 계산, 팀 나누기 (CLI로도 실행 가능: `python lol_balancer.py --demo`) |
| `index.html` | 웹사이트 |
| `server.py` | 봇 없이 웹사이트만 실행할 때 |

---
내전메이커는 Riot Games와 무관한 개인 프로젝트이며, Riot Games API를 사용합니다.
