#!/usr/bin/env python3
"""
내전메이커 디스코드 봇

명령어
  /등록 라이엇아이디     처음 한 번: 내 Riot ID 연결 (PUUID로 저장 → 닉변해도 유지)
  /내정보 [유저]        티어·승률·최근 게임·점수 확인
  /티어설정 티어         부캐/언랭 보정 (예: "D2 30", "M 150", "해제")
  /등록해제
  /내전                 참가 버튼이 달린 모집글 → 10명 차면 [팀 나누기]
  /팀나누기             지금 내가 있는 음성 채널 인원 10명으로 바로 팀 나누기

실행
  pip install -U discord.py
  .env 파일에 DISCORD_TOKEN / RIOT_API_KEY / (선택) GUILD_ID 적기
  python3 bot.py
"""
from __future__ import annotations
import asyncio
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
GUILD_ID = os.environ.get("GUILD_ID")          # 넣으면 슬래시 명령어가 그 서버에 즉시 등록됨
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
db.commit()


def db_user(did: int):
    return db.execute("SELECT puuid, riot_id, manual, platform FROM users WHERE discord_id=?",
                      (did,)).fetchone()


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
    p["score"] = lb.skill_score(p)
    return p


async def register(did: int, riot_id: str, server: str | None = None, name: str | None = None) -> dict:
    platform = parse_server(server)
    acc = await riot_call(riot.get_account, riot_id.strip())
    if platform is None:                                    # 서버 안 고르면 자동 감지
        platform = await riot_call(riot.detect_platform, acc["puuid"])
    db.execute("INSERT OR REPLACE INTO users(discord_id, puuid, riot_id, manual, created, platform) "
               "VALUES(?,?,?,(SELECT manual FROM users WHERE discord_id=?),?,?)",
               (did, acc["puuid"], f"{acc['gameName']}#{acc['tagLine']}", did, time.time(), platform))
    db.execute("UPDATE users SET discord_name=? WHERE discord_id=?", (name, did))
    db.commit()
    return await get_stats(did, force=True)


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
    pen = lb.inactivity_penalty(p.get("last_played"))
    e.add_field(name="마지막 솔랭", value=(f"{d:.0f}일 전" if d is not None else "-") +
                (f" (−{pen:.0f})" if pen else ""))
    e.add_field(name="내전 점수", value=f"**{p['score']:.0f}**")
    return e


def result_embed(players: list[dict], results, k: int) -> discord.Embed:
    _, a, b, sa, sb = results[k]
    e = discord.Embed(title=f"⚖️ 내전 팀 추천 #{k + 1} / {len(results)}", color=ACCENT,
                      description=f"점수 차이 **{abs(sa - sb):.0f}**점 · "
                                  f"블루 {sa / (sa + sb) * 100:.1f}% : {sb / (sa + sb) * 100:.1f}% 레드")
    for name, idx, s in (("🔵 블루팀", a, sa), ("🔴 레드팀", b, sb)):
        lines = [f"{players[i]['mention']}\n└ {short(players[i])} `{players[i]['score']:.0f}`{recent(players[i])}"
                 for i in sorted(idx, key=lambda i: -players[i]["score"])]
        e.add_field(name=f"{name} · 평균 {s / 5:.0f}", value="\n".join(lines), inline=True)
    e.set_footer(text="점수 = 티어 LP환산 + 승률 보정 − 휴식 감점")
    return e


# ───────────────────────── UI: 등록 모달 ─────────────────────────
class RegisterModal(discord.ui.Modal, title="라이엇 ID 등록"):
    riot_id = discord.ui.TextInput(label="라이엇 ID (닉네임#태그)", placeholder="Hide on bush#KR1", max_length=40)
    server = discord.ui.TextInput(label="서버 (비워두면 자동 감지)", placeholder="KR / NA / EUW / JP ...",
                                  required=False, max_length=6)

    def __init__(self, after=None):
        super().__init__()
        self.after = after          # 등록 후 이어서 할 일 (예: 로비 참가)

    async def on_submit(self, inter: discord.Interaction):
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            p = await register(inter.user.id, str(self.riot_id.value), str(self.server.value),
                               inter.user.display_name)
        except (ValueError, lb.RiotAuthError) as e:
            return await inter.followup.send(f"❌ {e}", ephemeral=True)
        await inter.followup.send("✅ 등록 완료!", embed=profile_embed(inter.user, p), ephemeral=True)
        if self.after:
            await self.after(inter)


# ───────────────────────── UI: 결과 ─────────────────────────
class ResultView(discord.ui.View):
    def __init__(self, players, results):
        super().__init__(timeout=3 * 3600)
        self.players, self.results, self.k = players, results, 0

    async def show(self, inter):
        await inter.response.edit_message(embed=result_embed(self.players, self.results, self.k), view=self)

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
        c, a, b, sa, sb = self.results[self.k]
        self.results[self.k] = (c, b, a, sb, sa)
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
        _, a, b, *_ = self.results[self.k]
        moved, skipped = 0, []
        for idx, ch in ((a, blue), (b, red)):
            for i in idx:
                m = inter.guild.get_member(self.players[i]["did"])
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


async def send_result(inter: discord.Interaction, members: list[discord.Member], stats: list[dict]):
    players = [dict(p, mention=m.mention, did=m.id, discord=m.display_name) for m, p in zip(members, stats)]
    results = lb.balance(players, top_n=3)
    view = ResultView(players, results)
    rid = secrets.token_urlsafe(6)
    shared_results[rid] = {"players": players, "view": view}
    view.add_item(discord.ui.Button(label="웹에서 보기", emoji="🌐", url=f"{WEB_URL}/#r={rid}"))
    try:
        await inter.followup.send(embed=result_embed(players, results, 0), view=view)
    except discord.HTTPException:               # 디코가 링크 주소를 거부하면 버튼 없이
        view.remove_item(view.children[-1])
        await inter.followup.send(embed=result_embed(players, results, 0), view=view,
                                  content=f"🌐 웹에서 보기: {WEB_URL}/#r={rid}")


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
    return web.FileResponse(os.path.join(ROOT, "index.html"))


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
    row = db.execute("SELECT manual FROM users WHERE riot_id=? COLLATE NOCASE", (p["id"],)).fetchone()
    if row and row[0]:                                     # 디코에서 /티어설정 한 값 반영
        p.update(lb.parse_manual(row[0]))
    return web.json_response(p)


async def h_registered(_):
    rows = db.execute("SELECT riot_id, platform, discord_name FROM users ORDER BY discord_name").fetchall()
    return web.json_response([{"riot_id": r, "server": lb.server_label(pl or lb.PLATFORM), "discord": n}
                              for r, pl, n in rows])


async def h_result(req):
    r = shared_results.get(req.match_info["rid"])
    if not r:
        return jerr("결과를 찾을 수 없어요 (봇을 재시작하면 예전 결과는 사라져요)", 404)
    view = r["view"]
    return web.json_response({
        "players": [{k: v for k, v in p.items() if k not in ("mention", "did")} for p in r["players"]],
        "results": [{"a": list(a), "b": list(b), "sa": sa, "sb": sb} for _, a, b, sa, sb in view.results],
        "k": view.k})


async def start_web():
    app = web.Application()
    app.add_routes([web.get("/", h_index), web.get("/api/status", h_status),
                    web.get("/api/player", h_player), web.get("/api/registered", h_registered),
                    web.get("/api/result/{rid}", h_result)])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
        print(f"웹사이트 → http://127.0.0.1:{WEB_PORT}")
    except OSError:
        print(f"※ {WEB_PORT}번 포트가 이미 사용 중이에요 (server.py가 켜져 있으면 꺼주세요). 웹 없이 봇만 실행해요.")


# ───────────────────────── UI: 모집 로비 ─────────────────────────
class Lobby(discord.ui.View):
    def __init__(self, host: discord.Member):
        super().__init__(timeout=6 * 3600)
        self.host = host
        self.members: list[discord.Member] = []
        self.stats: dict[int, dict] = {}
        self.message: discord.Message | None = None
        self.lock = asyncio.Lock()

    def embed(self):
        e = discord.Embed(title=f"🎮 내전 모집 ({len(self.members)}/10)", color=ACCENT,
                          description="**참가** 버튼을 누르세요. 처음이면 Riot ID 입력창이 떠요.")
        lines = [f"`{i + 1:>2}` {m.mention} · {short(self.stats[m.id])}{recent(self.stats[m.id])}"
                 for i, m in enumerate(self.members)]
        e.add_field(name="참가자", value="\n".join(lines) or "아직 없음", inline=False)
        e.set_footer(text=f"주최: {self.host.display_name}")
        return e

    async def refresh(self):
        self.split.disabled = len(self.members) != 10
        if self.message:
            await self.message.edit(embed=self.embed(), view=self)

    async def add(self, member: discord.Member) -> str | None:
        async with self.lock:
            if member in self.members:
                return "이미 참가했어요."
            if len(self.members) >= 10:
                return "10명이 꽉 찼어요."
            self.members.append(member)          # 자리 먼저 확보
        try:
            self.stats[member.id] = await get_stats(member.id)
        except Exception as e:
            self.members.remove(member)
            return f"전적 조회 실패: {e}"
        await self.refresh()
        return None

    @discord.ui.button(label="참가", emoji="✋", style=discord.ButtonStyle.success)
    async def join(self, inter: discord.Interaction, _):
        if not db_user(inter.user.id):
            async def after(modal_inter: discord.Interaction):
                err = await self.add(inter.user)
                await modal_inter.followup.send(err or "✅ 참가 완료!", ephemeral=True)
            return await inter.response.send_modal(RegisterModal(after))
        await inter.response.defer(ephemeral=True, thinking=True)
        err = await self.add(inter.user)
        await inter.followup.send(err or "✅ 참가 완료!", ephemeral=True)

    @discord.ui.button(label="나가기", emoji="🚪", style=discord.ButtonStyle.secondary)
    async def leave(self, inter: discord.Interaction, _):
        if inter.user not in self.members:
            return await inter.response.send_message("참가하지 않았어요.", ephemeral=True)
        self.members.remove(inter.user)
        await inter.response.defer()
        await self.refresh()

    @discord.ui.button(label="팀 나누기", emoji="⚖️", style=discord.ButtonStyle.primary, disabled=True)
    async def split(self, inter: discord.Interaction, _):
        if len(self.members) != 10:
            return await inter.response.send_message("10명이 모여야 해요.", ephemeral=True)
        await inter.response.defer()
        await send_result(inter, self.members, [self.stats[m.id] for m in self.members])


# ───────────────────────── 슬래시 명령어 ─────────────────────────
intents = discord.Intents.default()           # 음성 채널 인원 확인은 기본 intent로 충분
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


@tree.command(name="등록", description="내 라이엇 ID를 연결해요 (처음 한 번)")
@app_commands.describe(라이엇아이디="닉네임#태그 (예: Hide on bush#KR1)",
                       서버="게임하는 서버 (안 고르면 랭크 기록으로 자동 감지)")
@app_commands.choices(서버=[app_commands.Choice(name=k, value=k) for k in
                          ("KR", "NA", "EUW", "EUNE", "JP", "OCE", "BR", "LAN", "LAS", "TR", "ME", "SG", "TW", "VN")])
async def cmd_register(inter: discord.Interaction, 라이엇아이디: str,
                       서버: Optional[app_commands.Choice[str]] = None):
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        p = await register(inter.user.id, 라이엇아이디, 서버.value if 서버 else None,
                           inter.user.display_name)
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


@tree.command(name="내전", description="내전 모집글 올리기 (참가 버튼)")
async def cmd_lobby(inter: discord.Interaction):
    lobby = Lobby(inter.user)
    await inter.response.send_message(embed=lobby.embed(), view=lobby)
    lobby.message = await inter.original_response()


@tree.command(name="팀나누기", description="지금 내 음성 채널의 10명으로 바로 팀 나누기")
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


@client.event
async def setup_hook():
    await start_web()
    if GUILD_ID:
        g = discord.Object(id=int(GUILD_ID))
        tree.copy_global_to(guild=g)
        await tree.sync(guild=g)
    else:
        await tree.sync()      # 전역 등록은 반영까지 최대 1시간


@client.event
async def on_ready():
    print(f"로그인: {client.user} · 서버 {len(client.guilds)}개")


if __name__ == "__main__":
    client.run(TOKEN)
