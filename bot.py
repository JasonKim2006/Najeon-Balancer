#!/usr/bin/env python3
"""
내전메이커 디스코드 봇

명령어
  /등록 라이엇아이디     처음 한 번: 내 Riot ID 연결 (PUUID로 저장 → 닉변해도 유지)
  /내정보 [유저]        티어·승률·최근 게임·점수 확인
  /라인설정 주라인 부라인  내 주/부라인 설정
  /티어설정 티어         부캐/언랭 보정 (예: "D2 30", "M 150", "해제")
  /지난시즌 티어         지난 시즌 최고 티어 (현재보다 높으면 반영)
  /갱신 [유저]           전적 + 최근 게임 분석 다시 불러오기
  /등록해제
  /내전                 라인별 참가 버튼 (라인당 2명 선착순) → 10명 차면 [팀 나누기]
  /팀나누기             지금 내가 있는 음성 채널 인원 10명으로 바로 팀 나누기

실행
  pip install -U discord.py
  .env 파일에 DISCORD_TOKEN / RIOT_API_KEY / (선택) GUILD_ID 적기
  python3 bot.py
"""
from __future__ import annotations
import asyncio
import json
import os
import secrets
import sqlite3
import time
from typing import Optional

import discord
from aiohttp import web
from discord import app_commands

import lol_balancer as lb


def load_env(path=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
    """같은 폴더의 .env 파일(KEY=값 한 줄씩)을 읽어 환경변수로 설정."""
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip().removeprefix("export ").strip(), v.strip().strip('"\''))


load_env()
for _k in ("DISCORD_TOKEN", "RIOT_API_KEY"):
    if not os.environ.get(_k):
        raise SystemExit(f"{_k}가 없어요. naejeon 폴더의 .env 파일에 {_k}=... 을 적어주세요.")

TOKEN = os.environ["DISCORD_TOKEN"]
riot = lb.Riot(os.environ["RIOT_API_KEY"])
GUILD_ID = os.environ.get("GUILD_ID")          # 서버ID (쉼표로 여러 개) → 그 서버들에 즉시 등록. 비우면 전역 등록
CACHE_SEC = 10 * 60                            # 전적 캐시 10분 (API 요청 한도 절약)
ACCENT = 0x5D5FEF

# ───────────────────────── DB ─────────────────────────
db = sqlite3.connect(os.environ.get("DB_PATH", "naejeon.db"))
db.execute("""CREATE TABLE IF NOT EXISTS users(
  discord_id INTEGER PRIMARY KEY, puuid TEXT NOT NULL, riot_id TEXT, manual TEXT, created REAL)""")
_cols = [r[1] for r in db.execute("PRAGMA table_info(users)")]
if "platform" not in _cols:
    db.execute("ALTER TABLE users ADD COLUMN platform TEXT")
if "discord_name" not in _cols:
    db.execute("ALTER TABLE users ADD COLUMN discord_name TEXT")
for _c in ("main_lane", "sub_lane", "peak"):
    if _c not in _cols:
        db.execute(f"ALTER TABLE users ADD COLUMN {_c} TEXT")
db.execute("CREATE TABLE IF NOT EXISTS skill(puuid TEXT PRIMARY KEY, data TEXT, updated REAL)")
db.execute("CREATE TABLE IF NOT EXISTS rank_cache(puuid TEXT PRIMARY KEY, score REAL, updated REAL)")
SKILL_TTL = 3 * 86400          # 최근 게임 분석은 3일마다 다시
RANK_CACHE_TTL = 7 * 86400     # 다른 플레이어 티어는 7일 캐시
db.commit()


def db_user(did: int):
    return db.execute("SELECT puuid, riot_id, manual, platform FROM users WHERE discord_id=?",
                      (did,)).fetchone()


def db_lanes(did: int) -> tuple[str | None, str | None]:
    r = db.execute("SELECT main_lane, sub_lane FROM users WHERE discord_id=?", (did,)).fetchone()
    return (r[0], r[1]) if r else (None, None)


def set_lanes(did: int, main: str | None, sub: str | None):
    if main and sub and main == sub:
        sub = None
    db.execute("UPDATE users SET main_lane=?, sub_lane=? WHERE discord_id=?", (main, sub, did))
    db.commit()


def lane_txt(lane: str | None) -> str:
    return f"{lb.LANE_EMOJI[lane]}{lb.LANE_KO[lane]}" if lane else "-"


def parse_server(text: str | None) -> str | None:
    """'NA', 'na1', 'KR' → 'na1', 'kr'. 비어 있으면 None(자동 감지)."""
    if not text or not text.strip():
        return None
    t = text.strip().upper()
    if t in lb.SERVER_NAMES:
        return lb.SERVER_NAMES[t]
    if t.lower() in lb.PLATFORM_REGION:
        return t.lower()
    raise ValueError(f"서버 '{text}'를 모르겠어요. 예: KR, NA, EUW, JP")


_cache: dict[str, tuple[float, dict]] = {}
_riot_lock = asyncio.Lock()        # Riot 요청은 한 번에 하나씩 (요청 한도 대비)


async def riot_call(fn, *a):
    async with _riot_lock:
        return await asyncio.to_thread(fn, *a)


async def get_stats(did: int, force=False) -> dict | None:
    row = db_user(did)
    if not row:
        return None
    puuid, _, manual, platform = row
    platform = platform or lb.PLATFORM
    key = f"{puuid}:{platform}"
    hit = _cache.get(key)
    if hit and not force and time.time() - hit[0] < CACHE_SEC:
        p = dict(hit[1])
    else:
        try:
            p = await riot_call(riot.fetch_by_puuid, puuid, platform)
        except lb.RiotBadPuuid:                     # API 키가 바뀜 → Riot ID로 PUUID 다시 받기
            acc = await riot_call(riot.get_account, row[1])
            puuid = acc["puuid"]
            db.execute("UPDATE users SET puuid=? WHERE discord_id=?", (puuid, did))
            db.commit()
            key = f"{puuid}:{platform}"
            p = await riot_call(riot.fetch_by_puuid, puuid, platform)
        _cache[key] = (time.time(), p)
        db.execute("UPDATE users SET riot_id=? WHERE discord_id=?", (p["id"], did))
        db.commit()
        p = dict(p)
    if manual:                                   # 수동 티어 (승률·최근게임은 API 값 유지)
        p.update(lb.parse_manual(manual))
    attach_skill(p, puuid, did)
    p["score"] = lb.skill_score(p)
    p["main_lane"], p["sub_lane"] = db_lanes(did)
    return p


def peak_score(spec: str | None) -> float | None:
    if not spec:
        return None
    q = lb.parse_manual(spec)
    return lb.base_score(q["tier"], q.get("division"), q.get("lp", 0)) if q.get("tier") else None


def attach_skill(p: dict, puuid: str, did: int | None = None):
    """최근 게임 분석 결과와 지난 시즌 티어를 플레이어 정보에 붙이고, 오래됐으면 분석 예약."""
    row = db.execute("SELECT data, updated FROM skill WHERE puuid=?", (puuid,)).fetchone()
    if row:
        p.update(json.loads(row[0]))
        p["skill_updated"] = row[1]
    if did is not None:
        pr = db.execute("SELECT peak FROM users WHERE discord_id=?", (did,)).fetchone()
        p["peak"] = pr[0] if pr else None
        p["peak_score"] = peak_score(p["peak"])
        if not row or time.time() - row[1] > SKILL_TTL:
            queue_analysis(did)


# ───────────────────────── 최근 게임 분석 (백그라운드) ─────────────────────────
_analysis_q: asyncio.Queue | None = None
_analysis_pending: set[int] = set()


def queue_analysis(did: int):
    if _analysis_q is not None and did not in _analysis_pending:
        _analysis_pending.add(did)
        _analysis_q.put_nowait(did)


def analyzing(did: int) -> bool:
    return did in _analysis_pending


async def analysis_worker():
    """요청 한도를 나눠 쓰도록 천천히 분석 (1명당 1~3분). 끝나면 참가 중인 모집글 점수 갱신."""
    while True:
        did = await _analysis_q.get()
        try:
            row = db_user(did)
            if not row:
                continue
            puuid, rid, _, platform = row
            cache = {pu: sc for pu, sc in db.execute(
                "SELECT puuid, score FROM rank_cache WHERE updated > ?", (time.time() - RANK_CACHE_TTL,))}
            before = set(cache)
            print(f"[분석 시작] {rid}")
            try:
                res = await asyncio.to_thread(riot.analyze, puuid, platform or lb.PLATFORM, cache)
            except lb.RiotBadPuuid:
                await get_stats(did, force=True)          # PUUID 갱신 후 다음에 다시
                continue
            now = time.time()
            db.executemany("INSERT OR REPLACE INTO rank_cache VALUES(?,?,?)",
                           [(pu, cache[pu], now) for pu in set(cache) - before])
            db.execute("INSERT OR REPLACE INTO skill VALUES(?,?,?)", (puuid, json.dumps(res), now))
            db.commit()
            print(f"[분석 완료] {rid}: 추정 {res['mmr']} ({res['mmr_games']}판)")
            for lob in list(active_lobbies.values()):        # 모집글에 있으면 점수 갱신
                if any(r.id == did for r in lob.members):
                    lob.stats[did] = await get_stats(did)
                    await lob.refresh()
        except Exception as e:
            print(f"[분석 실패] {did}: {e!r}")
        finally:
            _analysis_pending.discard(did)


async def register(did: int, riot_id: str, server: str | None = None, name: str | None = None,
                   main_lane: str | None = None, sub_lane: str | None = None) -> dict:
    platform = parse_server(server)
    main_lane, sub_lane = lb.parse_lane(main_lane), lb.parse_lane(sub_lane)
    acc = await riot_call(riot.get_account, riot_id.strip())
    if platform is None:                                    # 서버 안 고르면 자동 감지
        platform = await riot_call(riot.detect_platform, acc["puuid"])
    db.execute("INSERT OR REPLACE INTO users(discord_id, puuid, riot_id, manual, created, platform) "
               "VALUES(?,?,?,(SELECT manual FROM users WHERE discord_id=?),?,?)",
               (did, acc["puuid"], f"{acc['gameName']}#{acc['tagLine']}", did, time.time(), platform))
    db.execute("UPDATE users SET discord_name=? WHERE discord_id=?", (name, did))
    db.commit()
    if main_lane:
        set_lanes(did, main_lane, sub_lane)
    p = await get_stats(did, force=True)
    queue_analysis(did)
    return p


# ───────────────────────── 표시 ─────────────────────────
TIER_EMOJI = {None: "⚪", "IRON": "⚫", "BRONZE": "🟤", "SILVER": "⚪", "GOLD": "🟡", "PLATINUM": "🔵",
              "EMERALD": "🟢", "DIAMOND": "💎", "MASTER": "🟣", "GRANDMASTER": "🔴", "CHALLENGER": "👑"}


def recent(p: dict) -> str:
    d = lb.days_since(p.get("last_played"))
    if d is None:
        return ""
    t = "오늘" if d < 1 else f"{d:.0f}일 전" if d < 30 else f"{d / 30:.0f}달 전"
    return f" · 💤{t}" if d > lb.INACTIVE_GRACE_DAYS else ""


def short(p: dict) -> str:
    return f"{TIER_EMOJI[p.get('tier')]} {lb.tier_label(p)}"


def profile_embed(user: discord.abc.User, p: dict) -> discord.Embed:
    w, l = p.get("wins", 0), p.get("losses", 0)
    g = w + l
    e = discord.Embed(title=f"{p['id']}  ·  {lb.server_label(p.get('server', lb.PLATFORM))}", color=ACCENT)
    e.set_author(name=user.display_name, icon_url=user.display_avatar.url)
    e.add_field(name="솔로랭크", value=short(p) + (" ✏️수동" if p.get("queue") == "MANUAL" else ""))
    e.add_field(name="승률", value=f"{w / g * 100:.0f}% ({w}승 {l}패)" if g else "기록 없음")
    d = lb.days_since(p.get("last_played"))
    pen = lb.score_parts(p)["penalty"] if not p.get("mmr_games") else 0
    e.add_field(name="마지막 솔랭", value=(f"{d:.0f}일 전" if d is not None else "-") +
                (f" (−{pen:.0f})" if pen else ""))
    sp = lb.score_parts(p)
    e.add_field(name="내전 점수", value=f"**{p['score']:.0f}**")
    if p.get("mmr_games"):
        ng, nw = p.get("normal_games", 0), p.get("normal_wins", 0)
        rg = p.get("ranked_games", 0)
        la = lb.days_since(p.get("last_any"))
        val = (f"추정 실력 **{p['mmr']}** · 최근 {p['mmr_games']}판 {p.get('mmr_wins', 0)}승\n"
               f"랭크 {rg}판 · 일반 {ng}판" + (f" ({nw}승 {ng - nw}패)" if ng else "") +
               (f" · 마지막 게임 {la:.0f}일 전" if la is not None else ""))
        if p["mmr_games"] < lb.MMR_MIN_GAMES:
            val += f"\n_분석된 게임이 {lb.MMR_MIN_GAMES}판 미만이라 아직 반영 안 됨_"
    else:
        val = "⏳ 분석 중… (1~3분)" if analyzing(user.id) else "아직 분석 전 · `/갱신`"
    e.add_field(name="📈 최근 게임 분석 (일반 포함)", value=val, inline=False)
    parts = []
    if sp["rank"] is not None:
        parts.append(f"랭크 {sp['rank']:.0f}" + (" (지난시즌 반영)" if p.get("peak_score") else ""))
    if sp["mmr"] is not None:
        parts.append(f"추정 실력 {sp['mmr']:.0f}")
    if sp["penalty"]:
        parts.append(f"휴식 −{sp['penalty']:.0f}")
    if parts:
        how = (f"랭크 {100 - lb.MMR_WEIGHT * 100:.0f}% + 추정 {lb.MMR_WEIGHT * 100:.0f}%"
               if sp["rank"] is not None and sp["mmr"] is not None else "")
        e.add_field(name="점수 구성", value=" · ".join(parts) + (f"\n_{how}_" if how else ""), inline=False)
    if p.get("peak"):
        e.add_field(name="지난 시즌", value=p["peak"])
    e.add_field(name="주라인 / 부라인", value=f"{lane_txt(p.get('main_lane'))} / {lane_txt(p.get('sub_lane'))}"
                + ("" if p.get("main_lane") else "\n`/라인설정`으로 정해주세요"))
    return e


def lane_mark(p: dict, lane: str | None) -> str:
    pen = lb.lane_penalty(p, lane)
    return "" if not pen else (" `부라인`" if pen == lb.SUB_LANE_PENALTY else " `오프라인`")


def champ_line(c: dict | None, m: dict | None) -> str:
    if not c:
        return ""
    if not m:
        return f" · **{c['ko']}**"
    pts = m["points"]
    p = f"{pts / 10000:.1f}만" if pts >= 10000 else f"{pts:,}"
    return f" · **{c['ko']}** `숙련 {m['level']} · {p} · {m['adj']:+.0f}`"


def predict_pct(players, r, mast: dict) -> float:
    eff = lambda i: (players[i]["score"] - lb.lane_penalty(players[i], r["lanes"].get(i))
                     + (mast[i]["adj"] if i in mast else 0))
    return lb.win_probability([eff(i) for i in r["a"]], [eff(i) for i in r["b"]])


def result_embed(players: list[dict], results, k: int, champs: dict | None = None,
                 mast: dict | None = None) -> discord.Embed:
    champs, mast = champs or {}, mast or {}
    r = results[k]
    a, b, sa, sb, lanes = r["a"], r["b"], r["sa"], r["sb"], r["lanes"]
    e = discord.Embed(title=f"⚖️ 내전 팀 추천 #{k + 1} / {len(results)}", color=ACCENT,
                      description=f"점수 차이 **{abs(sa - sb):.0f}**점 · "
                                  f"블루 {sa / (sa + sb) * 100:.1f}% : {sb / (sa + sb) * 100:.1f}% 레드")
    order = lambda i: lb.LANES.index(lanes[i]) if lanes.get(i) else 9
    for name, idx, s in (("🔵 블루팀", a, sa), ("🔴 레드팀", b, sb)):
        lines = [f"{lane_txt(lanes.get(i))} {players[i]['mention']}{lane_mark(players[i], lanes.get(i))}\n"
                 f"└ {short(players[i])} `{players[i]['score']:.0f}`{recent(players[i])}"
                 f"{champ_line(champs.get(i), mast.get(i))}"
                 for i in sorted(idx, key=order)]
        e.add_field(name=f"{name} · 평균 {s / 5:.0f}", value="\n".join(lines), inline=True)
    if mast:
        pb = predict_pct(players, r, mast)
        n = round(pb * 10)
        e.add_field(name=f"🎯 승부 예측 · 챔피언 {len(mast)}/10 입력",
                    value=f"🔵 **{pb * 100:.0f}%** {'🟦' * n}{'🟥' * (10 - n)} **{(1 - pb) * 100:.0f}%** 🔴\n"
                          f"_실력 + 라인 + 챔피언 숙련도 기준 추정이에요_", inline=False)
    e.set_footer(text=f"점수 = 현재 랭크 + 최근 게임 추정 실력(일반 포함) − 휴식 − 라인 감점(부 {lb.SUB_LANE_PENALTY}, 오프 {lb.OFF_LANE_PENALTY})")
    return e


# ───────────────────────── UI: 등록 모달 ─────────────────────────
class RegisterModal(discord.ui.Modal, title="라이엇 ID 등록"):
    riot_id = discord.ui.TextInput(label="라이엇 ID (닉네임#태그)", placeholder="Hide on bush#KR1", max_length=40)
    server = discord.ui.TextInput(label="서버 (비워두면 자동 감지)", placeholder="KR / NA / EUW / JP ...",
                                  required=False, max_length=6)
    main_lane = discord.ui.TextInput(label="주라인", placeholder="탑 / 정글 / 미드 / 원딜 / 서폿", max_length=6)
    sub_lane = discord.ui.TextInput(label="부라인 (선택)", placeholder="탑 / 정글 / 미드 / 원딜 / 서폿",
                                    required=False, max_length=6)

    def __init__(self, after=None):
        super().__init__()
        self.after = after          # 등록 후 이어서 할 일 (예: 로비 참가)

    async def on_submit(self, inter: discord.Interaction):
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            p = await register(inter.user.id, str(self.riot_id.value), str(self.server.value),
                               inter.user.display_name, str(self.main_lane.value), str(self.sub_lane.value))
        except (ValueError, lb.RiotAuthError) as e:
            return await inter.followup.send(f"❌ {e}", ephemeral=True)
        await inter.followup.send("✅ 등록 완료!", embed=profile_embed(inter.user, p), ephemeral=True)
        if self.after:
            await self.after(inter)


# ───────────────────────── UI: 결과 ─────────────────────────
class ChampModal(discord.ui.Modal):
    def __init__(self, view: "ResultView", team: str):
        super().__init__(title=f"{'🔵 블루' if team == 'a' else '🔴 레드'}팀 챔피언 입력")
        self.view_ref = view
        r = view.results[view.k]
        self.idx = sorted(r[team], key=lambda i: lb.LANES.index(r["lanes"][i]) if r["lanes"].get(i) else 9)
        for i in self.idx:
            p = view.players[i]
            L = r["lanes"].get(i)
            label = f"{lb.LANE_KO[L] + ' · ' if L else ''}{p.get('discord') or p['id'].split('#')[0]}"[:45]
            c = view.champs.get(i)
            self.add_item(discord.ui.TextInput(label=label, required=False, max_length=20,
                                               placeholder="예: 아리, 리신, 미포", default=c["ko"] if c else None))

    async def on_submit(self, inter: discord.Interaction):
        v, bad = self.view_ref, []
        for i, box in zip(self.idx, self.children):
            text = str(box.value).strip()
            if not text:
                v.champs.pop(i, None)
                v.mast.pop(i, None)
                continue
            c = CHAMPS.find(text)
            if not c:
                bad.append(text)
                continue
            if v.champs.get(i) != c:
                v.champs[i] = c
                v.mast.pop(i, None)
        await inter.response.defer()
        await fill_mastery(v.players, v.champs, v.mast)
        await inter.edit_original_response(embed=v.embed(), view=v)
        if bad:
            await inter.followup.send(f"❓ 이 챔피언은 못 찾았어요: {', '.join(bad)}", ephemeral=True)


_mast_cache: dict[tuple, tuple[float, dict]] = {}


async def player_account(p: dict) -> tuple[str, str] | None:
    """플레이어 → (puuid, 서버). 등록된 사람은 DB, 아니면 Riot ID로 조회."""
    if p.get("did"):
        row = db_user(p["did"])
        if row:
            return row[0], row[3] or lb.PLATFORM
    try:
        acc = await riot_call(riot.get_account, p["id"])
        return acc["puuid"], p.get("server") or lb.PLATFORM
    except Exception:
        return None


async def fill_mastery(players, champs: dict, mast: dict):
    """입력된 챔피언의 숙련도 조회 (1시간 캐시)."""
    for i, c in champs.items():
        if i in mast:
            continue
        acc = await player_account(players[i])
        info = {"points": 0, "level": 0, "last": None}
        if acc:
            key = (acc[0], c["id"])
            hit = _mast_cache.get(key)
            if hit and time.time() - hit[0] < 3600:
                info = hit[1]
            else:
                try:
                    info = await riot_call(riot.mastery, acc[0], acc[1], c["id"])
                    _mast_cache[key] = (time.time(), info)
                except Exception as e:
                    print(f"[숙련도 조회 실패] {players[i]['id']}: {e!r}")
        mast[i] = dict(info, adj=round(lb.mastery_adj(info["points"]), 1))


class ResultView(discord.ui.View):
    def __init__(self, players, results):
        super().__init__(timeout=3 * 3600)
        self.players, self.results, self.k = players, results, 0
        self.champs: dict[int, dict] = {}       # 선수 번호 → 챔피언
        self.mast: dict[int, dict] = {}         # 선수 번호 → 숙련도

    def embed(self):
        return result_embed(self.players, self.results, self.k, self.champs, self.mast)

    async def show(self, inter):
        await inter.response.edit_message(embed=self.embed(), view=self)

    async def open_champs(self, inter, team):
        if CHAMPS is None:
            return await inter.response.send_message("챔피언 목록을 아직 못 불러왔어요. 잠시 뒤 다시 해주세요.",
                                                     ephemeral=True)
        await inter.response.send_modal(ChampModal(self, team))

    @discord.ui.button(label="블루 챔피언", emoji="🎯", style=discord.ButtonStyle.primary, row=1)
    async def champ_a(self, inter, _):
        await self.open_champs(inter, "a")

    @discord.ui.button(label="레드 챔피언", emoji="🎯", style=discord.ButtonStyle.danger, row=1)
    async def champ_b(self, inter, _):
        await self.open_champs(inter, "b")

    @discord.ui.button(label="이전", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def prev(self, inter, _):
        self.k = (self.k - 1) % len(self.results)
        await self.show(inter)

    @discord.ui.button(label="다음 조합", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next(self, inter, _):
        self.k = (self.k + 1) % len(self.results)
        await self.show(inter)

    @discord.ui.button(label="진영 바꾸기", emoji="🔄", style=discord.ButtonStyle.secondary)
    async def swap(self, inter, _):
        r = self.results[self.k]
        r["a"], r["b"], r["sa"], r["sb"] = r["b"], r["a"], r["sb"], r["sa"]
        await self.show(inter)

    @discord.ui.button(label="음성 채널로 이동", emoji="🔊", style=discord.ButtonStyle.primary)
    async def move(self, inter: discord.Interaction, _):
        if not inter.user.guild_permissions.move_members:
            return await inter.response.send_message("'멤버 이동' 권한이 있는 사람만 쓸 수 있어요.", ephemeral=True)
        vcs = inter.guild.voice_channels
        blue = next((c for c in vcs if "블루" in c.name or "blue" in c.name.lower()), None)
        red = next((c for c in vcs if "레드" in c.name or "red" in c.name.lower()), None)
        if not (blue and red):
            return await inter.response.send_message(
                "이름에 '블루'와 '레드'가 들어간 음성 채널이 하나씩 필요해요.", ephemeral=True)
        await inter.response.defer()
        a, b = self.results[self.k]["a"], self.results[self.k]["b"]
        moved, skipped = 0, []
        for idx, ch in ((a, blue), (b, red)):
            for i in idx:
                did = self.players[i].get("did")
                m = inter.guild.get_member(did) if did else None
                if m and m.voice:
                    try:
                        await m.move_to(ch)
                        moved += 1
                    except discord.HTTPException:
                        skipped.append(m.display_name)
                elif m:
                    skipped.append(m.display_name)
        msg = f"🔊 {moved}명 이동 완료" + (f" · 이동 못함: {', '.join(skipped)}" if skipped else "")
        await inter.followup.send(msg)


async def send_result(inter: discord.Interaction, members: list, stats: list[dict],
                      lanes: list[str] | None = None):
    players = [dict(p, mention=m.mention, did=m.id, discord=m.display_name) for m, p in zip(members, stats)]
    if lanes:                                     # 모집글: 각자 고른 라인 고정
        for p, L in zip(players, lanes):
            p["lane"] = L
        results = lb.balance_lanes(players, top_n=3)
    else:                                         # 음성채널: 주/부라인으로 자동 배정
        results = lb.balance_auto(players, top_n=3)
    view = ResultView(players, results)
    rid = secrets.token_urlsafe(6)
    shared_results[rid] = {"players": players, "view": view, "channel_id": inter.channel_id}
    view.add_item(discord.ui.Button(label="웹에서 보기", emoji="🌐", url=f"{WEB_URL}/#r={rid}"))
    try:
        await inter.followup.send(embed=view.embed(), view=view)
    except discord.HTTPException:               # 디코가 링크 주소를 거부하면 버튼 없이
        view.remove_item(view.children[-1])
        await inter.followup.send(embed=view.embed(), view=view,
                                  content=f"🌐 웹에서 보기: {WEB_URL}/#r={rid}")
    return rid


# ───────────────────────── 웹사이트 (봇과 같이 실행) ─────────────────────────
WEB_PORT = int(os.environ.get("WEB_PORT", 8000))
WEB_HOST = os.environ.get("WEB_HOST", "127.0.0.1")       # 같은 와이파이 친구도 보게 하려면 0.0.0.0
WEB_URL = os.environ.get("WEB_URL", f"http://127.0.0.1:{WEB_PORT}").rstrip("/")
ROOT = os.path.dirname(os.path.abspath(__file__))
shared_results: dict[str, dict] = {}       # 봇에서 나눈 결과 (봇 재시작하면 사라짐)
_web_cache: dict[str, tuple[float, dict]] = {}


def jerr(msg, code):
    return web.json_response({"error": msg}, status=code)


async def h_index(_):
    return web.FileResponse(os.path.join(ROOT, "index.html"), headers={"Cache-Control": "no-cache"})


async def h_status(_):
    return web.json_response({"api": True, "bot": True})


async def h_player(req):
    rid = req.query.get("id", "").strip()
    if "#" not in rid:
        return jerr("닉네임#태그 형식으로 입력해주세요", 400)
    hit = _web_cache.get(rid.lower())
    if not hit or time.time() - hit[0] > CACHE_SEC:
        try:
            acc = await riot_call(riot.get_account, rid)
            row = db.execute("SELECT platform FROM users WHERE puuid=?", (acc["puuid"],)).fetchone()
            plat = row[0] if row and row[0] else await riot_call(riot.detect_platform, acc["puuid"])
            p = await riot_call(riot.fetch_by_puuid, acc["puuid"], plat)
        except ValueError as e:
            return jerr(str(e), 404)
        except lb.RiotAuthError as e:
            return jerr(str(e), 401)
        except Exception as e:
            return jerr(f"조회 실패: {e}", 502)
        hit = _web_cache[rid.lower()] = (time.time(), p)
    p = dict(hit[1])
    urow = db.execute("SELECT discord_id, puuid FROM users WHERE riot_id=? COLLATE NOCASE", (p["id"],)).fetchone()
    if urow:
        attach_skill(p, urow[1], urow[0])
    row = db.execute("SELECT manual, main_lane, sub_lane FROM users WHERE riot_id=? COLLATE NOCASE",
                     (p["id"],)).fetchone()
    if row:
        if row[0]:                                         # 디코에서 /티어설정 한 값 반영
            p.update(lb.parse_manual(row[0]))
        p["main_lane"], p["sub_lane"] = row[1], row[2]     # 디코에서 정한 주/부라인
    return web.json_response(p)


async def h_registered(_):
    rows = db.execute("SELECT riot_id, platform, discord_name, main_lane, sub_lane FROM users "
                      "ORDER BY discord_name").fetchall()
    return web.json_response([{"riot_id": r, "server": lb.server_label(pl or lb.PLATFORM), "discord": n,
                               "main_lane": ml, "sub_lane": sl} for r, pl, n, ml, sl in rows])


active_lobbies: dict[int, "Lobby"] = {}      # 진행 중인 디코 모집글 (웹에 표시)


def public_player(p: dict) -> dict:
    return {k: v for k, v in p.items() if k not in ("mention", "did")}


async def h_lobbies(_):
    out = []
    for mid, lob in sorted(active_lobbies.items(), key=lambda kv: -kv[1].created)[:5]:
        if time.time() - max(lob.created, lob.start_ts or 0) > LOBBY_KEEP_SEC or lob.closed:
            continue
        slots = {}
        for L in lb.LANES:
            slots[L] = [dict(public_player(lob.stats[m.id]), discord=m.display_name,
                             lane_pen=lb.lane_penalty(lob.stats[m.id], L))
                        for m in lob.slots[L] if m.id in lob.stats]
        out.append({"id": str(mid), "host": lob.host.display_name, "created": lob.created,
                    "guild": lob.message.guild.name if lob.message and lob.message.guild else None,
                    "channel": getattr(lob.message.channel, "name", None) if lob.message else None,
                    "channel_id": str(lob.message.channel.id) if lob.message else None,
                    "count": len(lob.members), "slots": slots, "result": lob.result_rid,
                    "start_ts": lob.start_ts, "memo": lob.memo})
    return web.json_response(out)


async def h_result(req):
    r = shared_results.get(req.match_info["rid"])
    if not r:
        return jerr("결과를 찾을 수 없어요 (봇을 재시작하면 예전 결과는 사라져요)", 404)
    view = r["view"]
    return web.json_response({
        "players": [public_player(p) for p in r["players"]],
        "results": [{"a": r["a"], "b": r["b"], "sa": r["sa"], "sb": r["sb"],
                     "lanes": [r["lanes"].get(i) for i in range(len(r["a"]) + len(r["b"]))]}
                    for r in view.results],
        "k": view.k, "channel_id": str(r.get("channel_id") or "")})


async def h_channels(_):
    """봇이 메시지를 보낼 수 있는 채널 목록 (웹 → 디코 보내기용)."""
    out = []
    for g in client.guilds:
        for ch in g.text_channels:
            perm = ch.permissions_for(g.me)
            if perm.view_channel and perm.send_messages and perm.embed_links:
                out.append({"id": str(ch.id), "name": ch.name, "guild": g.name})
    return web.json_response(out)


def _clean_player(q: dict) -> dict:
    """웹에서 온 플레이어 데이터 검증 (점수는 서버에서 다시 계산)."""
    tier = q.get("tier") if q.get("tier") in lb.TIERS else None
    div = q.get("division") if q.get("division") in ("I", "II", "III", "IV") else None
    if tier and lb.TIERS.index(tier) < lb.TIERS.index("MASTER") and not div:
        tier = None
    num = lambda k: max(0, int(q.get(k) or 0)) if str(q.get(k) or 0).lstrip("-").isdigit() else 0
    lane = lambda k: q.get(k) if q.get(k) in lb.LANES else None
    p = {"id": str(q.get("id") or "?#?")[:40], "tier": tier, "division": div, "lp": num("lp"),
         "wins": num("wins"), "losses": num("losses"),
         "queue": q.get("queue") if q.get("queue") in ("SOLO", "FLEX", "MANUAL") else None,
         "last_played": num("last_played") or None, "main_lane": lane("main_lane"), "sub_lane": lane("sub_lane"),
         "icon": num("icon") or None, "level": num("level") or None, "server": str(q.get("server") or "")[:6] or None,
         "mmr": num("mmr") or None, "mmr_games": num("mmr_games"), "last_any": num("last_any") or None,
         "peak_score": num("peak_score") or None}
    p["score"] = lb.skill_score(p)
    return p


async def h_send(req):
    """웹에서 나눈 결과를 디스코드 채널로 보내기."""
    try:
        d = await req.json()
        ch = client.get_channel(int(d.get("channel_id") or 0))
    except Exception:
        return jerr("잘못된 요청이에요", 400)
    if not isinstance(ch, discord.TextChannel):
        return jerr("채널을 찾을 수 없어요", 404)
    perm = ch.permissions_for(ch.guild.me)
    if not (perm.send_messages and perm.embed_links):
        return jerr(f"#{ch.name} 채널에 메시지를 보낼 권한이 없어요", 403)
    raw = d.get("players") or []
    if len(raw) != 10:
        return jerr("10명이어야 보낼 수 있어요", 400)
    players = []
    for q in raw:
        p = _clean_player(q)
        row = db.execute("SELECT discord_id FROM users WHERE riot_id=? COLLATE NOCASE", (p["id"],)).fetchone()
        did = row[0] if row else None
        m = ch.guild.get_member(did) if did else None
        p.update(did=did, mention=f"<@{did}>" if did else f"**{p['id'].split('#')[0]}**",
                 discord=m.display_name if m else None)
        players.append(p)
    results = []
    for r in (d.get("results") or [])[:3]:
        a, bb = r.get("a") or [], r.get("b") or []
        if sorted(list(a) + list(bb)) != list(range(10)) or len(a) != 5:
            return jerr("팀 구성이 올바르지 않아요", 400)
        lanes = r.get("lanes") or []
        lanes = {i: L for i, L in enumerate(lanes) if L in lb.LANES} if isinstance(lanes, list) else {}
        results.append(lb._result(players, a, bb, lanes, None))
    if not results:
        return jerr("보낼 결과가 없어요", 400)
    view = ResultView(players, results)
    view.k = min(max(int(d.get("k") or 0), 0), len(results) - 1)
    rid = secrets.token_urlsafe(6)
    shared_results[rid] = {"players": players, "view": view, "channel_id": ch.id}
    e = result_embed(players, results, view.k)
    e.set_author(name="🌐 웹사이트에서 보낸 결과")
    view.add_item(discord.ui.Button(label="웹에서 보기", emoji="🌐", url=f"{WEB_URL}/#r={rid}"))
    try:
        msg = await ch.send(embed=e, view=view)
    except discord.HTTPException:
        view.remove_item(view.children[-1])
        msg = await ch.send(embed=e, view=view)
    return web.json_response({"ok": True, "url": msg.jump_url, "channel": ch.name})


async def h_champions(_):
    if CHAMPS is None:
        return jerr("챔피언 목록을 아직 못 불러왔어요", 503)
    return web.json_response({"version": CHAMPS.version, "list": CHAMPS.list})


async def h_predict(req):
    """웹: 챔피언 입력 → 숙련도 조회 → 승부 예측."""
    if CHAMPS is None:
        return jerr("챔피언 목록을 아직 못 불러왔어요", 503)
    try:
        d = await req.json()
        raw, r = d["players"], d["result"]
        a, bb = list(r["a"]), list(r["b"])
        assert len(raw) == 10 and sorted(a + bb) == list(range(10))
    except Exception:
        return jerr("잘못된 요청이에요", 400)
    players = []
    for q in raw:
        p = _clean_player(q)
        row = db.execute("SELECT discord_id FROM users WHERE riot_id=? COLLATE NOCASE", (p["id"],)).fetchone()
        p["did"] = row[0] if row else None
        players.append(p)
    lanes = {i: L for i, L in enumerate(r.get("lanes") or []) if L in lb.LANES}
    champs, bad = {}, []
    for k, text in (d.get("champs") or {}).items():
        i = int(k)
        if not str(text).strip() or not 0 <= i < 10:
            continue
        c = CHAMPS.find(str(text))
        if c:
            champs[i] = c
        else:
            bad.append(str(text))
    mast = {}
    await fill_mastery(players, champs, mast)
    pct = predict_pct(players, {"a": a, "b": bb, "lanes": lanes}, mast) if mast else None
    return web.json_response({"blue": pct, "unknown": bad, "version": CHAMPS.version,
                              "rows": {str(i): {"champ": champs[i], **mast[i]} for i in mast}})


async def start_web():
    app = web.Application()
    app.add_routes([web.get("/", h_index), web.get("/api/status", h_status),
                    web.get("/api/player", h_player), web.get("/api/registered", h_registered), web.get("/api/lobbies", h_lobbies),
                    web.get("/api/channels", h_channels), web.post("/api/send", h_send),
                    web.get("/api/champions", h_champions), web.post("/api/predict", h_predict),
                    web.get("/api/result/{rid}", h_result)])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
        print(f"웹사이트 → http://127.0.0.1:{WEB_PORT}")
    except OSError:
        print(f"※ {WEB_PORT}번 포트가 이미 사용 중이에요 (server.py가 켜져 있으면 꺼주세요). 웹 없이 봇만 실행해요.")


# ───────────────────────── UI: 모집 로비 ─────────────────────────
class Ref:
    """참가자 (재시작 후에도 복원할 수 있게 ID와 이름만 저장)."""
    def __init__(self, id: int, display_name: str):
        self.id, self.display_name = int(id), display_name

    @property
    def mention(self):
        return f"<@{self.id}>"

    def __eq__(self, other):
        return getattr(other, "id", None) == self.id

    def __hash__(self):
        return hash(self.id)


db.execute("""CREATE TABLE IF NOT EXISTS lobbies(
  message_id INTEGER PRIMARY KEY, channel_id INTEGER, host_id INTEGER, host_name TEXT,
  created REAL, slots TEXT, result_rid TEXT)""")
_lcols = [r[1] for r in db.execute("PRAGMA table_info(lobbies)")]
for _c, _t in (("start_ts", "REAL"), ("memo", "TEXT"), ("closed", "INTEGER DEFAULT 0")):
    if _c not in _lcols:
        db.execute(f"ALTER TABLE lobbies ADD COLUMN {_c} {_t}")
db.commit()
LOBBY_KEEP_SEC = 24 * 3600      # 모집글은 만든 뒤(또는 시작 시간 뒤) 24시간 동안 유지

# ── 시작 시간 해석
import re
from datetime import datetime, timedelta
try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo(os.environ["TIMEZONE"]) if os.environ.get("TIMEZONE") else datetime.now().astimezone().tzinfo
except Exception:
    LOCAL_TZ = datetime.now().astimezone().tzinfo


def parse_start(text: str, now: datetime | None = None) -> datetime:
    """'21:00', '9시', '오후 9시 반', '내일 20:30', '12/5 21:00', '12월 5일 9시' → 시간.
    오전/오후 없이 1~11시면 저녁으로 봐요 (내전은 보통 저녁이니까). 지난 시간이면 내일."""
    now = now or datetime.now(LOCAL_TZ)
    t = text.strip().lower()
    day = now.date()
    explicit_day = True
    if "모레" in t:
        day += timedelta(days=2)
    elif "내일" in t:
        day += timedelta(days=1)
    elif m := re.search(r"(\d{1,2})\s*(?:/|\.|-|월)\s*(\d{1,2})\s*일?", t):
        mo, d = int(m.group(1)), int(m.group(2))
        day = day.replace(month=mo, day=d)
        if day < now.date() - timedelta(days=1):
            day = day.replace(year=day.year + 1)
        t = t[:m.start()] + " " + t[m.end():]
    else:
        explicit_day = "오늘" in t
    m = re.search(r"(\d{1,2})\s*(?::\s*(\d{2})|시\s*(?:(\d{1,2})\s*분|(반))?)", t)
    if not m:
        raise ValueError("시간을 이해하지 못했어요. 예: `21:00`, `9시`, `오후 9시 반`, `내일 20:30`")
    h = int(m.group(1))
    mi = int(m.group(2) or m.group(3) or (30 if m.group(4) else 0))
    pm = any(k in t for k in ("오후", "저녁", "밤", "pm"))
    am = any(k in t for k in ("오전", "아침", "새벽", "am"))
    if pm and h < 12:
        h += 12
    elif am and h == 12:
        h = 0
    elif not am and not pm and 1 <= h <= 11:
        h += 12                                   # '9시' → 21시
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise ValueError("시간이 이상해요. 예: `21:00`")
    dt = datetime(day.year, day.month, day.day, h, mi, tzinfo=LOCAL_TZ)
    if not explicit_day and dt < now - timedelta(minutes=10):
        dt += timedelta(days=1)                   # 이미 지난 시간이면 내일
    return dt


class LaneButton(discord.ui.Button):
    def __init__(self, lane: str):
        super().__init__(label=f"{lb.LANE_KO[lane]} 0/2", emoji=lb.LANE_EMOJI[lane],
                         style=discord.ButtonStyle.secondary, row=0, custom_id=f"lobby:lane:{lane}")
        self.lane = lane

    async def callback(self, inter: discord.Interaction):
        await self.view.join(inter, self.lane)


class Lobby(discord.ui.View):
    """라인당 2명 선착순. 같은 라인 두 명은 서로 다른 팀으로 나뉨. DB에 저장돼서 재시작해도 유지."""

    def __init__(self, host):
        super().__init__(timeout=None)
        self.host = Ref(host.id, host.display_name)
        self.slots: dict[str, list[Ref]] = {L: [] for L in lb.LANES}
        self.stats: dict[int, dict] = {}
        self.message = None
        self.lock = asyncio.Lock()
        self.created = time.time()
        self.result_rid: str | None = None
        self.start_ts: float | None = None       # 시작 시간 (유닉스 초)
        self.memo: str | None = None
        self.closed = False
        self.lane_buttons = {L: LaneButton(L) for L in lb.LANES}
        for btn in self.lane_buttons.values():
            self.add_item(btn)

    # ── 저장 / 복원
    def save(self):
        if not self.message:
            return
        slots = {L: [[r.id, r.display_name] for r in v] for L, v in self.slots.items()}
        db.execute("INSERT OR REPLACE INTO lobbies(message_id, channel_id, host_id, host_name, created, slots, "
                   "result_rid, start_ts, memo, closed) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (self.message.id, self.message.channel.id, self.host.id, self.host.display_name,
                    self.created, json.dumps(slots, ensure_ascii=False), self.result_rid,
                    self.start_ts, self.memo, int(self.closed)))
        db.commit()

    @classmethod
    def restore(cls, row):
        mid, cid, hid, hname, created, slots, rid, start_ts, memo, closed = row
        ch = client.get_channel(cid)
        if ch is None or closed:
            return None
        lob = cls(Ref(hid, hname))
        lob.created, lob.result_rid, lob.start_ts, lob.memo = created, rid, start_ts, memo
        lob.slots = {L: [Ref(i, n) for i, n in v] for L, v in json.loads(slots or "{}").items()}
        for L in lb.LANES:
            lob.slots.setdefault(L, [])
        lob.message = ch.get_partial_message(mid)
        return lob

    async def load_stats(self):
        for r in self.members:
            if r.id not in self.stats:
                try:
                    self.stats[r.id] = await get_stats(r.id)
                except Exception as e:
                    print(f"[모집글 복원] {r.display_name} 전적 조회 실패: {e}")
        for L in lb.LANES:                      # 전적을 못 불러온 사람은 제외
            self.slots[L] = [r for r in self.slots[L] if self.stats.get(r.id)]
        await self.refresh()

    @property
    def members(self) -> list[Ref]:
        return [m for L in lb.LANES for m in self.slots[L]]

    def lane_of(self, member) -> str | None:
        return next((L for L in lb.LANES if member in self.slots[L]), None)

    def embed(self):
        head = ""
        if self.start_ts:
            ts = int(self.start_ts)
            head += f"🕘 **시작: <t:{ts}:F>** (<t:{ts}:R>)\n"
        if self.memo:
            head += f"📝 {self.memo}\n"
        if self.closed:
            e = discord.Embed(title=f"🔒 내전 마감 ({len(self.members)}/10)", color=0x8A8EA3,
                              description=head + "모집이 마감됐어요.")
        else:
            e = discord.Embed(title=f"🎮 내전 모집 ({len(self.members)}/10)", color=ACCENT,
                              description=head + ("\n" if head else "") +
                                          "원하는 **라인 버튼**을 누르세요 (라인당 2명 선착순).\n"
                                          "🎲 **자동**은 주라인 → 부라인 → 빈 라인 순서로 들어가요.\n"
                                          "처음이면 Riot ID 입력창이 떠요.")
        for L in lb.LANES:
            ps = self.slots[L]
            val = "\n".join(f"{m.mention} · {short(self.stats[m.id])}{lane_mark(self.stats[m.id], L)}"
                            if m.id in self.stats else f"{m.mention} · ⏳" for m in ps) or "─ 빈자리 ─"
            e.add_field(name=f"{lane_txt(L)} ({len(ps)}/2)", value=val, inline=False)
        e.set_footer(text=f"주최: {self.host.display_name}")
        e.timestamp = discord.utils.utcnow()
        return e

    async def refresh(self):
        for L, btn in self.lane_buttons.items():
            n = len(self.slots[L])
            btn.label = f"{lb.LANE_KO[L]} {n}/2"
            btn.disabled = n >= 2
            btn.style = discord.ButtonStyle.secondary if n < 2 else discord.ButtonStyle.success
        self.split.disabled = len(self.members) != 10
        self.auto.disabled = len(self.members) >= 10
        if self.closed:
            for item in self.children:
                item.disabled = True
        self.save()
        if self.message:
            try:
                await self.message.edit(embed=self.embed(), view=self)
            except discord.HTTPException as e:
                print(f"[모집글 수정 실패] {e}")

    def pick_auto(self, did: int) -> str | None:
        main, sub = db_lanes(did)
        for L in [main, sub] + lb.LANES:
            if L and len(self.slots[L]) < 2:
                return L
        return None

    async def add(self, user, lane: str | None) -> str:
        member = Ref(user.id, user.display_name)
        async with self.lock:
            cur = self.lane_of(member)
            if lane is None:
                lane = self.pick_auto(member.id) if cur is None else cur
                if lane is None:
                    return "10명이 꽉 찼어요."
            if cur == lane:
                return f"이미 {lane_txt(lane)}에 참가 중이에요."
            if len(self.slots[lane]) >= 2:
                return f"{lane_txt(lane)}은 이미 2명이 찼어요."
            if cur:
                self.slots[cur].remove(member)          # 라인 변경
            self.slots[lane].append(member)              # 자리 먼저 확보 (선착순)
        if member.id not in self.stats:
            try:
                self.stats[member.id] = await get_stats(member.id)
            except Exception as e:
                self.slots[lane].remove(member)
                await self.refresh()
                return f"전적 조회 실패: {e}"
        await self.refresh()
        main, _ = db_lanes(member.id)
        tip = "\n💡 `/라인설정`으로 주/부라인을 정해두면 라인 감점이 계산돼요." if not main else ""
        return f"✅ {lane_txt(lane)}(으)로 {'이동' if cur else '참가'}했어요!{tip}"

    async def join(self, inter: discord.Interaction, lane: str | None):
        if self.closed:
            return await inter.response.send_message("🔒 마감된 내전이에요.", ephemeral=True)
        if not db_user(inter.user.id):
            async def after(modal_inter: discord.Interaction):
                msg = await self.add(inter.user, lane)
                await modal_inter.followup.send(msg, ephemeral=True)
            return await inter.response.send_modal(RegisterModal(after))
        await inter.response.defer(ephemeral=True, thinking=True)
        await inter.followup.send(await self.add(inter.user, lane), ephemeral=True)

    @discord.ui.button(label="자동", emoji="🎲", style=discord.ButtonStyle.primary, row=1, custom_id="lobby:auto")
    async def auto(self, inter: discord.Interaction, _):
        await self.join(inter, None)

    @discord.ui.button(label="나가기", emoji="🚪", style=discord.ButtonStyle.secondary, row=1, custom_id="lobby:leave")
    async def leave(self, inter: discord.Interaction, _):
        me = Ref(inter.user.id, inter.user.display_name)
        cur = self.lane_of(me)
        if not cur:
            return await inter.response.send_message("참가하지 않았어요.", ephemeral=True)
        self.slots[cur].remove(me)
        await inter.response.defer()
        await self.refresh()

    @discord.ui.button(label="팀 나누기", emoji="⚖️", style=discord.ButtonStyle.success, disabled=True, row=1,
                       custom_id="lobby:split")
    async def split(self, inter: discord.Interaction, _):
        if len(self.members) != 10:
            return await inter.response.send_message("10명이 모여야 해요.", ephemeral=True)
        await inter.response.defer()
        ms = self.members
        self.result_rid = await send_result(inter, ms, [self.stats[m.id] for m in ms],
                                            [self.lane_of(m) for m in ms])
        self.save()

    @discord.ui.button(label="마감", emoji="🔒", style=discord.ButtonStyle.danger, row=1, custom_id="lobby:close")
    async def close(self, inter: discord.Interaction, _):
        perms = getattr(inter.user, "guild_permissions", None)
        if inter.user.id != self.host.id and not (perms and perms.manage_messages):
            return await inter.response.send_message(
                f"마감은 주최자({self.host.display_name})나 '메시지 관리' 권한이 있는 사람만 할 수 있어요.",
                ephemeral=True)
        self.closed = True
        await inter.response.defer()
        await self.refresh()                     # 버튼 전부 끄고 '마감' 표시 + DB 저장
        if self.message:
            active_lobbies.pop(self.message.id, None)
        self.stop()


async def restore_lobbies():
    """봇이 켜질 때 24시간 안에 만든 모집글을 다시 연결."""
    db.execute("DELETE FROM lobbies WHERE MAX(created, COALESCE(start_ts, 0)) < ?",
               (time.time() - LOBBY_KEEP_SEC,))
    db.commit()
    rows = db.execute("SELECT message_id, channel_id, host_id, host_name, created, slots, result_rid, "
                      "start_ts, memo, closed FROM lobbies WHERE closed=0").fetchall()
    restored = []
    for row in rows:
        lob = Lobby.restore(row)
        if not lob:
            continue
        client.add_view(lob, message_id=lob.message.id)
        active_lobbies[lob.message.id] = lob
        restored.append(lob)
    if restored:
        print(f"모집글 {len(restored)}개 복원")
    for lob in restored:
        await lob.load_stats()


# ───────────────────────── 슬래시 명령어 ─────────────────────────
intents = discord.Intents.default()           # 음성 채널 인원 확인은 기본 intent로 충분
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


LANE_CHOICES = [app_commands.Choice(name=f"{lb.LANE_EMOJI[L]} {lb.LANE_KO[L]}", value=L) for L in lb.LANES]


@tree.command(name="등록", description="내 라이엇 ID를 연결해요 (처음 한 번)")
@app_commands.describe(라이엇아이디="닉네임#태그 (예: Hide on bush#KR1)", 주라인="가장 자신 있는 라인",
                       부라인="두 번째로 자신 있는 라인",
                       서버="게임하는 서버 (안 고르면 랭크 기록으로 자동 감지)")
@app_commands.choices(서버=[app_commands.Choice(name=k, value=k) for k in
                          ("KR", "NA", "EUW", "EUNE", "JP", "OCE", "BR", "LAN", "LAS", "TR", "ME", "SG", "TW", "VN")],
                      주라인=LANE_CHOICES, 부라인=LANE_CHOICES)
async def cmd_register(inter: discord.Interaction, 라이엇아이디: str,
                       주라인: Optional[app_commands.Choice[str]] = None,
                       부라인: Optional[app_commands.Choice[str]] = None,
                       서버: Optional[app_commands.Choice[str]] = None):
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        p = await register(inter.user.id, 라이엇아이디, 서버.value if 서버 else None,
                           inter.user.display_name, 주라인.value if 주라인 else None,
                           부라인.value if 부라인 else None)
    except (ValueError, lb.RiotAuthError) as e:
        return await inter.followup.send(f"❌ {e}", ephemeral=True)
    await inter.followup.send("✅ 등록 완료!", embed=profile_embed(inter.user, p), ephemeral=True)


@tree.command(name="내정보", description="티어·승률·내전 점수 확인")
async def cmd_info(inter: discord.Interaction, 유저: Optional[discord.Member] = None):
    user = 유저 or inter.user
    await inter.response.defer(thinking=True)
    p = await get_stats(user.id, force=True)
    if not p:
        return await inter.followup.send(f"{user.display_name}님은 아직 `/등록` 안 했어요.")
    await inter.followup.send(embed=profile_embed(user, p))


@tree.command(name="라인설정", description="내 주라인 / 부라인 설정")
@app_commands.choices(주라인=LANE_CHOICES, 부라인=LANE_CHOICES)
async def cmd_lanes(inter: discord.Interaction, 주라인: app_commands.Choice[str],
                    부라인: Optional[app_commands.Choice[str]] = None):
    if not db_user(inter.user.id):
        return await inter.response.send_message("먼저 `/등록` 해주세요.", ephemeral=True)
    set_lanes(inter.user.id, 주라인.value, 부라인.value if 부라인 else None)
    main, sub = db_lanes(inter.user.id)
    await inter.response.send_message(f"✅ 주라인 {lane_txt(main)} / 부라인 {lane_txt(sub)}", ephemeral=True)


@tree.command(name="갱신", description="내 전적과 최근 게임 분석을 지금 다시 불러오기")
async def cmd_refresh(inter: discord.Interaction, 유저: Optional[discord.Member] = None):
    user = 유저 or inter.user
    if not db_user(user.id):
        return await inter.response.send_message(f"{user.display_name}님은 아직 `/등록` 안 했어요.", ephemeral=True)
    await inter.response.defer(thinking=True)
    p = await get_stats(user.id, force=True)
    queue_analysis(user.id)
    await inter.followup.send("🔄 전적을 새로 불러왔어요. 최근 게임 분석은 백그라운드에서 1~3분 걸려요.",
                              embed=profile_embed(user, p))


@tree.command(name="지난시즌", description="지난 시즌 최고 티어 입력 (예: D2, M 200, 해제) — 현재보다 높으면 점수에 반영")
async def cmd_peak(inter: discord.Interaction, 티어: str):
    if not db_user(inter.user.id):
        return await inter.response.send_message("먼저 `/등록` 해주세요.", ephemeral=True)
    val = None if 티어.strip() in ("해제", "없음", "off") else 티어.strip()
    if val:
        try:
            if not lb.parse_manual(val).get("tier"):
                raise ValueError
        except (ValueError, IndexError):
            return await inter.response.send_message("형식 예: `D2`, `E1 50`, `M 200`", ephemeral=True)
    db.execute("UPDATE users SET peak=? WHERE discord_id=?", (val, inter.user.id))
    db.commit()
    await inter.response.send_message(f"🏆 지난 시즌 티어 {'설정: ' + val if val else '해제'}", ephemeral=True)


@tree.command(name="티어설정", description="부캐/언랭일 때 실제 실력으로 보정 (예: D2 30, M 150, 해제)")
async def cmd_manual(inter: discord.Interaction, 티어: str):
    if not db_user(inter.user.id):
        return await inter.response.send_message("먼저 `/등록` 해주세요.", ephemeral=True)
    val = None if 티어.strip() in ("해제", "없음", "off") else 티어.strip()
    if val:
        try:
            lb.parse_manual(val)
        except (ValueError, IndexError):
            return await inter.response.send_message("형식 예: `G2 50`, `E4 0`, `M 150`", ephemeral=True)
    db.execute("UPDATE users SET manual=? WHERE discord_id=?", (val, inter.user.id))
    db.commit()
    await inter.response.send_message(f"✏️ 수동 티어 {'설정: ' + val if val else '해제'}", ephemeral=True)


@tree.command(name="등록해제", description="연결된 라이엇 ID 삭제")
async def cmd_unregister(inter: discord.Interaction):
    db.execute("DELETE FROM users WHERE discord_id=?", (inter.user.id,))
    db.commit()
    await inter.response.send_message("🗑️ 등록 정보를 삭제했어요.", ephemeral=True)


@tree.command(name="내전", description="내전 모집글 올리기 (라인별 2명 선착순)")
@app_commands.describe(시간="시작 시간 (예: 21:00, 9시, 오후 9시 반, 내일 20:30, 12/5 21:00)",
                       메모="한 줄 안내 (예: 3판 2선승, 디코 음성 필수)")
async def cmd_lobby(inter: discord.Interaction, 시간: Optional[str] = None, 메모: Optional[str] = None):
    lobby = Lobby(inter.user)
    if 시간:
        try:
            lobby.start_ts = parse_start(시간).timestamp()
        except ValueError as e:
            return await inter.response.send_message(f"❌ {e}", ephemeral=True)
    if 메모:
        lobby.memo = 메모.strip()[:200]
    await inter.response.send_message(embed=lobby.embed(), view=lobby)
    sent = await inter.original_response()
    # 명령어 응답 메시지는 15분 뒤 수정 권한이 만료됨 → 봇 토큰으로 수정하도록 일반 메시지로 바꿔 저장
    lobby.message = inter.channel.get_partial_message(sent.id) if inter.channel else sent
    active_lobbies[lobby.message.id] = lobby
    lobby.save()


@tree.command(name="팀나누기", description="지금 내 음성 채널 10명으로 팀 나누기 (주/부라인으로 라인 자동 배정)")
async def cmd_voice_split(inter: discord.Interaction):
    vc = inter.user.voice.channel if inter.user.voice else None
    if not vc:
        return await inter.response.send_message("먼저 음성 채널에 들어가 주세요.", ephemeral=True)
    members = [m for m in vc.members if not m.bot]
    if len(members) != 10:
        return await inter.response.send_message(f"'{vc.name}'에 {len(members)}명 있어요. 10명이 필요해요.", ephemeral=True)
    missing = [m.mention for m in members if not db_user(m.id)]
    if missing:
        return await inter.response.send_message(
            f"아직 등록 안 한 사람: {' '.join(missing)}\n`/등록 닉네임#태그` 해주세요!")
    await inter.response.defer(thinking=True)
    try:
        stats = [await get_stats(m.id) for m in members]
    except lb.RiotAuthError as e:
        return await inter.followup.send(f"❌ {e}")
    await send_result(inter, members, stats)


@tree.error
async def on_app_error(inter: discord.Interaction, error: app_commands.AppCommandError):
    err = getattr(error, "original", error)
    msg = f"❌ {err}" if isinstance(err, (ValueError, lb.RiotAuthError)) else f"❌ 오류가 났어요: {type(err).__name__}: {err}"
    print(f"[명령어 오류] /{inter.command.name if inter.command else '?'}: {err!r}")
    try:
        if inter.response.is_done():
            await inter.followup.send(msg, ephemeral=True)
        else:
            await inter.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


CHAMPS: lb.Champions | None = None


async def load_champions():
    global CHAMPS
    try:
        CHAMPS = await asyncio.to_thread(lb.Champions.load, os.path.join(ROOT, "champions_cache.json"))
        print(f"챔피언 {len(CHAMPS.list)}개 불러옴 (패치 {CHAMPS.version})")
    except Exception as e:
        print(f"※ 챔피언 목록을 못 불러왔어요: {e!r}")


@client.event
async def setup_hook():
    global _analysis_q
    asyncio.create_task(load_champions())
    _analysis_q = asyncio.Queue()
    asyncio.create_task(analysis_worker())
    await start_web()
    ids = [x.strip() for x in (GUILD_ID or "").split(",") if x.strip()]
    if ids:                    # GUILD_ID=111,222,333 처럼 여러 서버 가능 (즉시 반영)
        for gid in ids:
            g = discord.Object(id=int(gid))
            tree.copy_global_to(guild=g)
            try:
                await tree.sync(guild=g)
            except discord.Forbidden:
                print(f"※ 서버 {gid}: 봇이 초대되지 않았거나 권한이 없어서 명령어 등록을 건너뛰어요.")
    else:
        await tree.sync()      # 전역 등록은 반영까지 최대 1시간


@client.event
async def on_ready():
    print(f"로그인: {client.user} · 서버 {len(client.guilds)}개")
    if not getattr(client, "_restored", False):
        client._restored = True
        await restore_lobbies()


if __name__ == "__main__":
    client.run(TOKEN)
