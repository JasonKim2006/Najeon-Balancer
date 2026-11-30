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


# ── 최근 게임 분석 (추정 실력)
#   최근 게임(솔랭·자랭·일반)에서 같이 매칭된 사람들의 티어 평균 = 그 사람의 실제 실력대
#   (롤 매칭은 비슷한 실력끼리 붙이므로 일반게임만 하거나 오래 쉰 사람도 실력이 드러남)
SKILL_QUEUES = {420: "솔랭", 440: "자랭", 400: "일반", 480: "스위프트", 490: "빠른대전", 430: "블라인드"}
NORMAL_QUEUES = {400, 480, 490, 430}
MMR_MAX_GAMES = 10         # 분석할 최근 게임 수
MMR_SAMPLE = 4             # 게임마다 티어를 확인할 다른 플레이어 수
MMR_WIN_BONUS = 60         # 이긴 게임 +60, 진 게임 −60
MMR_MIN_GAMES = 4          # 이 판수 이상 분석돼야 반영
MMR_WEIGHT = 0.6           # 최종 점수에서 추정 실력 비중 (나머지는 현재 랭크)
PEAK_WEIGHT = 0.3          # 지난 시즌 티어가 현재보다 높을 때 섞는 비중


def rank_part(p: dict) -> float | None:
    """현재 랭크 점수 (티어 LP환산 + 승률 보정 − 자랭만). 언랭이면 None."""
    if p.get("tier") is None:
        return None
    s = base_score(p["tier"], p.get("division"), p.get("lp", 0))
    w, l = p.get("wins", 0) or 0, p.get("losses", 0) or 0
    adj_wr = (w + WINRATE_PRIOR_GAMES * 0.5) / (w + l + WINRATE_PRIOR_GAMES)
    s += (adj_wr - 0.5) * WINRATE_WEIGHT
    if p.get("queue") == "FLEX":
        s -= FLEX_PENALTY
    return s


def score_parts(p: dict) -> dict:
    """최종 점수와 구성 요소."""
    r = rank_part(p)
    peak = p.get("peak_score")
    if peak:                                   # 지난 시즌이 더 높았으면 끌어올림 (낮추지는 않음)
        r = peak - 100 if r is None else max(r, (1 - PEAK_WEIGHT) * r + PEAK_WEIGHT * peak)
    m = p.get("mmr") if (p.get("mmr_games") or 0) >= MMR_MIN_GAMES else None
    if r is None and m is None:
        s, pen = UNRANKED_SCORE, 0
    elif m is None:                            # 분석 전: 예전 방식 (솔랭 휴식 감점)
        pen = inactivity_penalty(p.get("last_played"))
        s = r - pen
    else:                                      # 분석 후: 어떤 게임이든 마지막 게임 기준, 감점 절반
        pen = inactivity_penalty(p.get("last_any")) * 0.5
        s = (m if r is None else (1 - MMR_WEIGHT) * r + MMR_WEIGHT * m) - pen
    return {"score": round(s, 1), "rank": r, "mmr": m, "penalty": pen}


def skill_score(p: dict) -> float:
    return score_parts(p)["score"]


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


# ───────────────────────── 챔피언 / 숙련도 / 승부 예측 ─────────────────────────
_CHAMP_ALIAS = {"미포": "MissFortune", "트페": "TwistedFate", "블츠": "Blitzcrank", "마이": "MasterYi",
                "케틀": "Caitlyn", "트타": "Tristana", "문도": "DrMundo", "쓰레기": "Thresh", "카타": "Katarina",
                "럭스": "Lux", "오공": "MonkeyKing", "카이사": "Kaisa", "자르반": "JarvanIV", "벨코즈": "Velkoz",
                "초가스": "Chogath", "카직": "Khazix", "르블": "Leblanc", "레넥": "Renekton", "누누": "Nunu"}


def _norm(t: str) -> str:
    return "".join(ch for ch in t.lower() if ch.isalnum())


class Champions:
    """Data Dragon 챔피언 목록 (한글·영어 이름 검색)."""
    def __init__(self, data: dict):
        self.version = data["version"]
        self.list = data["champions"]                    # [{key:"Ahri", id:103, ko:"아리", en:"Ahri"}]
        self.by_id = {c["id"]: c for c in self.list}
        self.by_key = {c["key"]: c for c in self.list}

    @classmethod
    def load(cls, cache_path: str | None = None, max_age: float = 3 * 86400) -> "Champions":
        if cache_path and os.path.exists(cache_path) and time.time() - os.path.getmtime(cache_path) < max_age:
            with open(cache_path, encoding="utf-8") as f:
                return cls(json.load(f))
        get = lambda u: json.load(urllib.request.urlopen(urllib.request.Request(
            u, headers={"User-Agent": "naejeon-balancer/1.0"}), timeout=15))
        v = get("https://ddragon.leagueoflegends.com/api/versions.json")[0]
        base = f"https://ddragon.leagueoflegends.com/cdn/{v}/data"
        en, ko = get(f"{base}/en_US/champion.json")["data"], get(f"{base}/ko_KR/champion.json")["data"]
        data = {"version": v, "champions": sorted(
            ({"key": k, "id": int(c["key"]), "en": c["name"], "ko": ko.get(k, c)["name"]} for k, c in en.items()),
            key=lambda c: c["ko"])}
        if cache_path:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        return cls(data)

    def find(self, text: str | None) -> dict | None:
        """'아리', 'ahri', '미포', '누누' → 챔피언. 못 찾으면 None, 비어 있으면 None."""
        q = _norm(text or "")
        if not q:
            return None
        if q in _CHAMP_ALIAS:
            return self.by_key.get(_CHAMP_ALIAS[q])
        for c in self.list:                                   # 정확히 일치
            if q in (_norm(c["ko"]), _norm(c["en"]), _norm(c["key"])):
                return c
        hits = [c for c in self.list if _norm(c["ko"]).startswith(q) or _norm(c["en"]).startswith(q)]
        return hits[0] if len(hits) == 1 else None            # 앞글자로 하나만 걸리면 OK


MASTERY_BASE = 50_000       # 숙련도 이 점수면 보정 0
MASTERY_SLOPE = 40          # 숙련도 10배마다 ±40점
MASTERY_MIN, MASTERY_MAX = -120, 80
PREDICT_SCALE = 800         # 팀 평균 점수 차이 → 승률 (평균 100점 차 ≈ 57%, 400점(1티어) 차 ≈ 76%)


def mastery_adj(points: int | None) -> float:
    """챔피언 숙련도 → 점수 보정. 거의 안 해본 챔피언 약 −70, 5만점 0, 50만점 +40, 최대 +80."""
    import math
    pts = max(points or 0, 1000)
    return max(MASTERY_MIN, min(MASTERY_MAX, MASTERY_SLOPE * math.log10(pts / MASTERY_BASE)))


def win_probability(blue: list[float], red: list[float]) -> float:
    """각 팀 선수별 (실력 + 라인 + 챔피언) 점수 → 블루 승률."""
    diff = sum(blue) / len(blue) - sum(red) / len(red)
    return 1 / (1 + 10 ** (-diff / PREDICT_SCALE))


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

    def mastery(self, puuid: str, platform: str, champ_id: int) -> dict:
        """챔피언 숙련도 {points, level, last}. 한 번도 안 했으면 0점."""
        m = self.get(f"https://{platform}.api.riotgames.com/lol/champion-mastery/v4/champion-masteries/"
                     f"by-puuid/{puuid}/by-champion/{champ_id}")
        if not m:
            return {"points": 0, "level": 0, "last": None}
        return {"points": m.get("championPoints", 0), "level": m.get("championLevel", 0),
                "last": m.get("lastPlayTime")}

    def rank_score(self, puuid: str, platform: str) -> float | None:
        entries = self.get(f"https://{platform}.api.riotgames.com/lol/league/v4/entries/by-puuid/{puuid}") or []
        by_q = {e["queueType"]: e for e in entries}
        e = by_q.get("RANKED_SOLO_5x5") or by_q.get("RANKED_FLEX_SR")
        if not e:
            return None
        sc = base_score(e["tier"], e.get("rank"), e.get("leaguePoints", 0))
        return sc - (FLEX_PENALTY if e is by_q.get("RANKED_FLEX_SR") and "RANKED_SOLO_5x5" not in by_q else 0)

    def analyze(self, puuid: str, platform: str | None = None, rank_cache: dict | None = None,
                pace: float = 1.5, log=print) -> dict:
        """최근 게임 분석 → 추정 실력. rank_cache: {puuid: 점수 또는 None} (다른 플레이어 티어 캐시)."""
        plat = platform or PLATFORM
        mregion = PLATFORM_REGION.get(plat, "asia")
        cache = rank_cache if rank_cache is not None else {}
        ids = []
        for q in SKILL_QUEUES:
            ids += self.get(f"https://{mregion}.api.riotgames.com/lol/match/v5/matches/by-puuid/"
                            f"{puuid}/ids?queue={q}&count={MMR_MAX_GAMES}") or []
            time.sleep(pace)
        num = lambda mid: int(mid.rsplit("_", 1)[-1]) if mid.rsplit("_", 1)[-1].isdigit() else 0
        ids = sorted(set(ids), key=num, reverse=True)[:MMR_MAX_GAMES]     # 최신순
        games = []
        for mid in ids:
            m = self.get(f"https://{mregion}.api.riotgames.com/lol/match/v5/matches/{mid}")
            time.sleep(pace)
            if not m:
                continue
            info = m["info"]
            parts = info.get("participants", [])
            me = next((x for x in parts if x.get("puuid") == puuid), None)
            if not me:
                continue
            others = sorted((x for x in parts if x.get("puuid") != puuid),
                            key=lambda x: x.get("teamId") == me.get("teamId"))   # 상대팀 먼저
            scores, looked = [], 0
            for o in others:
                if len(scores) >= MMR_SAMPLE or looked >= MMR_SAMPLE + 3:
                    break
                op = o.get("puuid")
                if not op or op == "BOT":
                    continue
                if op not in cache:
                    cache[op] = self.rank_score(op, plat)
                    looked += 1
                    time.sleep(pace)
                if cache[op] is not None:
                    scores.append(cache[op])
            if len(scores) < 2:
                continue
            end = info.get("gameEndTimestamp") or (info.get("gameStartTimestamp", 0) + info.get("gameDuration", 0) * 1000)
            games.append({"q": info.get("queueId"), "win": bool(me.get("win")), "end": end,
                          "est": sum(scores) / len(scores) + (MMR_WIN_BONUS if me.get("win") else -MMR_WIN_BONUS)})
        out = {"mmr": None, "mmr_games": len(games), "mmr_wins": sum(g["win"] for g in games),
               "normal_games": sum(g["q"] in NORMAL_QUEUES for g in games),
               "normal_wins": sum(g["win"] for g in games if g["q"] in NORMAL_QUEUES),
               "ranked_games": sum(g["q"] in (420, 440) for g in games),
               "last_any": max((g["end"] for g in games), default=None)}
        if games:
            out["mmr"] = round(sum(g["est"] for g in games) / len(games))
        return out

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
