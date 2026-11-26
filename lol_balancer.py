#!/usr/bin/env python3
"""
롤 내전 팀 밸런서
- 플레이어 10명의 Riot ID(닉#태그)를 넣으면 솔랭 티어/LP/승률/판수를 Riot API로 가져와
  실력 점수(MMR 추정치)를 계산하고, 가능한 모든 5:5 조합(126가지)을 비교해
  점수 차이가 가장 작은 팀을 추천합니다.

사용법:
  export RIOT_API_KEY=RGAPI-xxxx
  python lol_balancer.py players.txt
  python lol_balancer.py --demo            # API 없이 예시 데이터로 테스트

players.txt 형식 (한 줄에 한 명, # 뒤에 태그 필수):
  Hide on bush#KR1
  친구닉#KR1 = G2 50          <- '=' 뒤는 수동 입력(언랭/부캐 보정용). 티어 디비전 LP
  다른친구#0000 = M 120        <- 마스터 이상은 디비전 없이 LP만
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
import time
import urllib.parse
import urllib.request
import urllib.error


def load_env(path=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
    """같은 폴더의 .env 파일(KEY=값)을 환경변수로. 봇·웹·CLI 공통."""
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip().removeprefix("export ").strip(), v.strip().strip('"\''))


load_env()

# ───────────────────────── 설정 ─────────────────────────
PLATFORM = os.environ.get("DEFAULT_SERVER", "kr").lower()   # 기본 서버
REGION = "asia"     # account-v1 라우팅 (계정 조회는 어느 지역이든 결과 동일)

# 서버 → match-v5 라우팅 지역
PLATFORM_REGION = {"kr": "asia", "jp1": "asia",
                   "na1": "americas", "br1": "americas", "la1": "americas", "la2": "americas",
                   "euw1": "europe", "eun1": "europe", "tr1": "europe", "ru": "europe", "me1": "europe",
                   "oc1": "sea", "sg2": "sea", "tw2": "sea", "vn2": "sea"}
SERVER_NAMES = {"KR": "kr", "NA": "na1", "EUW": "euw1", "EUNE": "eun1", "JP": "jp1", "OCE": "oc1",
                "BR": "br1", "LAN": "la1", "LAS": "la2", "TR": "tr1", "RU": "ru", "ME": "me1",
                "SG": "sg2", "TW": "tw2", "VN": "vn2"}


def server_label(platform: str) -> str:
    return next((k for k, v in SERVER_NAMES.items() if v == platform), platform.upper())

TIERS = ["IRON", "BRONZE", "SILVER", "GOLD", "PLATINUM", "EMERALD",
         "DIAMOND", "MASTER", "GRANDMASTER", "CHALLENGER"]
TIER_SHORT = {"I": "IRON", "B": "BRONZE", "S": "SILVER", "G": "GOLD",
              "P": "PLATINUM", "E": "EMERALD", "D": "DIAMOND",
              "M": "MASTER", "GM": "GRANDMASTER", "C": "CHALLENGER"}
DIVS = {"IV": 0, "III": 1, "II": 2, "I": 3, "4": 0, "3": 1, "2": 2, "1": 3}

UNRANKED_SCORE = 1300      # 언랭일 때 기본값 (대략 실버~골드 사이)
WINRATE_WEIGHT = 400       # 승률 보정 강도 (보정 승률 60% → +40점)
WINRATE_PRIOR_GAMES = 20   # 판수 적을 때 승률을 50% 쪽으로 당기는 정도
FLEX_PENALTY = 100         # 솔랭 없고 자랭만 있을 때 감점
INACTIVE_GRACE_DAYS = 14   # 마지막 솔랭 후 이 기간까지는 감점 없음
INACTIVE_PER_DAY = 1.0     # 그 이후 하루당 감점
INACTIVE_MAX = 150         # 최대 감점 (디비전 1.5칸)


def days_since(ts_ms):
    return None if not ts_ms else max(0, (time.time() * 1000 - ts_ms) / 86_400_000)


def inactivity_penalty(ts_ms) -> float:
    """오래 쉬면 손이 굳는다: 2주 이후 하루 1점씩, 최대 150점."""
    d = days_since(ts_ms)
    if d is None:
        return 0
    return min(INACTIVE_MAX, max(0, d - INACTIVE_GRACE_DAYS) * INACTIVE_PER_DAY)


# ───────────────────────── 점수 계산 ─────────────────────────
def base_score(tier: str, division: str | None, lp: int) -> int:
    """티어를 'LP 환산 점수'로. 아이언4 0LP = 0, 디비전 한 칸 = 100, 마스터 0LP = 2800."""
    t = TIERS.index(tier)
    if t >= TIERS.index("MASTER"):
        return 2800 + lp           # 마스터/그마/챌은 LP가 연속이므로 LP만 사용
    return t * 400 + DIVS[division] * 100 + lp


def skill_score(p: dict) -> float:
    """티어 점수 + 승률 보정 (판수가 적으면 승률 영향 축소)."""
    if p.get("tier") is None:
        return UNRANKED_SCORE
    s = base_score(p["tier"], p.get("division"), p.get("lp", 0))
    w, l = p.get("wins", 0), p.get("losses", 0)
    adj_wr = (w + WINRATE_PRIOR_GAMES * 0.5) / (w + l + WINRATE_PRIOR_GAMES)
    s += (adj_wr - 0.5) * WINRATE_WEIGHT
    if p.get("queue") == "FLEX":
        s -= FLEX_PENALTY
    s -= inactivity_penalty(p.get("last_played"))
    return round(s, 1)


def tier_label(p: dict) -> str:
    if p.get("tier") is None:
        return "언랭"
    t = p["tier"].capitalize()
    if TIERS.index(p["tier"]) >= TIERS.index("MASTER"):
        lab = f"{t} {p.get('lp', 0)}LP"
    else:
        lab = f"{t} {p.get('division')} {p.get('lp', 0)}LP"
    return lab + (" (자랭)" if p.get("queue") == "FLEX" else "")


# ───────────────────────── 라인 ─────────────────────────
LANES = ["TOP", "JUNGLE", "MID", "ADC", "SUPPORT"]
LANE_KO = {"TOP": "탑", "JUNGLE": "정글", "MID": "미드", "ADC": "원딜", "SUPPORT": "서폿"}
LANE_EMOJI = {"TOP": "🗡️", "JUNGLE": "🌲", "MID": "🔮", "ADC": "🏹", "SUPPORT": "🛡️"}
_LANE_ALIAS = {
    "TOP": ["탑", "top", "t"], "JUNGLE": ["정글", "jungle", "jg", "jgl", "j", "정"],
    "MID": ["미드", "mid", "m", "middle"], "ADC": ["원딜", "바텀", "봇", "adc", "ad", "bot", "bottom", "원"],
    "SUPPORT": ["서폿", "서포터", "서포트", "sup", "supp", "support", "spt", "서"]}
SUB_LANE_PENALTY = 50      # 부라인으로 가면 감점
OFF_LANE_PENALTY = 150     # 주/부라인이 아닌 라인으로 가면 감점


def parse_lane(text: str | None) -> str | None:
    if not text or not text.strip():
        return None
    t = text.strip().lower()
    for lane, names in _LANE_ALIAS.items():
        if t == lane.lower() or t in names:
            return lane
    raise ValueError(f"라인 '{text}'를 모르겠어요. 탑/정글/미드/원딜/서폿 중에 골라주세요")


def lane_penalty(p: dict, lane: str | None) -> int:
    main, sub = p.get("main_lane"), p.get("sub_lane")
    if not lane or not main or lane == main:
        return 0
    return SUB_LANE_PENALTY if lane == sub else OFF_LANE_PENALTY


def _result(players, a, b, lanes, cost):
    sa = sum(players[i]["score"] - lane_penalty(players[i], lanes.get(i)) for i in a)
    sb = sum(players[i]["score"] - lane_penalty(players[i], lanes.get(i)) for i in b)
    return {"cost": cost if cost is not None else abs(sa - sb), "a": list(a), "b": list(b),
            "sa": round(sa, 1), "sb": round(sb, 1), "lanes": dict(lanes)}


def balance_lanes(players: list[dict], top_n: int = 3) -> list[dict]:
    """라인이 정해진 10명 (라인당 2명) → 같은 라인 두 명은 서로 다른 팀. 2^4 = 16가지 비교."""
    by_lane = {L: [i for i, p in enumerate(players) if p.get("lane") == L] for L in LANES}
    if any(len(v) != 2 for v in by_lane.values()):
        raise ValueError("라인마다 정확히 2명씩 있어야 해요")
    lanes = {i: p["lane"] for i, p in enumerate(players)}
    out = []
    for mask in range(16):
        a, b = [by_lane[LANES[0]][0]], [by_lane[LANES[0]][1]]      # 탑 1번은 블루 고정 (대칭 제거)
        for j, L in enumerate(LANES[1:]):
            x, y = by_lane[L]
            if mask >> j & 1:
                x, y = y, x
            a.append(x)
            b.append(y)
        out.append(_result(players, a, b, lanes, None))
    out.sort(key=lambda r: r["cost"])
    return out[:top_n]


def _best_lanes(players, team):
    """한 팀 5명에게 감점이 가장 적게 라인 배정."""
    best = None
    for perm in itertools.permutations(LANES):
        pen = sum(lane_penalty(players[i], L) for i, L in zip(team, perm))
        if best is None or pen < best[0]:
            best = (pen, dict(zip(team, perm)))
            if pen == 0:
                break
    return best


def balance_auto(players: list[dict], top_n: int = 3) -> list[dict]:
    """라인을 안 정한 10명 → 팀 나누기 + 주/부라인 기준 자동 라인 배정."""
    out = []
    for team_a in itertools.combinations(range(10), 5):
        if 0 not in team_a:
            continue
        team_b = tuple(i for i in range(10) if i not in team_a)
        pa, la = _best_lanes(players, team_a)
        pb, lb_ = _best_lanes(players, team_b)
        r = _result(players, team_a, team_b, {**la, **lb_}, None)
        r["cost"] = abs(r["sa"] - r["sb"]) + 0.5 * (pa + pb)     # 각자 편한 라인일수록 우선
        out.append(r)
    out.sort(key=lambda r: r["cost"])
    return out[:top_n]


# ───────────────────────── Riot API ─────────────────────────
class RiotAuthError(Exception):
    pass


class RiotBadPuuid(Exception):
    """PUUID는 API 키마다 다르게 암호화됨 → 키를 바꾸면 예전 PUUID는 400 에러."""


class Riot:
    def __init__(self, key: str):
        self.key = key

    def get(self, url: str):
        for attempt in range(5):
            req = urllib.request.Request(url, headers={
                "X-Riot-Token": self.key.strip(),
                "User-Agent": "naejeon-balancer/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:                       # 속도 제한 → 기다렸다 재시도
                    wait = int(e.headers.get("Retry-After", "5"))
                    print(f"  (요청 제한, {wait}초 대기)")
                    time.sleep(wait)
                    continue
                if e.code == 404:
                    return None
                if e.code == 400 and "/by-puuid/" in url:
                    raise RiotBadPuuid(url)
                if e.code in (401, 403):
                    body = e.read().decode("utf-8", "replace")[:200]
                    path = urllib.parse.urlparse(url).path
                    print(f"[Riot {e.code}] {path}\n  응답: {body}\n  사용 중인 키: {self.key.strip()[:14]}...")
                    raise RiotAuthError(f"Riot API가 요청을 거부했어요 ({e.code}). "
                                        f"키가 만료됐거나 잘못 들어갔을 수 있어요. 봇 터미널에 자세한 내용이 찍혀요.")
                raise
        raise RuntimeError("재시도 횟수 초과")

    def get_account(self, riot_id: str) -> dict:
        """'닉#태그' → {puuid, gameName, tagLine}"""
        if "#" not in riot_id:
            raise ValueError("닉네임#태그 형식으로 입력해주세요 (예: Hide on bush#KR1)")
        name, tag = (x.strip() for x in riot_id.rsplit("#", 1))
        acc = self.get(f"https://{REGION}.api.riotgames.com/riot/account/v1/accounts/"
                       f"by-riot-id/{urllib.parse.quote(name)}/{urllib.parse.quote(tag)}")
        if acc is None:
            raise ValueError(f"'{riot_id}' 계정을 찾을 수 없어요 (닉/태그 확인)")
        return acc

    def fetch_player(self, riot_id: str) -> dict:
        return self.fetch_by_puuid(self.get_account(riot_id)["puuid"])

    def detect_platform(self, puuid: str) -> str:
        """랭크 기록이 있는 서버 찾기 (기본 서버 먼저, 없으면 주요 서버 순서대로)."""
        order = [PLATFORM] + [p for p in ("kr", "na1", "euw1", "eun1", "jp1", "oc1", "br1",
                                          "la1", "la2", "tr1", "ru", "me1", "sg2", "tw2", "vn2")
                              if p != PLATFORM]
        for plat in order:
            if self.get(f"https://{plat}.api.riotgames.com/lol/league/v4/entries/by-puuid/{puuid}"):
                return plat
        return PLATFORM

    def fetch_by_puuid(self, puuid: str, platform: str | None = None) -> dict:
        """PUUID 기준 조회 (닉네임을 바꿔도 그대로 추적됨)."""
        acc = self.get(f"https://{REGION}.api.riotgames.com/riot/account/v1/accounts/"
                       f"by-puuid/{puuid}") or {"puuid": puuid}
        name, tag = acc.get("gameName", "?"), acc.get("tagLine", "?")
        plat = platform or PLATFORM
        mregion = PLATFORM_REGION.get(plat, "asia")
        entries = self.get(f"https://{plat}.api.riotgames.com/lol/league/v4/"
                           f"entries/by-puuid/{acc['puuid']}") or []
        by_q = {e["queueType"]: e for e in entries}
        p = {"id": f"{acc.get('gameName', name)}#{acc.get('tagLine', tag)}", "tier": None, "server": plat}
        summ = self.get(f"https://{plat}.api.riotgames.com/lol/summoner/v4/"
                        f"summoners/by-puuid/{acc['puuid']}")
        if summ:
            p.update(icon=summ.get("profileIconId"), level=summ.get("summonerLevel"))
        e, q = by_q.get("RANKED_SOLO_5x5"), "SOLO"
        if e is None:
            e, q = by_q.get("RANKED_FLEX_SR"), "FLEX"
        if e:
            p.update(tier=e["tier"], division=e["rank"], lp=e["leaguePoints"],
                     wins=e["wins"], losses=e["losses"], queue=q)
        # 마지막 솔랭 게임 시각 (match-v5: 목록 1개 + 상세 1개)
        ids = self.get(f"https://{mregion}.api.riotgames.com/lol/match/v5/matches/"
                       f"by-puuid/{acc['puuid']}/ids?queue=420&count=1")
        if ids:
            m = self.get(f"https://{mregion}.api.riotgames.com/lol/match/v5/matches/{ids[0]}")
            if m:
                info = m["info"]
                p["last_played"] = info.get("gameEndTimestamp") or (
                    info["gameStartTimestamp"] + info["gameDuration"] * 1000)
        return p


# ───────────────────────── 입력 처리 ─────────────────────────
def parse_manual(spec: str) -> dict:
    """'G2 50', 'GOLD II 50', 'M 120', '언랭' 같은 수동 입력 해석."""
    parts = spec.upper().split()
    if not parts or parts[0] in ("UNRANKED", "언랭"):
        return {"tier": None}
    tok = parts[0]
    tier = TIER_SHORT.get(tok) or (tok if tok in TIERS else None)
    div, rest = None, parts[1:]
    if tier is None:                                   # 'G2' 처럼 붙여 쓴 경우
        for k in sorted(TIER_SHORT, key=len, reverse=True):
            if tok.startswith(k) and tok[len(k):] in DIVS:
                tier, div = TIER_SHORT[k], tok[len(k):]
                break
    if tier is None:
        raise ValueError(f"티어를 이해하지 못했어요: '{spec}'")
    if TIERS.index(tier) < TIERS.index("MASTER") and div is None:
        div, rest = rest[0], rest[1:]
    div_roman = {"4": "IV", "3": "III", "2": "II", "1": "I"}.get(div, div)
    lp = int(rest[0]) if rest else 0
    return {"tier": tier, "division": div_roman, "lp": lp, "queue": "MANUAL"}


def load_players(path: str) -> list[tuple[str, str | None]]:
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            rid, _, manual = line.partition("=")
            rid = rid.strip()
            if "#" not in rid:
                raise ValueError(f"'{rid}' 에 #태그가 없어요 (예: 닉네임#KR1)")
            out.append((rid, manual.strip() or None))
    return out


# ───────────────────────── 팀 나누기 ─────────────────────────
def balance(players: list[dict], top_n: int = 3):
    """10명 → 5:5 전체 조합(126가지)을 다 비교. 점수합 차이가 작은 순으로 top_n개."""
    n = len(players)
    idx = range(n)
    results = []
    for team_a in itertools.combinations(idx, n // 2):
        if 0 not in team_a:          # A팀에 0번 고정 → 대칭 중복 제거
            continue
        team_b = tuple(i for i in idx if i not in team_a)
        sa = sum(players[i]["score"] for i in team_a)
        sb = sum(players[i]["score"] for i in team_b)
        # 1순위: 합계 차이, 2순위: 각 팀 최고 에이스 차이(캐리 한 명 몰림 방지)
        ace_gap = abs(max(players[i]["score"] for i in team_a) -
                      max(players[i]["score"] for i in team_b))
        results.append((abs(sa - sb) + 0.1 * ace_gap, team_a, team_b, sa, sb))
    results.sort(key=lambda r: r[0])
    return results[:top_n]


def print_result(players, results):
    print("\n=== 플레이어 점수 ===")
    for p in sorted(players, key=lambda p: -p["score"]):
        g = p.get("wins", 0) + p.get("losses", 0)
        wr = f"{p['wins'] / g * 100:.0f}% ({g}판)" if g else "-"
        d = days_since(p.get("last_played"))
        last = f"{d:.0f}일 전" if d is not None else "-"
        print(f"  {p['id']:<24} {tier_label(p):<26} 승률 {wr:<12} 최근 {last:<8} 점수 {p['score']}")

    for k, (_, a, b, sa, sb) in enumerate(results, 1):
        print(f"\n=== 추천 #{k}  (팀 점수 차이 {abs(sa - sb):.0f}) ===")
        for label, team, s in (("블루팀", a, sa), ("레드팀", b, sb)):
            print(f"  [{label}] 합계 {s:.0f}  평균 {s / 5:.0f}")
            for i in sorted(team, key=lambda i: -players[i]["score"]):
                print(f"     - {players[i]['id']}  ({tier_label(players[i])})")


DEMO = [
    ("탑신병자#KR1", "D1 45"), ("미드고자#KR1", "E3 20"), ("정글러#0000", "P1 80"),
    ("서폿장인#KR1", "G2 50"), ("원딜왕#KR2", "M 150"), ("뉴비#KR1", "S4 10"),
    ("부캐임#KR1", "E1 0"), ("칼바람전문#KR1", "언랭"), ("골드탈출#KR1", "G4 90"),
    ("플레찍음#KR1", "P3 30"),
]


def main():
    ap = argparse.ArgumentParser(description="롤 내전 5:5 팀 밸런서")
    ap.add_argument("file", nargs="?", help="플레이어 목록 파일 (한 줄에 Riot ID)")
    ap.add_argument("--demo", action="store_true", help="API 없이 예시 데이터로 실행")
    ap.add_argument("--top", type=int, default=3, help="추천 조합 개수 (기본 3)")
    args = ap.parse_args()

    if args.demo:
        entries = DEMO
    elif args.file:
        entries = load_players(args.file)
    else:
        ap.error("플레이어 파일을 주거나 --demo 를 쓰세요")

    if len(entries) != 10:
        sys.exit(f"플레이어가 {len(entries)}명이에요. 정확히 10명이 필요해요.")

    key = os.environ.get("RIOT_API_KEY")
    need_api = any(m is None for _, m in entries)
    if need_api and not key:
        sys.exit("RIOT_API_KEY 환경변수가 필요해요 (https://developer.riotgames.com 에서 발급).\n"
                 "API 없이 하려면 각 줄에 '= G2 50' 처럼 티어를 직접 적어주세요.")
    riot = Riot(key) if key else None
    try:
        run(entries, riot, args.top)
    except RiotAuthError as e:
        sys.exit(str(e))


def run(entries, riot, top):

    players = []
    for rid, manual in entries:
        if manual:
            p = {"id": rid, **parse_manual(manual)}
            if riot:                      # 수동 티어 + API 승률 같이 쓰기
                try:
                    api = riot.fetch_player(rid)
                    if api.get("tier"):
                        p.update(wins=api["wins"], losses=api["losses"])
                except Exception:
                    pass
        else:
            print(f"조회 중: {rid}")
            p = riot.fetch_player(rid)
        p["score"] = skill_score(p)
        players.append(p)

    print_result(players, balance(players, top))


if __name__ == "__main__":
    main()
