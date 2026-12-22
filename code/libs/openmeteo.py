'''
实验名称：pyClock天气时钟
版本：v2.6.0
日期：2026.12
作者：Jeffrey Liu

#版本信息
version = '2.6.0'

libs/openmeteo.py -- free Open-Meteo source for pyClock (no API token)

MicroPython v1.18-49 (2022-03-25), 01Studio PYCLOCK / ESP32-C3.

   geocoding-api.open-meteo.com/v1/search       (English names only)
   api.open-meteo.com/v1/forecast               (WMO weather_code)
   air-quality-api.open-meteo.com/v1/air-quality (current=us_aqi)

 MicroPython rules honoured here:
   * str has NO isalnum()/isalpha()  -> ASCII range checks only.
   * ussl.wrap_socket() -> read()/write() ONLY -> plain sockets use
     write()/read() too, so one code path serves HTTP and HTTPS.
   * bytearray has NO find() -> HTTP responses are accumulated as bytes.
   * HTTP (port 80) first, HTTPS (ussl, port 443) fallback if the HTTP
     attempt fails or returns a non-200 status.
 Geocoding results are cached in-module for the process lifetime:
 ap.py's Step-3 probe and main.py's first fetch share _GEO_CACHE.
'''
#版本信息
version = '2.6.0'

import gc
import json
import socket
import time

GEO_HOST = 'geocoding-api.open-meteo.com'
FORECAST_HOST = 'api.open-meteo.com'
AQ_HOST = 'air-quality-api.open-meteo.com'
SOURCE_01STUDIO = '01studio'
SOURCE_OPENMETEO = 'openmeteo'

# Geocode cache: lower-cased city -> geo dict, or None (known miss).
_GEO_CACHE = {}
_LAST_BYTES = 0                      # bytes of last successful _http_get()


# ------------------------------------------------------------- ASCII -----
def _is_ascii_letter(ch):
    o = ord(ch)
    return (65 <= o <= 90) or (97 <= o <= 122)      # 'A'-'Z', 'a'-'z'


def is_english_city(city):
    """English-only check using range checks (no isalpha/isalnum).

    Letters plus space, hyphen, apostrophe, dot, comma (e.g.
    "New York", "St. Louis", "Paris, France"). No digits, no
    non-ASCII (Chinese etc.). At least one letter, 2-60 chars.
    """
    if not city:
        return False
    name = str(city).strip()
    if len(name) < 2 or len(name) > 60:
        return False
    letters = 0
    for ch in name:
        if _is_ascii_letter(ch):
            letters += 1
        elif ch in " -'.,":
            pass
        else:
            return False
    return letters > 0


def _url_encode(text):
    out = []
    for ch in str(text):
        o = ord(ch)
        if _is_ascii_letter(ch) or (48 <= o <= 57) or ch in '-_.~':
            out.append(ch)
        else:
            out.append('%%%02X' % o)
    return ''.join(out)


# --------------------------------------------------------------- HTTP -----
def _http_once(host, path, port, use_tls, timeout):
    """One GET attempt. Returns (status, body_bytes). write()/read() only."""
    ai = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not ai:
        raise OSError('getaddrinfo returned empty for ' + host)
    s = socket.socket(ai[0][0], ai[0][1], ai[0][2])
    try:
        s.settimeout(timeout)
        s.connect(ai[0][-1])
        if use_tls:
            import ussl
            s = ussl.wrap_socket(s, server_hostname=host)
        req = ('GET %s HTTP/1.0\r\nHost: %s\r\nAccept: application/json\r\n'
               'User-Agent: pyClock/2.5\r\nConnection: close\r\n\r\n'
               % (path, host))
        s.write(req.encode('ascii'))
        chunks = []
        total = 0
        while True:
            try:
                chunk = s.read(1024)
            except OSError:
                break                      # timeout: keep what we got
            if not chunk:
                break                      # EOF: server closed (HTTP/1.0)
            chunks.append(chunk)
            total += len(chunk)
            if total > 32768:
                raise OSError('response too large')
        if not chunks:
            raise OSError('no response from ' + host)
        raw = b''.join(chunks)             # bytes: find() available
        idx = raw.find(b'\r\n\r\n')
        if idx < 0:
            raise OSError('malformed HTTP response from ' + host)
        head, body = raw[:idx], raw[idx + 4:]
        if b'chunked' in head.lower():
            raise OSError('chunked encoding not supported')
        parts = head.split(b'\r\n', 1)[0].split()
        if len(parts) < 2:
            raise OSError('malformed status line from ' + host)
        return int(parts[1]), body
    finally:
        try:
            s.close()
        except Exception:
            pass


def _http_get(host, path, timeout=10.0):
    """HTTP first; HTTPS (ussl) fallback on failure or non-200. Returns body."""
    global _LAST_BYTES
    last_err = None
    try:
        status, body = _http_once(host, path, 80, False, timeout)
        _LAST_BYTES = len(body)
        if status == 200:
            return body
        last_err = OSError('HTTP %d (plain)' % status)
    except Exception as e:
        last_err = e
    try:
        status, body = _http_once(host, path, 443, True, timeout)
        _LAST_BYTES = len(body)
        if status == 200:
            return body
        raise OSError('HTTP %d (HTTPS)' % status)
    except Exception as e:
        raise OSError('HTTP/HTTPS failed: plain: %s; https: %s'
                      % (last_err, e)) from e


def _http_get_json(host, path, timeout=10.0):
    """_http_get + JSON decode, with error chaining (MicroPython 1.18)."""
    try:
        body = _http_get(host, path, timeout)
    except Exception as e:
        raise OSError('Open-Meteo request failed (%s%s): %s'
                      % (host, path, e)) from e
    try:
        return json.loads(body.decode('utf-8'))
    except Exception as e:
        raise ValueError('Open-Meteo JSON parse failed (%s): %s'
                         % (path, e)) from e


# ----------------------------------------------------------- geocoding ----
def geocode(city):
    """Return {name, latitude, longitude, timezone, country, admin1}.

    Cached in-module (hits and misses). Raises ValueError if not found.
    """
    name = (city or '').strip()
    if not name:
        raise ValueError('empty city')
    key = name.lower()
    if key in _GEO_CACHE:
        cached = _GEO_CACHE[key]
        if cached is None:
            raise ValueError('city not found: ' + name)
        return cached
    path = ('/v1/search?name=%s&count=1&language=en&format=json'
            % _url_encode(name))
    data = _http_get_json(GEO_HOST, path)
    results = data.get('results') if isinstance(data, dict) else None
    if not results or not isinstance(results, list):
        _GEO_CACHE[key] = None
        raise ValueError('city not found: ' + name)
    first = results[0]
    try:
        lat = float(first['latitude'])
        lon = float(first['longitude'])
    except Exception as e:
        raise ValueError('bad geocoding result for ' + name) from e
    geo = {'name': first.get('name', name), 'latitude': lat, 'longitude': lon,
           'timezone': first.get('timezone', ''), 'country': first.get('country', ''),
           'admin1': first.get('admin1', '')}
    _GEO_CACHE[key] = geo
    gc.collect()
    return geo


# -------------------------------------------------------- WMO mapping -----
# Only glyphs present in data/Fonts/fonts.py (hanzi_24x24_dict, 64 glyphs).
_WMO_CN = {
    0: '晴', 1: '晴', 2: '多云', 3: '阴',
    45: '雾', 48: '雾',
    51: '小雨', 53: '小雨', 55: '小雨',
    56: '冻雨', 57: '冻雨',
    61: '小雨', 63: '中雨', 65: '大雨',
    66: '冻雨', 67: '冻雨',
    71: '小雪', 73: '中雪', 75: '大雪', 77: '小雪',
    80: '阵雨', 81: '阵雨', 82: '大雨',
    85: '小雪', 86: '中雪',
    95: '雷阵雨', 96: '雷阵雨', 99: '雷阵雨',
}


def wmo_to_chinese(code):
    try:
        return _WMO_CN.get(int(code), '阴')
    except Exception:
        return '阴'


_COMPASS = ['北', '东北', '东', '东南', '南', '西南', '西', '西北']


def wind_compass(deg):
    """Degrees -> 8-point compass using only available glyphs."""
    if deg is None:
        return ''
    try:
        idx = int(((float(deg) % 360.0) + 22.5) // 45) % 8
    except Exception:
        return ''
    return _COMPASS[idx]


_LEVEL_LIMITS = [1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]


def wind_level_from_kmh(speed):
    """km/h -> Beaufort level as a digit string (ui prints it + '级')."""
    if speed is None:
        return ''
    try:
        kmh = float(speed)
    except Exception:
        return ''
    for i, limit in enumerate(_LEVEL_LIMITS):
        if kmh < limit:
            return str(i)
    return '12'


def _first(seq):
    if isinstance(seq, list) and len(seq) > 0:
        return seq[0]
    return None


def _fmt_num(v):
    if v is None:
        return ''
    try:
        return str(int(round(float(v))))
    except Exception:
        return ''


def _build_weather(forecast_data, aqi):
    """forecast JSON + AQI string -> main.py weather[9] list."""
    if not isinstance(forecast_data, dict):
        raise ValueError('forecast response is not an object')
    cur = forecast_data.get('current') or {}
    daily = forecast_data.get('daily') or {}
    if not cur or not daily:
        raise ValueError('forecast missing current/daily')
    return [
        wmo_to_chinese(_first(daily.get('weather_code'))),          # [0]
        _fmt_num(_first(daily.get('temperature_2m_min'))),          # [1]
        _fmt_num(_first(daily.get('temperature_2m_max'))),          # [2]
        wmo_to_chinese(cur.get('weather_code')),                    # [3]
        aqi,                                                        # [4]
        wind_compass(cur.get('wind_direction_10m')),                # [5]
        wind_level_from_kmh(cur.get('wind_speed_10m')),             # [6]
        _fmt_num(cur.get('temperature_2m')),                        # [7]
        _fmt_num(cur.get('relative_humidity_2m')),                  # [8]
    ]


def _forecast_path(lat, lon):
    return ('/v1/forecast?latitude=%s&longitude=%s'
            '&current=temperature_2m,relative_humidity_2m,weather_code,'
            'wind_speed_10m,wind_direction_10m'
            '&daily=weather_code,temperature_2m_max,temperature_2m_min'
            '&timezone=auto&forecast_days=1' % (lat, lon))


def _fetch_aqi_raw(lat, lon):
    """Raise on failure; caller decides whether AQI is fatal."""
    data = _http_get_json(AQ_HOST, '/v1/air-quality?latitude=%s&longitude=%s'
                          '&current=us_aqi&timezone=auto' % (lat, lon))
    cur = data.get('current') or {}
    aqi = cur.get('us_aqi')
    if isinstance(aqi, (int, float)):
        return str(min(int(round(aqi)), 500))
    return ''


def _fetch_aqi(lat, lon):
    try:
        return _fetch_aqi_raw(lat, lon)
    except Exception as e:
        print('Open-Meteo AQI:', e)
        return ''


# -------------------------------------------------------------- public ----
def fetch_openmeteo(city, lat=None, lon=None, timezone_name=None):
    """Return (weather[9], geo). Raises on forecast/geocode failure."""
    if lat is None or lon is None:
        geo = geocode(city)
        lat, lon = geo['latitude'], geo['longitude']
    else:
        geo = {'name': city, 'latitude': lat, 'longitude': lon,
               'timezone': timezone_name or '', 'country': '', 'admin1': ''}
    data = _http_get_json(FORECAST_HOST, _forecast_path(lat, lon))
    weather = _build_weather(data, _fetch_aqi(lat, lon))
    if data.get('timezone'):
        geo['timezone'] = data['timezone']
    gc.collect()
    return weather, geo


def get_utc_offset(city, lat=None, lon=None):
    """Return (utc_offset_seconds, timezone) for the selected city.

    Minimal forecast (current=temperature_2m only) so the offset is
    resolved at request time, DST included. Geocode is cache-shared.
    """
    tz_name = ''
    if lat is None or lon is None:
        geo = geocode(city)
        lat, lon = geo['latitude'], geo['longitude']
        tz_name = geo.get('timezone', '')
    path = ('/v1/forecast?latitude=%s&longitude=%s'
            '&current=temperature_2m&timezone=auto&forecast_days=1'
            % (lat, lon))
    data = _http_get_json(FORECAST_HOST, path)
    if 'utc_offset_seconds' not in data:
        raise ValueError('utc_offset_seconds missing in forecast response')
    return int(data['utc_offset_seconds']), data.get('timezone') or tz_name


def probe(city, lat=None, lon=None):
    """Diagnostic probe for ap.py Step 3. Never raises.

    result['ok'] requires geocode + forecast; AQI is best-effort.
    """
    result = {'ok': False, 'source': SOURCE_OPENMETEO,
              'city': (city or '').strip(), 'citycode': '', 'data': None,
              'weather': None, 'geo': {}, 'stages': [], 'attempts': 1,
              'bytes': 0, 'error': ''}
    start = time.ticks_ms()
    stages = result['stages']
    try:
        if lat is not None and lon is not None:
            geo = {'name': result['city'], 'latitude': lat, 'longitude': lon,
                   'timezone': '', 'country': '', 'admin1': ''}
            stages.append(('Saved coordinates', True, '%s,%s' % (lat, lon)))
        else:
            geo = geocode(city)
            stages.append(('Geocode', True,
                           '%s,%s %s' % (geo['latitude'], geo['longitude'],
                                         geo.get('timezone', ''))))
    except Exception as e:
        stages.append(('Geocode', False, str(e)))
        result.update(error='Geocode: %s' % e,
                      elapsed_ms=time.ticks_diff(time.ticks_ms(), start))
        return result
    result['geo'] = geo
    try:
        data = _http_get_json(FORECAST_HOST, _forecast_path(geo['latitude'],
                                                             geo['longitude']))
        result['bytes'] = _LAST_BYTES
        stages.append(('Forecast', True, '%s,%s' % (geo['latitude'],
                                                    geo['longitude'])))
        weather = _build_weather(data, '')
        stages.append(('Field check', True, '9/9 fields'))
    except Exception as e:
        stages.append(('Forecast', False, str(e)))
        result.update(error='Forecast: %s' % e,
                      elapsed_ms=time.ticks_diff(time.ticks_ms(), start))
        return result
    try:
        aqi = _fetch_aqi_raw(geo['latitude'], geo['longitude'])
        weather[4] = aqi
        stages.append(('Air quality (us_aqi)', True, aqi or 'no data'))
    except Exception as e:
        stages.append(('Air quality (us_aqi)', False, str(e)))
        weather[4] = ''
    result.update(ok=True, weather=weather, error='',
                  elapsed_ms=time.ticks_diff(time.ticks_ms(), start))
    return result
