# -*- coding: utf-8 -*-
import os
import re
import sys
import time
import shutil
import logging
import requests
import chardet
import traceback
import subprocess
import sqlite3
import threading
from urllib.parse import urljoin
from concurrent.futures import ThreadPoolExecutor

try:
    from tqdm import tqdm
except ImportError:
    tqdm = None


def _is_ci():
    """是否运行在 GitHub Actions 等无人值守环境"""
    return bool(os.environ.get("GITHUB_ACTIONS") or os.environ.get("CI"))


class UltimateFTPProcessor:
    def __init__(self):
        # 基础配置
        self.base_url = os.environ.get("FTP_BASE_URL", "http://ftp.airnet.ne.jp/pub/pc/freem/")
        self.max_files_per_folder = 5

        # 并发配置：6线程批量下载，但数据库按序号顺序逐条提交
        self.threads = max(1, int(os.environ.get("FTP_THREADS", "6")))
        self.batch_size = max(self.threads, int(os.environ.get("FTP_BATCH_SIZE", str(self.threads * 10))))
        self.start_num = int(os.environ.get("FTP_START", "1"))
        self.end_num = int(os.environ.get("FTP_END", "6314"))
        self.extra_folders = ['mac', 'old_review']
        self.show_progress = os.environ.get("FTP_PROGRESS", "0") == "1"

        # 路径配置
        default_exe = "D:\\Documents\\ftp_downloaded_exes" if sys.platform == 'win32' else "ftp_downloaded_exes"
        self.exe_storage = os.environ.get("FTP_EXE_STORAGE", default_exe)
        self.keyword_log = "keyword_matches.log"
        self.temp_dir = "temp_ftp_downloads"

        # 数据库配置（只用一个表）
        default_db = "D:\\ftp_txt_database.db" if sys.platform == 'win32' else "ftp_txt_database.db"
        self.db_path = os.environ.get("FTP_DB_PATH", default_db)
        self.db_table = "ftp_txt"
        self.conn = None

        # 关键词配置
        self.keywords = ['consider', 'カエ', '坂木カエ']
        self.keyword_pattern = re.compile('|'.join(map(re.escape, self.keywords)), re.IGNORECASE)

        # 文件类型配置
        self.allowed_archive_extensions = ('.zip', '.lzh')
        self.allowed_text_extensions = ('.txt', '.md', '.htm', '.html')

        # 线程锁：保护共享的关键词日志、EXE保存目录
        self._lock = threading.Lock()

        # 7-Zip配置
        self.sevenzip_path = self._find_7zip()
        if not self.sevenzip_path:
            print("错误：7-Zip未安装，请从 https://www.7-zip.org/ 下载")
            if not _is_ci():
                input("按Enter键退出...")
            sys.exit(1)

        # 初始化
        self._prepare_directories()
        self._setup_logging()
        self._init_db()

        # 统计信息（只在主线程累加，线程内不修改）
        self.total_processed = 0
        self.keyword_hits = 0
        self.skipped_folders = 0
        self.skipped_files = 0
        self.text_files_checked = 0
        self.failed_archives = 0
        self.db_records = 0

        # 控制台编码设置
        if sys.platform == 'win32':
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleOutputCP(65001)
            kernel32.SetConsoleCP(65001)

        print("\n" + "=" * 50)
        print("Ultimate FTP文件处理器 (6线程批量版 / 顺序入库)")
        print(f"序号范围: {self.start_num} - {self.end_num} (+ {', '.join(self.extra_folders)})")
        print(f"下载线程: {self.threads}  每批数量: {self.batch_size}")
        print(f"EXE保存位置: {self.exe_storage}")
        print(f"关键词日志: {self.keyword_log}")
        print(f"数据库路径: {self.db_path}")
        print(f"7-Zip路径: {self.sevenzip_path}")
        print(f"检测的文本文件类型: {', '.join(self.allowed_text_extensions)}")
        print("=" * 50 + "\n")

    def _find_7zip(self):
        """查找7-Zip可执行文件路径"""
        paths_to_try = [
            "7z",
            "C:\\Program Files\\7-Zip\\7z.exe",
            "C:\\Program Files (x86)\\7-Zip\\7z.exe"
        ]
        for path in paths_to_try:
            try:
                result = subprocess.run(
                    [path, "--help"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
                )
                if result.returncode == 0:
                    return path
            except Exception:
                continue
        return None

    def _prepare_directories(self):
        """准备目录结构"""
        try:
            if os.path.exists(self.temp_dir):
                shutil.rmtree(self.temp_dir, ignore_errors=True)
            os.makedirs(self.temp_dir, exist_ok=True)
            os.makedirs(self.exe_storage, exist_ok=True)
            with open(self.keyword_log, 'w', encoding='utf-8') as f:
                f.write("=== 关键词匹配记录 ===\n\n")
        except Exception as e:
            print(f"初始化目录失败: {str(e)}")
            sys.exit(1)

    def _setup_logging(self):
        """配置日志系统"""
        self.logger = logging.getLogger('UltimateFTP')
        self.logger.setLevel(logging.INFO)
        formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

        file_handler = logging.FileHandler('ftp_processor.log', encoding='utf-8', errors='replace')
        file_handler.setFormatter(formatter)
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)

        self.logger.addHandler(file_handler)
        self.logger.addHandler(console_handler)

    def _init_db(self):
        """初始化SQLite数据库，只有一个表"""
        try:
            db_dir = os.path.dirname(os.path.abspath(self.db_path))
            if db_dir and not os.path.exists(db_dir):
                os.makedirs(db_dir, exist_ok=True)
            self.conn = sqlite3.connect(self.db_path)
            cursor = self.conn.cursor()
            cursor.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.db_table} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    folder_num TEXT,
                    archive_name TEXT,
                    download_url TEXT,
                    txt_filename TEXT,
                    txt_content TEXT
                )
            """)
            self.conn.commit()
            self.logger.info(f"数据库已就绪: {self.db_path} (表: {self.db_table})")
        except Exception as e:
            self.logger.error(f"初始化数据库失败: {str(e)}")
            raise

    @staticmethod
    def _safe_text(value):
        """清理字符串中的代理项字符，避免写入 SQLite 时报 surrogates not allowed"""
        if value is None:
            return ""
        if not isinstance(value, str):
            value = str(value)
        return value.encode('utf-8', 'replace').decode('utf-8', 'replace')

    def _commit_result(self, result):
        """主线程按序号顺序把一个文件夹的结果入库（一次提交，避免并发写乱）"""
        folder_num = result['folder_num']
        records = [
            tuple(self._safe_text(v) for v in row)
            for row in result['records']
        ]
        if records:
            try:
                cursor = self.conn.cursor()
                cursor.executemany(
                    f"""
                    INSERT INTO {self.db_table}
                    (folder_num, archive_name, download_url, txt_filename, txt_content)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    records
                )
                self.conn.commit()
                self.db_records += len(records)
                self.logger.info(f"[入库] 序号={folder_num} 写入 {len(records)} 条")
            except Exception as e:
                self.conn.rollback()
                self.logger.error(f"[入库失败] 序号={folder_num}: {str(e)}")

        stats = result['stats']
        self.total_processed += stats['total_processed']
        self.skipped_folders += stats['skipped_folders']
        self.skipped_files += stats['skipped_files']
        self.text_files_checked += stats['text_files_checked']
        self.keyword_hits += stats['keyword_hits']
        self.failed_archives += stats['failed_archives']

    def _log_keyword_match(self, file_info, content_sample=""):
        """记录关键词匹配到专用日志（加锁，线程安全）"""
        try:
            with self._lock:
                with open(self.keyword_log, 'a', encoding='utf-8') as f:
                    f.write(f"【时间】{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                    f.write(f"【来源】{file_info['folder_url']}\n")
                    f.write(f"【文件】{file_info['filename']}\n")
                    f.write(f"【路径】{file_info['filepath']}\n")
                    if content_sample:
                        f.write(f"【匹配内容】{content_sample[:300]}...\n")
                    f.write("-" * 50 + "\n")
        except Exception as e:
            self.logger.error(f"写入关键词日志失败: {str(e)}")

    def _detect_file_encoding(self, content):
        """检测文件编码"""
        try:
            result = chardet.detect(content)
            encoding = result['encoding'] or 'shift_jis'
            confidence = result['confidence'] or 0
            if confidence < 0.8:
                for enc in ['shift_jis', 'euc-jp', 'utf-8']:
                    try:
                        content.decode(enc)
                        return enc
                    except Exception:
                        continue
            return encoding
        except Exception:
            return 'shift_jis'

    def _check_keywords(self, filepath):
        """检查文件是否包含关键词"""
        try:
            with open(filepath, 'rb') as f:
                content = f.read()
                encoding = self._detect_file_encoding(content)
                try:
                    text = content.decode(encoding, errors='replace')
                    match = self.keyword_pattern.search(text)
                    if match:
                        start = max(0, match.start() - 50)
                        end = min(len(text), match.end() + 50)
                        return True, text[start:end]
                except UnicodeDecodeError:
                    pass
                return False, ""
        except Exception as e:
            self.logger.warning(f"关键词检查失败 {filepath}: {str(e)}")
            return False, ""

    def _download_with_retry(self, url, save_path, max_retries=5):
        """带重试机制的下载"""
        for attempt in range(max_retries):
            try:
                with requests.get(url, stream=True, timeout=(10, 30)) as r:
                    r.raise_for_status()
                    total_size = int(r.headers.get('content-length', 0))
                    use_bar = self.show_progress and tqdm is not None
                    pbar = tqdm(total=total_size, unit='B', unit_scale=True,
                                desc=os.path.basename(url), leave=False) if use_bar else None
                    try:
                        with open(save_path, 'wb') as f:
                            for chunk in r.iter_content(chunk_size=8192):
                                if chunk:
                                    f.write(chunk)
                                    if pbar:
                                        pbar.update(len(chunk))
                    finally:
                        if pbar:
                            pbar.close()
                    return True
            except Exception as e:
                if attempt == max_retries - 1:
                    self.logger.error(f"最终下载失败 {url}: {str(e)}")
                    return False
                time.sleep(5 * (attempt + 1))

    def _extract_with_7zip(self, archive_path, output_dir):
        """使用7-Zip解压文件"""
        try:
            cmd = [self.sevenzip_path, 'x', archive_path, f'-o{output_dir}', '-y', '-mcp=932']
            result = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                errors='replace',
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0,
                timeout=300
            )
            if result.returncode != 0:
                self.logger.error(f"7-Zip解压失败: {result.stderr}")
                return False
            return True
        except subprocess.TimeoutExpired:
            self.logger.error("解压操作超时")
            return False
        except Exception as e:
            self.logger.error(f"解压命令执行失败: {str(e)}")
            return False

    def _save_exe_file(self, exe_path):
        """保存无法解压的EXE文件（加锁避免线程重名冲突）"""
        try:
            with self._lock:
                base_name = os.path.basename(exe_path)
                dest_path = os.path.join(self.exe_storage, base_name)
                counter = 1
                while os.path.exists(dest_path):
                    name, ext = os.path.splitext(base_name)
                    dest_path = os.path.join(self.exe_storage, f"{name}_{counter}{ext}")
                    counter += 1
                shutil.move(exe_path, dest_path)
            self.logger.info(f"保存无法解压的EXE文件: {base_name}")
            return True
        except Exception as e:
            self.logger.error(f"保存EXE文件失败 {exe_path}: {str(e)}")
            return False

    def _read_full_text(self, filepath):
        """读取文本文件的完整内容（自动识别编码）"""
        try:
            with open(filepath, 'rb') as f:
                content = f.read()
            encoding = self._detect_file_encoding(content)
            return content.decode(encoding, errors='replace')
        except Exception as e:
            self.logger.warning(f"读取文本内容失败 {filepath}: {str(e)}")
            return ""

    def _process_archive(self, archive_path, folder_url, download_url, folder_num):
        """解压并读取压缩包内文本文件，返回待入库记录，不直接写数据库"""
        temp_dir = f"{archive_path}_extract"
        records = []
        stats = {'text_files_checked': 0, 'keyword_hits': 0, 'failed_archives': 0}
        try:
            os.makedirs(temp_dir, exist_ok=True)

            if not self._extract_with_7zip(archive_path, temp_dir):
                if archive_path.lower().endswith('.exe'):
                    stats['failed_archives'] += 1
                    ok = self._save_exe_file(archive_path)
                    return ok, records, stats
                return False, records, stats

            # 确认压缩包内是否有文本文件
            has_text_files = False
            for root, _, files in os.walk(temp_dir):
                for file in files:
                    if file.lower().endswith(self.allowed_text_extensions):
                        has_text_files = True
                        break
                if has_text_files:
                    break

            if not has_text_files:
                self.logger.info(f"压缩包内无文本文件，跳过检测: {os.path.basename(archive_path)}")
                return True, records, stats

            archive_name = os.path.basename(archive_path)
            for root, _, files in os.walk(temp_dir):
                for file in files:
                    file_path = os.path.join(root, file)
                    if file.lower().endswith(self.allowed_text_extensions):
                        stats['text_files_checked'] += 1
                        full_text = self._read_full_text(file_path)
                        # 记录内容 + 该编号对应的压缩包下载链接
                        records.append((str(folder_num), archive_name, download_url, file, full_text))

                        # 关键词检测（原有功能保留）
                        has_keyword, content_sample = self._check_keywords(file_path)
                        if has_keyword:
                            stats['keyword_hits'] += 1
                            self._log_keyword_match({
                                'folder_url': folder_url,
                                'filename': file,
                                'filepath': file_path
                            }, content_sample)
                            self.logger.info(f"文本文件关键词匹配: {file}")
                    try:
                        os.remove(file_path)
                    except Exception:
                        pass

            return True, records, stats
        except Exception as e:
            self.logger.error(f"处理压缩文件失败: {str(e)}")
            return False, records, stats
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
            if os.path.exists(archive_path):
                try:
                    os.remove(archive_path)
                except Exception:
                    pass

    def _process_folder(self, folder_num):
        """线程任务：处理单个文件夹，返回该序号的全部待入库记录和统计"""
        result = {
            'folder_num': folder_num,
            'records': [],
            'stats': {
                'total_processed': 0,
                'skipped_folders': 0,
                'skipped_files': 0,
                'text_files_checked': 0,
                'keyword_hits': 0,
                'failed_archives': 0
            }
        }
        stats = result['stats']
        folder_url = f"{self.base_url}{folder_num}/"
        folder_dir = os.path.join(self.temp_dir, str(folder_num))
        self.logger.info(f"=== 开始处理文件夹 {folder_num} ===")

        try:
            try:
                response = requests.get(folder_url, timeout=15)
                response.raise_for_status()
            except Exception as e:
                stats['skipped_folders'] += 1
                self.logger.warning(f"无法访问文件夹 {folder_num}: {str(e)}")
                return result

            file_pattern = re.compile(r'href="([^"]+\.(?:zip|lzh|exe))"', re.IGNORECASE)
            file_links = file_pattern.findall(response.text)
            file_links = [
                f for f in file_links
                if f.lower().endswith(self.allowed_archive_extensions + ('.exe',))
            ]

            if not file_links:
                stats['skipped_folders'] += 1
                self.logger.info(f"空文件夹或无目标文件: {folder_url}")
                return result

            os.makedirs(folder_dir, exist_ok=True)
            processed_files = 0
            for file in file_links[:self.max_files_per_folder]:
                try:
                    file_url = urljoin(folder_url, file)
                    save_path = os.path.join(folder_dir, os.path.basename(file))

                    self.logger.info(f"正在下载: {file}")
                    if not self._download_with_retry(file_url, save_path):
                        continue

                    low = save_path.lower()
                    if low.endswith(self.allowed_archive_extensions) or low.endswith('.exe'):
                        ok, records, sub_stats = self._process_archive(
                            save_path, folder_url, file_url, folder_num
                        )
                        result['records'].extend(records)
                        for k in ('text_files_checked', 'keyword_hits', 'failed_archives'):
                            stats[k] += sub_stats[k]
                        if ok:
                            processed_files += 1
                    else:
                        stats['skipped_files'] += 1
                        self.logger.warning(f"跳过非目标文件类型: {file}")
                        if os.path.exists(save_path):
                            os.remove(save_path)
                        continue

                    stats['total_processed'] += 1
                except Exception as e:
                    self.logger.error(f"处理文件 {file} 失败: {str(e)}")
                    continue

            self.logger.info(f"=== 文件夹 {folder_num} 处理完成 (处理了 {processed_files} 个文件) ===")
        except Exception as e:
            self.logger.error(f"处理文件夹 {folder_num} 失败: {str(e)}")
        finally:
            shutil.rmtree(folder_dir, ignore_errors=True)
        return result

    def _show_summary(self):
        """显示处理摘要"""
        scanned = self.end_num - self.start_num + 1 + len(self.extra_folders)
        summary = f"""
=== 处理摘要 ===
总处理时间: {time.strftime('%H:%M:%S', time.gmtime(time.time() - self.start_time))}
扫描文件夹数: {scanned}
下载线程数: {self.threads}
处理文件总数: {self.total_processed}
检查的文本文件数: {self.text_files_checked}
发现关键词匹配: {self.keyword_hits}
入库文本记录数: {self.db_records}
数据库路径: {self.db_path}
跳过文件夹数: {self.skipped_folders}
跳过文件数: {self.skipped_files}
无法解压保留的EXE文件: {self.failed_archives}
检测的文本文件类型: {', '.join(self.allowed_text_extensions)}
        """
        self.logger.info(summary)
        print(summary)

    def run(self):
        """主运行逻辑：6线程批量下载，主线程按序号顺序逐条入库"""
        try:
            self.start_time = time.time()
            self.logger.info("=== 开始处理 ===")
            print("\n正在处理文件，请稍候...\n")

            folders = list(range(self.start_num, self.end_num + 1)) + self.extra_folders
            total_batches = (len(folders) + self.batch_size - 1) // self.batch_size

            with ThreadPoolExecutor(max_workers=self.threads) as executor:
                for batch_index, start in enumerate(range(0, len(folders), self.batch_size), 1):
                    batch = folders[start:start + self.batch_size]
                    self.logger.info(f"=== 批次 {batch_index}/{total_batches} 开始 (序号 {batch[0]} - {batch[-1]}) ===")
                    # executor.map 按提交顺序产出结果，保证按编号顺序入库
                    for result in executor.map(self._process_folder, batch):
                        self._commit_result(result)
                    self.logger.info(f"=== 批次 {batch_index}/{total_batches} 完成，累计入库 {self.db_records} 条 ===")

            self._show_summary()
        except KeyboardInterrupt:
            self.logger.warning("用户中断操作")
            print("\n操作已被用户中断！")
        except Exception as e:
            error_msg = f"致命错误: {str(e)}\n{traceback.format_exc()}"
            self.logger.critical(error_msg)
            print(error_msg)
        finally:
            try:
                shutil.rmtree(self.temp_dir)
                self.logger.info("已清理临时目录")
            except Exception:
                pass

            try:
                if self.conn:
                    self.conn.close()
                    self.logger.info("数据库连接已关闭")
            except Exception:
                pass

            print(f"\n处理完成！关键词日志已保存到: {self.keyword_log}")
            print(f"数据库已保存到: {self.db_path} (表: {self.db_table}, 共 {self.db_records} 条记录)")
            if not _is_ci():
                input("按Enter键退出...")


if __name__ == "__main__":
    processor = UltimateFTPProcessor()
    processor.run()
