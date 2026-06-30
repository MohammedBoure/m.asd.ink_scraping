import cloudscraper
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
import time
import threading
import queue
import urllib3
import json
import os
import re
import itertools
import ssl
import base64
import random

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ssl_ctx = ssl.create_default_context()
ssl_ctx.check_hostname = False
ssl_ctx.verify_mode = ssl.CERT_NONE


class APIScraperV13:
    def __init__(self, base_url, json_filename="media_master.json"):
        self.base_url = base_url
        self.domain = urlparse(base_url).netloc

        self.visited_urls = set()
        self.urls_queue = queue.PriorityQueue()
        self.counter = itertools.count()

        self.json_filename = json_filename
        self.temp_filename = f"{json_filename}.tmp"

        self.data_lock = threading.Lock()
        self.set_lock = threading.Lock()
        self.tree_data = {}
        self.is_running = True

        if os.path.exists(json_filename):
            try:
                with open(json_filename, 'r', encoding='utf-8') as f:
                    self.tree_data = json.load(f)
                print(f"[*] تم تحميل {len(self.tree_data)} عنصر من الملف السابق")
            except Exception:
                pass

        self.base_headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36 Edg/149.0.0.0',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Connection': 'keep-alive',
        }

        self.scraper = cloudscraper.create_scraper(
            browser={'browser': 'chrome', 'platform': 'windows', 'mobile': False},
            ssl_context=ssl_ctx
        )
        self.scraper.verify = False

        print("[*] جلب الـ cookies...")
        try:
            self.scraper.get(base_url, headers=self.base_headers, timeout=20)
            print(f"[*] Cookies: {dict(self.scraper.cookies)}")
        except Exception as e:
            print(f"[!] خطأ cookies: {e}")

        self.add_to_queue({
            "url": base_url, "type": "discovery",
            "parent_title": None, "epi_num": None, "retries": 0
        })

    def add_to_queue(self, item):
        priorities = {"api_server_extract": 1, "watch_page": 2, "media_page": 3, "discovery": 4}
        p = priorities.get(item["type"], 5)
        self.urls_queue.put((p, next(self.counter), item))

    def is_internal(self, url):
        return urlparse(url).netloc == self.domain

    def extract_base_title(self, full_title):
        match = re.search(r'(.+?)\s+الحلقة\s+(\d+)', full_title)
        if match:
            return match.group(1).strip(), match.group(2).strip()
        return full_title.strip(), None

    def decode_data_link(self, data_link):
        if not data_link:
            return None
        m = re.search(r'(?:/play\.php\?url=|/play/\?id=)([A-Za-z0-9+/=_-]+)', data_link)
        if m:
            b64 = m.group(1).replace('-', '+').replace('_', '/')
            b64 += '=' * (-len(b64) % 4)
            try:
                return base64.b64decode(b64).decode('utf-8')
            except Exception:
                pass
        if data_link.startswith('http'):
            return data_link
        return urljoin(self.base_url, data_link)

    def get_csrf_token(self, html_text):
        matches = re.findall(r'["\']([a-f0-9]{32})["\']', html_text)
        if matches:
            return matches[0]
        m = re.search(r'(?:csrf|token|nonce)[^a-f0-9]*([a-f0-9]{16,})', html_text, re.IGNORECASE)
        return m.group(1) if m else ""

    def save_server(self, parent_title, epi_num, server_key, link):
        with self.data_lock:
            if parent_title not in self.tree_data:
                self.tree_data[parent_title] = {"type": "unknown", "episodes": {}}
            if epi_num:
                ep = self.tree_data[parent_title].setdefault("episodes", {}).setdefault(epi_num, {})
                ep.setdefault("servers", {})[server_key] = link
            else:
                self.tree_data[parent_title].setdefault("servers", {})[server_key] = link

    def live_saver_worker(self, interval=5):
        while self.is_running:
            time.sleep(interval)
            self._save_tree_to_disk()

    def _save_tree_to_disk(self):
        with self.data_lock:
            if not self.tree_data:
                return
            data_to_save = self.tree_data.copy()
        try:
            with open(self.temp_filename, 'w', encoding='utf-8') as f:
                json.dump(data_to_save, f, ensure_ascii=False, indent=4)
            os.replace(self.temp_filename, self.json_filename)
        except Exception as e:
            print(f"[!] خطأ حفظ: {e}")

    def process_url(self, item):
        url          = item['url']
        req_type     = item['type']
        parent_title = item['parent_title']
        epi_num      = item['epi_num']
        retries      = item.get('retries', 0)

        # ✅ تأخير عشوائي خفيف لتفادي الحظر
        time.sleep(random.uniform(0.3, 1.2))

        try:
            # ── API Server Extract ───────────────────────
            if req_type == "api_server_extract":
                payload    = item.get("payload")
                referer    = item.get("referer")
                server_key = item.get("server_key")

                api_headers = {
                    'User-Agent':       self.base_headers['User-Agent'],
                    'Accept':           'application/json, text/javascript, */*; q=0.01',
                    'Content-Type':     'application/x-www-form-urlencoded; charset=UTF-8',
                    'X-Requested-With': 'XMLHttpRequest',
                    'Origin':           f"https://{self.domain}",
                    'Referer':          referer,
                    'Sec-Fetch-Dest':   'empty',
                    'Sec-Fetch-Mode':   'cors',
                    'Sec-Fetch-Site':   'same-origin',
                }
                r = self.scraper.post(url, data=payload, headers=api_headers, timeout=20)
                if r.status_code == 200:
                    data = r.json()
                    if data.get("type") == "success" and data.get("server"):
                        self.save_server(parent_title, epi_num, server_key, data["server"])
                        print(f"[✓] API {server_key}: {data['server'][:50]}")
                    else:
                        print(f"[✗] {server_key}: {data.get('message','?')}")
                return

            # ── GET Request ──────────────────────────────
            response = self.scraper.get(url, headers=self.base_headers, timeout=35)
            if response.status_code != 200:
                raise Exception(f"HTTP {response.status_code}")

            html_text = response.text
            soup      = BeautifulSoup(response.content, 'html.parser')

            # ── Discovery ────────────────────────────────
            if req_type == "discovery":
                for block in soup.select('a.movie__block'):
                    link = block.get('href', '')
                    if not link.startswith('http'):
                        link = urljoin(self.base_url, link)
                    h3 = block.select_one('h3')
                    raw_title = h3.text.strip() if h3 else "Untitled"
                    base_title, extracted_epi = self.extract_base_title(raw_title)

                    with self.set_lock:
                        if link not in self.visited_urls:
                            self.visited_urls.add(link)
                            with self.data_lock:
                                if base_title not in self.tree_data:
                                    self.tree_data[base_title] = {
                                        "type": "series" if extracted_epi else "processing...",
                                        "url": link if not extracted_epi else None,
                                        "episodes": {}
                                    }
                            self.add_to_queue({
                                "url": link, "type": "media_page",
                                "parent_title": base_title,
                                "epi_num": extracted_epi, "retries": 0
                            })

                for a in soup.select('a[href]'):
                    nu = urljoin(self.base_url, a['href']).split('#')[0]
                    with self.set_lock:
                        if self.is_internal(nu) and nu not in self.visited_urls:
                            self.visited_urls.add(nu)
                            self.add_to_queue({
                                "url": nu, "type": "discovery",
                                "parent_title": None, "epi_num": None, "retries": 0
                            })

            # ── Media Page ───────────────────────────────
            elif req_type == "media_page" and parent_title:
                watch_btn    = soup.select_one('a.watch__btn[href]')
                download_btn = soup.select_one('a.download__btn[href]')
                epi_divs     = soup.select('div.epi__num')
                dl_link      = urljoin(self.base_url, download_btn['href']) if download_btn else None

                if epi_num:
                    with self.data_lock:
                        ep = self.tree_data[parent_title].setdefault("episodes", {}).setdefault(epi_num, {})
                        ep["url"] = url
                        if dl_link:
                            ep["download_url"] = dl_link

                if epi_divs:
                    with self.data_lock:
                        self.tree_data[parent_title]["type"] = "series"
                        if not self.tree_data[parent_title].get("url"):
                            self.tree_data[parent_title]["url"] = url
                    for div in epi_divs:
                        ap = div.find_parent('a')
                        if ap and ap.has_attr('href'):
                            ep_link = ap['href']
                            if not ep_link.startswith('http'):
                                ep_link = urljoin(self.base_url, ep_link)
                            b = div.select_one('b')
                            ep_num = b.text.strip() if b else "Unknown"
                            with self.set_lock:
                                if ep_link not in self.visited_urls:
                                    self.visited_urls.add(ep_link)
                                    self.add_to_queue({
                                        "url": ep_link, "type": "media_page",
                                        "parent_title": parent_title,
                                        "epi_num": ep_num, "retries": 0
                                    })

                if watch_btn:
                    wl = urljoin(self.base_url, watch_btn['href'])
                    with self.set_lock:
                        if wl not in self.visited_urls:
                            self.visited_urls.add(wl)
                            with self.data_lock:
                                if not epi_num:
                                    self.tree_data[parent_title]["type"] = "movie"
                                    if dl_link:
                                        self.tree_data[parent_title]["download_url"] = dl_link
                                    if not self.tree_data[parent_title].get("url"):
                                        self.tree_data[parent_title]["url"] = url
                            self.add_to_queue({
                                "url": wl, "type": "watch_page",
                                "parent_title": parent_title,
                                "epi_num": epi_num, "retries": 0
                            })

            # ── Watch Page ───────────────────────────────
            elif req_type == "watch_page" and parent_title:
                # ✅ الـ selector الصحيح
                server_items = soup.select('.servers__list li[data-post]')
                csrf_token   = self.get_csrf_token(html_text)
                api_endpoint = urljoin(self.base_url, "/get__watch__server/")

                print(f"[WATCH] {len(server_items)} سيرفر | {url[:50]}")

                for li in server_items:
                    span        = li.select_one('span')
                    server_name = span.text.strip() if span else "Server"
                    quality     = li.get('data-qu', '480')
                    post_id     = li.get('data-post', '')
                    server_id   = li.get('data-server', '')
                    data_link   = li.get('data-link', '')
                    server_key  = f"{server_name} - {quality}"

                    # ✅ فك تشفير data-link مباشرة
                    direct = self.decode_data_link(data_link)
                    if direct and direct.startswith('http'):
                        self.save_server(parent_title, epi_num, server_key, direct)
                        print(f"[✓] {server_key}: {direct[:50]}")
                    else:
                        # احتياطي: API
                        self.add_to_queue({
                            "url": api_endpoint, "type": "api_server_extract",
                            "payload": {
                                "post_id": post_id, "quality": quality,
                                "server": server_id, "csrf_token": csrf_token
                            },
                            "referer": url, "parent_title": parent_title,
                            "epi_num": epi_num, "server_key": server_key, "retries": 0
                        })

        except Exception as e:
            print(f"[ERR] {req_type} | {url[:50]} | {e}")
            if retries < 5:  # ✅ زيادة retries إلى 5
                item['retries'] = retries + 1
                # ✅ تأخير تصاعدي: 2s, 4s, 8s, 16s, 32s
                time.sleep(2 ** (retries + 1))
                self.add_to_queue(item)

    def scraper_worker(self):
        while True:
            _, _, item = self.urls_queue.get()
            try:
                self.process_url(item)
            finally:
                self.urls_queue.task_done()

    def run(self, num_threads=8):  # ✅ تقليل الخيوط لتفادي الحظر
        print(f"=== APIScraperV13 ===")
        print(f"[*] Target:  {self.base_url}")
        print(f"[*] Threads: {num_threads}")

        saver = threading.Thread(target=self.live_saver_worker)
        saver.daemon = True
        saver.start()

        for _ in range(num_threads):
            t = threading.Thread(target=self.scraper_worker)
            t.daemon = True
            t.start()

        self.urls_queue.join()
        self.is_running = False
        self._save_tree_to_disk()
        print(f"\n=== اكتمل! البيانات في {self.json_filename} ===")


if __name__ == "__main__":
    scraper = APIScraperV13("https://m.asd.ink/")
    scraper.run(num_threads=8)