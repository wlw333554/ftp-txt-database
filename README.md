# FTP TXT 采集入库

从 `ftp.airnet.ne.jp` 批量下载每个编号文件夹中的压缩包，解压读取其中的文本文件，把「文本内容 + 该编号文件的下载链接」存入一个 SQLite 表。

## 特性
- 6 线程批量下载/解压/读取（线程数可配置）
- 数据库写入仍由主线程按编号顺序逐条提交，避免并发写导致数据错乱
- 只有一个表 `ftp_txt`：`id / folder_num / archive_name / download_url / txt_filename / txt_content`

## 本地运行
```bash
pip install -r requirements.txt
# Windows 需安装 7-Zip；Linux 需 p7zip-full
python collector.py
```

可通过环境变量配置：
- `FTP_START` / `FTP_END`：编号范围（默认 1 ~ 6314）
- `FTP_THREADS`：线程数（默认 6）
- `FTP_BATCH_SIZE`：每批数量（默认 线程数×10）
- `FTP_DB_PATH`：数据库路径（Windows 默认 `D:\ftp_txt_database.db`，其他系统默认当前目录）
- `FTP_PROGRESS=1`：显示下载进度条

## GitHub Actions
在仓库页面进入 **Actions → FTP TXT 采集入库 → Run workflow**，可填起始/结束序号和线程数。
运行结束后在本次 run 页面底部 **Artifacts** 下载 `ftp-txt-database`，解压即得 `.db` 文件。
