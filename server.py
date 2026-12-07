import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen


STEAM_STORE = "https://store.steampowered.com"
USER_AGENT = "PlaylogGameRecommender/1.0"


class UpstreamError(Exception):
    pass


class SimilarGamesParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.div_depth = 0
        self.released_depth = None
        self.games = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "div":
            self.div_depth += 1
            classes = attributes.get("class", "").split()
            if attributes.get("id") == "released" and "similar_grid_ctn" in classes:
                self.released_depth = self.div_depth
            return

        if self.released_depth is None or tag != "a":
            return

        classes = attributes.get("class", "").split()
        app_id = attributes.get("data-ds-appid", "")
        href = attributes.get("href", "")
        if "similar_grid_capsule" in classes and app_id.isdigit() and href.startswith(STEAM_STORE + "/app/"):
            self.games.append({"id": app_id, "url": href.split("?", 1)[0]})

    def handle_endtag(self, tag):
        if tag != "div":
            return
        if self.released_depth == self.div_depth:
            self.released_depth = None
        self.div_depth = max(0, self.div_depth - 1)


def fetch_url(url):
    request = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=20) as response:
            return response.read()
    except HTTPError as error:
        raise UpstreamError(f"Steam 요청이 실패했습니다 (HTTP {error.code}).") from error
    except (URLError, TimeoutError) as error:
        raise UpstreamError("Steam에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.") from error


def fetch_json(url):
    try:
        return json.loads(fetch_url(url))
    except json.JSONDecodeError as error:
        raise UpstreamError("Steam에서 올바른 게임 정보를 받지 못했습니다.") from error


def game_details(app_id):
    query = urlencode({"appids": app_id, "cc": "kr", "l": "korean"})
    response = fetch_json(f"{STEAM_STORE}/api/appdetails?{query}")
    result = response.get(str(app_id), {})
    if not result.get("success"):
        return None

    data = result.get("data", {})
    if data.get("type") != "game":
        return None

    release_date = data.get("release_date", {}).get("date", "")
    year_match = re.search(r"\b(?:19|20)\d{2}\b", release_date)
    platforms = data.get("platforms", {})
    return {
        "id": str(app_id),
        "name": data.get("name", "이름을 확인할 수 없는 게임"),
        "description": data.get("short_description", ""),
        "image": data.get("header_image", ""),
        "genres": [genre.get("description", "") for genre in data.get("genres", []) if genre.get("description")],
        "platforms": [name for key, name in (("windows", "PC"), ("mac", "Mac"), ("linux", "Linux")) if platforms.get(key)],
        "year": year_match.group(0) if year_match else "",
        "metascore": data.get("metacritic", {}).get("score"),
        "url": f"{STEAM_STORE}/app/{app_id}/",
    }


class PlaylogHandler(SimpleHTTPRequestHandler):
    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed_url = urlsplit(self.path)
        if not parsed_url.path.startswith("/api/"):
            super().do_GET()
            return

        try:
            parameters = parse_qs(parsed_url.query)
            if parsed_url.path == "/api/search":
                self.search_games(parameters.get("q", [""])[0].strip())
            elif parsed_url.path == "/api/similar":
                self.similar_games(parameters.get("id", [""])[0].strip())
            else:
                self.send_json(404, {"error": "요청한 API를 찾을 수 없습니다."})
        except UpstreamError as error:
            self.send_json(502, {"error": str(error)})

    def search_games(self, term):
        if not term or len(term) > 80:
            self.send_json(400, {"error": "게임 이름은 1자 이상 80자 이하로 입력해 주세요."})
            return

        query = urlencode({"term": term, "l": "korean", "cc": "kr"})
        response = fetch_json(f"{STEAM_STORE}/api/storesearch/?{query}")
        items = []
        for item in response.get("items", []):
            app_id = str(item.get("id", ""))
            name = item.get("name", "")
            if item.get("type") != "app" or not app_id.isdigit() or not name:
                continue
            if "soundtrack" in name.casefold() or "사운드트랙" in name:
                continue
            items.append({
                "id": app_id,
                "name": name,
                "image": item.get("tiny_image", ""),
                "metascore": item.get("metascore") or None,
                "url": f"{STEAM_STORE}/app/{app_id}/",
            })
        self.send_json(200, {"items": items})

    def similar_games(self, app_id):
        if not app_id.isdigit() or len(app_id) > 10:
            self.send_json(400, {"error": "게임을 검색한 뒤 목록에서 선택해 주세요."})
            return

        source = game_details(app_id)
        if source is None:
            self.send_json(404, {"error": "선택한 항목의 게임 정보를 Steam에서 찾지 못했습니다."})
            return

        url = f"{STEAM_STORE}/recommended/morelike/app/{app_id}/?{urlencode({'l': 'korean', 'cc': 'kr'})}"
        parser = SimilarGamesParser()
        try:
            parser.feed(fetch_url(url).decode("utf-8", "replace"))
        except (ValueError, AssertionError) as error:
            raise UpstreamError("Steam의 유사 게임 정보를 읽을 수 없습니다.") from error

        app_ids = []
        seen_ids = {app_id}
        for item in parser.games:
            if item["id"] in seen_ids:
                continue
            seen_ids.add(item["id"])
            app_ids.append(item["id"])
            if len(app_ids) == 9:
                break

        with ThreadPoolExecutor(max_workers=5) as executor:
            details_list = executor.map(game_details, app_ids)
            recommendations = [details for details in details_list if details is not None]

        self.send_json(200, {"source": source, "recommendations": recommendations})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), PlaylogHandler)
    print(f"플레이로그 실행 중: http://localhost:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n서버를 종료합니다.")
    finally:
        server.server_close()
