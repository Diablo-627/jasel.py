from flask import Flask, jsonify, render_template_string
import gspread
from oauth2client.service_account import ServiceAccountCredentials
import re
import requests
import os
import threading
import time
import traceback
from urllib.parse import unquote

scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
KEY_FILE = "/etc/secrets/your_key.json"  # так ключ лежит на Render
if not os.path.exists(KEY_FILE):
    # Локальный запуск: ключ лежит рядом с jasel.py (файл указан в .gitignore)
    KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "your_key.json")
creds = ServiceAccountCredentials.from_json_keyfile_name(KEY_FILE, scope)
client = gspread.authorize(creds)

SPREADSHEET_KEY = "1qZfhq1E9CzxWv1tUUDDr4dVDfu4cZ53pEA2lESkVW1E"
SHEET_NAME = "АДРЕСА2026"

RESOLVE_BUDGET = 8       # сколько секунд один запрос /points может определять координаты
RETRY_AFTER = 5 * 60     # через сколько секунд повторять ссылку, которая не сработала

coords_cache = {}        # ссылка -> (lat, lng), только удачные результаты
failed_until = {}        # ссылка -> время, раньше которого её не пробуем снова
resolve_lock = threading.Lock()

app = Flask(__name__)


def extract_coords(url):
    """Достаёт (lat, lng) из ссылки 2ГИС. В ссылках сначала идёт долгота, потом широта."""
    path, _, query = unquote(url).partition("?")
    # Координаты в пути указывают на сам объект, а m= это лишь центр экрана.
    match = (re.search(r"/(\d+(?:\.\d+)?),(\d+(?:\.\d+)?)", path)
             or re.search(r"(?:^|&)m=(\d+(?:\.\d+)?),(\d+(?:\.\d+)?)", query))
    if not match:
        return None
    lng, lat = float(match.group(1)), float(match.group(2))
    if lat > 90 or lng > 180:
        return None
    return lat, lng


def load_items():
    """Читает таблицу и возвращает строки, в которых есть ссылка и описание."""
    sheet = client.open_by_key(SPREADSHEET_KEY).worksheet(SHEET_NAME)
    items = []
    for number, row in enumerate(sheet.get_all_values()[1:], start=2):
        cells = [str(cell).strip() for cell in row] + [""] * (11 - len(row))
        # В ячейке рядом со ссылкой бывает посторонний текст, берём только саму ссылку.
        link = re.search(r"https?://\S+", cells[5])
        if not link or not any(cells[1:5]):
            continue
        done = cells[9].lower() == "true"
        priority = cells[10].lower() == "true"
        items.append({
            "id": number,
            "coordinator": cells[1],
            "address": cells[2],
            "people": cells[3],
            "bags": cells[4],
            "trash": cells[8],
            "url": link.group(),
            "photo": cells[7],
            "color": "green" if done else ("orange" if priority else "red"),
        })
    return items


def find_coords(url):
    """Координаты без обращения к сети: из самой ссылки или из кэша."""
    return extract_coords(url) or coords_cache.get(url)


def is_pending(url):
    return find_coords(url) is None and failed_until.get(url, 0) <= time.time()


def resolve_pending(items):
    """Открывает короткие ссылки 2ГИС, пока не кончится отведённое время."""
    if not resolve_lock.acquire(timeout=5):
        return  # координаты уже определяет другой запрос
    try:
        deadline = time.time() + RESOLVE_BUDGET
        for item in items:
            url = item["url"]
            if not is_pending(url):
                continue
            if time.time() >= deadline:
                break
            coords = None
            try:
                coords = extract_coords(requests.get(url, allow_redirects=True, timeout=3).url)
                if coords is None:
                    print(f"[!] Нет координат в ответе на {url}")
            except requests.exceptions.RequestException as e:
                print(f"[!] Ошибка при загрузке {url}: {e}")
            if coords:
                coords_cache[url] = coords
            else:
                failed_until[url] = time.time() + RETRY_AFTER
            time.sleep(0.1)
    finally:
        resolve_lock.release()


def build_state(items):
    points = []
    pending = failed = 0
    for item in items:
        coords = find_coords(item["url"])
        if coords:
            points.append({**item, "lat": coords[0], "lng": coords[1]})
        elif is_pending(item["url"]):
            pending += 1
        else:
            failed += 1
    print(f"[INFO] Точек={len(points)}, в очереди={pending}, без координат={failed}")
    return {"points": points, "pending": pending, "failed": failed}


@app.route("/")
def map_view():
    try:
        return render_template_string(html_template, state=build_state(load_items()))
    except Exception as e:
        print("🔴 Ошибка в map_view:", e)
        print(traceback.format_exc())
        return "Внутренняя ошибка сервера", 500


@app.route("/points")
def points_view():
    """Определяет очередную порцию координат и возвращает все известные точки."""
    try:
        items = load_items()
        resolve_pending(items)
        return jsonify(build_state(items))
    except Exception as e:
        print("🔴 Ошибка в points_view:", e)
        print(traceback.format_exc())
        return jsonify({"error": "Внутренняя ошибка сервера"}), 500


html_template = """
<!DOCTYPE html>
<html>
<head>
    <title>Карта точек вывоза — Жасыл Ел</title>
    <meta charset="utf-8" />
    <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
          integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="" />
    <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
            integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
    <style>
        #map { height: 600px; width: 100%; }
        #controls { text-align:center; margin-top:10px; }
        #loadStatus { text-align:center; min-height:1.2em; }
        button, label {
            font-size: 18px;
            padding: 10px 15px;
            margin: 5px;
        }
    </style>
    <script>
        let allMarkers = [];
        let priorityMode = false;
        let routeSelectMode = false;
        let priorityPoints = new Set();
        let routePoints = new Set();
        let routePolyline = null;
        let map;
        let shownIds = new Set();

        function initMap() {
            map = L.map('map').setView([50.05, 72.95], 13);
            L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
                maxZoom: 19,
                attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
            }).addTo(map);
            showState({{ state | tojson }});
        }

        function showState(state) {
            state.points.forEach(addMarker);

            let text = "";
            if(state.pending) {
                text = "Определяем координаты, осталось адресов: " + state.pending;
            } else if(state.failed) {
                text = "Не удалось определить координаты, адресов: " + state.failed;
            }
            document.getElementById('loadStatus').textContent = text;

            if(state.pending) {
                setTimeout(loadMorePoints, 2000);
            }
        }

        function loadMorePoints() {
            fetch('/points')
                .then(r => {
                    if(!r.ok) throw new Error("HTTP " + r.status);
                    return r.json();
                })
                .then(showState)
                .catch(e => {
                    console.error(e);
                    document.getElementById('loadStatus').textContent =
                        "Не удалось загрузить остальные точки. Обновите страницу.";
                });
        }

        function addMarker(pt) {
            if(shownIds.has(pt.id)) return;
            shownIds.add(pt.id);

            let marker = L.circleMarker([pt.lat, pt.lng]);
            marker.baseColor = pt.color;
            marker.priority = false;
            marker.routeSelected = false;
            marker.index = allMarkers.length;
            refreshMarker(marker);

            marker.on('click', function() {
                if(priorityMode) {
                    togglePriority(marker);
                    return;
                }
                if(routeSelectMode) {
                    toggleRouteSelection(marker);
                    return;
                }
                L.popup().setLatLng(marker.getLatLng()).setContent(buildInfo(pt)).openOn(map);
            });

            allMarkers.push(marker);
        }

        // Данные из таблицы вставляем только как текст, чтобы HTML из ячеек не выполнялся.
        function buildInfo(pt) {
            let box = document.createElement('div');
            function addLine(...parts) {
                let line = document.createElement('div');
                line.append(...parts);
                box.append(line);
            }
            function link(href, text) {
                let a = document.createElement('a');
                a.href = href;
                a.target = '_blank';
                a.rel = 'noopener';
                a.textContent = text;
                return a;
            }
            addLine("👤 Координатор: " + pt.coordinator);
            addLine("📍 Адрес: " + pt.address);
            addLine("🧹 Мусор: " + pt.trash);
            addLine("📦 Мешков: " + pt.bags);
            addLine("👥 Бойцов: " + pt.people);
            addLine("🔗 ", link(pt.url, "2ГИС"));
            if(pt.photo) {
                let isLink = /^https?:\\/\\//i.test(pt.photo);
                addLine("📷 ", isLink ? link(pt.photo, "Фото") : pt.photo);
            }
            return box;
        }

        // Вид метки зависит только от её состояния: синяя в маршруте,
        // крупная оранжевая при назначенном приоритете, иначе цвет из таблицы.
        function refreshMarker(marker) {
            let marked = marker.priority || marker.routeSelected;
            marker.setStyle({
                radius: marker.priority ? 10 : 8,
                fillColor: marker.routeSelected ? 'blue' : (marker.priority ? 'orange' : marker.baseColor),
                fillOpacity: 1,
                weight: marked ? 2 : 1,
                color: "#000"
            });
            let showGreen = document.getElementById('greenToggle').checked;
            if(showGreen || marked || marker.baseColor !== 'green') {
                marker.addTo(map);
                // Вывезенные рисуем снизу, чтобы они не закрывали остальные метки
                if(!marked && marker.baseColor === 'green') marker.bringToBack();
            } else {
                marker.remove();
            }
        }

        function togglePriority(marker) {
            marker.priority = !marker.priority;
            if(marker.priority) {
                priorityPoints.add(marker.index);
            } else {
                priorityPoints.delete(marker.index);
            }
            refreshMarker(marker);
        }

        function toggleRouteSelection(marker) {
            marker.routeSelected = !marker.routeSelected;
            if(marker.routeSelected) {
                routePoints.add(marker.index);
            } else {
                routePoints.delete(marker.index);
            }
            refreshMarker(marker);
        }

        function togglePriorityMode() {
            priorityMode = !priorityMode;
            if(priorityMode) {
                routeSelectMode = false;
                document.getElementById('priorityBtn').style.backgroundColor = '#ffa500';
                document.getElementById('routeSelectBtn').style.backgroundColor = '';
                map.closePopup();
            } else {
                document.getElementById('priorityBtn').style.backgroundColor = '';
            }
        }

        function toggleRouteSelectionMode() {
            routeSelectMode = !routeSelectMode;
            if(routeSelectMode) {
                priorityMode = false;
                document.getElementById('routeSelectBtn').style.backgroundColor = '#00f';
                document.getElementById('priorityBtn').style.backgroundColor = '';
                map.closePopup();
            } else {
                document.getElementById('routeSelectBtn').style.backgroundColor = '';
            }
        }

        function buildRoute() {
            if(routePoints.size < 2) {
                alert("Выберите минимум 2 точки для маршрута");
                return;
            }
            if(routePolyline) {
                routePolyline.remove();
            }

            let pathCoords = [];
            routePoints.forEach(idx => {
                let m = allMarkers[idx];
                pathCoords.push(m.getLatLng());
            });

            routePolyline = L.polyline(pathCoords, {
                color: '#0000FF',
                opacity: 0.8,
                weight: 4
            }).addTo(map);
        }

        function resetMap() {
            map.closePopup();
            priorityMode = false;
            routeSelectMode = false;
            document.getElementById('priorityBtn').style.backgroundColor = '';
            document.getElementById('routeSelectBtn').style.backgroundColor = '';
            if(routePolyline) {
                routePolyline.remove();
                routePolyline = null;
            }
            priorityPoints.clear();
            routePoints.clear();
            allMarkers.forEach(marker => {
                marker.priority = false;
                marker.routeSelected = false;
                refreshMarker(marker);
            });
        }

        function toggleGreenMarkers() {
            allMarkers.forEach(refreshMarker);
        }
    </script>
</head>
<body onload="initMap()">
    <h2 style="text-align:center;">🗺️ Карта точек вывоза (Жасыл Ел)</h2>
    <div id="map"></div>
    <div id="loadStatus"></div>
    <div id="controls">
        <label><input type="checkbox" id="greenToggle" checked onchange="toggleGreenMarkers()"> Показывать зелёные метки (вывезено)</label>
        <button id="priorityBtn" onclick="togglePriorityMode()">Назначить приоритет</button>
        <button id="routeSelectBtn" onclick="toggleRouteSelectionMode()">Выбрать точки маршрута</button>
        <button onclick="buildRoute()">Построить маршрут</button>
        <button onclick="resetMap()">Сбросить</button>
    </div>
</body>
</html>
"""

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
