# 乐谱识别 → 钢琴播放

## 这个程序是干嘛的

上传五线谱图片，本机用 Audiveris 识别成乐谱，可以在浏览器里看谱、听钢琴播放、下载 MusicXML / MIDI / WAV。历史识别会自动保存，下次可直接点开。

<img width="1920" height="945" alt="4866eb9c-61b4-43cb-9740-996adb607755" src="https://github.com/user-attachments/assets/2fcb45e9-1709-4c53-bbc9-dea2b165c6ca" />

## 准备工作
1. 先准备运行环境：
   - Python 3.10+
   - pip install -r requirements.txt
   - Audiveris 5.x（通过github自行下载安装）
2. 项目启动：运行`start.bat`，打开程序后，设置Audiveris路径。
3. 浏览器打开 http://127.0.0.1:8765
4. 关闭服务：启动窗口里按 `Ctrl+C`，或双击 `stop.bat` 。

## 怎么用

1. 选择一张或多张乐谱图片，多页按文件名排序：`1.jpg`、`2.jpg`、`3.jpg`。
2. 点「开始识别」，等 10 秒到几分钟。
3. 识别完后可播放、暂停、调 BPM、下载 MusicXML / MIDI，或录制 WAV。
4. 左侧「识别历史」会保存历史曲谱，点进去即可重新打开，不需要重复上传。
5. 左侧「运行环境」会显示 Audiveris 是否已找到，方便把程序交给别人时检查配置。

## 注意
1、为提高识别度，识别的速度很慢。
2、识别率并不能达到100%，看后续有没有机会优化一下。

