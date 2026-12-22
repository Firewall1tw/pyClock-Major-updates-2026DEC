2026DEC22:<br>
Major change:主要重大变更<br>
● Added supporting international city. 新增对国际城市的支持<br>
● Option to choose from free weather data source Open-Meteo or weather.01studio.cc 提供支持选择免费天气数据源Open-Meteo/weather.01studio.cc<br>
● Split config into 3 steps for easy checking and reset.将配置拆分为 3 个步骤，方便检查与重置。<br>
<br>
Step 1 (On LCD will show step 1 and 2 once it has a device connects to it.设备连接后，LCD 屏幕将显示第 1 步和第 2 步)<br>
<table>
  <tr>
    <td valign="top">
      <img width="178" height="196" alt="IMG_1671" src="https://github.com/user-attachments/assets/67533069-1677-49c5-9b35-77d27bc684e3" />
      <img width="178" height="196" alt="IMG_1671" src="https://github.com/user-attachments/assets/9cb58e7f-5c2a-4f8e-a743-aa2681c172c5" />
    </td>
    <td valign="top">
      <img width="330" height="367" alt="IMG_1673" src="https://github.com/user-attachments/assets/df31bbe0-e6d6-4ed3-8dfa-e2dc49ed6146" />
    </td>
  </tr>
</table>
Step 2 Allows selecting a weather data source 可自由选择天气数据源<br>
<table>
  <tr>
    <td valign="top">
      <img width="330" height="365" alt="IMG_1674" src="https://github.com/user-attachments/assets/c46a638d-450f-41b3-8466-a45144e8f768" /><br>
    </td>
    <td valign="top">
      <img width="330" height="434" alt="IMG_1675" src="https://github.com/user-attachments/assets/fafc9fcd-ae7e-4de4-8403-515d47ba9446" />
    </td>
  </tr>
</table>
<br>
Step 3<br>
<table>
  <tr>
    <td valign="top">
     <img width="312" height="1139" alt="IMG_1678" src="https://github.com/user-attachments/assets/5b6b4682-b57f-4c8e-903a-d57267858531" /> 
    </td>
    <td valign="top">
     <img width="327" height="299" alt="IMG_1678" src="https://github.com/user-attachments/assets/e95df231-63aa-4019-bbf1-930dd595f87c" /><br>
    <img width="256" height="241" alt="IMG_1679" src="https://github.com/user-attachments/assets/00368aa6-72d5-4b94-b02c-0c28570a201a" />
    </td>
  </tr>
</table>
<br>
<br>
2026DEC21:<br>
<br>
#Changed notes:<br>
平台：MicroPython v1.18-49 (2022-03-25)，01Studio PYCLOCK / ESP32-C3<br>
ESP32-C3 仅支持 2.4 GHz —— 本向导中无 5 GHz 选项。<br>
AP（pyClock）与 STA 保持同时开启（与原代码一致）；<br>
仅在第三步保存 wifi.txt 后才会关闭 AP。<br>

流程：<br>
第一步 WiFi：POST /wifi       -> STA 连接与 DHCP 必须成功，<br>
                                    否则停留在当前页面。<br>
第二步 城市：POST /city_check -> 必须在 /data/CityCode.txt（UTF-8 JSON）中<br>
                                    精确匹配成功；确认（下一步）或重新输入城市。<br>
第三步 天气：POST /weather    -> 实时探测天气数据源，显示各阶段详细状态；<br>
                                    城市可编辑；确认（保存）将写入 wifi.txt<br>
                                    并退出 AP 模式。<br>
<br>
与 main.py 的约定（保持不变）：wifi.txt 为 JSON 格式，包含键名<br>
SSID、PASSWORD、CITY（CITYCODE 为额外字段，main.py 会忽略）。<br>
main.py 仅在缺少 wifi.txt 时运行 ap.startAP()，且要求 startAP()<br>
返回时 STA 仍保持连接状态。<br>
<br>
REQUIRE_WEATHER_OK：若为 True，实时天气探测失败时第三步将无法保存。<br>
默认为 False：避免因临时的服务器或 DNS 故障导致用户卡在当前页面；<br>
main.py 会重试获取天气 3 次，且之后每 30 分钟刷新一次。<br>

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
