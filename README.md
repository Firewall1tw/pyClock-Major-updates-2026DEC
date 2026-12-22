2026DEC22:
Major change:
  a. Added supporting international city.
  b. Option to choose from free weather data source Open-Meteo or weather.01studio.cc
  c. Split config into 3 step for easy checking and reset.

2026DEC21:
Changed notes:
libs/ap.py -- 三步 AP 配网向导（可直接替换）

平台：MicroPython v1.18-49 (2022-03-25)，01Studio PYCLOCK / ESP32-C3
ESP32-C3 仅支持 2.4 GHz —— 本向导中无 5 GHz 选项。
AP（pyClock）与 STA 保持同时开启（与原代码一致）；
仅在第三步保存 wifi.txt 后才会关闭 AP。

流程：
第一步 WiFi：POST /wifi       -> STA 连接与 DHCP 必须成功，
                                    否则停留在当前页面。
第二步 城市：POST /city_check -> 必须在 /data/CityCode.txt（UTF-8 JSON）中
                                    精确匹配成功；确认（下一步）或重新输入城市。
第三步 天气：POST /weather    -> 实时探测天气数据源，显示各阶段详细状态；
                                    城市可编辑；确认（保存）将写入 wifi.txt
                                    并退出 AP 模式。

与 main.py 的约定（保持不变）：wifi.txt 为 JSON 格式，包含键名
SSID、PASSWORD、CITY（CITYCODE 为额外字段，main.py 会忽略）。
main.py 仅在缺少 wifi.txt 时运行 ap.startAP()，且要求 startAP()
返回时 STA 仍保持连接状态。

REQUIRE_WEATHER_OK：若为 True，实时天气探测失败时第三步将无法保存。
默认为 False：避免因临时的服务器或 DNS 故障导致用户卡在当前页面；
main.py 会重试获取天气 3 次，且之后每 30 分钟刷新一次。

# pyClock
由01Studio发起的MicroPython开源天气时钟项目。  
![pyController](https://www.01studio.cc/data/picture/pyClock.jpg)

## 项目简介
Micropython是指使用python做各类嵌入式硬件设备编程。MicroPython发展势头强劲，01Studio一直致力于Python嵌入式编程，特此推出pyClock天气时钟开源项目，旨在让MicroPython变得更加流行。使用MicroPython，你可以轻松地实现AP配网、网页爬虫、数据处理、图文显示、蓝牙/WiFi联网等功能。


## 硬件资源
● 主控：ESP32-C3（Flash:4MBytes）支持WiFi/BLE   
● 1 x 1.54寸显示屏（240x240）   
● 1 x 按键 
● 1 x LED (蓝灯)  
● 1 x 传感器接口（XH-1.25MM-3P）  
● 1 x TPYE-C（下载/REPL调试/供电）  

## 贡献说明
本项目预设以下文件夹：

### code
项目代码。

### firmware
pyClock的MicroPython固件。
https://github.com/01studio-lab/micropython/tree/master/ports/esp32/boards/PYCLOCK

### hardware
硬件资料，原理图、尺寸图等。

## 贡献用户
【CaptainJacky】 pyClock项目发起人，负责硬件和MicroPython软件设计。    
【Spring641】pyClock MicroPython固件开发。    

欢迎参与项目贡献！

## 联系方式
Jeffrey.Liu@firewall.tw
