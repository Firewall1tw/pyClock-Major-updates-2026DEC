'''
实验名称：pyClock天气时钟-出厂例程
版本：v2.6.0
日期：2026.12
作者：Jeffrey Liu
天气源：01Studio (weather.01studio.cc:10241, 中文城市) 或
        Open-Meteo (libs/openmeteo.py, 英文城市, 免费, 无 token)
'''
#版本信息
version = '2.6.0'

#导入相关模块
import network,time,re,json,os,machine,usocket
from machine import Pin,RTC,WDT
from libs.urllib import urequest
from libs import global_var,ap,openmeteo
import gc,tftlcd,ntptime

#导入主题
from ui import default #默认经典主题
from ui import dial    #极简表盘主题
from ui import photo_album #相册主题

ui_qty = 3 #UI总数量
ui_choice = 0 #初始UI标志位

########################
# 构建1.5寸LCD对象并初始化
########################
d = global_var.LCD

#定义常用颜色
RED = (255,0,0)
GREEN = (0,255,0)
BLUE = (0,0,255)
BLACK = (0,0,0)
WHITE = (255,255,255)
YELLOW = (255,255,0)
DEEPGREEN = (1,179,105)

#获取Chip_ID(即MAC地址)，并转换为十六进制字符串格式
chip_id_str = ':'.join([f"{b:02x}" for b in machine.unique_id()])
print('chip id: ', chip_id_str)

'''
城市信息:
[0]城市,[1]编码(01Studio) / 坐标 lat,lon (Open-Meteo)
'''
city=['','']

'''
天气信息:
[0]当日天气,[1]当日最高温,[2]当日最低温,[3]实时天气,[4]实时空气质量,[5]实时风向,[6]实时风力级数,[7]实时温度,[8]实时湿度,
'''
weather = ['']*9 #定义一个长度为9的字符列表

# 天气源: '01studio' (默认, 兼容旧 wifi.txt) 或 'openmeteo'
weather_source = '01studio'
city_geo = {}      # Open-Meteo: {name, latitude, longitude, timezone, ...}

#构建RTC时钟对象
rtc = RTC()

#初始化WIFI指示灯
WIFI_LED=Pin(2, Pin.OUT)

def _load_wifi_info():
    try:
        f = open('wifi.txt', 'r')
        info = json.loads(f.read())
        f.close()
        return info if isinstance(info, dict) else {}
    except Exception as e:
        print('wifi.txt:', e)
        return {}

def _saved_coords(info):
    try:
        return float(info['LAT']), float(info['LON'])
    except Exception:
        return None, None

#WIFI连接函数
def WIFI_Connect():

    wlan = network.WLAN(network.STA_IF) #STA模式
    wlan.active(True)                   #激活接口
    start_time=time.time()              #记录时间做超时判断

    if not wlan.isconnected():

        print('Connecting to network...')

        info = _load_wifi_info()
        if not info.get('SSID'):
            print('No SSID in wifi.txt!')
            return False
        print(info)
        d.fill(BLACK)
        d.printStr('Connecting...', 10, 50, RED, size=2)
        d.printStr(info['SSID'], 10, 110, WHITE, size=2)
        d.printStr('Press KEY 5s RESET!', 5, 180, BLUE, size=2)
        wlan.connect(info['SSID'], info.get('PASSWORD', '')) #输入WIFI账号密码

        while not wlan.isconnected():

            #LED闪烁提示
            WIFI_LED.value(1)
            time.sleep_ms(300)
            WIFI_LED.value(0)
            time.sleep_ms(300)

            #超时判断,15秒没连接成功判定为超时
            if time.time()-start_time > 15 :

                wlan.active(False)

                #点亮LED表示没连接上WiFi
                WIFI_LED.value(1)

                print('WIFI Connected Timeout!')

                return False

    #连接成功，熄灭LED
    WIFI_LED.value(0)

    #串口打印信息
    print('network information:', wlan.ifconfig())

    return True


# NTP 时间偏移: ntptime.NTP_DELTA = 3155673600 - 时区偏移(秒)
# 原出厂值 UTC+8: 3155673600 - 8*3600 = 3155644800
ntptime.host = 'ntp1.aliyun.com'   # 返回 UTC, 偏移由 NTP_DELTA 决定

def _set_ntp_delta(offset_seconds):
    ntptime.NTP_DELTA = 3155673600 - int(offset_seconds)

def setup_timezone():
    """按所选城市设置时区。Open-Meteo 用 forecast 的 utc_offset_seconds
    (请求时解析, 含夏令时); 01Studio 仅中文城市, 保持 UTC+8。"""
    global city_geo
    if weather_source == 'openmeteo':
        lat, lon = _saved_coords(_load_wifi_info())
        try:
            offset, tz = openmeteo.get_utc_offset(city[0], lat, lon)
            _set_ntp_delta(offset)
            city_geo['timezone'] = tz
            print('timezone:', tz, 'utc_offset_seconds:', offset)
            return
        except Exception as e:
            print('timezone lookup failed, fallback UTC+8:', e)
    _set_ntp_delta(8 * 3600)

#获取网络时间
def ntp_get():

    for i in range(10): #最多尝试获取10次

        try:
            ntptime.settime() #获取网络时间
            print("ntp time: ",rtc.datetime())
            return True

        except:
            print("Can not get time!")

        time.sleep_ms(500)

def _weather_get_01studio():

    global weather,city,mac_str,version

    #发送给服务器数据
    send_info = {
        'city':city[0],
        'citycode': city[1],
        'product':'pyClock',
        'chip_id':chip_id_str,
        'version':version
        }

    send_info_str = json.dumps(send_info) #转成json字符串

    for i in range(3): #尝试3次

        try:
            # 创建socket对象
            s=usocket.socket()

            # 连接服务器
            addr_info = usocket.getaddrinfo('weather.01studio.cc', 10241)
            addr = addr_info[0][-1]

            s.connect(addr)

            # 设置接收超时时间为30秒
            s.settimeout(20.0)

            # 发送数据
            s.send(send_info_str)

            #等待接收，等待时间20秒
            data = s.recv(256)
            print('Got message:', data.decode('utf-8'))

            rev_data = json.loads(data.decode('utf-8'))

            weather = [
                        rev_data['当日天气'],
                        rev_data['当日最低温'],
                        rev_data['当日最高温'],
                        rev_data['实时天气'],
                        rev_data['实时空气质量'],
                        rev_data['实时风向'],
                        rev_data['实时风力级数'],
                        rev_data['实时温度'],
                        rev_data['实时湿度'],
                    ]

            # 关闭socket连接
            s.close()

            return True

        except Exception as e:
            print('获取天气信息失败:', e)
            try:
                s.close()
            except:
                pass

        time.sleep(1)

def _weather_get_openmeteo():
    """Open-Meteo: geocode (cached) + forecast + air-quality(us_aqi)."""
    global weather,city,city_geo
    lat, lon = _saved_coords(_load_wifi_info())
    for i in range(3):
        try:
            data, geo = openmeteo.fetch_openmeteo(city[0], lat, lon)
            weather = data
            city_geo = geo
            try:
                city[1] = '%s,%s' % (geo.get('latitude', ''), geo.get('longitude', ''))
            except Exception:
                pass
            print('Open-Meteo:', city[0], geo.get('timezone', ''), weather)
            return True
        except Exception as e:
            print('Open-Meteo 获取天气信息失败:', e)
        time.sleep(1)
    return False

def weather_get():
    if weather_source == 'openmeteo':
        return _weather_get_openmeteo()
    return _weather_get_01studio()

#信息打印
def info_print():

    global city,weather

    print(rtc.datetime())
    print('天气来源:', weather_source)
    if weather_source == 'openmeteo':
        print('时区:', city_geo.get('timezone', ''))
    print('城市:',city[0],city[1])

    print('当日天气:',weather[0])
    print('当日最低温:',weather[1])
    print('当日最高温:',weather[2])
    print('实时天气:',weather[3])
    print('实时空气质量:',weather[4])
    print('实时风向:',weather[5])
    print('实时风力级数:',weather[6])
    print('实时温度:',weather[7])
    print('实时湿度:',weather[8])


#获取城市信息
def city_get():

    global city,weather_source,city_geo

    info = _load_wifi_info()
    weather_source = info.get('WEATHER_SOURCE', '01studio')
    if weather_source not in ('01studio', 'openmeteo'):
        weather_source = '01studio'
    city[0] = info.get('CITY', '')

    # Open-Meteo: 不查 CityCode.txt, 不生成中文 city.txt 字库
    if weather_source == 'openmeteo':
        if not openmeteo.is_english_city(city[0]):
            print('Open-Meteo 城市必须为英文:', city[0])
            return
        lat, lon = _saved_coords(info)
        city[1] = '%s,%s' % (lat, lon) if lat is not None else ''
        if info.get('TIMEZONE'):
            city_geo = {'timezone': info['TIMEZONE']}
        print('city (Open-Meteo):', city[0], city[1])
        return

    #获取城市编码
    #获取城市名称
    f = open('/data/CityCode.txt', 'r')
    num = 0
    while True:

        text = f.readline()

        if city[0] in text:

            if city[0] == re.match(r'"(.+?)"',text).group(1): #城市名称完全一样

                city[1] = re.match(r'"(.+?)"',text.split(': ')[1]).group(1) #"获取城市编码"

                break

        elif '}' in text: #结束，没这个城市。
            print('No City Name!')
            break

        num = num + 1

        if num == 300:

            gc.collect() #内存回收
            num = 0

    f.close()

    city_node = 0

    #city.txt文件存在,判断文件是否已经有当前城市字库
    if 'city.txt' in os.listdir('/data/'):

        f = open('/data/city.txt', 'r')

        city_text = f.read()

        for i in range(len(city[0])):

            if city[0][i] in city_text:

                if i == len(city[0])-1: #全部字体都有

                    city_node = 1 #标记字符信息正常
        f.close()

    #城市字库正常，无需制作
    if city_node == 1:

        pass

    else: #获取字库文件并保存

        #生成城市字模文件
        city_font= {}

        for i in range(len(city[0])):

            f = open('/data/Fonts/fonts_city.py', 'r')

            while True:

                text = f.readline()

                if city[0][i] in text:

                    while True:

                        text = text + f.readline()

                        if ')' in text:
                            a = re.search('[(]' + '(.*?)' + '[)]',text).group(1).replace('\r\n','').replace(' ','').split(',')

                            for j in range(len(a)):
                                a[j] = int(a[j])

                            city_font[city[0][i]] = a
                            break
                    break

                if not text: #读完
                    print("No City Fonts.")
                    break

            f.close()


        f = open('/data/city.txt', 'w') #以写的方式打开一个文件，没有该文件就自动新建
        f.write((json.dumps(city_font))) #写入数据
        f.close() #每次操作完记得关闭文件

        gc.collect() #内存回收

#按键
KEY=Pin(9,Pin.IN,Pin.PULL_UP) #构建KEY对象

#按键中断触发
def key(KEY):

    global ui_choice,ui_qty
    time.sleep_ms(10) #消除抖动
    if KEY.value() == 0: #确认按键被按下

        #短按切换UI
        global_var.UI_Change = 1
        ui_choice = ui_choice + 1
        if ui_choice == ui_qty : #UI数量
            ui_choice =0

        #出厂模式
        start = time.ticks_ms()
        while KEY.value() == 0:

            if time.ticks_ms() - start >5000: #长按按键5秒

                WIFI_LED.value(1) #指示灯亮
                print("Factory Mode!")
                try:
                    os.remove('wifi.txt')
                    print('Remove wifi.txt')
                except:
                    print('no wifi.txt')

                machine.reset() #重启开发板。


KEY.irq(key,Pin.IRQ_FALLING) #定义中断，下降沿触发

################
#    主程序    #
################

#没有WiFi配置文件,出厂模式
while 'wifi.txt' not in os.listdir():

    ap.startAP() #启动AP配网模式

#启动看门狗，超时30秒。
wdt = WDT(timeout=30000)

#连接WiFi
while not WIFI_Connect(): #等待wifi连接

    pass

wdt.feed() #喂狗

#获取城市名称和编码
d.fill(BLACK)
d.printStr('Getting...', 10, 60, RED, size=3)
d.printStr('City Data', 10, 120, WHITE, size=3)
city_get()
wdt.feed()

#按所选城市设置时区 (Open-Meteo: forecast utc_offset_seconds)
setup_timezone()

#同步网络时钟
d.fill(BLACK)
d.printStr('Getting...', 10, 60, RED, size=3)
d.printStr('Date & Time', 10, 120, WHITE, size=3)
ntp_get()
wdt.feed()

#同步天气信息
d.fill(BLACK)
d.printStr('Getting...', 10, 60, RED, size=3)
d.printStr('Weather Data', 10, 120, WHITE, size=3)
weather_get()
wdt.feed()

#信息打印
info_print()

tick = 61 #每秒刷新标志位

second_count = 0 #计数

while True:

    #获取时间
    datetime = rtc.datetime()

    #每秒刷新一次UI
    if tick != datetime[6]:

        tick = datetime[6]

        wdt.feed() #喂狗

        if ui_choice == 0 :
            default.UI_Display(city,weather,datetime) #默认UI

        elif ui_choice == 1 :
            dial.UI_Display(datetime) #极简表盘

        elif ui_choice == 2 :
            photo_album.UI_Display(datetime) #相册主图

        second_count = second_count + 1

        #30分钟在线获取一次天气信息,顺便检测wifi是否掉线
        if second_count > 1800:

            WIFI_Connect() #检查WiFi，掉线的话自动重连

            weather_get() #获取天气信息

            info_print() #打印相关信息

            second_count = 0

    time.sleep_ms(200)
