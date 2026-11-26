#!/usr/bin/env python3
"""
내전 밸런서 웹 서버
  (.env 파일에 RIOT_API_KEY 적어두기)
  python3 server.py            → 브라우저에서 http://localhost:8000

Riot API는 브라우저에서 직접 호출할 수 없고(CORS) 키가 노출되면 안 되기 때문에,
이 서버가 중간에서 대신 조회해줍니다. 팀 나누기 계산은 브라우저(index.html)에서 합니다.
"""
from __future__ import annotations
import json
import os
import sys
import urllib.parse
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

from lol_balancer import Riot, RiotAuthError

ROOT = Path(__file__).parent
KEY = os.environ.get("RIOT_API_KEY")
riot = Riot(KEY) if KEY else None
cache: dict[str, dict] = {}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/api/status":
            return self.send_json(200, {"api": riot is not None})
        if url.path == "/api/player":
            rid = urllib.parse.parse_qs(url.query).get("id", [""])[0].strip()
            if "#" not in rid:
                return self.send_json(400, {"error": "닉네임#태그 형식으로 입력해주세요"})
            if riot is None:
                return self.send_json(503, {"error": "서버에 RIOT_API_KEY가 설정되지 않았어요"})
            key = rid.lower()
            if key not in cache:
                try:
                    puuid = riot.get_account(rid)["puuid"]
                    cache[key] = riot.fetch_by_puuid(puuid, riot.detect_platform(puuid))
                except RiotAuthError as e:          # 키 만료 등
                    return self.send_json(401, {"error": str(e)})
                except ValueError as e:          # 계정 없음
                    return self.send_json(404, {"error": str(e)})
                except Exception as e:
                    return self.send_json(502, {"error": f"조회 실패: {e}"})
            return self.send_json(200, cache[key])
        if url.path == "/":
            self.path = "/index.html"
        return super().do_GET()

    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else ""):
            sys.stderr.write("  " + (fmt % args) + "\n")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"내전 밸런서 실행 중 → http://localhost:{port}")
    if not KEY:
        print("※ RIOT_API_KEY가 없어서 전적 자동 조회는 꺼져 있어요 (티어 직접 입력은 가능)")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
