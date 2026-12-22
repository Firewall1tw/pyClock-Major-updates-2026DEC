'''
实验名称：pyClock天气时钟
版本：v2.6.0
日期：2026.12
作者：Jeffrey Liu

libs/weather.py -- weather data sources for pyClock (drop-in)

Platform: MicroPython v1.18-49, ESP32-C3.

Two sources, both feeding the same 9-element `weather` list that
ui/default.py already renders:

  [0] today weather (Chinese)   [1] min temp   [2] max temp
  [3] current weather (Chinese) [4] air quality (numeric AQI string)
  [5] wind direction (Chinese)  [6] wind force (Beaufort, str)
  [7] current temperature       [8] current humidity

  '01studio'   weather.01studio.cc:10241, raw TCP plain JSON,
               city matched against /data/CityCode.txt (see main.py).
  'openmeteo'  Free, no API token/key:
               geocoding-api.open-meteo.com/v1/search
               api.open-meteo.com/v1/forecast
               air-quality-api.open-meteo.com/v1/air-quality
               (current=us_aqi; the forecast API has no AQI field)
               English city names only; WMO weather_code is mapped
               to the Chinese glyphs already in data/Fonts/fonts.py
               (hanzi_24x24_dict, 64 glyphs -- 8-point compass only).

HTTP: plain HTTP first (no ussl cost on the C3), HTTPS fallback
via ussl if the HTTP attempt fails or returns a non-200 status.
Geocoding results are cached in-module for the lifetime of the
process (ap probe and the first main.py fetch share the cache).
AQI is optional: if the air-quality request fails, weather[4]
stays '' and the forecast still succeeds.

MicroPython API notes (all bite on this firmware):
  * str has no isalnum()/isalpha() -- use the ASCII range helpers.
  * ussl.wrap_socket() returns a stream object with read()/write()
    only -- NO send()/sendall()/recv() (unlike CPython SSLSocket).
  * bytearray has no find(); only bytes does -- accumulate HTTP
    responses as bytes, as libs/ap.py does.
'''

#版本信息
version = '2.6.0'

import gc
import json
import socket
import time

SOURCE_01STUDIO = '01studio'
SOURCE_OPENMETEO = 'openmeteo'
SOURCES = (SOURCE_01STUDIO, SOURCE_OPENMETEO)

# WMO weather_code -> Chinese pattern. Only glyphs present in
# data/Fonts/fonts.py are used, so printChinese() never KeyErrors.
_WMO_MAP = {
    0: '晴', 1: '晴', 2: '多云', 3: '阴',
    45: '雾', 48: '雾',
    51: '小雨', 53: '小雨', 55: '小雨',
    56: '冻雨', 57: '冻雨',
    61: '小雨', 63: '中雨', 65: '大雨',
    66: '冻雨', 67: '冻雨',
    71: '小雪', 73: '中雪', 75: '大雪', 77: '小雪',
    80: '小雨', 81: '中雨', 82: '大雨',
    85: '小雪', 86: '大雪',
    95: '雷阵雨', 96: '雷阵雨', 99: '雷阵雨',
}

# 8-point compass (16-point glyphs are not in the bundled font).
_DIRECTIONS = ['北', '东北', '东', '东南', '南', '西南', '西', '西北']

# km/h lower bounds for Beaufort levels 1..12.
_BEAUFORT_KMH = [1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]

_01STUDIO_HOST = 'weather.01studio.cc'
_01STUDIO_PORT = 10241
_01STUDIO_KEYS = ['当日天气', '当日最低温', '当日最高温', '实时天气',
                  '实时空气质量', '实时风向', '实时风力级数',
                  '实时温度', '实时湿度']

_GEO_HOST = 'geocoding-api.open-meteo.com'
_OM_HOST = 'api.open-meteo.com'
_AQ_HOST = 'air-quality-api.open-meteo.com'
_GEO_CACHE = {'city': '', 'geo': None}
_LAST_RESPONSE_BYTES = 0


# ------------------------------------------------------------- ASCII ----
# MicroPython 1.18 str has NO isalnum()/isalpha(): use range checks.
def _is_ascii_letter(ch):
    return ('A' <= ch <= 'Z') or ('a' <= ch <= 'z')


def _is_ascii_digit(ch):
    return '0' <= ch <= '9'


# ---------------------------------------------------------------- mapping --
def wmo_to_chinese(code):
    try:
        return _WMO_MAP.get(int(code), '阴')
    except Exception:
        return '阴'


def wind_direction_chinese(deg):
    try:
        return _DIRECTIONS[int(((float(deg) % 360) + 22.5) // 45) % 8]
    except Exception:
        return '北'


def wind_kmh_to_beaufort(kmh):
    level = 0
    try:
        kmh = float(kmh)
    except Exception:
        return '0'
    for i in range(len(_BEAUFORT_KMH)):
        if kmh >= _BEAUFORT_KMH[i]:
            level = i + 1
        else:
            break
    return str(level)


def is_english_city(name):
    '''True only for English city names, e.g. "London", "New York",
    "Los Angeles, CA". Rejects digits, CJK and any non-ASCII input.'''
    name = (name or '').strip()
    if len(name) < 2 or len(name) > 60:
        return False
    if not _is_ascii_letter(name[0]):
        return False
    letters = 0
    for ch in name:
        if ord(ch) >= 128:
            return False
        if _is_ascii_letter(ch):
            letters += 1
        elif ch in " -'.,":
            pass
        else:
            return False
    return letters >= 2


# ------------------------------------------------------------------ HTTP --
def _quote(text):
    out = []
    for byte in text.encode('utf-8'):
        if byte < 128:
            ch = chr(byte)
            if (_is_ascii_letter(ch) or _is_ascii_digit(ch)
                    or ch in '-_.~,' ):
                out.append(ch)
                continue
        out.append('%%%02X' % byte)
    return ''.join(out)


def _decode_chunked(data):
    # data is bytes (not bytearray): bytes.find() exists, bytearray
    # has no find() in MicroPython.
    out = bytearray()
    pos = 0
    while True:
        end = data.find(b'\r\n', pos)
        if end < 0:
            break
        try:
            size = int(bytes(data[pos:end]).decode('ascii'), 16)
        except Exception:
            break
        if size == 0:
            break
        start = end + 2
        out += data[start:start + size]
        pos = start + size + 2
    return bytes(out)


def _http_get(host, path, use_tls=False, timeout=10.0):
    '''Return (status, body_bytes). Raises OSError on transport error.

    Uses ONLY the stream interface (write/read), which exists on both
    plain sockets and ussl-wrapped sockets. SSLSocket in MicroPython
    has no sendall()/recv() -- using them here was the reported bug.
    Response is accumulated as bytes (not bytearray) because only
    bytes has find() in MicroPython -- same pattern as libs/ap.py.
    '''
    global _LAST_RESPONSE_BYTES
    port = 443 if use_tls else 80
    ai = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not ai:
        raise OSError('getaddrinfo returned empty')
    s = None
    try:
        s = socket.socket(ai[0][0], ai[0][1], ai[0][2])
        s.settimeout(timeout)
        s.connect(ai[0][-1])
        if use_tls:
            import ussl
            s = ussl.wrap_socket(s, server_hostname=host)
        req = ('GET %s HTTP/1.0\r\nHost: %s\r\n'
               'User-Agent: pyClock\r\nConnection: close\r\n\r\n'
               % (path, host)).encode('utf-8')
        s.write(req)                      # stream API, not sendall()
        buf = b''                         # bytes, not bytearray()
        while True:
            chunk = s.read(512)           # stream API, not recv()
            if not chunk:
                break
            buf += chunk
            if len(buf) > 16384:
                raise OSError('response too large')
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
    idx = buf.find(b'\r\n\r\n')
    if idx < 0:
        raise OSError('bad HTTP response')
    try:
        head = buf[:idx].decode('utf-8')
    except Exception:
        head = ''.join(chr(b) for b in buf[:idx])
    lines = head.split('\r\n')
    parts = lines[0].split()
    if len(parts) < 2:
        raise OSError('bad HTTP status line')
    status = int(parts[1])
    headers = {}
    for line in lines[1:]:
        if ':' in line:
            k, v = line.split(':', 1)
            headers[k.strip().lower()] = v.strip()
    body = buf[idx + 4:]
    if headers.get('transfer-encoding', '').lower() == 'chunked':
        body = _decode_chunked(body)
    elif 'content-length' in headers:
        try:
            body = body[:int(headers['content-length'])]
        except Exception:
            pass
    _LAST_RESPONSE_BYTES = len(body)
    return status, body


def _http_get_json(host, path):
    '''Plain HTTP first, HTTPS fallback. Raises on any failure,
    combining both attempts' errors for diagnostics.'''
    errors = []
    for use_tls in (False, True):
        try:
            status, body = _http_get(host, path, use_tls=use_tls)
            if status != 200:
                raise OSError('HTTP %d' % status)
            data = json.loads(body.decode('utf-8'))
            if isinstance(data, dict) and data.get('error'):
                raise ValueError(data.get('reason', 'API error'))
            return data
        except Exception as e:
            errors.append(('HTTPS' if use_tls else 'HTTP') + ': ' + str(e))
            gc.collect()
    raise OSError('; '.join(errors))


# ------------------------------------------------------------- Open-Meteo --
def geocode(city):
    path = '/v1/search?name=%s&count=1&language=en&format=json' % _quote(city)
    data = _http_get_json(_GEO_HOST, path)
    results = data.get('results')
    if not results:
        raise ValueError('city not found: %s' % city)
    r = results[0]
    return {'name': r.get('name', ''), 'latitude': r['latitude'],
            'longitude': r['longitude'], 'country': r.get('country', ''),
            'admin1': r.get('admin1', ''),
            'country_code': r.get('country_code', ''),
            'timezone': r.get('timezone', '')}


def _geocode_cached(city):
    key = city.strip().lower()
    if _GEO_CACHE['city'] == key and _GEO_CACHE['geo']:
        return _GEO_CACHE['geo']
    geo = geocode(city)
    _GEO_CACHE.update(city=key, geo=geo)
    return geo


def _fetch_aqi(latitude, longitude):
    '''Return (aqi_str, detail). aqi_str is the US AQI as a numeric
    string ('30'), or '' when unavailable. Never raises: AQI is
    optional, so a failure here must not sink the whole fetch.
    us_aqi bands (0-50 / 50-100 / 100-150 / 150-200 / 200-300 /
    300-500) match the thresholds ui/default.py maps to
    优/良/轻度/中度/重度/严重.'''
    try:
        path = ('/v1/air-quality?latitude=%.4f&longitude=%.4f'
                '&current=us_aqi&timezone=auto' % (latitude, longitude))
        data = _http_get_json(_AQ_HOST, path)
        cur = data.get('current') or {}
        if 'us_aqi' not in cur or cur['us_aqi'] is None:
            return '', 'us_aqi missing'
        aqi = int(round(float(cur['us_aqi'])))
        if aqi < 0:
            aqi = 0
        if aqi > 500:
            aqi = 500
        return str(aqi), 'us_aqi %d' % aqi
    except Exception as e:
        return '', str(e)


def fetch_openmeteo(city, attempts=2):
    '''Return (weather_list_or_None, diag_dict). Never raises.'''
    diag = {'ok': False, 'source': SOURCE_OPENMETEO, 'city': city,
            'citycode': '', 'weather': None, 'detail': None,
            'stages': [], 'attempts': 0, 'bytes': 0, 'elapsed_ms': 0,
            'error': ''}
    start = time.ticks_ms()
    for attempt in range(attempts):
        stages = []
        stage = 'Geocoding'
        try:
            geo = _geocode_cached(city)
            stages.append(('Geocoding', True,
                           '%s, %s (%.4f, %.4f)' % (
                               geo.get('name', ''), geo.get('country', ''),
                               geo.get('latitude', 0), geo.get('longitude', 0))))
            stage = 'Forecast request'
            path = ('/v1/forecast?latitude=%.4f&longitude=%.4f'
                    '&current=temperature_2m,relative_humidity_2m,'
                    'weather_code,wind_speed_10m,wind_direction_10m'
                    '&daily=weather_code,temperature_2m_max,'
                    'temperature_2m_min&timezone=auto&forecast_days=1'
                    '&wind_speed_unit=kmh'
                    % (geo['latitude'], geo['longitude']))
            data = _http_get_json(_OM_HOST, path)
            stages.append(('Forecast request', True,
                           '%s bytes' % _LAST_RESPONSE_BYTES))
            stage = 'Field check'
            cur = data['current']
            daily = data['daily']
            for k in ('temperature_2m', 'relative_humidity_2m',
                      'weather_code', 'wind_speed_10m',
                      'wind_direction_10m'):
                if k not in cur:
                    raise KeyError('current.%s missing' % k)
            for k in ('weather_code', 'temperature_2m_max',
                      'temperature_2m_min'):
                if k not in daily or not daily[k]:
                    raise KeyError('daily.%s missing' % k)
            stage = 'WMO mapping'
            cur_cn = wmo_to_chinese(cur['weather_code'])
            daily_cn = wmo_to_chinese(daily['weather_code'][0])
            stages.append(('WMO mapping', True,
                           'current %s -> %s, daily %s -> %s' % (
                               cur['weather_code'], cur_cn,
                               daily['weather_code'][0], daily_cn)))
            # AQI is optional: a failure here must not sink the fetch.
            aqi_str, aqi_detail = _fetch_aqi(geo['latitude'],
                                             geo['longitude'])
            stages.append(('Air Quality', bool(aqi_str), aqi_detail))
            weather = [
                daily_cn,
                str(int(round(daily['temperature_2m_min'][0]))),
                str(int(round(daily['temperature_2m_max'][0]))),
                cur_cn,
                aqi_str,  # numeric US AQI; '' only if AQI request failed
                wind_direction_chinese(cur['wind_direction_10m']),
                wind_kmh_to_beaufort(cur['wind_speed_10m']),
                str(int(round(cur['temperature_2m']))),
                str(int(round(cur['relative_humidity_2m']))),
            ]
            diag.update(ok=True, weather=weather, stages=stages,
                        attempts=attempt + 1,
                        bytes=_LAST_RESPONSE_BYTES, error='',
                        detail={'resolved_name': geo.get('name', ''),
                                'country': geo.get('country', ''),
                                'admin1': geo.get('admin1', ''),
                                'country_code': geo.get('country_code', ''),
                                'latitude': geo.get('latitude', ''),
                                'longitude': geo.get('longitude', ''),
                                'current_code': cur['weather_code'],
                                'current_chinese': cur_cn,
                                'daily_code': daily['weather_code'][0],
                                'daily_chinese': daily_cn,
                                'temperature': cur['temperature_2m'],
                                'humidity': cur['relative_humidity_2m'],
                                'wind_speed_kmh': cur['wind_speed_10m'],
                                'wind_direction': weather[5],
                                'wind_level': weather[6],
                                'aqi': aqi_str})
            diag['elapsed_ms'] = time.ticks_diff(time.ticks_ms(), start)
            return weather, diag
        except Exception as e:
            stages.append((stage, False, str(e)))
            diag.update(stages=stages, attempts=attempt + 1,
                        error='%s: %s' % (stage, e))
        gc.collect()
        if attempt < attempts - 1:
            time.sleep(1)
    diag['elapsed_ms'] = time.ticks_diff(time.ticks_ms(), start)
    return None, diag


# -------------------------------------------------------------- 01Studio --
def fetch_01studio(city, citycode, chip_id='', version='2.6.0', attempts=3):
    '''Return (weather_list_or_None, diag_dict). Never raises.

    Replicates the original main.py:weather_get() raw-TCP request,
    with a receive loop instead of a single recv(256). Plain socket
    only -- no TLS wrapping, so send()/recv() are valid here.'''
    diag = {'ok': False, 'source': SOURCE_01STUDIO, 'city': city,
            'citycode': citycode, 'weather': None, 'detail': None,
            'stages': [], 'attempts': 0, 'bytes': 0, 'elapsed_ms': 0,
            'error': ''}
    send_info = {'city': city, 'citycode': citycode, 'product': 'pyClock',
                 'chip_id': chip_id, 'version': version}
    payload = json.dumps(send_info).encode('utf-8')
    start = time.ticks_ms()
    for attempt in range(attempts):
        stages = []
        stage = 'DNS getaddrinfo'
        sock = None
        try:
            ai = socket.getaddrinfo(_01STUDIO_HOST, _01STUDIO_PORT)
            if not ai:
                raise OSError('getaddrinfo returned empty')
            stages.append(('DNS getaddrinfo', True,
                           '%s:%d' % (_01STUDIO_HOST, _01STUDIO_PORT)))
            stage = 'TCP connect'
            sock = socket.socket()
            sock.settimeout(20.0)
            sock.connect(ai[0][-1])
            stages.append(('TCP connect', True, str(ai[0][-1])))
            stage = 'Send request'
            sock.send(payload)
            stages.append(('Send request', True, '%d bytes' % len(payload)))
            stage = 'Receive response'
            buf = bytearray()
            while len(buf) < 4096:
                chunk = sock.recv(256)
                if not chunk:
                    break
                buf += chunk
            if not buf:
                raise OSError('no data received')
            stages.append(('Receive response', True, '%d bytes' % len(buf)))
            stage = 'JSON parse'
            data = json.loads(bytes(buf).decode('utf-8'))
            stages.append(('JSON parse', True, 'ok'))
            stage = 'Field check'
            missing = [k for k in _01STUDIO_KEYS if k not in data]
            if missing:
                raise ValueError('missing fields: ' + ','.join(missing))
            stages.append(('Field check', True, '9/9 fields'))
            weather = [data['当日天气'], data['当日最低温'], data['当日最高温'],
                       data['实时天气'], data['实时空气质量'],
                       data['实时风向'], data['实时风力级数'],
                       data['实时温度'], data['实时湿度']]
            diag.update(ok=True, weather=weather, detail=data, stages=stages,
                        attempts=attempt + 1, bytes=len(buf), error='')
            diag['elapsed_ms'] = time.ticks_diff(time.ticks_ms(), start)
            return weather, diag
        except Exception as e:
            stages.append((stage, False, str(e)))
            diag.update(stages=stages, attempts=attempt + 1,
                        error='%s: %s' % (stage, e))
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        gc.collect()
        if attempt < attempts - 1:
            time.sleep(1)
    diag['elapsed_ms'] = time.ticks_diff(time.ticks_ms(), start)
    return None, diag

