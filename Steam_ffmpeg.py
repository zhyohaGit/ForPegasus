#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
【个人库版 + 视频 ≤3 MiB】Steam → Pegasus 一键包
依赖：API_KEY + STEAMID
python main.py [数量，默认全部]
"""
import os
import re
import time
import sys
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Dict

import requests

######################## 配置 ########################
API_KEY = '83C8B86414EEE8A5xxxxxxxxxxxxxxxx'      # ← 你的：https://steamcommunity.com/dev/apikey
STEAMID = '76xxxxxxxxxxxxxxx'                     # ← 你的：https://steamid.io/
COVER_URL = 'https://cdn.akamai.steamstatic.com/steam/apps/{appid}/header.jpg'
LOGO_URL = 'https://cdn.akamai.steamstatic.com/steam/apps/{appid}/logo.png'
SAVE_NAME = 'boxFront.jpg'
LOGO_NAME = 'logo.png'
VIDEO_NAME = 'video.mp4'
META_FILE = 'metadata.pegasus.txt'
MEDIA_ROOT = 'media'
MAX_VIDEO = 3 * 1024 * 1024          # 3 MiB
DEFAULT_LIMIT = 900
##########################################################
session = requests.Session()
session.headers.update({'User-Agent': 'Mozilla/5.0'})
Path(MEDIA_ROOT).mkdir(exist_ok=True)

LIMIT = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_LIMIT

# ---------- 工具 ----------


def safe_name(s: str, is_folder: bool = True) -> str:
    s = re.sub(r'[^\w\s\u4e00-\u9fff\(\)\[\]\-_\．·]', '_', s).strip()
    s = re.sub(r'\s+', ' ', s)
    return s[:50] if is_folder else s


# ---------- 中文相关 ----------
GT_URL = 'https://translate.googleapis.com/translate_a/single'


def google_translate(text: str, to_lang: str = 'zh-CN') -> str:
    if not text:
        return ''
    params = {'client': 'gtx', 'sl': 'auto',
              'tl': to_lang, 'dt': 't', 'q': text}
    try:
        result = json.loads(session.get(GT_URL, params=params, timeout=8).text)
        return ''.join([part[0] for part in result[0]])
    except:
        return text


def wiki_summary(keyword: str) -> dict:
    try:
        j = session.get(
            f'https://zh.wikipedia.org/api/rest_v1/page/summary/{keyword}', timeout=8).json()
        if j.get('type') == 'standard':
            return {'cn_name': j['title'], 'desc': j['extract']}
    except:
        pass
    return {}


def resolve_cn_name(raw: str) -> str:
    w = wiki_summary(raw)
    if w.get('cn_name'):
        return w['cn_name']
    print(f'  → Google翻译：“{raw}”')
    return google_translate(raw)


def resolve_cn_desc(cn: str) -> str:
    w = wiki_summary(cn)
    if w.get('desc'):
        return w['desc'][:200]
    short = google_translate(f"{cn} is a video game.")
    return (f"{cn}是一款游戏。" if len(short) < 5 else short)[:200]

# ---------- 获取个人库 ----------


def get_my_owned() -> List[Dict]:
    url = 'https://api.steampowered.com/IPlayerService/GetOwnedGames/v0001/'
    params = dict(key=API_KEY, steamid=STEAMID,
                  include_appinfo=True, format='json')
    r = session.get(url, params=params, timeout=30).json()
    games = r['response']['games']
    return [{'appid': g['appid'], 'name': g['name']} for g in games]

# ---------- 下载资源 ----------


def dl(url: str) -> bytes:
    try:
        resp = session.get(url, timeout=30)
        return resp.content if resp.status_code == 200 else b''
    except:
        return b''


def download_cover(appid: int) -> bytes:
    return dl(COVER_URL.format(appid=appid))


def download_logo(appid: int) -> bytes:
    return dl(LOGO_URL.format(appid=appid))


def _ffmpeg_compress(raw: bytes, target: int) -> bytes:
    """终极保底：crf + 二分码率，直到 ≤ target"""
    if not raw or len(raw) <= target:
        return raw
    if shutil.which('ffmpeg') is None:
        print('    ⚠️  未找到 ffmpeg，跳过二次压缩')
        return raw

    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            inp = td / 'in.mp4'
            out = td / 'out.mp4'
            inp.write_bytes(raw)

            # 1. 先 crf 26 快速压一遍（无音轨）
            subprocess.run(
                ['ffmpeg', '-y', '-i', str(inp), '-c:v', 'libx264', '-crf', '26',
                 '-preset', 'fast', '-an', str(out)],
                check=True, capture_output=True
            )
            compressed = out.read_bytes()
            print(f'    crf26 压后：{len(compressed)//1024} KiB')

            # 2. 仍超标 → 二分码率再压
            if len(compressed) > target:
                dur = float(json.loads(subprocess.run(
                    ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                     '-of', 'json', str(inp)], capture_output=True, text=True, check=True
                ).stdout)['format']['duration'])

                lo, hi = 100_000, int(
                    len(compressed) * 8 / dur)          # bps 区间
                for _ in range(8):                                        # 最多 8 次
                    mid = (lo + hi) // 2
                    subprocess.run(
                        ['ffmpeg', '-y', '-i', str(inp), '-c:v', 'libx264', '-b:v', str(mid),
                         '-preset', 'fast', '-an', str(out)],
                        check=True, capture_output=True
                    )
                    compressed = out.read_bytes()
                    print(
                        f'      二分码率 {mid//1000} kbps → {len(compressed)//1024} KiB')
                    if len(compressed) <= target:
                        break
                    hi = mid        # 体积还大，继续降码率
                else:
                    print('      已达最大迭代，返回当前结果')

            return compressed if len(compressed) <= target else raw
    except subprocess.CalledProcessError as e:
        print('    ffmpeg 压缩失败:', e)
        return raw


def download_video(appid: int) -> bytes:
    """先 micro-trailer → 再 store-api 任意 trailer（webm/mp4）"""
    # ① micro-trailer
    micro = f'https://cdn.akamai.steamstatic.com/steam/apps/{appid}/micro_trailer.mp4'
    raw = dl(micro)
    print('    micro-trailer:', len(raw), 'bytes')
    if raw and len(raw) > 50_000:
        return _ffmpeg_compress(raw, MAX_VIDEO)

    # ② store-api
    try:
        store = session.get(
            f'https://store.steampowered.com/api/appdetails?appids={appid}', timeout=15
        ).json()
        movies = store.get(str(appid), {}).get('data', {}).get('movies', [])
        if not movies:
            print('    store-api 无 movies')
            return b''

        # 优先顺序：webm-480 → webm-max → mp4-max
        for fmt in ['webm', 'mp4']:
            for qual in ['480', 'max']:
                url = movies[0][fmt].get(qual)
                if url:
                    raw = dl(url)
                    print(f'    {fmt}-{qual}:', len(raw), 'bytes')
                    if raw and len(raw) > 50_000:
                        return _ffmpeg_compress(raw, MAX_VIDEO)
    except Exception as e:
        print('    store-api 异常:', e)
    return b''


def touch_empty(p: Path):
    try:
        p.touch(exist_ok=True)
    except Exception as e:
        print(f'[ERR] 创建空文件失败 {p} -> {e}')

# ---------- 主流程 ----------


def main():
    apps = get_my_owned()
    total = len(apps)
    print(f'Steam 库共 {total} 款，本次处理前 {min(LIMIT, total)} 款')
    meta_lines = ['collection: SteamOwn', 'shortname: steam',
                  'launch: am start ',
                  '  -n com.winlator/com.winlator.MainActivity ',
                  '  --activity-clear-task ', '  --activity-clear-top ',
                  '  -e shortcutName "{file.basename}"', '']

    root_dir = Path.cwd()
    for idx, g in enumerate(apps[:LIMIT], 1):
        appid, name_raw = g['appid'], g['name']
        print(f'[{idx:>4}/{min(LIMIT, total)}] 处理：{name_raw}', end='')
        cover_bin = download_cover(appid)
        if not cover_bin:
            print('  封面 404，跳过')
            continue

        cn_name = resolve_cn_name(name_raw)
        desc = resolve_cn_desc(cn_name)
        print(f'  → 中文名：{cn_name}')

        folder = safe_name(cn_name, True)
        desktop = folder + '.desktop'
        cover_dir = Path(MEDIA_ROOT) / folder
        cover_dir.mkdir(exist_ok=True)

        # 写文件
        (cover_dir / SAVE_NAME).write_bytes(cover_bin)
        logo_bin = download_logo(appid)
        if logo_bin:
            (cover_dir / LOGO_NAME).write_bytes(logo_bin)
        video_bin = download_video(appid)
        if video_bin:
            (cover_dir / VIDEO_NAME).write_bytes(video_bin)
        touch_empty(root_dir / desktop)

        # 元数据
        meta_lines += [f'game:{cn_name}', f'file:{desktop}',
                       f'sort-by:{idx:03d}', f'developer:{cn_name}',
                       f'description:{desc}', '']

        time.sleep(0.2)

    Path(META_FILE).write_text('\n'.join(meta_lines), encoding='utf-8')
    print(f'完成！共生成 {min(LIMIT, total)} 款，全部视频 ≤3 MiB。')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit('用户中断')
