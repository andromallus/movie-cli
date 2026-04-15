from __future__ import annotations

import os
import sys
import requests
import subprocess
import tempfile
import gzip
import io
import zipfile
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()
API_KEY = os.getenv("TMDB_API_KEY")

# ─── HTTP Session ────────────────────────────────────────────────────────────

session = requests.Session()
session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; movieplay/2.0)"})

# ─── Subtítulos ──────────────────────────────────────────────────────────────

def fetch_subtitles(title: str, year: str = "", lang: str = "en") -> str | None:
    """
    Descarga subtítulos desde Subdl.com (gratuito, sin registro).
    Retorna la ruta al archivo .srt o None si falla.
    """
    print(f"  💬 Buscando subtítulos ({lang})...")

    # Subdl usa códigos ISO 639-1
    lang_map = {"en": "EN", "es": "ES", "fr": "FR", "de": "DE", "pt": "PT"}
    subdl_lang = lang_map.get(lang, lang.upper())

    try:
        params = {"query": title, "languages": subdl_lang, "type": "movie"}
        if year:
            params["year"] = year

        res = session.get(
            "https://api.subdl.com/api/v1/subtitles",
            params=params,
            timeout=8,
        )
        res.raise_for_status()
        data = res.json()

        subs = data.get("subtitles") or []
        if not subs:
            raise ValueError("no subtitles found")

        # Preferir subs con más descargas
        subs.sort(key=lambda s: s.get("download_count", 0), reverse=True)
        zip_url = "https://dl.subdl.com" + subs[0]["url"]

        zip_res = session.get(zip_url, timeout=12)
        zip_res.raise_for_status()

        with zipfile.ZipFile(io.BytesIO(zip_res.content)) as z:
            srt_files = [f for f in z.namelist() if f.endswith(".srt")]
            if not srt_files:
                raise ValueError("no .srt inside zip")

            tmp = tempfile.NamedTemporaryFile(
                delete=False, suffix=".srt", prefix="movieplay_sub_"
            )
            tmp.write(z.read(srt_files[0]))
            tmp.close()

        print(f"  ✅ Subtítulos descargados ({subs[0].get('release_name', '')})")
        return tmp.name

    except Exception as e:
        print(f"  ⚠️  Subtítulos no disponibles (Subdl): {e}")
        return None


def fetch_subtitles_opensubtitles_v2(tmdb_id: int, lang: str = "en") -> str | None:
    """
    Alternativa usando la API de OpenSubtitles.com.
    """
    api_key = os.getenv("OPENSUBTITLES_API_KEY")
    if not api_key:
        return None

    print(f"  💬 Buscando subtítulos via OpenSubtitles.com ({lang})...")

    try:
        headers = {
            "Api-Key": api_key,
            "Content-Type": "application/json",
            "User-Agent": "movieplay v2.0",
        }

        res = session.get(
            "https://api.opensubtitles.com/api/v1/subtitles",
            headers=headers,
            params={"tmdb_id": tmdb_id, "languages": lang, "type": "movie"},
            timeout=8,
        )
        res.raise_for_status()
        data = res.json()

        subs = data.get("data", [])
        if not subs:
            raise ValueError("no subtitles found")

        subs.sort(key=lambda s: s.get("attributes", {}).get("download_count", 0), reverse=True)
        file_id = subs[0]["attributes"]["files"][0]["file_id"]

        dl_res = session.post(
            "https://api.opensubtitles.com/api/v1/download",
            headers=headers,
            json={"file_id": file_id},
            timeout=8,
        )
        dl_res.raise_for_status()
        download_url = dl_res.json()["link"]

        sub_content = session.get(download_url, timeout=10)
        sub_content.raise_for_status()

        content = sub_content.content
        if content.startswith(b'\x1f\x8b'):
            content = gzip.decompress(content)

        tmp = tempfile.NamedTemporaryFile(
            delete=False, suffix=".srt", prefix="movieplay_sub_"
        )
        tmp.write(content)
        tmp.close()

        print(f"  ✅ Subtítulos descargados → {tmp.name}")
        return tmp.name

    except Exception as e:
        print(f"  ⚠️  OpenSubtitles.com falló: {e}")
        return None


# ─── Proveedores de Torrent ──────────────────────────────────────────────────

def get_from_yts(title: str) -> list[dict]:
    urls = ["https://yts.mx/api/v2/list_movies.json", "https://yts.lt/api/v2/list_movies.json"]
    for url in urls:
        try:
            res = session.get(url, params={"query_term": title, "limit": 5}, timeout=8)
            res.raise_for_status()
            movies = res.json().get("data", {}).get("movies") or []
            results = []
            for movie in movies[:2]:
                for t in movie.get("torrents", []):
                    if t.get("seeds", 0) > 0:
                        q = t.get("quality", "?")
                        results.append({"url": t["url"], "seeds": t["seeds"], "source": f"YTS [{q}]", "is_magnet": False})
            if results:
                results.sort(key=lambda x: ("1080" in x["source"], x["seeds"]), reverse=True)
                return results
        except Exception: continue
    return []

def get_from_1337x(title: str) -> list[dict]:
    from bs4 import BeautifulSoup
    results = []
    try:
        res = session.get(f"https://www.1337x.to/search/{requests.utils.quote(title)}/1/", timeout=8)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")
        for row in soup.select("table tbody tr")[:4]:
            link = row.select_one("td.name a:nth-of-type(2)")
            seeds_td = row.select_one("td.seeds")
            if not link: continue
            seeds = int(seeds_td.text.strip()) if seeds_td else 0
            try:
                page = session.get("https://www.1337x.to" + link["href"], timeout=8)
                soup2 = BeautifulSoup(page.text, "html.parser")
                magnet = soup2.select_one('a[href^="magnet:"]')
                if magnet: results.append({"url": magnet["href"], "seeds": seeds, "source": "1337x", "is_magnet": True})
            except Exception: continue
    except Exception: pass
    return results

def get_from_piratebay(title: str) -> list[dict]:
    from bs4 import BeautifulSoup
    results = []
    try:
        res = session.get(f"https://thepiratebay.org/search.php?q={requests.utils.quote(title)}&cat=200", timeout=8)
        soup = BeautifulSoup(res.text, "html.parser")
        for a in soup.select('a[href^="magnet:"]')[:5]:
            results.append({"url": a["href"], "seeds": 0, "source": "PirateBay", "is_magnet": True})
    except Exception: pass
    return results

def get_all_torrents(title: str) -> list[dict]:
    clean = title.split("⭐")[0].strip()
    all_torrents = []
    for provider in [get_from_yts, get_from_1337x, get_from_piratebay]:
        print(f"  🔎 {provider.__name__.replace('get_from_', '')}...", end=" ", flush=True)
        try:
            results = provider(clean)
            all_torrents.extend(results)
            print(f"({len(results)} encontrados)")
        except Exception as e: print(f"⚠️  falló ({e})")
    all_torrents.sort(key=lambda x: x["seeds"], reverse=True)
    return all_torrents

# ─── TMDB ────────────────────────────────────────────────────────────────────

def search_movies(query: str) -> list[dict]:
    res = session.get("https://api.themoviedb.org/3/search/movie", params={"api_key": API_KEY, "query": query}, timeout=8)
    res.raise_for_status()
    return res.json().get("results", [])

def format_movies(movies: list[dict]) -> list[str]:
    lines = []
    for m in movies[:15]:
        lines.append(f"{m['title']} ({m.get('release_date', '')[:4] or 'N/A'}) ⭐{m.get('vote_average', 0):.1f}")
    return lines

def choose_movie(options: list[str]) -> str:
    fzf = subprocess.Popen(["fzf", "--reverse", "--height=40%", "--border", "--prompt=🎬 "], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    selected, _ = fzf.communicate("\n".join(options))
    return selected.strip()

# ─── Reproducción ────────────────────────────────────────────────────────────

def play_with_webtorrent(torrent_url: str, sub_file: str | None = None) -> bool:
    """Ejecuta webtorrent configurando mpv mediante un archivo de configuración temporal."""
    import shutil
    
    # 1. Crear carpeta temporal de configuración
    config_dir = Path("mpv_tmp_config")
    config_dir.mkdir(exist_ok=True)
    conf_file = config_dir / "mpv.conf"
    local_sub = Path("subtitles.srt")
    
    try:
        # 2. Preparar el subtítulo
        if sub_file:
            try: shutil.copy(sub_file, local_sub)
            except: pass

        # 3. Escribir el archivo mpv.conf
        # Esto es lo más robusto: mpv lo leerá directamente ignorando a webtorrent
        with open(conf_file, "w") as f:
            f.write("cache=yes\n")
            f.write("cache-secs=30\n")
            f.write("demuxer-max-bytes=250MiB\n")
            if local_sub.exists():
                f.write(f"sub-file={local_sub.absolute()}\n")
                f.write("sub-visibility=yes\n")
                f.write("sub-auto=all\n")
                f.write("sub-font-size=45\n")
                f.write("sub-bold=yes\n")
                f.write("sub-color='#FFFF00'\n")
                f.write("sub-codepage=utf-8\n")
                f.write("sid=1\n") # Intentar forzar la primera pista de subs

        # 4. Lanzar webtorrent con MPV_HOME apuntando a nuestra carpeta
        env = os.environ.copy()
        env["MPV_HOME"] = str(config_dir.absolute())
        
        # El comando ahora es simple, la "magia" está en el entorno
        cmd = ["webtorrent", torrent_url, "--mpv"]
        
        print(f"  🎬 Iniciando streaming (inyectando subs vía config)...")
        result = subprocess.run(cmd, env=env)
        
        return result.returncode == 0
        
    except FileNotFoundError:
        print("  ❌ webtorrent no encontrado.")
        return False
    except Exception as e:
        print(f"  ❌ Error: {e}")
        return False
    finally:
        # Limpieza absoluta de archivos temporales
        try:
            if local_sub.exists(): local_sub.unlink()
            if config_dir.exists(): shutil.rmtree(config_dir)
        except: pass


def play_movie(title: str, tmdb_id: int | None = None, year: str = "") -> None:
    print(f"\n📡 Buscando torrents para: {title.split('⭐')[0].strip()}")
    torrents = get_all_torrents(title)

    if not torrents:
        print("❌ No se encontraron torrents disponibles.")
        return

    sub_file = None
    if tmdb_id:
        sub_file = fetch_subtitles_opensubtitles_v2(tmdb_id, lang="en")
    
    if not sub_file:
        sub_file = fetch_subtitles(title.split("⭐")[0].strip(), year=year, lang="en")

    for i, torrent in enumerate(torrents):
        print(f"\n🎬 Intentando fuente [{i+1}/{len(torrents)}]: {torrent['source']} ({torrent['seeds']} seeds)")
        success = play_with_webtorrent(torrent["url"], sub_file=sub_file)
        if success: break
        print("  ⚠️ Falló la reproducción, intentando con la siguiente fuente...")

    if sub_file and Path(sub_file).exists():
        try: Path(sub_file).unlink()
        except: pass

    print("\n👋 ¡Disfruta la película!")


def main() -> None:
    query = input("🔎 Película a buscar: ").strip()
    if not query: return

    print("⏳ Buscando en TMDB...")
    try:
        movies = search_movies(query)
    except Exception as e:
        print(f"❌ Error en TMDB: {e}"); return

    if not movies:
        print("❌ No se encontraron resultados."); return

    options = format_movies(movies)
    selected = choose_movie(options)
    if not selected: return

    title_clean = selected.split(" (")[0]
    year = ""
    tmdb_id = None

    for m in movies[:15]:
        if m["title"] == title_clean:
            year = m.get("release_date", "")[:4]
            tmdb_id = m.get("id")
            break

    play_movie(selected, tmdb_id=tmdb_id, year=year)

if __name__ == "__main__":
    main()