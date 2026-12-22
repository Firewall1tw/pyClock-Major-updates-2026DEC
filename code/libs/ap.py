'''
实验名称：pyClock天气时钟
版本：v2.6.0
日期：2026.12
作者：Jeffrey Liu

libs/ap.py -- three-step AP provisioning wizard (drop-in replacement)

 Platform: MicroPython v1.18-49 (2022-03-25), 01Studio PYCLOCK / ESP32-C3
   ESP32-C3 is 2.4 GHz ONLY -- no 5 GHz option. AP (pyClock) and STA stay
   up simultaneously; AP is switched off only after Step 3 saves wifi.txt.

 Flow:
   Step 1 WiFi : POST /wifi      -> STA connect + DHCP must succeed,
                                    otherwise stay on this page.
   Step 2 City : POST /city_check-> weather source chosen on THIS page:
                                    01studio  -> exact match in
                                                  /data/CityCode.txt;
                                    openmeteo -> English only, live
                                                  geocoding-api check.
                                    Confirm (Next) or re-enter the city.
   Step 3 Weather: POST /weather -> live probe of the chosen source,
                                    detailed per-stage status; city
                                    editable; Confirm (Save) writes
                                    wifi.txt and exits AP mode.

 Contract with main.py: wifi.txt is JSON with SSID, PASSWORD, CITY,
 CITYCODE, WEATHER_SOURCE ('01studio'|'openmeteo', default 01studio),
 LAT, LON, TIMEZONE (Open-Meteo only). main.py runs ap.startAP() only
 while wifi.txt is missing, and expects STA still connected on return.
 Geocoding in the probe populates libs/openmeteo._GEO_CACHE, which
 main.py's first fetch then reuses (same process).

 REQUIRE_WEATHER_OK: if True, Step 3 will not save while the probe
 fails. Default False: a transient outage must not trap the user;
 main.py retries 3x and every 30 minutes.
'''
#版本信息
version = '2.6.0'

import gc
import json
import os
import re
import time

import machine
import network
import socket
import ure

from libs import global_var
from libs import openmeteo

AP_SSID = 'pyClock'
AP_CHANNEL = 1
WIFI_TIMEOUT_MS = 12000          # 12 s connect/DHCP budget, Step 1
CITYCODE_PATH = '/data/CityCode.txt'

WEATHER_HOST = 'weather.01studio.cc'
WEATHER_PORT = 10241
WEATHER_VERSION = '2.5.0'       # keep in sync with main.py:version
REQUIRE_WEATHER_OK = False
WEATHER_KEYS = ['当日天气', '当日最低温', '当日最高温', '实时天气',
                '实时空气质量', '实时风向', '实时风力级数',
                '实时温度', '实时湿度']

# Pending (unsaved) configuration. wifi.txt is written ONLY on Step-3 Save.
_STATE = {'ssid': '', 'password': '', 'city': '', 'citycode': '',
          'source': '01studio', 'lat': '', 'lon': '', 'timezone': '',
          'weather': None, 'done': False}

wlan_ap = network.WLAN(network.AP_IF)
wlan_sta = network.WLAN(network.STA_IF)
server_socket = None

d = global_var.LCD
RED = (255, 0, 0)
GREEN = (0, 255, 0)
BLACK = (0, 0, 0)
WHITE = (255, 255, 255)

_CITY_RE = re.compile(r'"([^"]+)"\s*:\s*"([^"]+)"')


# ---------------------------------------------------------------- LCD ----
def _lcd_pic(path):
    try:
        d.Picture(0, 0, path)
    except Exception as e:
        print('LCD pic:', e)


def _lcd_text(lines):
    try:
        d.fill(BLACK)
        y = 50
        for line in lines:
            d.printStr(str(line)[:22], 10, y, WHITE, size=2)
            y += 40
    except Exception as e:
        print('LCD text:', e)


def stop():
    global server_socket
    if server_socket:
        try:
            server_socket.close()
        except Exception:
            pass
        server_socket = None


# ------------------------------------------------------------- HTTP I/O --
def _esc(s):
    return (str(s).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;'))


def _unquote(raw):
    """application/x-www-form-urlencoded bytes -> str (UTF-8, GBK fallback)."""
    if not raw:
        return ''
    out = bytearray()
    i = 0
    while i < len(raw):
        c = raw[i]
        if c == 43:                       # '+'
            out.append(32)
            i += 1
        elif c == 37 and i + 2 < len(raw):  # '%XX'
            try:
                out.append(int(raw[i + 1:i + 3].decode('ascii'), 16))
                i += 3
            except Exception:
                out.append(c)
                i += 1
        else:
            out.append(c)
            i += 1
    try:
        return bytes(out).decode('utf-8')
    except Exception:
        pass
    try:
        return bytes(out).decode('gbk')
    except Exception:
        return ''.join(chr(b) for b in out)  # last resort, never crashes


def _parse(data):
    params = {}
    for pair in data.split(b'&'):
        if not pair:
            continue
        if b'=' in pair:
            k, v = pair.split(b'=', 1)
        else:
            k, v = pair, b''
        params[_unquote(k)] = _unquote(v)
    return params


def _read_request(conn):
    """Read headers AND the full POST body (Content-Length aware).

    Returns (method, path, params) or None.
    """
    conn.settimeout(5)
    buf = b''
    while b'\r\n\r\n' not in buf:
        chunk = conn.recv(1024)
        if not chunk:
            return None
        buf += chunk
        if len(buf) > 8192:
            return None
    idx = buf.find(b'\r\n\r\n')
    head, rest = buf[:idx], buf[idx + 4:]
    lines = head.split(b'\r\n')
    if not lines:
        return None
    parts = lines[0].split()
    if len(parts) < 2:
        return None
    try:
        method = parts[0].decode('ascii')
    except Exception:
        method = ''
    try:
        target = parts[1].decode('utf-8')
    except Exception:
        target = ''.join(chr(b) for b in parts[1])
    path, _, query = target.partition('?')
    params = _parse(query.encode('utf-8'))

    content_length = 0
    for line in lines[1:]:
        if line[:15].lower() == b'content-length:':
            try:
                content_length = int(line[15:].strip())
            except Exception:
                content_length = 0
    while len(rest) < content_length:
        chunk = conn.recv(1024)
        if not chunk:
            break
        rest += chunk
    params.update(_parse(rest[:content_length]))
    return method, path, params


def _send(conn, body, status=200):
    if isinstance(body, str):
        body = body.encode('utf-8')
    try:
        reason = 'OK' if status == 200 else 'Error'
        hdr = ('HTTP/1.0 %d %s\r\n'
               'Content-Type: text/html; charset=utf-8\r\n'
               'Content-Length: %d\r\n'
               'Connection: close\r\n\r\n'
               % (status, reason, len(body))).encode('utf-8')
        conn.sendall(hdr)
        if body:
            conn.sendall(body)
    except OSError as e:
        print('send:', e)
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------- pages --
_CSS = ('body{font-family:verdana;text-align:center;background:#222;color:#eee}'
        ' .wrap{display:inline-block;min-width:260px;max-width:520px;text-align:left}'
        ' input,button{box-sizing:border-box;width:100%;padding:8px;margin:6px 0;'
        ' font-size:1em;border-radius:.3rem}'
        ' button,input[type=submit]{cursor:pointer;border:0;background:#1fa3ec;'
        ' color:#fff;line-height:2.2rem;font-size:1.1rem}'
        ' button.alt,input.alt{background:#555} a.btn{display:block;text-align:center;'
        ' background:#555;color:#fff;text-decoration:none;padding:10px;border-radius:.3rem}'
        ' .b{padding:10px;border-radius:.3rem;margin:10px 0}'
        ' .ok{background:#1e6b34}.err{background:#8c1d18}.warn{background:#8c6d1d}'
        ' .info{background:#1d4e8c} .step{display:inline-block;padding:4px 10px;'
        ' margin:2px;background:#444;border-radius:.3rem}'
        ' .step.on{background:#1fa3ec} table{width:100%;border-collapse:collapse}'
        ' td,th{padding:6px;border-bottom:1px solid #555;text-align:left}'
        ' .small{font-size:.85em;color:#bbb}')


def _page(step, title, body):
    labels = ['1 WiFi', '2 City', '3 Weather']
    marks = ''.join('<span class="step%s">%s</span>'
                    % (' on' if i == step - 1 else '', labels[i])
                    for i in range(3))
    return ('<!DOCTYPE html><html><head><title>%s</title>'
            '<meta charset="UTF-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<style>%s</style></head><body><div class="wrap">'
            '<h1>%s</h1><div>%s</div>%s'
            '</div></body></html>'
            % (_esc(title), _CSS, _esc(title), marks, body))


def _banner(kind, text):
    return '<div class="b %s">%s</div>' % (kind, _esc(text))


def _wifi_summary():
    if wlan_sta.isconnected():
        try:
            ip = wlan_sta.ifconfig()[0]
        except Exception:
            ip = '?'
        try:
            rssi = wlan_sta.status('rssi')
        except Exception:
            rssi = '?'
        return ('<p class="ok">WiFi 已连接：%s · IP %s · RSSI %s dBm</p>'
                % (_esc(_STATE.get('ssid', '')), _esc(ip), _esc(rssi)))
    return '<p class="err">WiFi 未连接</p>'


# ------------------------------------------------------------ Step 1 ----
def _wifi_page(error=None, ssid=''):
    body = ''
    if error:
        body += _banner('err', error)
    body += (
        '<p class="small">连接本地 <b>2.4 GHz</b> WiFi（ESP32-C3 不支持 5 GHz）。'
        '提交后设备会尝试连接，成功进入下一步，失败停留在本页。</p>'
        '<form action="/wifi" method="post">'
        '<label>WiFi 账号 (SSID)</label>'
        '<input type="text" name="ssid" value="%s" autocomplete="off" required />'
        '<label>WiFi 密码（开放网络留空，WPA2 需 8-63 位）</label>'
        '<input type="password" id="pw" name="password" autocomplete="off" />'
        '<label class="small"><input type="checkbox" style="width:auto" '
        'onchange="var p=document.getElementById(\'pw\');'
        'p.type=this.checked?\'text\':\'password\';"> 显示密码</label>'
        '<input type="submit" value="连接并测试 WiFi" />'
        '</form>'
        % _esc(ssid))
    return _page(1, 'pyClock WiFi 配网', body)


def _try_connect(ssid, password):
    """Return (ok, reason). On failure STA is deactivated for a clean retry."""
    if not ssid or len(ssid.encode('utf-8')) > 32:
        return False, 'SSID 为空或超过 32 字节'
    if password and not (8 <= len(password) <= 63):
        return False, 'WPA2 密码需 8-63 个字符（开放网络留空）'
    try:
        if wlan_sta.isconnected():
            wlan_sta.disconnect()
    except Exception:
        pass
    wlan_sta.active(True)
    try:
        wlan_sta.connect(ssid, password)
    except Exception as e:
        return False, str(e)
    deadline = time.ticks_ms() + WIFI_TIMEOUT_MS
    while time.ticks_diff(deadline, time.ticks_ms()) > 0:
        if wlan_sta.isconnected():
            return True, ''
        time.sleep_ms(200)
    try:
        wlan_sta.active(False)
    except Exception:
        pass
    return False, '连接超时：请确认是 2.4 GHz 网络且 SSID / 密码正确'


# ------------------------------------------------------------ Step 2 ----
def lookup_city(name):
    """Exact-match lookup in /data/CityCode.txt (UTF-8 JSON, one entry/line).

    Streams the file instead of caching a 2,445-entry dict in the C3's
    limited SRAM. Returns the 9-digit code, or None.
    """
    name = (name or '').strip()
    if not name:
        return None
    try:
        f = open(CITYCODE_PATH, 'rb')
        try:
            for raw in f:
                try:
                    line = raw.decode('utf-8').strip()
                except Exception:
                    continue
                m = _CITY_RE.search(line)
                if m and m.group(1) == name:
                    return m.group(2)
        finally:
            f.close()
    except OSError as e:
        print('CityCode:', e)
    gc.collect()
    return None


def _city_page(error=None, city=None, source=None):
    if city is None:
        city = _STATE.get('city', '')
    if source not in ('01studio', 'openmeteo'):
        source = _STATE.get('source', '01studio')
    hint = ('输入城市名（按 <b>/data/CityCode.txt</b> 精确匹配中文，例：深圳）。'
            '提交后先显示校验结果，再决定下一步或重新输入。'
            if source == '01studio' else
            '输入 <b>英文</b> 城市名（例：Shenzhen, New York），'
            '将通过 Open-Meteo 免费接口实时校验。中文城市请改选 01Studio。')
    body = _wifi_summary()
    if error:
        body += _banner('err', error)
    body += (
        '<p>%s</p>'
        '<form action="/city_check" method="post">'
        '<label>天气数据源</label>'
        '<label><input type="radio" style="width:auto" name="source" '
        'value="01studio"%s> 01Studio（中文城市，免费服务器）</label>'
        '<label><input type="radio" style="width:auto" name="source" '
        'value="openmeteo"%s> Open-Meteo（英文城市，免费、无需 API token）</label>'
        '<label>城市名</label>'
        '<input type="text" name="city" value="%s" autocomplete="off" required />'
        '<input type="submit" value="校验城市" />'
        '</form>'
        % (hint, ' checked' if source == '01studio' else '',
           ' checked' if source == 'openmeteo' else '', _esc(city)))
    return _page(2, 'pyClock 城市配置', body)


def _city_result(city, code, source, geo=None):
    body = _wifi_summary()
    if source == 'openmeteo':
        geo = geo or {}
        body += _banner('ok', '有效城市：%s%s%s'
                        % (city, (', ' + geo.get('admin1', '')) if geo.get('admin1') else '',
                           (', ' + geo.get('country', '')) if geo.get('country') else ''))
        body += (
            '<table><tr><th>项目</th><th>值</th></tr>'
            '<tr><td>数据源</td><td>Open-Meteo（免费，无需 token）</td></tr>'
            '<tr><td>城市</td><td>%s</td></tr>'
            '<tr><td>坐标</td><td>%s, %s</td></tr>'
            '<tr><td>时区</td><td>%s</td></tr></table>'
            '<form action="/weather" method="post">'
            '<input type="hidden" name="source" value="openmeteo" />'
            '<input type="hidden" name="city" value="%s" />'
            '<input type="submit" value="确认，下一步：测试天气 →" />'
            '</form><a class="btn" href="/city">修改城市</a>'
            % (_esc(city), _esc(geo.get('latitude', '')),
               _esc(geo.get('longitude', '')), _esc(geo.get('timezone', '')),
               _esc(city)))
    else:
        body += _banner('ok', '有效城市：%s（编码 %s）' % (city, code))
        body += (
            '<table><tr><th>项目</th><th>值</th></tr>'
            '<tr><td>城市</td><td>%s</td></tr>'
            '<tr><td>城市编码</td><td>%s</td></tr>'
            '<tr><td>来源</td><td>%s</td></tr></table>'
            '<form action="/weather" method="post">'
            '<input type="hidden" name="source" value="01studio" />'
            '<input type="hidden" name="city" value="%s" />'
            '<input type="hidden" name="citycode" value="%s" />'
            '<input type="submit" value="确认，下一步：测试天气 →" />'
            '</form><a class="btn" href="/city">修改城市</a>'
            % (_esc(city), _esc(code), _esc(CITYCODE_PATH),
               _esc(city), _esc(code)))
    return _page(2, 'pyClock 城市配置', body)


# ------------------------------------------------------------ Step 3 ----
def _chip_id():
    return ':'.join('%02x' % b for b in machine.unique_id())


def _probe_weather(city, code):
    """Live probe replicating main.py weather_get() (raw TCP, plain JSON).

    Returns a dict with per-stage diagnostics; never raises.
    """
    result = {'ok': False, 'source': '01studio', 'city': city,
              'citycode': code, 'data': None, 'weather': None,
              'stages': [], 'attempts': 0, 'bytes': 0, 'error': ''}
    send_info = {'city': city, 'citycode': code, 'product': 'pyClock',
                 'chip_id': _chip_id(), 'version': WEATHER_VERSION}
    payload = json.dumps(send_info).encode('utf-8')
    start = time.ticks_ms()
    for attempt in range(2):
        result['attempts'] = attempt + 1
        stages = []
        stage = 'DNS getaddrinfo'
        sock = None
        try:
            ai = socket.getaddrinfo(WEATHER_HOST, WEATHER_PORT)
            if not ai:
                raise OSError('getaddrinfo returned empty')
            stages.append(('DNS getaddrinfo', True, '%s:%d' % (WEATHER_HOST, WEATHER_PORT)))
            stage = 'TCP connect'
            sock = socket.socket()
            sock.settimeout(8.0)
            sock.connect(ai[0][-1])
            stages.append(('TCP connect', True, str(ai[0][-1])))
            stage = 'Send request'
            sock.send(payload)
            stages.append(('Send request', True, '%d bytes' % len(payload)))
            stage = 'Receive response'
            buf = bytearray()
            while len(buf) < 2048:
                chunk = sock.recv(256)
                if not chunk:
                    break
                buf += chunk
            result['bytes'] = len(buf)
            if not buf:
                raise OSError('no data received')
            stages.append(('Receive response', True, '%d bytes' % len(buf)))
            stage = 'JSON parse'
            data = json.loads(bytes(buf).decode('utf-8'))
            stages.append(('JSON parse', True, 'ok'))
            stage = 'Field check'
            missing = [k for k in WEATHER_KEYS if k not in data]
            if missing:
                raise ValueError('missing fields: ' + ','.join(missing))
            stages.append(('Field check', True, '9/9 fields'))
            result.update(ok=True, data=data, stages=stages, error='')
            result['elapsed_ms'] = time.ticks_diff(time.ticks_ms(), start)
            return result
        except Exception as e:
            stages.append((stage, False, str(e)))
            result.update(stages=stages, error='%s: %s' % (stage, e))
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        gc.collect()
        time.sleep(1)
    result['elapsed_ms'] = time.ticks_diff(time.ticks_ms(), start)
    return result


def _weather_page(result, error=None, source=None):
    if source not in ('01studio', 'openmeteo'):
        source = (result or {}).get('source') or _STATE.get('source', '01studio')
    body = _wifi_summary()
    if error:
        body += _banner('err', error)
    elif result and result.get('ok'):
        body += _banner('ok', '天气获取成功：%s（%s）'
                        % (result['city'],
                           result['citycode'] or
                           ('%s,%s' % ((result.get('geo') or {}).get('latitude', ''),
                                       (result.get('geo') or {}).get('longitude', '')))))
    elif result:
        body += _banner('warn', '天气获取未成功：%s。'
                        '城市有效时仍可保存，main.py 会重试。' % result.get('error', ''))
    else:
        body += _banner('info', '尚未测试天气。')
    if result:
        if source == 'openmeteo':
            geo = result.get('geo') or {}
            body += ('<table><tr><th>天气源</th><th>值</th></tr>'
                     '<tr><td>数据源</td><td>Open-Meteo</td></tr>'
                     '<tr><td>城市 / 坐标</td><td>%s / %s,%s</td></tr>'
                     '<tr><td>时区</td><td>%s</td></tr>'
                     '<tr><td>尝试次数</td><td>%s</td></tr>'
                     '<tr><td>接收字节</td><td>%s</td></tr>'
                     '<tr><td>耗时</td><td>%s ms</td></tr></table>'
                     % (_esc(result['city']), _esc(geo.get('latitude', '')),
                        _esc(geo.get('longitude', '')), _esc(geo.get('timezone', '')),
                        _esc(result.get('attempts', '')), _esc(result.get('bytes', '')),
                        _esc(result.get('elapsed_ms', ''))))
        else:
            body += ('<table><tr><th>天气源</th><th>值</th></tr>'
                     '<tr><td>地址</td><td>%s:%d</td></tr>'
                     '<tr><td>城市 / 编码</td><td>%s / %s</td></tr>'
                     '<tr><td>尝试次数</td><td>%s</td></tr>'
                     '<tr><td>接收字节</td><td>%s</td></tr>'
                     '<tr><td>耗时</td><td>%s ms</td></tr></table>'
                     % (_esc(WEATHER_HOST), WEATHER_PORT, _esc(result['city']),
                        _esc(result['citycode']), _esc(result.get('attempts', '')),
                        _esc(result.get('bytes', '')), _esc(result.get('elapsed_ms', ''))))
        rows = ''.join(
            '<tr><td>%s</td><td>%s</td><td>%s</td></tr>'
            % (_esc(name), 'OK' if ok else 'FAIL', _esc(detail))
            for name, ok, detail in result.get('stages', []))
        body += '<h3>获取过程</h3><table><tr><th>阶段</th><th>状态</th><th>详情</th></tr>' + rows + '</table>'
        if result.get('weather'):
            rows = ''.join('<tr><td>%s</td><td>%s</td></tr>'
                           % (_esc(k), _esc(v))
                           for k, v in zip(WEATHER_KEYS, result['weather']))
            body += '<h3>天气数据</h3><table>' + rows + '</table>'
        elif result.get('data'):
            rows = ''.join('<tr><td>%s</td><td>%s</td></tr>'
                           % (_esc(k), _esc(result['data'].get(k, '')))
                           for k in WEATHER_KEYS)
            body += '<h3>天气数据</h3><table>' + rows + '</table>'
    city = (result or {}).get('city') or _STATE.get('city', '')
    body += (
        '<form action="/step3" method="post">'
        '<input type="hidden" name="source" value="%s" />'
        '<label>城市名（可修改，保存时重新校验）</label>'
        '<input type="text" name="city" value="%s" autocomplete="off" required />'
        '<button type="submit" name="action" value="save">保存配置</button>'
        '<button type="submit" name="action" value="test" class="alt">仅测试天气</button>'
        '</form>'
        '<form action="/back_wifi" method="post">'
        '<input type="submit" value="返回修改 WiFi" class="alt" />'
        '</form>'
        '<p class="small">保存后写入 wifi.txt 并退出配网；'
        '“仅测试天气”只重新测试，不保存。时区由所选城市自动设置。</p>'
        % (_esc(source), _esc(city)))
    return _page(3, 'pyClock 天气测试', body)


def _done_page(result):
    body = _banner('ok', '配置已保存！pyClock 正在进入时钟界面。')
    body += _wifi_summary()
    if _STATE.get('source') == 'openmeteo':
        body += ('<p>数据源：Open-Meteo · 城市：%s · 坐标：%s,%s · 时区：%s</p>'
                 % (_esc(_STATE.get('city', '')), _esc(_STATE.get('lat', '')),
                    _esc(_STATE.get('lon', '')), _esc(_STATE.get('timezone', ''))))
    else:
        body += ('<p>数据源：01Studio · 城市：%s（编码 %s）</p>'
                 % (_esc(_STATE.get('city', '')), _esc(_STATE.get('citycode', ''))))
    if result and result.get('ok'):
        body += _banner('ok', '天气测试通过（%s 字节，%s ms）。'
                        % (result.get('bytes', ''), result.get('elapsed_ms', '')))
    else:
        body += _banner('warn', '已保存，但天气测试未成功（%s）。'
                        'main.py 将重试，请确认网络后稍候。'
                        % _esc((result or {}).get('error', 'unknown')))
    return _page(3, 'pyClock 配置完成', body)


def _save(city, code, source='01studio', geo=None):
    geo = geo or {}
    info = {'SSID': _STATE['ssid'], 'PASSWORD': _STATE['password'],
            'CITY': city, 'CITYCODE': code, 'WEATHER_SOURCE': source,
            'LAT': str(geo.get('latitude', '')),
            'LON': str(geo.get('longitude', '')),
            'TIMEZONE': geo.get('timezone', '')}
    text = json.dumps(info)
    try:                                   # atomic-ish: tmp + rename
        with open('wifi.txt.tmp', 'w') as f:
            f.write(text)
        os.rename('wifi.txt.tmp', 'wifi.txt')
    except Exception:
        with open('wifi.txt', 'w') as f:
            f.write(text)
    return info


# ------------------------------------------------------------- routing ---
def _handle(conn, addr):
    print('Connection:', addr)
    req = _read_request(conn)
    if req is None:
        try:
            conn.close()
        except Exception:
            pass
        return
    method, path, params = req
    print(method, path)

    if path in ('', '/'):
        _send(conn, _wifi_page())
        return
    if path == '/favicon.ico':
        _send(conn, '', 404)
        return

    if path == '/wifi':
        if method != 'POST':
            _send(conn, _wifi_page('请提交表单。'))
            return
        ssid = params.get('ssid', '').strip()
        password = params.get('password', '')
        ok, reason = _try_connect(ssid, password)
        if not ok:
            _lcd_pic('/data/picture/error2.jpg')   # WiFi failed: stay Step 1
            _send(conn, _wifi_page('WiFi 连接失败：' + reason, ssid))
            return
        _STATE.update(ssid=ssid, password=password, city='', citycode='',
                      source='01studio', lat='', lon='', timezone='',
                      weather=None)
        try:
            ip = wlan_sta.ifconfig()[0]
        except Exception:
            ip = '?'
        _lcd_text(['WiFi OK', ssid[:20], ip])
        _send(conn, _city_page())
        return

    if path == '/city' and method == 'GET':
        _send(conn, _city_page(city=_STATE.get('city', ''),
                               source=_STATE.get('source', '01studio')))
        return

    if path == '/city_check':
        city = params.get('city', '').strip()
        source = params.get('source', '01studio')
        if source not in ('01studio', 'openmeteo'):
            source = '01studio'
        if source == 'openmeteo':
            if not openmeteo.is_english_city(city):
                _lcd_pic('/data/picture/error1.jpg')
                _send(conn, _city_page('Open-Meteo 仅接受英文城市名'
                                        '（字母/空格/连字符/撇号/点/逗号），'
                                        '请重新输入。', city, source))
                return
            try:
                geo = openmeteo.geocode(city)
            except Exception as e:
                _lcd_pic('/data/picture/error1.jpg')
                _send(conn, _city_page('Open-Meteo 未找到英文城市「%s」：%s'
                                        % (city, e), city, source))
                return
            _STATE.update(city=city, citycode='', source=source,
                          lat=str(geo['latitude']), lon=str(geo['longitude']),
                          timezone=geo.get('timezone', ''))
            _lcd_text(['City OK', city, geo.get('timezone', '')[:20]])
            _send(conn, _city_result(city, '', source, geo))
            return
        code = lookup_city(city)
        if not code:
            _lcd_pic('/data/picture/error1.jpg')   # bad city: stay Step 2
            _send(conn, _city_page('未找到城市「%s」：请按 CityCode.txt '
                                    '中的名称重新输入（区分全称）。' % city,
                                    city, source))
            return
        _STATE.update(city=city, citycode=code, source=source,
                      lat='', lon='', timezone='')
        _lcd_text(['City OK', city, code])
        _send(conn, _city_result(city, code, source))
        return

    if path == '/weather':
        city = params.get('city', '').strip()
        source = params.get('source', _STATE.get('source', '01studio'))
        if source not in ('01studio', 'openmeteo'):
            source = '01studio'
        if source == 'openmeteo':
            if not openmeteo.is_english_city(city):
                _send(conn, _city_page('Open-Meteo 仅接受英文城市名。', city, source))
                return
            try:
                openmeteo.geocode(city)           # re-validate (cached)
            except Exception as e:
                _send(conn, _city_page('城市「%s」无效：%s' % (city, e), city, source))
                return
            result = openmeteo.probe(city)        # geocode hits cache
            geo = result.get('geo') or {}
            _STATE.update(city=city, citycode='', source=source,
                          lat=str(geo.get('latitude', '')),
                          lon=str(geo.get('longitude', '')),
                          timezone=geo.get('timezone', ''), weather=result)
        else:
            code = lookup_city(city)              # re-validate
            if not code:
                _lcd_pic('/data/picture/error1.jpg')
                _send(conn, _city_page('城市「%s」无效，请重新输入。' % city, city, source))
                return
            result = _probe_weather(city, code)
            _STATE.update(city=city, citycode=code, source=source,
                          lat='', lon='', timezone='', weather=result)
        _lcd_text(['Weather ' + ('OK' if result['ok'] else 'FAIL'),
                   city, result.get('error', '')[:20]])
        _send(conn, _weather_page(result))
        return

    if path == '/step3':
        action = params.get('action', 'test')
        city = params.get('city', '').strip()
        source = params.get('source', _STATE.get('source', '01studio'))
        if source not in ('01studio', 'openmeteo'):
            source = '01studio'
        geo = None
        if source == 'openmeteo':
            if not openmeteo.is_english_city(city):
                _send(conn, _weather_page(None, '仅接受英文城市名：%s' % city, source))
                return
            try:
                openmeteo.geocode(city)
            except Exception as e:
                _send(conn, _weather_page(None,
                           '城市「%s」无效：%s' % (city, e), source))
                return
        else:
            code = lookup_city(city)
            if not code:
                _send(conn, _weather_page(None,
                           '城市「%s」无效：未保存、未测试，请重新输入。' % city, source))
                return
        if not wlan_sta.isconnected():
            _send(conn, _wifi_page('WiFi 已断开，请重新连接。'))
            return
        if source == 'openmeteo':
            result = openmeteo.probe(city)
            geo = result.get('geo') or {}
            _STATE.update(city=city, citycode='', source=source,
                          lat=str(geo.get('latitude', '')),
                          lon=str(geo.get('longitude', '')),
                          timezone=geo.get('timezone', ''), weather=result)
        else:
            result = _probe_weather(city, code)
            _STATE.update(city=city, citycode=code, source=source,
                          lat='', lon='', timezone='', weather=result)
        if action == 'save':
            if REQUIRE_WEATHER_OK and not result['ok']:
                _send(conn, _weather_page(result, '天气测试未成功，尚未保存。修正后重试。'))
                return
            _save(city, _STATE['citycode'], source, geo)
            _STATE['done'] = True                    # startAP() exits after this reply
            _send(conn, _done_page(result))
            return
        _send(conn, _weather_page(result))           # test only: no save
        return

    if path == '/back_wifi':
        try:
            wlan_sta.disconnect()
        except Exception:
            pass
        _STATE.update(ssid='', password='', city='', citycode='',
                      source='01studio', lat='', lon='', timezone='',
                      weather=None)
        _send(conn, _wifi_page())
        return

    if path == '/disconnect':
        try:
            wlan_sta.disconnect()
        except Exception:
            pass
        _send(conn, _wifi_page())
        return

    _send(conn, _page(1, 'Not Found', '<p>404</p>'), 404)


def startAP():
    global server_socket
    _STATE.update(ssid='', password='', city='', citycode='',
                  source='01studio', lat='', lon='', timezone='',
                  weather=None, done=False)
    stop()
    print('Connect pyClock AP to Config WiFi.')

    wlan_ap.active(True)
    try:
        wlan_ap.config(essid=AP_SSID, authmode=0, channel=AP_CHANNEL)
    except Exception:
        wlan_ap.config(essid=AP_SSID, authmode=0)

    server_socket = socket.socket()
    server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_socket.bind(('0.0.0.0', 80))
    server_socket.listen(10)

    _lcd_pic('/data/picture/Step1.jpg')             # join the pyClock AP
    while not wlan_ap.isconnected():                # wait for a client
        time.sleep_ms(200)
    _lcd_pic('/data/picture/Step2.jpg')             # open http://192.168.4.1

    while not _STATE['done']:                       # STA-connected is NOT the exit condition
        try:
            conn, addr = server_socket.accept()
            _handle(conn, addr)
        except OSError as e:
            print('accept/handle:', e)
        gc.collect()

    wlan_ap.active(False)                           # leave STA connected: main.py reuses it
    stop()
    print('ap exit: wifi.txt saved')
