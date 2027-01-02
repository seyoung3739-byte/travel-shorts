"""
숙소 작업실 — 내 PC에서 실행하는 작업 도구 (http://localhost:8790)

  1. 숙소 찾기: 인스타 해시태그 인기/최신 게시물 검색 (좋아요·댓글 순 정렬)
  2. 링크 넣기 → 가져오기: 캐러셀 모든 장 / 릴스 영상 장면 캡처
     처음 보는 계정은 '사용 허락 받음' 체크가 있어야 가져온다 (허락기록.json 에 기록)
  3. 글자 지우기: 글자 위치만 마스크로 GPT 이미지 편집에 넘기고,
     결과는 글자 자리만 원본에 합성한다 (나머지 픽셀은 원본 그대로)

키는 %LOCALAPPDATA%\\travel-shorts\\keys.env 에만 저장한다 (GitHub/OneDrive 에 올라가지 않음).
"""
import base64
import contextlib
import msvcrt
import subprocess
import io
import itertools
import json
import os
import re
import sys
import tempfile
import threading
import time
import shutil
import traceback
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import remove_text as rt  # noqa: E402

ROOT = rt.ROOT
HOME = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'travel-shorts'
KEYS = HOME / 'keys.env'
WORK = ROOT / '작업실'
PERMIT = WORK / '허락기록.json'
GRAPH = 'https://graph.facebook.com/v21.0'
PORT = int(os.environ.get('STUDIO_PORT', '8790'))
SHORT = re.compile(r'instagram\.com/(?:[\w.]+/)?(p|reel|reels|tv)/([\w-]+)')


# ---------------- 설정 / 키 ----------------
def keys():
    out = {}
    if KEYS.exists():
        for line in KEYS.read_text(encoding='utf8').splitlines():
            if '=' in line and not line.strip().startswith('#'):
                k, v = line.split('=', 1)
                out[k.strip()] = v.strip().strip('"')
    return out


def config():
    return json.loads((ROOT / 'config.json').read_text(encoding='utf8'))


def permits():
    if PERMIT.exists():
        return json.loads(PERMIT.read_text(encoding='utf8'))
    # 처음엔 config.json 의 허락 계정으로 시작
    return {a.lower(): {'account': a, 'date': '기존 등록', 'note': 'config.json'} for a in config().get('textRemovalAccounts', [])}


def save_permits(p):
    WORK.mkdir(parents=True, exist_ok=True)
    PERMIT.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding='utf8')


SETTINGS = WORK / '설정.json'


def settings():
    if SETTINGS.exists():
        return json.loads(SETTINGS.read_text(encoding='utf8'))
    return {'permitAll': True, 'since': datetime.now().strftime('%Y-%m-%d %H:%M')}   # 사용자 요청(2026-12-11): 허락 체크 생략


DEFAULT_EXCLUDE = ['travel___note']   # 사용자 요청(2026-12-12): 숙소 모을 때 빼는 계정


def excluded():
    return {a.strip().lstrip('@').lower() for a in settings().get('exclude', DEFAULT_EXCLUDE) if a.strip()}


def save_settings(d):
    WORK.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding='utf8')


# ---------------- 인스타 ----------------
def ig_get(path, params):
    k = keys()
    if not k.get('IG_ACCESS_TOKEN') or not k.get('IG_USER_ID'):
        raise RuntimeError('인스타 토큰이 없어요. keys.env 에 IG_USER_ID 와 IG_ACCESS_TOKEN 을 넣어주세요.')
    q = urllib.parse.urlencode({**params, 'access_token': k['IG_ACCESS_TOKEN']})
    try:
        with urllib.request.urlopen(f'{GRAPH}/{path}?{q}', timeout=40) as r:
            return json.loads(r.read().decode('utf8'))
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode('utf8')).get('error', {})
        except Exception:
            err = {}
        msg = err.get('message', str(e))
        if err.get('code') == 190:
            msg = '인스타 토큰이 만료됐어요. 새 토큰을 받아 keys.env 와 GitHub 을 바꿔주세요.'
        elif err.get('code') in (4, 17, 32, 613):
            msg = '인스타 요청 한도에 걸렸어요. 1시간쯤 뒤에 다시 해주세요.'
        raise RuntimeError(msg) from None


SEARCH_CACHE = {}   # shortcode → 게시물 정보 (검색 결과에서 이미지 주소 재사용)
HASHTAG_IDS = {}


def media_info(m, author=None):
    sc = SHORT.search(m.get('permalink', ''))
    if not sc:
        return None
    children = (m.get('children') or {}).get('data') or []
    images = [c.get('media_url') for c in children if c.get('media_type') != 'VIDEO' and c.get('media_url')]
    videos = [c.get('media_url') for c in children if c.get('media_type') == 'VIDEO' and c.get('media_url')]
    if not children:
        if m.get('media_type') == 'VIDEO':
            if m.get('media_url'):
                videos.append(m['media_url'])
            if m.get('thumbnail_url'):
                images.append(m['thumbnail_url'])
        elif m.get('media_url'):
            images.append(m['media_url'])
    is_reel = m.get('media_product_type') == 'REELS' or sc.group(1) != 'p'
    return {
        'code': sc.group(2), 'kind': 'reel' if is_reel else 'p',
        'type': '릴스' if is_reel else ('캐러셀' if m.get('media_type') == 'CAROUSEL_ALBUM' else '사진'),
        'url': f"https://www.instagram.com/{'reel' if is_reel else 'p'}/{sc.group(2)}/",
        'caption': (m.get('caption') or '')[:2000], 'likes': m.get('like_count'), 'comments': m.get('comments_count'),
        'date': m.get('timestamp'), 'images': images, 'videos': videos, 'author': author,
    }


def search(tag):
    tag = tag.strip().lstrip('#')
    uid = keys().get('IG_USER_ID')
    if tag not in HASHTAG_IDS:
        r = ig_get('ig_hashtag_search', {'user_id': uid, 'q': tag})
        if not r.get('data'):
            raise RuntimeError(f'#{tag} 해시태그를 찾지 못했어요.')
        HASHTAG_IDS[tag] = r['data'][0]['id']
    fields = 'id,media_type,media_product_type,permalink,caption,timestamp,like_count,comments_count,media_url,children{media_type,media_url}'
    out, seen = [], set()
    for edge in ('top_media', 'recent_media'):
        data = None
        for limit in (50, 25, 10):
            try:
                data = ig_get(f'{HASHTAG_IDS[tag]}/{edge}', {'user_id': uid, 'fields': fields, 'limit': limit}).get('data', [])
                break
            except RuntimeError as e:
                if limit == 10 or 'reduce' not in str(e):
                    raise
        for m in data or []:
            info = media_info(m)
            if not info or info['code'] in seen or info['type'] == '사진':
                continue
            seen.add(info['code'])
            info['popular'] = edge == 'top_media'
            SEARCH_CACHE[info['code']] = info
            out.append(info)
    return out


AUTHOR_CACHE = {}


def lookup_author(code):
    """게시물 공개 미리보기(링크 미리보기용 페이지)에서 계정 아이디를 읽는다."""
    if code in AUTHOR_CACHE:
        return AUTHOR_CACHE[code]
    pats = (r'og:url" content="https://www\.instagram\.com/([\w.]+)/(?:p|reel)/',
            r'class="UsernameText"[^>]*>([\w.]+)<',
            r'content="[^"]*? - ([\w.]+) - [^"]*"')
    for path in (f'p/{code}/', f'p/{code}/embed/captioned/', f'reel/{code}/'):
        try:
            req = urllib.request.Request('https://www.instagram.com/' + path, headers={'User-Agent': 'facebookexternalhit/1.1'})
            with urllib.request.urlopen(req, timeout=20) as r:
                html = r.read().decode('utf8', 'ignore')
        except Exception:
            continue
        for p in pats:
            m = re.search(p, html)
            if m and m.group(1).lower() not in ('p', 'reel', 'reels', 'explore', 'accounts'):
                AUTHOR_CACHE[code] = m.group(1)
                return m.group(1)
    return ''


def find_in_account(username, code):
    """business_discovery 로 해당 계정의 최근 게시물에서 shortcode 를 찾는다 (최대 100개)."""
    uid = keys().get('IG_USER_ID')
    fields = 'id,media_type,media_product_type,permalink,caption,timestamp,like_count,comments_count,media_url,thumbnail_url,children{media_type,media_url,thumbnail_url}'
    after = None
    for _ in range(4):
        page = f'.after({after})' if after else ''
        r = ig_get(uid, {'fields': f'business_discovery.username({username}){{username,media{page}.limit(25){{{fields}}}}}'})
        media = r.get('business_discovery', {}).get('media', {})
        for m in media.get('data', []):
            if code in (m.get('permalink') or ''):
                return media_info(m, '@' + username)
        after = media.get('paging', {}).get('cursors', {}).get('after')
        if not after:
            break
    return None


def ytdlp_info(post_url, code, kind):
    """API 로 못 찾은 게시물: yt-dlp 로 글·사진(각 장 대표 이미지)을 가져온다."""
    try:
        import yt_dlp
    except ImportError:
        return None
    try:
        with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'noprogress': True, 'socket_timeout': 30,
                               'ignore_no_formats_error': True}) as y:   # 사진만 있는 게시물도 정보는 받기
            info = y.extract_info(post_url, download=False)
    except Exception as e:
        print('yt-dlp 정보 가져오기 실패:', e)
        return None
    ents = [e for e in (info.get('entries') or [info]) if e]
    def best_thumb(e):
        if e.get('thumbnail'):          # 잘리지 않은 원본 크기
            return e['thumbnail']
        th = [t for t in (e.get('thumbnails') or []) if t.get('url')]
        th.sort(key=lambda t: (t.get('width') or 0) * (t.get('height') or 0))
        return th[-1]['url'] if th else e.get('thumbnail')
    images = [u for u in (best_thumb(e) for e in ents) if u]
    is_reel = kind != 'p' or (len(ents) == 1 and ents[0].get('vcodec') not in (None, 'none'))

    def video_url(e):   # 캐러셀 안의 영상 한 장 → 바로 받을 수 있는 mp4 주소
        fs = [f for f in (e.get('formats') or []) if f.get('url') and f.get('vcodec') != 'none'
              and (f.get('ext') == 'mp4' or (f.get('vcodec') or '').startswith(('avc', 'h264')))]
        if not fs:
            return None
        return max(fs, key=lambda f: ((f.get('height') or 0) * (f.get('width') or 0), f.get('tbr') or 0, fs.index(f)))['url']
    videos = [] if is_reel else [u for u in (video_url(e) for e in ents) if u]
    ts = info.get('timestamp') or (ents[0].get('timestamp') if ents else None)
    return {
        'code': code, 'kind': 'reel' if is_reel else 'p',
        'type': '릴스' if is_reel else ('캐러셀' if len(ents) > 1 else '사진'),
        'url': f"https://www.instagram.com/{'reel' if is_reel else 'p'}/{code}/",
        'caption': (info.get('description') or (ents[0].get('description') if ents else '') or '')[:2000],
        'likes': info.get('like_count'), 'comments': info.get('comment_count'),
        'date': datetime.fromtimestamp(ts).isoformat() if ts else None,
        'images': images[:1] if is_reel else images, 'videos': videos,
        'author': ('@' + info['channel']) if re.fullmatch(r'[\w.]+', info.get('channel') or '') else None,
    }


INFO_CACHE = {}


def post_info(url):
    """모아온 링크 하나의 좋아요·댓글·썸네일·글 (순위 매기기용, 사진은 받지 않음)."""
    sc = SHORT.search(url or '')
    if not sc:
        raise RuntimeError('인스타 링크가 아니에요.')
    code = sc.group(2)
    if code in INFO_CACHE:
        return INFO_CACHE[code]
    info = SEARCH_CACHE.get(code) or ytdlp_info(f'https://www.instagram.com/{sc.group(1)}/{code}/', code, sc.group(1))
    if not info:
        out = {'code': code, 'url': f'https://www.instagram.com/{sc.group(1)}/{code}/', 'error': True}
    else:
        out = {k: info.get(k) for k in ('code', 'kind', 'type', 'url', 'likes', 'comments', 'date', 'author')}
        out['caption'] = (info.get('caption') or '')[:300]
        out['images'] = (info.get('images') or [])[:1]
        if (out.get('author') or '').lstrip('@').lower() in excluded():
            out['excluded'] = True
    INFO_CACHE[code] = out
    return out


# ---------------- 이미지 ----------------
def download_bytes(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def frames_from_file(path, n=6):
    """영상에서 장면을 많이 훑어본 뒤 예쁜 장면 n 개를 고른다 (선명·밝기·색감, 비슷한 장면·흔들린 장면은 뺌)."""
    cap = cv2.VideoCapture(str(path))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    K = max(20, n * 4)
    targets = {int(total * (0.03 + 0.94 * (i + 0.5) / K)): i for i in range(K)}
    cands, f = [], -1
    while targets and f < max(targets):          # 앞에서부터 한 번만 읽기 (건너뛰기보다 훨씬 빠름)
        if not cap.grab():
            break
        f += 1
        if f not in targets:
            continue
        i = targets[f]
        ok, fr = cap.retrieve()
        if not ok:
            continue
        sm = cv2.resize(fr, (192, int(192 * fr.shape[0] / fr.shape[1])))
        g = cv2.cvtColor(sm, cv2.COLOR_BGR2GRAY)
        sharp = cv2.Laplacian(g, cv2.CV_64F).var()
        b, gg, r = [c.astype(np.float32) for c in cv2.split(sm)]
        rg, yb = r - gg, 0.5 * (r + gg) - b
        color = np.sqrt(rg.std() ** 2 + yb.std() ** 2) + 0.3 * np.sqrt(rg.mean() ** 2 + yb.mean() ** 2)
        light = g.mean()
        expo = -abs(light - 125) / 40.0                      # 너무 어둡거나 하얗게 날아간 장면은 감점
        hist = cv2.calcHist([cv2.cvtColor(sm, cv2.COLOR_BGR2HSV)], [0, 1], None, [24, 16], [0, 180, 0, 256])
        cv2.normalize(hist, hist)
        cands.append({'i': i, 'fr': fr, 'sharp': np.log1p(sharp), 'color': color, 'expo': expo, 'hist': hist})
    cap.release()
    if not cands:
        return []
    z = lambda k: (lambda v: (v - v.mean()) / (v.std() + 1e-6))(np.array([c[k] for c in cands], np.float32))
    score = z('sharp') + 0.7 * z('color') + 0.8 * np.array([c['expo'] for c in cands])
    pick = []
    gap = max(1, K // (n * 3))
    for k in np.argsort(-score):
        c = cands[k]
        if any(abs(c['i'] - p['i']) < gap or cv2.compareHist(c['hist'], p['hist'], cv2.HISTCMP_CORREL) > 0.93 for p in pick):
            continue
        pick.append(c)
        if len(pick) >= n:
            break
    return [c['fr'] for c in sorted(pick, key=lambda c: c['i'])]


def frames_even(path, n=7):
    """영상 파일에서 처음~끝을 고르게 n 장면 캡처."""
    cap = cv2.VideoCapture(str(path))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    frames = []
    for i in range(n):
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(total * (0.04 + 0.92 * (i + 0.5) / n)))
        ok, fr = cap.read()
        if ok:
            frames.append(fr)
    cap.release()
    return frames


def video_frames(url, n=6):
    """릴스 영상 주소를 받아 장면 캡처."""
    with tempfile.NamedTemporaryFile(suffix='.mp4', delete=False) as f:
        f.write(download_bytes(url))
        path = f.name
    try:
        return frames_from_file(path, n)
    finally:
        os.unlink(path)


def ytdlp_frames(post_url, n=6):
    """인스타가 API 로 영상을 주지 않는 릴스: yt-dlp 로 받아서 장면 캡처."""
    try:
        import yt_dlp
    except ImportError:
        raise RuntimeError('yt-dlp 가 설치돼 있지 않아요.') from None
    with tempfile.TemporaryDirectory() as d:
        opts = {'quiet': True, 'no_warnings': True, 'noprogress': True, 'noplaylist': True, 'format': 'best[ext=mp4]/best',
                'outtmpl': os.path.join(d, 'v.%(ext)s'), 'socket_timeout': 30}
        with yt_dlp.YoutubeDL(opts) as y:
            y.download([post_url])
        files = [os.path.join(d, x) for x in os.listdir(d)]
        if not files:
            raise RuntimeError('영상을 받지 못했어요.')
        return frames_from_file(max(files, key=os.path.getsize), n)


def save_img(path, img):
    rt.imwrite(path, img)
    return '/files/' + path.relative_to(WORK).as_posix()


GEN_SIZES = {1.0: (1024, 1024), 2 / 3: (1024, 1536), 1.5: (1536, 1024)}
GPT_MODELS = ['gpt-image-2', 'gpt-image-1-mini', 'gpt-image-1.5', 'gpt-image-1']   # 싼 것부터, 없어진 모델은 건너뜀
_GPT_OK = []


def _gpt_call(api_key, fields, image_png, mask_png):
    boundary = uuid.uuid4().hex
    body = io.BytesIO()
    for name, val in fields.items():
        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{val}\r\n'.encode())
    for name, data in (('image', image_png), ('mask', mask_png)):
        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{name}.png"\r\nContent-Type: image/png\r\n\r\n'.encode())
        body.write(data)
        body.write(b'\r\n')
    body.write(f'--{boundary}--\r\n'.encode())
    req = urllib.request.Request('https://api.openai.com/v1/images/edits', data=body.getvalue(), method='POST',
                                 headers={'Authorization': f'Bearer {api_key}', 'Content-Type': f'multipart/form-data; boundary={boundary}'})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read().decode('utf8')), None
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode('utf8')).get('error', {})
        except Exception:
            err = {'message': str(e)}
        return None, err


def gpt_edit(img, mask, retouch=False):
    """글자 자리(mask)만 GPT 로 지우고, 그 자리만 원본에 합성. 기본: 가장 싼 모델 + 낮은 품질."""
    k = keys()
    api_key = k.get('OPENAI_API_KEY')
    if not api_key:
        raise RuntimeError('OpenAI 키가 없어요. keys.env 에 OPENAI_API_KEY 를 넣어주세요.')
    quality = k.get('OPENAI_IMAGE_QUALITY', 'low')
    models = [k['OPENAI_IMAGE_MODEL']] if k.get('OPENAI_IMAGE_MODEL') else (_GPT_OK[:1] or GPT_MODELS)
    pimg, pmask, (top, left, h, w) = pad_for_gen(img, mask)
    ratio = min(GEN_SIZES, key=lambda r: abs(np.log((pimg.shape[1] / pimg.shape[0]) / r)))
    gw, gh = GEN_SIZES[ratio]
    small = cv2.resize(pimg, (gw, gh), interpolation=cv2.INTER_AREA)
    smask = cv2.resize(pmask, (gw, gh), interpolation=cv2.INTER_NEAREST)
    rgba = np.dstack([cv2.cvtColor(small, cv2.COLOR_BGR2RGB), np.full((gh, gw), 255, np.uint8)])
    m = rgba.copy()
    m[..., 3] = 0 if retouch else np.where(smask > 0, 0, 255).astype(np.uint8)
    png = lambda a: cv2.imencode('.png', cv2.cvtColor(a, cv2.COLOR_RGBA2BGRA))[1].tobytes()
    prompt = ('Remove every piece of overlaid text, captions, subtitles, watermarks and logos in the masked areas. '
              'Fill them with the natural background so it looks like the original photo without any text. '
              'Do not change anything else: same composition, colors, lighting, objects and details.')
    if retouch:
        prompt = ('Remove all overlaid text, captions, subtitles, watermarks and logos. Then apply only a very light photo '
                  'correction like a gentle filter (slightly brighter, a touch more color); it must look almost identical to the original. Keep the same place, framing, '
                  'objects and layout; do not add or remove objects.')
    last = None
    for model in models:
        fields = {'model': model, 'prompt': prompt, 'n': '1', 'size': f'{gw}x{gh}', 'quality': quality}
        res, err = _gpt_call(api_key, fields, png(rgba), png(m))
        if res:
            if model not in _GPT_OK:
                _GPT_OK.insert(0, model)
            break
        last = err.get('message', '')
        low = (last + ' ' + str(err.get('code', ''))).lower()
        if any(x in low for x in ('model', 'not found', 'does not exist', 'deprecated', 'not supported', 'invalid value')) \
                and 'billing' not in low and 'quota' not in low:
            continue   # 그 모델이 없거나 안 맞음 → 다음 모델
        break
    else:
        res = None
    if not res:
        low = (last or '').lower()
        if 'quota' in low or 'billing' in low or 'credit' in low:
            raise RuntimeError('GPT 크레딧이 부족해요. platform.openai.com → Billing 에서 충전해 주세요.')
        if 'verif' in low:
            raise RuntimeError('OpenAI 조직 인증이 필요해요. platform.openai.com → Organization → Verify 를 해주세요.')
        raise RuntimeError(f'GPT 오류: {last}')
    out = cv2.imdecode(np.frombuffer(base64.b64decode(res['data'][0]['b64_json']), np.uint8), cv2.IMREAD_COLOR)
    out = cv2.resize(out, (pimg.shape[1], pimg.shape[0]), interpolation=cv2.INTER_CUBIC)[top:top + h, left:left + w]
    return out if retouch else merge_in_mask(img, out, mask)


# ---------------- ChatGPT 구독(Codex) 으로 지우기 ----------------
_CODEX = []


def codex_exe():
    """codex CLI 위치: PATH → Codex 앱(스토어) 안의 codex.exe."""
    if _CODEX:
        return _CODEX[0]
    import shutil
    npm = os.path.join(os.environ.get('APPDATA', ''), 'npm', 'codex.cmd')   # npm 으로 깐 최신 Codex
    found = npm if os.path.exists(npm) else shutil.which('codex')
    if not found:
        try:
            r = subprocess.run(['powershell', '-NoProfile', '-Command', '(Get-AppxPackage OpenAI.Codex).InstallLocation'],
                               capture_output=True, text=True, timeout=30)
            loc = (r.stdout or '').strip().splitlines()
            cand = os.path.join(loc[-1].strip(), 'app', 'resources', 'codex.exe') if loc else ''
            if cand and os.path.exists(cand):
                found = cand
        except Exception:
            pass
    if found:
        _CODEX.append(found)
    return found


def codex_env():
    """codex.cmd 는 node 가 필요 — node·npm 폴더를 PATH 에 보탠다."""
    env = dict(os.environ)
    extra = [os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'), 'nodejs'),
             os.path.join(os.environ.get('APPDATA', ''), 'npm')]
    env['PATH'] = os.pathsep.join(extra + [env.get('PATH', '')])
    return env


@contextlib.contextmanager
def codex_turn():
    """ChatGPT(Codex) 사진 만들기는 컴퓨터 전체에서 한 번에 하나만.
    숙소딸깍·야식이 레시피가 같은 파일로 차례를 정해요 (동시에 하면 멈추거나 10분 넘게 걸림)."""
    path = os.path.join(os.environ.get('LOCALAPPDATA') or tempfile.gettempdir(), 'codex-image-turn.lock')
    f = open(path, 'a+b')
    waited = False
    try:
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if not waited:
                    print('⏳ 다른 작업이 ChatGPT 로 사진을 만드는 중 → 끝나면 이어서 해요', flush=True)
                    waited = True
                time.sleep(2)
        yield
    finally:
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        f.close()


def run_codex(cmd, timeout=300, **kw):
    """Codex 실행. 시간이 넘으면 Codex 까지 통째로 끈다 (안 그러면 뒤에서 계속 돌아 다음 작업이 느려짐)."""
    kw.pop('capture_output', None)
    turn = codex_turn() if 'image_generation' in cmd else contextlib.nullcontext()   # 사진 만들기만 줄 서기
    with turn:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            subprocess.run(['taskkill', '/PID', str(p.pid), '/T', '/F'], capture_output=True)
            p.communicate()
            raise
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def codex_logged_in():
    exe = codex_exe()
    if not exe:
        return False
    try:
        r = subprocess.run([exe, 'login', 'status'], capture_output=True, text=True, timeout=20, encoding='utf8', errors='ignore', env=codex_env())
        return 'logged in' in (r.stdout + r.stderr).lower() and 'not logged in' not in (r.stdout + r.stderr).lower()
    except Exception:
        return False


def pad_for_gen(img, mask):
    """생성 모델이 쓰는 비율(1:1, 2:3, 3:2)에 맞게 여백을 붙여 찌그러짐을 막는다."""
    h, w = img.shape[:2]
    target = min((1.0, 2 / 3, 1.5), key=lambda r: abs(np.log((w / h) / r)))
    if w / h > target:
        nh, nw = int(round(w / target)), w
    else:
        nh, nw = h, int(round(h * target))
    top, left = (nh - h) // 2, (nw - w) // 2
    pad = lambda a: cv2.copyMakeBorder(a, top, nh - h - top, left, nw - w - left, cv2.BORDER_REPLICATE)
    pm = cv2.copyMakeBorder(mask, top, nh - h - top, left, nw - w - left, cv2.BORDER_CONSTANT, value=0)
    return pad(img), pm, (top, left, h, w)


def halo_mask(img, mask):
    """글자만이 아니라 자막의 빛 번짐·그림자·바탕 상자까지 지울 범위에 넣는다."""
    if mask is None:
        return None
    h, w = mask.shape
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.int16)
    out = mask.copy()
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    for i in range(1, n):
        x, y, bw, bh, _ = stats[i]
        th = max(8, bh)
        px, py = int(th * 1.0), int(th * 0.9)
        x0, y0, x1, y1 = max(0, x - px), max(0, y - py), min(w, x + bw + px), min(h, y + bh + py)
        win, mwin = lab[y0:y1, x0:x1], mask[y0:y1, x0:x1]
        ring = np.concatenate([win[0], win[-1], win[:, 0], win[:, -1]])
        bg = np.median(ring, 0)
        cand = (np.abs(win - bg).max(-1) > 18).astype(np.uint8)   # 배경과 색이 다른 곳 (번짐·상자)
        cand[mwin > 0] = 1
        _, lb = cv2.connectedComponents(cand)
        keep = np.unique(lb[mwin > 0])
        sel = np.isin(lb, keep[keep > 0])
        out[y0:y1, x0:x1][sel] = 255
        cv2.rectangle(out, (max(0, x - int(th * .25)), max(0, y - int(th * .3))),
                      (min(w - 1, x + bw + int(th * .25)), min(h - 1, y + bh + int(th * .3))), 255, -1)
    k = max(3, int(min(h, w) * 0.006)) | 1
    return cv2.dilate(out, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))


def align_to(img, out, mask):
    """AI 결과가 조금 밀리거나 커져 있으면 원본에 딱 맞게 맞춘다."""
    h, w = img.shape[:2]
    out = cv2.resize(out, (w, h), interpolation=cv2.INTER_CUBIC)
    try:
        f = 512 / max(h, w)
        sz = (max(1, int(w * f)), max(1, int(h * f)))
        g1 = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), sz).astype(np.float32)
        g2 = cv2.resize(cv2.cvtColor(out, cv2.COLOR_BGR2GRAY), sz).astype(np.float32)
        m = (cv2.resize(mask, sz, interpolation=cv2.INTER_NEAREST) == 0).astype(np.uint8)
        warp = np.eye(2, 3, dtype=np.float32)
        cv2.findTransformECC(g1, g2, warp, cv2.MOTION_AFFINE, (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 60, 1e-5), m, 5)
        a = warp[:, :2]
        if np.abs(a - np.eye(2)).max() > 0.12 or np.abs(warp[:, 2]).max() > 0.08 * max(sz):
            return out
        warp[:, 2] /= f
        return cv2.warpAffine(out, warp, (w, h), flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    except cv2.error:
        return out


def merge_in_mask(img, out, mask):
    """결과는 글자 자리(mask)에만 합성 — 나머지 픽셀은 원본 그대로."""
    out = align_to(img, out, mask)
    soft = cv2.GaussianBlur(mask, (0, 0), 3).astype(np.float32)[..., None] / 255.0
    soft = np.maximum(soft, (mask > 0).astype(np.float32)[..., None])
    return (img.astype(np.float32) * (1 - soft) + out.astype(np.float32) * soft).astype(np.uint8)


# 인스타 AI 가공: 원본과 구도가 확실히 다르게 카메라 위치를 돌아가며 바꿈 (2026-12-20 사용자: '위치 다르게 해줘야지')
AI_ANGLES = (
    'move the camera to the left side and shoot diagonally at about a 35-degree angle, revealing the depth of the space',
    'move the camera to the right side and shoot diagonally at about a 35-degree angle',
    'step much further back and lower, a wider shot that shows more of the surroundings',
    'move closer and lower, a low-angle shot near the ground or floor looking slightly up at the main subject',
    'raise the camera higher and look down across the scene (for outdoor scenes a higher drone view)',
)
AI_ANGLE = itertools.cycle(AI_ANGLES)
AI_MOOD = itertools.cycle((   # 2026-12-25 사용자: 각도만으론 비슷해 보임 → 시간대·날씨도 번갈아
    'golden hour sunset with warm orange and pink sky',
    'blue hour just after sunset, deep blue sky with all warm lights glowing',
    # 2026-12-30 사용자: 감성 무드(블루아워·노을·눈 오는 밤) 샘플 마음에 듦 → 인스타도 같은 무드로 (낮 아침 빼고)
    'soft pink-violet dusk sky with the first warm lights turned on, warm indirect cove lights glowing indoors',
    'gentle snowfall on a soft bright winter day',
))
AI_SLIGHT = itertools.cycle((   # 2026-12-25 사용자: 약간만 각도 틀기 → 10도는 너무 똑같음 → 15~20도 → 조금만 더 (25~30도)
    'walk three or four steps to the right and turn the camera about 30 degrees to the left, so the subject is clearly seen more from the side',
    'walk three or four steps to the left and turn the camera about 30 degrees to the right, so the subject is clearly seen more from the side',
    'raise the camera much higher (about two meters) and look down at the scene',
    'step three steps back and two steps to the side, showing more of the surroundings',
))


def codex_edit(img, mask, retouch=False, mode='', refs=(), account=''):
    exe = codex_exe()
    if not exe:
        raise RuntimeError('Codex 앱을 찾지 못했어요.')
    pimg, pmask, (top, left, h, w) = pad_for_gen(img, mask)
    start = time.time()
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, 'input.png')
        cv2.imwrite(src, pimg)
        prompt = ('Use your image generation tool to EDIT the attached photo (input.png). '
                  'Remove ONLY the overlaid text: captions, subtitles, watermarks, usernames and logos. '
                  'Fill those areas with the natural background. Keep everything else identical: same framing, '
                  'aspect ratio, colors, lighting, objects and details. Do not add anything. ')
        if retouch:
            prompt = ('Use your image generation tool to EDIT the attached photo (input.png). '
                      'Remove all overlaid text: captions, subtitles, watermarks, usernames and logos, filling with the natural background. '
                      'Then apply only a very light photo correction, like a gentle editing filter: '
                      'slightly brighter and cleaner, a touch more color. The result must look almost identical to the original. '
                      'Keep the same place, framing, aspect ratio, objects and layout. Do not add or remove any objects. ')
        if mode == 'collage':
            prompt = ('Use your image generation tool to EDIT the attached image (input.png). It is a collage of several separate '
                      'horizontal photo strips stacked vertically and separated by solid magenta bars. '
                      'In EVERY strip remove ONLY the overlaid text: captions, subtitles, their glow, shadow or background boxes, '
                      'watermarks, usernames and logos. Fill those areas with the natural background of that same strip. '
                      'Keep the magenta bars, the exact layout, strip sizes, framing, colors and every other detail identical. '
                      'Do not merge, move or resize the strips. Do not add anything. ')
        if mode == 'people':
            prompt = ('Use your image generation tool to EDIT the attached photo (input.png) of a travel accommodation. '
                      'Remove ALL people completely (whole bodies, hands, legs, their shadows and reflections) and also remove all overlaid '
                      'text: captions, subtitles, their glow or boxes, watermarks, usernames and logos. Fill those areas with the natural '
                      'background of the place (bed, floor, water, wall, furniture continue naturally). Keep everything else identical: '
                      'same framing, aspect ratio, colors, lighting, objects and details. Do not add anything. ')
        if mode == 'ai':
            prompt = ('Use your image generation tool to EDIT the attached photo (input.png) of a travel accommodation. '
                      'Remove all overlaid text: captions, subtitles, watermarks, usernames and logos, filling with the natural background. '
                      'Remove ALL people completely (whole bodies, hands, legs, their shadows and reflections) and fill with the natural background. '
                      # 2026-12-25 사용자: 너무 안 예쁘게 보정됨 + 각도 크게 바꾸면 이상함 → 각도는 살짝만, 잡지 사진처럼 예쁘게
                      # 2026-12-25 사용자: 괜찮은데 각도는 약간만 틀어서
                      'Change the camera position clearly but not extremely (about 25-30 degrees): ' + next(AI_SLIGHT) + '. The same subject stays in the center, the whole place stays in view and '
                      'it must still look like a natural photo of exactly the same spot (no big re-shoot, no strong perspective change, do not crop or zoom in a lot). '
                      'Also change the time of day and weather to: ' + next(AI_MOOD) + ' (if input.png already looks like that, pick a clearly different time of day). '
                      'Indoor rooms: change the light through the windows and the lamps to match. '
                      # 2026-12-30 사용자: 숙소가 돋보이고 가고 싶게 → 앞을 가리는 나무·물건 없이, 숙소가 주인공
                      'The accommodation must be the clear hero that makes people want to go: nothing blocking it in the foreground '
                      '(no trees, branches, bushes, poles or clutter in front of the building, room, pool or view); for exteriors the building is large, whole and unobstructed. '
                      # 2026-12-29 사용자: AI 느낌 안 나게 직촬 느낌
                      'Then make it look like a real photo a traveler who is good at photography took themselves during the stay with a good camera or a recent phone (직촬 느낌): natural daylight or room light, true colors, real textures, natural soft shadows, a very slight natural lens vignette; beautiful flattering light and rich but natural colors, clearly more beautiful and inviting than input.png - the best eye-catching shot of the trip. '
                      'Bright and clear, clear blue sky and water where visible, balanced contrast, real textures; no glow, no HDR look, no oversaturation, no plastic-smooth surfaces. '
                      'Never make it darker, greyer, flatter or duller than input.png; it must look clearly more beautiful and attractive than the original. '
                      'Same place with the same buildings, objects, materials and layout (without any people). '
                      'Show only parts that logically exist; do not invent new rooms, buildings or objects. Photorealistic. ')
        if mode == 'person':   # 2026-12-22 사용자 제안: 각도는 비슷하게 + 사람을 넣어 원본과 다르게 (뒷모습·작게)
            prompt = ('Use your image generation tool to EDIT the attached photo (input.png) of a travel accommodation. '
                      'Remove all overlaid text: captions, subtitles, watermarks, usernames and logos, filling with the natural background. '
                      'Remove any existing people. '
                      'Make it look like a real photo a traveler who is good at photography took themselves during the stay with a good camera or a recent phone (직촬 느낌): natural daylight or room light, true colors, real textures, natural soft shadows, a very slight natural lens vignette; beautiful flattering light and rich but natural colors, clearly more beautiful and inviting than input.png - the best eye-catching shot of the trip. '
                      'Bright and clear, real textures, no glow, no HDR look, no oversaturation; never darker, greyer or duller than input.png. '
                      'Keep almost the same camera angle and framing, only a tiny natural shift. '
                      'Then ADD ONE person enjoying this exact place, seen from behind or from the side so the face is NOT visible, '
                      'small to medium in the frame (about 15-25% of the image height), placed naturally where a guest would really be '
                      '(e.g. sitting by the window looking at the view, sitting on a terrace chair, walking on the terrace or path). '
                      'The person may be IN WATER only if it is a small private bathtub (only shoulders and back visible); NEVER put anyone in a swimming pool, '
                      'infinity pool or large outdoor pool. Never a big close-up person in the foreground: keep the person small, the place is the main subject. If the photo is taken INSIDE a room, the person MUST be inside that same room close to the camera '
                      '(e.g. sitting on the edge of the bed or on the sofa with the back to the camera, looking out of the window), '
                      'NEVER outside the window or far in the background. The person must be clearly noticeable. Natural relaxed pose, simple casual or bathrobe clothing fitting the scene and winter season, '
                      'correct scale, perspective, lighting and shadows so it looks like a real photo, not AI. Natural hands. '
                      'Keep the place, objects, materials and layout exactly the same. No text. ')
        ref_args = []
        if mode == 'style':
            for k, rimg in enumerate(refs[:3], 1):
                rp = os.path.join(d, f'style_ref{k}.jpg')
                cv2.imwrite(rp, rimg)
                ref_args.append(f'--image={rp}')
            prompt = ('Use your image generation tool to EDIT the FIRST attached photo (input.png) of a travel accommodation. '
                      'Remove all overlaid text: captions, subtitles, watermarks, usernames and logos, filling with the natural background. '
                      'Remove ALL people completely (whole bodies, hands, legs, their shadows and reflections) and fill with the natural background. '
                      'Improve the quality: sharp, clean, well exposed. ')
            if ref_args:
                prompt += (f'The other attached images (style_ref*.jpg) are posts from the Instagram account @{account}. '
                           'Re-edit input.png so it matches their look: the same color grading, tone, contrast, warmth and the same kind of '
                           'composition (level horizon, centered wide framing, crop feel). Do not copy any content from the reference images. ')
            else:
                prompt += 'Give it a bright, warm, clean premium travel-magazine look with a level horizon and a well balanced wide composition. '
            prompt += 'It must clearly be the same place with the same objects and layout (without any people). Do not invent new objects. '
        prompt += 'Use only the image generation tool. Do not run code, do not write or modify any files. Do nothing else.'
        try:
            r = run_codex([exe, 'exec', '--skip-git-repo-check', '--enable', 'image_generation', '-c', 'approval_policy="never"',
                                '-s', 'read-only', '-C', d, prompt, f'--image={src}', *ref_args], stdin=subprocess.DEVNULL, env=codex_env(), capture_output=True, text=True, timeout=300, encoding='utf8', errors='ignore')
        except subprocess.TimeoutExpired:
            raise RuntimeError('Codex 가 5분 안에 끝내지 못했어요.') from None
        log = (r.stdout or '') + (r.stderr or '')
        # 진짜 이미지 생성 결과만 사용 (Codex 가 코드로 흉내 낸 파일은 쓰지 않음)
        gen = Path.home() / '.codex' / 'generated_images'
        sid = re.search(r'session id:\s*([0-9a-f-]{36})', log)
        if sid and (gen / sid.group(1)).exists():      # 이번 작업 폴더만 (여러 장 동시에 해도 안 섞이게)
            gen = gen / sid.group(1)
        cand = sorted((str(p) for p in gen.rglob('*.png') if p.stat().st_mtime >= start), key=os.path.getmtime, reverse=True) if gen.exists() else []
        out = next((cv2.imread(c) for c in cand if os.path.exists(c) and cv2.imread(c) is not None), None)
    if out is None:
        low = log.lower()
        if 'not logged in' in low or 'login' in low and 'error' in low:
            raise RuntimeError('Codex 에 로그인이 필요해요. 설정에서 "Codex 로그인" 을 눌러주세요.')
        if 'usage limit' in low or 'rate limit' in low:
            raise RuntimeError('ChatGPT 구독 한도에 걸렸어요. 잠시 뒤에 다시 해주세요.')
        print('Codex 출력:', log[-2000:])
        raise RuntimeError('Codex 가 이미지를 만들지 못했어요. Codex 에 Pro 계정으로 로그인돼 있는지 확인해 주세요.')
    out = cv2.resize(out, (pimg.shape[1], pimg.shape[0]), interpolation=cv2.INTER_CUBIC)[top:top + h, left:left + w]
    return out if (retouch or mode) else merge_in_mask(img, out, mask)


STYLE_CACHE = {}


def style_refs(account):
    """@계정의 최근 사진 3장 (색감·구도 참고용). 비즈니스·크리에이터 계정이면 공식 API 로 가져온다."""
    account = (account or '').strip().lstrip('@').lower()
    if not account:
        return []
    if account in STYLE_CACHE:
        return STYLE_CACHE[account]
    folder = WORK / '스타일' / account
    refs = [rt.imread(f) for f in sorted(folder.glob('*.jpg'))][:3] if folder.exists() else []
    refs = [r for r in refs if r is not None]
    if not refs:
        try:
            uid = keys().get('IG_USER_ID')
            r = ig_get(uid, {'fields': f'business_discovery.username({account}){{media.limit(12){{media_type,media_url,thumbnail_url}}}}'})
            for m in r.get('business_discovery', {}).get('media', {}).get('data', []):
                u = m.get('thumbnail_url') if m.get('media_type') == 'VIDEO' else m.get('media_url')
                if not u:
                    continue
                img = cv2.imdecode(np.frombuffer(download_bytes(u), np.uint8), cv2.IMREAD_COLOR)
                if img is not None:
                    refs.append(img)
                    save_img(folder / f'{len(refs):02d}.jpg', img)
                if len(refs) >= 3:
                    break
        except Exception as e:
            print(f'@{account} 스타일 사진 가져오기 실패:', e)
    refs = [cv2.resize(r, (768, int(768 * r.shape[0] / r.shape[1]))) for r in refs]
    STYLE_CACHE[account] = refs
    return refs


def codex_ask(prompt, imgs, timeout=180, width=320):
    """사진 여러 장을 보여주고 글로 답을 받는다 (이미지 생성 아님 → 빠름)."""
    exe = codex_exe()
    if not exe:
        raise RuntimeError('Codex 앱을 찾지 못했어요.')
    with tempfile.TemporaryDirectory() as d:
        args = []
        for k, img in enumerate(imgs, 1):
            pth = os.path.join(d, f'img{k:02d}.jpg')
            cv2.imwrite(pth, cv2.resize(img, (width, int(width * img.shape[0] / img.shape[1]))))
            args.append(f'--image={pth}')
        outp = os.path.join(d, 'answer.txt')
        r = run_codex([exe, 'exec', '--skip-git-repo-check', '-c', 'approval_policy="never"', '-s', 'read-only', '-C', d,
                            '-o', outp, prompt, *args], stdin=subprocess.DEVNULL, env=codex_env(), capture_output=True,
                           text=True, timeout=timeout, encoding='utf8', errors='ignore')
        return Path(outp).read_text(encoding='utf8', errors='ignore') if os.path.exists(outp) else (r.stdout or '')


def people_flags(imgs, timeout=120):
    """각 사진에 사람이 보이는지 [True/False, ...]. Codex 가 없거나 실패하면 전부 False."""
    if not imgs or not codex_exe():
        return [False] * len(imgs)
    try:
        ans = codex_ask(f'There are {len(imgs)} attached photos named img01.jpg, img02.jpg, ... in order. '
                        'For each photo answer whether any person or part of a person (body, hand, legs, back, face) is visible. '
                        'Answer ONLY a JSON array of true/false, one per photo, in order. No other text. Do not run code.', imgs[:30], timeout)
        m = re.findall(r'\[[^\[\]]*\]', ans, re.S)
        flags = [bool(x) for x in json.loads(m[-1])] if m else []
    except Exception as e:
        print('사람 찾기 실패:', e)
        flags = []
    return (flags + [False] * len(imgs))[:len(imgs)]


def people_mask(img, out):
    """AI 가 사람을 지운 결과와 원본을 비교해, 바뀐 곳(사람 자리)만 골라낸다."""
    h, w = img.shape[:2]
    a = cv2.GaussianBlur(img, (0, 0), 2).astype(np.float32)
    b = cv2.GaussianBlur(out, (0, 0), 2).astype(np.float32)
    b += (a.mean((0, 1)) - b.mean((0, 1)))          # 전체 색 차이는 무시
    d = np.abs(a - b).max(-1)
    thr = max(38.0, float(np.percentile(d, 75)) * 1.6)
    m = (d > thr).astype(np.uint8) * 255
    k = max(3, int(min(h, w) * 0.01)) | 1
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))   # 손가락처럼 가는 것도 남기기
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k * 3, k * 3)))
    n, lb, st_, _ = cv2.connectedComponentsWithStats(m)
    keep = np.zeros_like(m)
    for i in range(1, n):
        if st_[i, cv2.CC_STAT_AREA] > h * w * 0.0002:
            keep[lb == i] = 255
    return cv2.dilate(keep, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k * 3 + 1, k * 3 + 1)))


def remove_people(img, mask):
    """사람 + 자막을 AI 로 지우고, 바뀐 곳(사람·자막 자리)만 원본에 합성."""
    m = mask if mask is not None else np.zeros(img.shape[:2], np.uint8)
    out = align_to(img, codex_edit(img, m, mode='people'), m)
    both = cv2.bitwise_or(m, people_mask(img, out))
    return merge_in_mask(img, out, both)


SCENES = ['전경', '외관', '수영장·온천', '시설', '객실', '음식·뷰']


def scene_order(files):
    """Codex 가 사진을 보고 전경→외관→수영장·온천→시설→통창 객실→음식·뷰 순서로 정렬."""
    exe = codex_exe()
    if not exe:
        raise RuntimeError('Codex 앱을 찾지 못했어요.')
    files = files[:20]
    with tempfile.TemporaryDirectory() as d:
        args, keep = [], []
        for f in files:
            img = rt.imread(WORK / urllib.parse.unquote(f.split('?')[0].replace('/files/', '', 1)))
            if img is None:
                continue
            img = cv2.resize(img, (384, int(384 * img.shape[0] / img.shape[1])))
            p = os.path.join(d, f'img{len(args) + 1:02d}.jpg')
            cv2.imwrite(p, img)
            args.append(f'--image={p}')
            keep.append(f)
        files = keep
        if len(files) < 2:
            return {'ok': True, 'files': files, 'labels': ['기타'] * len(files)}
        outp = os.path.join(d, 'answer.txt')
        prompt = (f'There are {len(args)} attached photos of one travel accommodation, named img01.jpg, img02.jpg, ... in the given order. '
                  'Classify each photo into exactly one category: '
                  '"전경" (wide/aerial overview of the whole property or landscape), "외관" (building exterior, entrance), '
                  '"수영장·온천" (pool, hot tub, spa, onsen), "시설" (facilities: lounge, bbq, garden, kitchen, amenities), '
                  '"객실" (bedroom, living room, bathroom, windows), "음식·뷰" (food, dining, scenic view), "기타" (people, text slides, other). '
                  'Answer ONLY a JSON array of category strings, one per photo, in order. No other text. Do not run code.')
        try:
            r = run_codex([exe, 'exec', '--skip-git-repo-check', '-c', 'approval_policy="never"', '-s', 'read-only', '-C', d,
                                '-o', outp, prompt, *args], stdin=subprocess.DEVNULL, env=codex_env(), capture_output=True,
                               text=True, timeout=240, encoding='utf8', errors='ignore')
        except subprocess.TimeoutExpired:
            raise RuntimeError('장면 고르기가 너무 오래 걸려서 멈췄어요.') from None
        ans = Path(outp).read_text(encoding='utf8', errors='ignore') if os.path.exists(outp) else (r.stdout or '')
    m = re.findall(r'\[[^\[\]]*\]', ans, re.S)
    if not m:
        print('장면 고르기 출력:', ((r.stdout or '') + (r.stderr or ''))[-1500:])
        raise RuntimeError('Codex 가 장면을 고르지 못했어요.')
    labels = json.loads(m[-1])
    labels = (list(labels) + ['기타'] * len(files))[:len(files)]
    rank = {c: k for k, c in enumerate(SCENES)}
    order = sorted(range(len(files)), key=lambda k: (rank.get(labels[k], len(SCENES)), k))
    return {'ok': True, 'files': [files[k] for k in order], 'labels': [labels[k] for k in order]}


from concurrent.futures import ThreadPoolExecutor
CODEX_POOL = ThreadPoolExecutor(1)   # ChatGPT 이미지는 동시에 여러 개 하면 멈추거나 훨씬 느려짐 → 하나씩


def codex_batch(items):
    """여러 장의 자막 줄만 오려 한 장에 모아 Codex 한 번으로 지운다. items: [(img, mask)] → 결과 이미지 목록."""
    W, SEP = 1024, 24
    bands = []   # (사진 번호, y0, y1)
    for k, (img, mask) in enumerate(items):
        if mask is None or not mask.any():
            continue
        h = mask.shape[0]
        rows = np.where(mask.any(1))[0]
        runs, start, prev = [], rows[0], rows[0]
        for r in rows[1:]:
            if r - prev > h * 0.05:
                runs.append((start, prev + 1))
                start = r
            prev = r
        runs.append((start, prev + 1))
        merged = []
        for y0, y1 in runs:   # 자막 줄마다 위아래 여유를 두고, 겹치면 합치기
            m = max(int((y1 - y0) * 0.5), int(h * 0.035))
            y0, y1 = max(0, y0 - m), min(h, y1 + m)
            if merged and y0 <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], y1))
            else:
                merged.append((y0, y1))
        bands += [(k, y0, y1) for y0, y1 in merged]
    groups, cur, ch = [], [], 0
    for k, y0, y1 in bands:
        bh = max(1, int((y1 - y0) * W / items[k][0].shape[1]))
        if cur and ch + bh > W * 1.5:
            groups.append(cur)
            cur, ch = [], 0
        cur.append((k, y0, y1, bh))
        ch += bh + SEP
    if cur:
        groups.append(cur)
    fulls = [img.copy() for img, _ in items]
    jobs = []
    for g in groups:
        H = sum(b[3] for b in g) + SEP * (len(g) - 1)
        col = np.zeros((H, W, 3), np.uint8)
        col[:] = (255, 0, 255)
        cmask = np.zeros((H, W), np.uint8)
        y, pos = 0, []
        for k, y0, y1, bh in g:
            img, mask = items[k]
            col[y:y + bh] = cv2.resize(img[y0:y1], (W, bh), interpolation=cv2.INTER_AREA)
            cmask[y:y + bh] = cv2.resize(mask[y0:y1], (W, bh), interpolation=cv2.INTER_NEAREST)
            pos.append((k, y0, y1, y, bh))
            y += bh + SEP
        jobs.append((CODEX_POOL.submit(codex_edit, col, cmask, mode='collage'), pos))
    for fut, pos in jobs:
        res = fut.result()
        for k, y0, y1, y, bh in pos:
            img = items[k][0]
            fulls[k][y0:y1] = cv2.resize(res[y:y + bh], (img.shape[1], y1 - y0), interpolation=cv2.INTER_CUBIC)
    return [merge_in_mask(img, full, mask) if mask is not None and mask.any() else img
            for (img, mask), full in zip(items, fulls)]


BATCH_JOBS = {}   # 작업 번호 → 진행 상황 (사진이 끝나는 대로 결과를 하나씩 알려줌)


def batch_start(files, engine, level='light'):
    jid = uuid.uuid4().hex[:10]
    job = BATCH_JOBS[jid] = {'total': len(files), 'items': [], 'errors': [], 'finished': False, 'stop': False, 'step': '준비 중'}
    threading.Thread(target=batch_run, args=(job, files, engine, level), daemon=True).start()
    return {'ok': True, 'job': jid}


def batch_run(job, files, engine, level, people=True, person_files=()):
    def done(f, out=None, err=None):
        if err is not None:
            job['errors'].append({'file': f, 'error': str(err)})
            return
        src = WORK / urllib.parse.unquote(f.split('?')[0].replace('/files/', '', 1))
        if level == 'light':
            out = enhance_light(out)
        rel = src.relative_to(WORK / '가져온것')
        job['items'].append({'file': f, 'result': save_img(WORK / '결과' / rel.parent / f'{rel.stem}_{engine}_{level}.jpg', out)})
    try:
        if engine != 'codex' or level not in ('light', 'text'):
            for f in files:   # 다른 방식은 한 장씩
                if job['stop']:
                    break
                job['step'] = '한 장씩 가공 중'
                try:
                    r = fix(f, engine, 'person' if f in person_files else level)   # 고른 2~3장은 사람(뒷모습) 넣기
                    job['items'].append({'file': f, 'result': r['result']})
                except Exception as e:
                    job['errors'].append({'file': f, 'error': str(e)})
            return
        items = []
        for f in files:
            img = rt.imread(WORK / urllib.parse.unquote(f.split('?')[0].replace('/files/', '', 1)))
            items.append((img, halo_mask(img, rt.text_mask(img)) if img is not None else None))
        if people:
            job['step'] = '사람 있는 사진 찾는 중'
            flags = people_flags([img for img, _ in items if img is not None])
            it = iter(flags)
            flags = [next(it) if img is not None else False for img, _ in items]
        else:   # 자동 모음은 가져올 때 이미 사람 나온 장면을 뺐으니 다시 찾지 않음 (빠르게)
            flags = [False] * len(items)
        rest = [k for k, (img, _) in enumerate(items) if img is not None and not flags[k]]
        if rest and not job['stop']:
            job['step'] = f'자막 {len(rest)}장 한꺼번에 빼는 중'
            try:
                for k, o in zip(rest, codex_batch([items[k] for k in rest])):
                    done(files[k], o)
            except Exception as e:   # 한꺼번에 하다 실패하면 한 장씩 다시
                print('한꺼번에 빼기 실패, 한 장씩 다시:', e)
                for k in rest:
                    if job['stop']:
                        break
                    job['step'] = '자막 한 장씩 빼는 중'
                    try:
                        img, m = items[k]
                        done(files[k], codex_edit(img, m) if m is not None else img)
                    except Exception as e2:
                        done(files[k], err=e2)
        for k, f in enumerate(flags):   # 사람 있는 사진은 한 장씩
            if job['stop']:
                break
            if items[k][0] is None:
                done(files[k], err='이미지를 열 수 없어요.')
            elif f:
                job['step'] = '사람 지우는 중'
                try:
                    done(files[k], remove_people(*items[k]))
                except Exception as e:
                    done(files[k], err=e)
    except Exception as e:
        traceback.print_exc()
        job['errors'].append({'file': '', 'error': str(e)})
    finally:
        job['finished'] = True


def batch_status(jid, stop=False):
    job = BATCH_JOBS.get(jid)
    if not job:
        return {'error': '작업을 찾지 못했어요. 숙소딸깍을 다시 켰다면 [전부 가공]을 다시 눌러주세요.'}
    if stop:
        job['stop'] = True
    return {'ok': True, **job}


# ---------------- 자동으로 N개: 모으기 → 가공·저장 → 캡션 + 쿠팡 링크 ----------------
AUTO_DIR = WORK / '자동모음'
AUTO_DONE = AUTO_DIR / '했던것.json'
AUTO = {}   # 지금(또는 마지막) 자동 작업


def auto_done_codes():
    try:
        return set(json.loads(AUTO_DONE.read_text(encoding='utf8')))
    except Exception:
        return set()


def auto_candidates():
    """모은 목록에서 안 쓴 것·안 한 것·뺄 계정 아닌 것을 인기순으로. 모자라면 해시태그 인기글도."""
    done, ex = auto_done_codes(), excluded()
    out, seen = [], set()

    def add(x):
        code = x.get('code')
        if not code or code in seen or code in done or x.get('used') or x.get('failed'):
            return
        if (x.get('author') or '').lstrip('@').lower() in ex:
            return
        seen.add(code)
        out.append(x)
    for x in with_must(load_collected()):
        add(x)
    if len(out) < 40:
        for tag in [t for t in config().get('instagramHashtags', []) if t not in config().get('abroadTags', [])][:4]:
            try:
                for x in search(tag):
                    if x.get('popular'):
                        add(x)
            except Exception as e:
                print('해시태그 인기글 못 가져옴:', e)
    # 사용자 요청: 릴스 위주 (릴스 먼저, 그다음 캐러셀) · 각각 인기순
    # 사용자 요청(2026-12-13): 계절감 맞게 — 지금 계절 게시글 먼저, 반대 계절 게시글은 빼기
    season = season_of(datetime.now().month)
    out = [x for x in out if x.get('must') or season_fit(x, season) >= 0]   # 고정 계정은 계절 상관없이
    since = (datetime.now() - timedelta(days=365)).isoformat()
    out.sort(key=lambda x: (not x.get('must'), x.get('type') != '릴스' and x.get('kind') != 'reel', -season_fit(x, season),
                            (x.get('date') or '') < since, -((x.get('likes') or 0) + (x.get('comments') or 0))))
    return out


SEASON_WORDS = {
    '겨울': ['겨울', '눈 내리', '눈오는', '설경', '크리스마스', '연말', '온수풀', '온수 풀', '온천', '스파', '노천탕', '히노끼', '사우나', '불멍', '벽난로', '스키', '썰매', '눈썰매'],
    '여름': ['여름', '물놀이', '계곡', '바캉스', '해수욕', '워터파크', '피서', '시원한', '휴가철', '수박'],
    '봄': ['봄', '벚꽃', '꽃놀이', '유채', '튤립'],
    '가을': ['가을', '단풍', '억새', '핑크뮬리'],
}
OPPOSITE = {'겨울': '여름', '여름': '겨울', '봄': '가을', '가을': '봄'}


def season_of(month):
    return {12: '겨울', 1: '겨울', 2: '겨울', 3: '봄', 4: '봄', 5: '봄', 6: '여름', 7: '여름', 8: '여름'}.get(month, '가을')


def season_fit(x, season):
    """3: 지금 계절 글 + 이 계절에 올라옴, 2: 둘 중 하나, 1: 상관없음, -1: 반대 계절(빼기)"""
    cap = x.get('caption') or ''
    now = sum(w in cap for w in SEASON_WORDS[season])
    opp = sum(w in cap for w in SEASON_WORDS[OPPOSITE[season]])
    try:
        posted = season_of(int((x.get('date') or '')[5:7]))
    except ValueError:
        posted = ''
    if opp > now or (posted == OPPOSITE[season] and now == 0):
        return -1
    return 3 if now and posted == season else 2 if now or posted == season else 1


def coupang_link(name):
    return 'https://www.coupang.com/np/search?q=' + urllib.parse.quote(name) if name else ''


def place_name(caption, imgs):
    """캡션 + 릴스 화면 글씨(📍숙소명 등)에서 숙소 이름을 찾는다. 이름이 없으면 '지역 + 숙소 종류' 검색어로.
    → (검색어, 확실한지)"""
    if not codex_exe():
        return '', False
    try:
        ans = codex_ask('These photos are frames from a Korean Instagram reel about one accommodation (hotel, pension, pool villa, '
                        'glamping, resort). Read the on-screen text in the photos and the caption below, and find the '
                        'accommodation name. Answer ONLY JSON like {"name": "...", "sure": true}. '
                        'name: the accommodation name in Korean as written, with the area if known (e.g. "가평 OO글램핑"). '
                        'If the exact name is not given anywhere, set sure=false and give the best search words from the area and '
                        'type instead (e.g. "가평 온천수영장 글램핑"); use hashtags for the area too. If even the area is unknown, give the type '
                        'with one key feature (e.g. "오션뷰 자쿠지 펜션"). Search words must be short: 2 to 4 words. name must never be empty. Do not run code. Caption (line breaks shown as " / "): '
                        + re.sub(r'\s*\n+\s*', ' / ', (caption or '')[:1500]),   # 줄바꿈이 있으면 Codex 가 첫 줄까지만 받음
                        imgs[:6], 180, width=640)
        m = re.findall(r'\{[^{}]*\}', ans, re.S)
        d = json.loads(m[-1]) if m else {}
        return str(d.get('name') or '').strip(), bool(d.get('sure'))
    except Exception as e:
        print('숙소 이름 찾기 실패:', e)
        return '', False


def feature_lines(caption, imgs):
    """인스타 원문 + 사진을 보고 특징글 ✔️ 3줄을 새로 쓴다 (2026-12-23 사용자가 보여준 형식).
    원문 문장 그대로 베끼지 않고, 숙소 이름은 빼고, 반말(~어/~야)로."""
    if not codex_exe():
        return []
    try:
        ans = codex_ask('These photos are frames from a Korean Instagram reel about one accommodation. Using the caption below and '
                        'what you can see in the photos, write exactly 3 short feature lines in Korean for our own post. Rules: '
                        'casual banmal ending like ~어, ~야, ~돼 (e.g. "통창 너머로 동해가 펼쳐지고 날씨와 객실 방향이 맞으면 방에서 일출도 볼 수 있어.", '
                        '"침실이 2개로 나뉜 객실도 있어서 아이랑 같이 가기 좋아.", "큰 냉장고와 전자레인지, 식탁이 있어서 포장 음식 먹기 편해."); '
                        'each line one sentence of 20 to 45 characters ending with a period; each line a different point (view, room, '
                        'bath/pool, facilities, who it suits, price) with a concrete detail; rewrite in your own words, never copy caption '
                        'sentences; no accommodation name, no emoji, no hashtags, nothing not supported by the caption or photos. '
                        'Answer ONLY a JSON array of 3 strings. Do not run code. Caption (line breaks shown as " / "): '
                        + re.sub(r'\s*\n+\s*', ' / ', (caption or '')[:1500]),
                        imgs[:6], 180, width=640)
        m = re.findall(r'\[[^\[\]]*\]', ans, re.S)
        out = [one_line(x, 80).lstrip('✔️ ').strip() for x in (json.loads(m[-1]) if m else []) if str(x).strip()]
        return out[:3]
    except Exception as e:
        print('특징글 만들기 실패:', e)
        return []


def feature_text(lines):
    return '\n'.join(['✔️ ' + x for x in lines] + ['자세한 정보는 프로필 링크 [ ]번에!']) if lines else ''


def auto_write(job):
    """중간중간 목록 파일(목록.txt, 목록.json)을 갱신 — 도중에 꺼도 된 것까지는 남음."""
    d = Path(job['dir'])
    d.mkdir(parents=True, exist_ok=True)
    (d / '목록.json').write_text(json.dumps(job['posts'], ensure_ascii=False, indent=1), encoding='utf8')
    lines = []
    for p in job['posts']:
        guess = '' if p.get('sure') or not p.get('name') else '  (정확한 이름이 없어 추정한 검색어)'
        lines += [f"■ {p['no']:02d}. {p.get('name') or '(숙소 이름 못 찾음)'}{guess}  —  {p.get('author') or ''}",
                  f"쿠팡: {p.get('coupang') or '(직접 검색해 주세요)'}",   # 인스타 주소는 인스타주소.txt 에만 (사용자 요청)
                  f"사진: {p.get('folder', '')}", '', p.get('caption') or '', '', '-' * 40, '']
    (d / '목록.txt').write_text('\n'.join(lines), encoding='utf8')
    # 사용자 요청(2026-12-13): 인스타 주소만 메모장 파일로 따로
    (d / '인스타주소.txt').write_text('\n'.join(f"{p['no']:02d}. {p['url']}  {p.get('author') or ''}" for p in job['posts']) + '\n', encoding='utf8')


def last_run():
    """가장 최근 자동 작업 폴더와 게시글 목록."""
    runs = sorted(AUTO_DIR.glob('*/목록.json')) if AUTO_DIR.exists() else []
    if not runs:
        return None, []
    try:
        return runs[-1].parent, json.loads(runs[-1].read_text(encoding='utf8'))
    except Exception:
        return runs[-1].parent, []


AUTO_MIN = 5   # 게시글 하나에 최소 사진 수 (2026-12-20 사용자: 2~3장이면 안 됨, 최소 5장)


def person_picks(files, most=2):
    """AI 가공 때 사람(뒷모습)을 넣을 사진 2~3장 고르기 (2026-12-22 사용자: 각도 비슷하게 + 사람 추가 '좋아 넣어줘').
    노천탕·수영장·욕실 → 객실 → 외관·테라스 순, 풍경·음식은 빼고. 나머지는 다른 각도로 다시 찍은 숙소 사진."""
    imgs = [rt.imread(WORK / urllib.parse.unquote(f.split('?')[0].replace('/files/', '', 1))) for f in files]
    ok = [k for k, im in enumerate(imgs) if im is not None]
    tags = scene_tags([imgs[k] for k in ok], 90)
    kind = {k: t[0] for k, t in zip(ok, tags)}
    order = [k for want in (('bath',), ('room',), ('outside',)) for k in ok if kind.get(k) in want]   # 2026-12-23 사용자: 수영장엔 사람 넣지 말 것(배경만), 물속은 욕조만
    pick, seen = [], set()
    for k in order:   # 같은 종류만 몰리지 않게 종류별 한 장씩 먼저
        if kind[k] not in seen:
            pick.append(k); seen.add(kind[k])
    pick += [k for k in order if k not in pick]
    n = most if len(files) >= 6 else 1   # 2026-12-24 사용자: 사람 사진은 1~2장만 (너무 많음)
    return {files[k] for k in pick[:n]}


def auto_start(n=20, level='light', resume=False, picks=None, tag='', want=0):
    if AUTO.get('running'):
        return {'error': '자동 작업이 이미 돌고 있어요.'}
    if resume:   # 지난번에 못 끝낸 게시글만 이어서
        d, posts = last_run()
        if not d or all(str(p.get('state', '')).startswith(('끝', '건너뜀')) for p in posts):
            return {'error': '이어서 할 게시글이 없어요.'}
        AUTO.clear()
        target = max(len(posts), int(want or 0))   # want: 받다가 멈춘 작업을 원래 개수까지 마저 받기
        AUTO.update({'running': True, 'stop': False, 'want': target, 'posts': posts, 'step': '이어서 하는 중', 'sub': None,
                     'dir': str(d), 'zip': '', 'error': '', 'level': level if level in ('light', 'ai') else 'light'})
        threading.Thread(target=auto_run, args=(AUTO, target, True), daemon=True).start()
        return {'ok': True}
    asked = bool(picks)
    picks = [x for x in (picks or []) if isinstance(x, dict) and SHORT.search(x.get('url') or '')][:50]
    if asked and not picks:
        return {'error': '체크한 게시글의 인스타 주소를 읽지 못했어요.'}
    if picks:   # 인스타 찾기에서 체크한 게시글만 (2026-12-14 사용자 요청)
        n = len(picks)
    AUTO.clear()
    AUTO.update({'running': True, 'stop': False, 'want': n, 'posts': [], 'step': '모을 게시글 고르는 중', 'sub': None, 'picks': picks,
                 'dir': str(AUTO_DIR / (datetime.now().strftime('%Y-%m-%d_%H%M') + ('_' + safe_name(tag) if tag else ''))), 'zip': '', 'error': ''})
    AUTO['level'] = level if level in ('light', 'ai') else 'light'
    threading.Thread(target=auto_run, args=(AUTO, n), daemon=True).start()
    return {'ok': True}


def auto_one(job, p, done):
    """게시글 하나: 숙소 이름 → 특징글 → 사진 가공 → 폴더 저장 (2026-12-24 사용자: 하나 받으면 바로 가공해서 결과 빨리)."""
    if not p.get('name'):
        job['step'] = f"숙소 이름 찾는 중 ({p['no']}/{job['want']})"
        imgs = [im for im in (rt.imread(WORK / urllib.parse.unquote(f.split('?')[0].replace('/files/', '', 1))) for f in p['src']) if im is not None]
        p['name'], p['sure'] = place_name(p['caption'], imgs)
        p['coupang'] = coupang_link(p['name'])
        auto_write(job)
    if job['stop']:
        return
    p['files'] = []
    if not all((WORK / urllib.parse.unquote(f.split('?')[0].replace('/files/', '', 1))).exists() for f in p['src']):
        try:   # 받아둔 사진이 없어졌으면 다시 받기
            r = fetch(p['url'], (p.get('author') or '').lstrip('@'), True)
            p['src'] = r.get('files') or p['src']
        except Exception as e:
            print('자동: 다시 받기 실패', p['url'], e)
    p['src'] = drop_same_scenes(p['src']) or p['src']   # 같은 장면 여러 장이면 한 장만 가공
    if len(p['src']) < AUTO_MIN:   # 사진이 모자라면 한 번 더 받아 보고(장면 찾기 개선 전 목록 등), 그래도 모자라면 건너뜀
        try:
            job['step'] = f"사진이 모자라 다시 받는 중 ({p['no']}/{job['want']})"
            r = fetch(p['url'], (p.get('author') or '').lstrip('@'), True)
            more = drop_same_scenes(r.get('files') or [])
            if len(more) > len(p['src']):
                p['src'] = more
        except Exception as e:
            print('자동: 다시 받기 실패', p['url'], e)
    if len(p['src']) < AUTO_MIN:
        p['state'] = f"건너뜀 (사람 없는 장면이 {len(p['src'])}장뿐)"
        print('자동: 사진이 모자라 건너뜀', p['url'], len(p['src']))
        auto_write(job)
        return
    folder =Path(job['dir']) / safe_name(f"{p['no']:02d}_{p['name'] or (p['author'] or '').lstrip('@')}")
    folder.mkdir(parents=True, exist_ok=True)
    p['folder'] = str(folder)
    if not p.get('feat'):   # 특징글 ✔️ 3줄 (2026-12-23 사용자 요청)
        job['step'] = f"특징글 쓰는 중 ({p['no']}/{job['want']})"
        imgs = [im for im in (rt.imread(WORK / urllib.parse.unquote(f.split('?')[0].replace('/files/', '', 1))) for f in p['src']) if im is not None]
        p['feat'] = feature_lines(p['caption'], imgs)
    if p.get('feat'):
        (folder / '특징글.txt').write_text(feature_text(p['feat']), encoding='utf8')
    (folder / '캡션.txt').write_text(f"{p['name']}\n쿠팡: {p['coupang']}\n원본: {p['url']}\n\n"
                                     + (f"[특징글]\n{feature_text(p['feat'])}\n\n[원문]\n" if p.get('feat') else '') + p['caption'], encoding='utf8')
    p['state'] = '가공 중'
    job['step'] = f"사진 가공 중 ({p['no']}/{job['want']}) · {p['name'] or p['author']}"
    sub = job['sub'] = {'total': len(p['src']), 'items': [], 'errors': [], 'finished': False, 'stop': False, 'step': ''}
    pf = person_picks(p['src']) if job.get('level') == 'ai' else ()
    batch_run(sub, p['src'], 'codex', job.get('level', 'light'), people=False, person_files=pf)   # ai: 화질·각도까지 AI 로 새로 (한 장씩, 오래 걸림)
    res = {i['file']: i['result'] for i in sub['items']}
    for k, f in enumerate(p['src'], 1):
        r = res.get(f)
        src = WORK / urllib.parse.unquote((r or f).split('?')[0].replace('/files/', '', 1))
        name = f'{k:02d}.jpg' if r else f'{k:02d}_가공못함.jpg'
        if src.exists():
            shutil.copyfile(src, folder / name)
            p['files'].append(save_img_rel(folder / name))
    p['failed'] = len(p['src']) - len(res)
    p['state'] = '끝' if not p['failed'] else f"끝 ({p['failed']}장 가공 못함)"
    done.add(p['code'])   # 가공까지 끝난 것만 '했던 것'으로 (도중에 꺼지면 다음에 다시)
    AUTO_DONE.parent.mkdir(parents=True, exist_ok=True)
    AUTO_DONE.write_text(json.dumps(sorted(done)), encoding='utf8')
    auto_chunk(job)
    auto_write(job)


def auto_run(job, n, resume=False):
    done = auto_done_codes()
    finished = lambda p: str(p.get('state', '')).startswith(('끝', '건너뜀'))
    try:
        # 0) 이어서: 받아 둔 것부터 가공
        for p in list(job['posts']):
            if job['stop']:
                break
            if not finished(p):
                auto_one(job, p, done)
        more = not job['stop'] and len(job['posts']) < n
        cands = (job.get('picks') or auto_candidates()) if more else []
        if more and not cands and not job['posts']:
            raise RuntimeError('모은 목록에 새 게시글이 없어요. [🔎 숙소 인스타 찾기]로 먼저 모아주세요.')
        # 1) 게시글 가져오기 (사진·영상 장면 + 캡션 전체)
        have = {p.get('code') for p in job['posts']}
        for x in cands:
            if job['stop'] or len(job['posts']) >= n:
                break
            if x.get('code') and x['code'] in have:
                continue
            job['step'] = f"게시글 가져오는 중 ({len(job['posts']) + 1}/{n})"
            try:
                r = fetch(x['url'], (x.get('author') or '').lstrip('@'), True)
            except Exception as e:
                print('자동: 가져오기 실패', x.get('url'), e)
                continue
            if not r.get('ok') or not r.get('files'):
                continue
            files = drop_same_scenes(r['files'])
            if len(files) < AUTO_MIN and not job.get('picks'):   # 사람·같은 장면을 빼고 5장도 안 남는 게시글은 건너뛰고 다음 것으로 (2026-12-20 사용자: 최소 5장)
                print('자동: 사진이 모자라 건너뜀', x['url'], len(files))
                continue
            r['files'] = files
            post = r['post']
            no = len(job['posts']) + 1
            job['posts'].append({'no': no, 'code': post['code'], 'url': post['url'], 'author': post.get('author'),
                                 'type': post.get('type'), 'likes': post.get('likes'), 'comments': post.get('comments'),
                                 'caption': post.get('caption') or '', 'name': '', 'coupang': '',
                                 'src': r['files'], 'files': [], 'failed': 0, 'state': '가공 기다리는 중'})
            have.add(post['code'])
            auto_write(job)
            auto_one(job, job['posts'][-1], done)   # 받자마자 바로 가공
        if not job['posts']:
            raise RuntimeError('게시글을 하나도 가져오지 못했어요. 인스타 연결을 확인하고 다시 해 주세요.')
        auto_chunk(job, last=True)
        # 4) 다운로드 폴더에 압축파일 (중지해서 끝난 게 하나도 없으면 만들지 않음)
        if job['stop'] and not any(finished(p) for p in job['posts']):
            job['step'] = '중지했어요'
            return
        job['step'] = '압축파일 만드는 중'
        import zipfile
        d = Path(job['dir'])
        zpath = downloads_dir() / f'숙소딸깍_자동{len(job["posts"])}개_{d.name}.zip'
        with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_STORED) as z:
            for f in sorted(d.rglob('*')):
                if f.is_file():
                    z.write(f, f'{d.name}/{f.relative_to(d).as_posix()}')
        job['zip'] = str(zpath)
        if not os.environ.get('NO_BROWSER'):
            subprocess.Popen(['notepad', str(d / '인스타주소.txt')])   # 끝나면 메모장으로 주소 목록 열기
            subprocess.Popen(['explorer', '/select,', str(zpath)])
        job['step'] = '중지했어요' if job['stop'] else '다 끝났어요'
    except Exception as e:
        traceback.print_exc()
        job['error'] = str(e)
        job['step'] = '멈췄어요'
    finally:
        job['running'] = False
        job['sub'] = None


CHUNK = 5   # 2026-12-24 사용자: 5개씩 끊어서 폴더로 (중간중간 작업하려고)


def auto_chunk(job, last=False):
    """끝난 게시글이 5개 모일 때마다 다운로드\숙소딸깍_<작업>\묶음N 폴더로 복사 (last=True 면 남은 것도)."""
    try:
        ready = [p for p in job['posts'] if str(p.get('state', '')).startswith('끝') and p.get('folder') and not p.get('chunk')]
        while len(ready) >= CHUNK or (last and ready):
            part, ready = ready[:CHUNK], ready[CHUNK:]
            n = max([p.get('chunk') or 0 for p in job['posts']] + [0]) + 1
            dest = downloads_dir() / f'숙소딸깍_{Path(job["dir"]).name}' / f'묶음{n}'
            dest.mkdir(parents=True, exist_ok=True)
            for p in part:
                shutil.copytree(p['folder'], dest / Path(p['folder']).name, dirs_exist_ok=True)
                p['chunk'] = n
            job['chunks'] = n
            print('자동: 묶음', n, dest)
    except Exception as e:
        print('묶음 폴더 만들기 실패:', e)


def save_img_rel(path):
    return '/files/' + Path(path).relative_to(WORK).as_posix()


def auto_status(stop=False):
    if stop and AUTO.get('running'):
        AUTO['stop'] = True
        if AUTO.get('sub'):
            AUTO['sub']['stop'] = True
    if not AUTO:   # 숙소딸깍을 다시 켰으면 마지막 결과를 파일에서
        d, posts = last_run()
        if not d or not posts:
            return {'ok': True, 'none': True}
        stopped = 0
        for p in posts:   # 지난번에 도중에 꺼진 게시글
            if not str(p.get('state', '')).startswith(('끝', '건너뜀')):
                p['state'] = '중간에 멈춤 (가공 안 됨)'
                stopped += 1
        step = '지난번 결과' + (f' — {stopped}개는 중간에 멈췄어요. [▶ 이어서 하기]를 누르면 이어서 해요' if stopped else '')
        return {'ok': True, 'running': False, 'posts': posts, 'dir': str(d), 'step': step, 'old': True}
    sub = AUTO.get('sub')
    out = {k: v for k, v in AUTO.items() if k != 'sub'}
    if sub:
        out['subStep'] = f"{len(sub['items']) + len(sub['errors'])}/{sub['total']}장 · {sub['step']}"
    return {'ok': True, **out}


def open_path(p):
    f = Path(p or '').resolve()
    if f == WORK.resolve() or WORK.resolve() in f.parents or f.parent == downloads_dir().resolve():
        if f.is_file():
            subprocess.Popen(['explorer', '/select,', str(f)])
        elif f.exists():
            os.startfile(str(f))
        return {'ok': True}
    return {'error': '열 수 없는 위치예요.'}


# ---------------- 쿠팡 링크 → 숏폼 (훅 문구 + 6컷 콘티 + AI 사진) ----------------
# 사용자 요청(2026-12-13): 릴스 대신 쿠팡 트래블 숙소 링크로. 숙소가 보이는 컷은 쿠팡 실제 사진을 첨부해 그대로(창작 금지),
# 쿠팡에 없는 주변 명소는 웹 검색으로 실제 모습 확인 후.
CP_DIR = WORK / '쿠팡숏폼'
CP = {}   # 지금(또는 마지막) 쿠팡 작업
CP_UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36',
         'Accept-Language': 'ko-KR,ko;q=0.9'}
CP_PERSON = '20대 후반 한국 여성으로 보이는 실존하지 않는 가상의 인물 한 명. 어깨 길이 검은 머리.'
CP_REAL = ('[실제 모습 유지] 첨부한 실제 숙소 사진을 기준으로 만들 것. 건물 외관·객실 구조·노천탕·수영장·부대시설의 모양, 창문 위치, 재질, 색, '
           '배치를 첨부 사진과 똑같이 유지하고 새로 지어내지 말 것. 호텔 외관을 다른 건물로 바꾸거나 창작하는 것 금지. '
           '바꿔도 되는 것은 계절(겨울), 날씨, 시간대, 빛, 카메라 각도·높이(드론 항공샷 가능), 놓을 수 있는 작은 소품(담요·커피잔·책 등)뿐. '
           '사진에 안 보이는 건물 옆면·지붕은 보이는 면과 같은 재질·창 패턴으로 이어지게 하고 새 시설을 더하지 말 것.')
CP_COMMON = ('숙소 이름이 적힌 간판·로고·조형물 글자는 깨끗이 지워 어느 숙소인지 알 수 없게 할 것(글자 자리는 같은 벽·재질로 자연스럽게, 건물 모양은 그대로). '
             '차량 번호판·전화번호·사람 이름 같은 개인정보도 보이지 않게. ')
# 사진 느낌 (2026-12-14 사용자가 보낸 예시: 손 조형물 전망대·정원 산책로·대관람차 야경·해안 절벽 리조트 항공샷 → 'vivid')
CP_LOOK = {
    'vivid': '사진 느낌: 맑은 날 여행 잡지·관광 홍보 사진처럼 쨍하고 선명하게. 새파란 하늘과 흰 구름, 투명한 청록빛 바다, 싱그러운 초록, '
             '높은 채도와 또렷한 디테일, 광각으로 넓고 시원하게, 풍경이 주인공. 노을·야경 컷은 주황·분홍 하늘과 반짝이는 불빛을 화려하게. '
             '탁하거나 뿌연 필름 톤 금지, 단 실사 사진처럼 자연스럽게(그림·CG 느낌 금지). 세로 9:16 비율.',
    'film': '사진 느낌: 인스타 여행 인플루언서가 미러리스로 찍은 감성 사진. 따뜻하고 부드러운 자연광(골든아워·늦은 오후 햇살·저녁 조명), '
            '부드러운 그림자, 은은한 필름 톤, 아늑하고 머물고 싶은 분위기. 과한 HDR·과포화·인공적인 광택 없이 자연스럽게. 세로 9:16 비율.',
}
CP_PLAN_LOOK = {
    'vivid': ('1 외관(대표 컷, 사람 없음, 압도적인 한 장: 드론으로 높은 곳에서 비스듬히 내려다본 항공샷, 맑은 한낮의 새파란 하늘·청록 바다처럼 쨍한 날씨, '
              '숙소와 주변의 실제 해안 절벽·바다·섬·산·정원을 함께 넓게. 시설은 사진에 있는 것만)',
              '쨍한 여행 홍보 사진 연출을 꼭 넣을 것: 맑은 하늘, 넓은 광각, 풍경이 주인공, 객실은 큰 창 너머 시원한 뷰가 보이게, '
              '6컷 중 한 컷은 화려한 노을이나 야경. 주변 명소는 그곳의 상징(전망대·조형물·산책로·대관람차 등)을 드론이나 넓은 구도로 시원하게. '
              '숙소 정면을 밋밋하게 찍은 예약 사이트 같은 구도는 피할 것. 단 숙소 구조·시설은 사진 그대로. '),
    'film': ('1 외관(대표 컷, 사람 없음, 압도적인 한 장: 드론으로 높은 곳에서 비스듬히 내려다본 항공샷, 블루아워(해 진 직후 푸른 하늘), '
             '창마다 켜진 따뜻한 불빛과 조명, 숙소 주변의 실제 바다·해변·산·도시 풍경을 함께 넓게. 수영장·조명 같은 시설은 사진에 있는 것만)',
             '인스타 감성 연출을 꼭 넣을 것: 빛(골든아워, 창으로 드는 비스듬한 햇살, 저녁 조명), 낮은 눈높이·앞쪽 소품이나 침구는 살짝 흐리게, '
             '계절 소품(니트 담요, 커피·와인잔, 책, 귤 등). 숙소 정면을 그대로 찍은 예약 사이트 같은 구도는 피할 것. 단 숙소 구조·시설은 사진 그대로. '),
}
CP_PHOTO_CUTS = ('cuts: 감성 AI 사진용, 6컷이 모두 서로 다른 종류·장소·거리감이어야 함. 정확히 6개, 이 순서와 title 형식 그대로: '
                 # 2026-12-30 사용자: 조회수 잘 나오는 감성 숙소 계정처럼 첫 장은 제일 멋진 스파(탕+풍경) 훅으로
                 '1 스파(노천탕·자쿠지·욕조·수영장 중 창밖·바깥 풍경과 함께 보이는 가장 멋진 것 하나, 김이 오르는 모습, title "스파: ...") '
                 '2 외관 전경(숙소 전체가 보이는 넓은 구도, title 은 "외관: ...") '
                 '3 침실(침대와 큰 창이 함께 보이는 실내, title "침실: ...") '
                 '4 거실·라운지·다이닝·주방 중 하나(실내 공간, title "거실: ..." 등) '
                 # 2026-12-26 사용자(28번 정선): 외관·리조트의 밤·야경 다 비슷, 거실·디테일·침실 중복 → 같은 건물·같은 방을 두 번 쓰지 않기
                 '5 부대시설이나 뷰(테라스·정원·수영장·라운지·카페·바비큐장·창밖 풍경 중 침실·거실과 다른 공간, title "시설: ..." 또는 "뷰: ...") '
                 '6 야경(실제 사진에 밤에 찍힌 외관이나 테라스가 있을 때만, 2번 외관과 확실히 다른 각도·다른 건물일 때만, title "야경: ..."; 아니면 욕실·주방처럼 아직 안 쓴 다른 공간). '
                 '스파가 없으면 1번은 창밖 풍경이 가장 멋진 객실이나 테라스로. 실내 사진이 부족하면 3·4번은 사진에 있는 다른 실내 공간으로 바꾸고, 그래도 없으면 테라스·정원처럼 다른 장소로. '
                 '같은 종류(예: 수영장)를 두 컷 이상 쓰지 말 것. 외관(건물 바깥 모습)은 6컷 중 최대 2컷, 침대가 보이는 컷은 최대 1컷 (트윈룸·더블룸처럼 비슷한 방을 두 번 쓰지 말 것). '
                 '침구·베개만 가까이 찍은 클로즈업 디테일 컷은 만들지 말 것. kind 는 모두 place (주변 명소 컷 없음). '
                 # 2026-12-28 사용자(운악채): 찻상 모서리·바비큐 벤치 확대컷은 쓸데없음 → 공간 전체가 보이는 넓은 사진만
                 '모든 컷의 refs 는 방·테라스·수영장 같은 공간 전체가 넓게 보이는 사진만 고를 것: 의자·벤치·테이블·찻상·다기·그릴·소품·방 한쪽 모서리를 가까이 찍은 사진은 절대 고르지 말 것 '
                 '(바비큐장도 데크 전체와 주변 풍경이 함께 보이는 사진일 때만). 그런 넓은 사진이 없는 공간은 빼고 다른 공간으로. '
                 '[실사 유지] scene 에는 실제 사진에 보이는 것만 쓸 것: 눈·서리·눈 덮인 나무·소나무 숲·나뭇가지 프레임처럼 사진에 없는 자연을 덧붙이지 말 것. '
                 '계절감은 햇빛·조명·김(수증기)으로만 표현. ')
CP_NOTICE = '이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다.'


def one_line(s, n=None):
    s = re.sub(r'\s*\n+\s*', ' / ', str(s or '')).strip()
    return s[:n] if n else s


class SkipItem(Exception):
    pass


CP_DONE = CP_DIR / '했던것.json'


def cp_done_ids():
    try:
        return set(json.loads(CP_DONE.read_text(encoding='utf8')))
    except Exception:
        return set()


def cp_id(url):
    m = re.search(r'/products/(\d+)', url or '')
    return m.group(1) if m else ''


def cp_settled(it):   # 끝났거나 건너뛴 것
    return str(it.get('state', '')).startswith(('끝', '건너뜀'))


def cp_clean_name(name):
    """'★단독특가★ 속초 아이파크스위트호텔, 오션뷰 …' → '속초 아이파크스위트호텔' (홍보 문구 빼고 숙소 이름만)"""
    promo = re.compile(r'특가|할인|회원|단독|인기|도보|예약|보유|전객실|오션뷰|기간|한정|제공|무료|추천|WOW|쿠팡|쿠폰|기프티콘|스타벅스|아메리카노|입장권|이용권|티켓|PKG|패키지|가볼만한곳|데이트|나들이|%|^\d+월$|추가|비용|인원|직영|최대|혜택|상품|룸온리|^or$|^객실|^\W*$', re.I)
    segs = [re.sub(r'\s+', ' ', re.split(r'[,~]', x)[0]).strip(' !') for x in re.split(r'[★☆♥♡◆●【】\[\]｜|]', name or '')]
    segs = [' '.join(w for w in x.split() if not promo.search(w)) for x in segs]   # 홍보 낱말만 빼기
    segs = [x for x in segs if len(x) >= 2]
    lodging = [x for x in segs if re.search(r'호텔|리조트|펜션|스테이|풀빌라|모텔|하우스|빌라|콘도|글램핑|캠핑|한옥|게스트|레지던스|스위트|민박|숙소', x)]
    place = [x for x in segs if re.search(r'전시|뮤지엄|미술관|갤러리|테마파크|아쿠아|사파리|투어|스튜디오|랜드|월드|파크|정원|박물관', x)]   # 전시·투어 (2026-12-18)
    return (lodging or place or sorted(segs, key=len, reverse=True) or [(name or '').strip()])[0]


def coupang_product(url):
    """쿠팡 트래블 숙소 상품 페이지 → 이름·주소·소개·시설·후기·사진 주소."""
    url = (url or '').strip()
    if not re.match(r'https?://([\w-]+\.)*coupang\.com/', url):
        raise ValueError('쿠팡 링크가 아니에요')
    with urllib.request.urlopen(urllib.request.Request(url, headers=CP_UA), timeout=30) as r:
        final, html = r.geturl(), r.read().decode('utf8', 'ignore')
    m = re.search(r'<script id="travel-detail-product-data" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        raise ValueError('쿠팡 여행 숙소 상품 페이지가 아니에요 (trip.coupang.com/tp/products/... 링크를 넣어주세요)')
    p = json.loads(m.group(1)).get('product') or {}
    ticket = p.get('productType') == 'TICKET'   # 2026-12-18 사용자: 전시·해외 투어도 (티켓 상품)
    if p.get('productType') and p['productType'] not in ('ACCOMMODATION', 'TICKET'):
        raise SkipItem('숙소·전시·투어 상품이 아니에요 (항공·렌터카 등)')
    pid = p.get('productId') or (re.search(r'/products/(\d+)', final) or [None, ''])[1]
    imgs, seen = [], set()
    groups = sorted(p.get('imageGroups') or [], key=lambda g: g.get('type') == 'all')   # '전체'는 맨 뒤 (분류 이름을 살리려고)

    def src_of(i):
        s = i.get('originImagePath') or ''
        if '/remote/' in s:   # 잘린 썸네일 대신 원본 크기
            s = 'https://image.coupangcdn.com/' + s.split('/remote/', 1)[1].split('/', 1)[1]
        elif s.startswith('//'):
            s = 'https:' + s
        return s
    # 2026-12-31 사용자(6·7·8번 외부 사진만): 외관 묶음이 14장을 다 차지해 객실 사진이 잘렸음 → 외관·객실·부대시설 묶음에서 번갈아 한 장씩
    queues = [[src_of(i) for i in g.get('images') or []] for g in groups if g.get('type') != 'all']
    names = [g.get('name') or '' for g in groups if g.get('type') != 'all']
    while len(imgs) < 16 and any(queues):
        for gi, q in enumerate(queues):
            while q and len(imgs) < 16:
                s = q.pop(0)
                if s and s not in seen:
                    seen.add(s)
                    imgs.append({'url': s, 'group': names[gi]})
                    break
    for g in groups:   # 분류가 없으면 '전체'에서 채우기
        for i in g.get('images') or []:
            s = src_of(i)
            if s and s not in seen and len(imgs) < 16:
                seen.add(s)
                imgs.append({'url': s, 'group': g.get('name') or ''})
    if ticket:   # 티켓은 대표 사진이 적어서 상세 설명 사진도 (글자 많은 긴 포스터는 나중에 사진 컷에서 빠짐)
        for src in re.findall(r'<img[^>]+src="([^"]+)"', (p.get('content') or {}).get('content') or ''):
            src = 'https:' + src if src.startswith('//') else src
            if src not in seen and len(imgs) < 22:
                seen.add(src)
                imgs.append({'url': src, 'group': '상세 설명'})
    # 객실 사진은 페이지에 없고 따로 불러옴 (객실 타입별 공식 사진)
    rooms = []
    for days in (() if ticket else (7, 14, 30)):
        try:
            ci = datetime.now() + timedelta(days=days)
            body = json.dumps({'checkIn': f'{ci:%Y-%m-%d}', 'checkOut': f'{ci + timedelta(days=1):%Y-%m-%d}',
                               'numberOfAdults': 2, 'childrenAges': []}).encode()
            req = urllib.request.Request(f'https://trip.coupang.com/api/lodging/hotels/{pid}/rooms', data=body, method='POST',
                                         headers={**CP_UA, 'Content-Type': 'application/json', 'Referer': final})
            with urllib.request.urlopen(req, timeout=30) as r:
                rooms = json.loads(r.read().decode('utf8', 'ignore')).get('rooms') or []
        except Exception as e:
            print('쿠팡 객실 사진 불러오기 실패', e)
        if rooms:
            break
    prices = [int(((rm.get('representativePrice') or {}).get('discountedSalePrice')) or 0) for rm in rooms]
    price = min([x for x in prices if x > 0] or [0])   # 평일 1박·2인 최저가 (스레드 글에 '1박 N만원대')
    if ticket:
        pr = (p.get('representativeVendorItem') or {}).get('price') or {}
        price = int(pr.get('discountedSalePrice') or pr.get('salePrice') or 0)
    per_room, room_imgs = {}, []
    for rm in rooms:
        rname = re.sub(r'\s*-\s*.*?(?=\()', ' ', rm.get('vendorItemName') or '객실').strip()
        for i in rm.get('images') or []:
            s = i.get('originImagePath') or ''
            s = 'https:' + s if s.startswith('//') else s
            key = re.sub(r'\s', '', rname)
            if s and s not in seen and per_room.get(key, 0) < 3:
                seen.add(s)
                per_room[key] = per_room.get(key, 0) + 1
                room_imgs.append({'url': s, 'group': f'객실: {rname}'})
    imgs += room_imgs[:12]
    loc = p.get('location') or {}
    review = (p.get('bestReview') or {}).get('reviewContent') or {}
    rv = p.get('productReview') or {}
    return {
        'id': str(pid), 'link': f'https://trip.coupang.com/tp/products/{pid}' if pid else final,
        'name': cp_clean_name(p.get('productName')), 'type': p.get('productDetailType') or '',
        'address': loc.get('address') or '', 'landmark': loc.get('landmarkDistance') or '',
        'rating': f"{rv.get('ratingAverage')}점 ({rv.get('ratingCount')}개 후기)" if rv.get('ratingCount') else '',
        'intro': one_line(' '.join(x.get('description') or '' for x in (p.get('introductions') or [])[:1]), 1500),
        'facilities': sorted({f.get('description') for g in (p.get('facilities') or []) for f in (g.get('facilities') or []) if f.get('description')}),
        'review': one_line(review.get('content'), 300), 'images': imgs, 'price': price,
        'kind': ('전시' if p.get('productDetailType') == 'EXHIBITION' else '투어·입장권') if ticket else '숙소',
        'keyInfos': [f"{k.get('title')}: {k.get('description')}" for k in (p.get('keyInfos') or []) if k.get('description')],
    }


def codex_generate(prompt, refs=(), search=False, timeout=420, ratio=9 / 16):
    """참고 사진(refs: [(이름, 이미지)])을 붙여 새 사진 한 장 만들기. 진짜 이미지 생성 결과만 돌려줌."""
    exe = codex_exe()
    if not exe:
        raise RuntimeError('Codex 앱을 찾지 못했어요.')
    start = time.time()
    with tempfile.TemporaryDirectory() as d:
        args = []
        for name, img in refs:
            pth = os.path.join(d, name)
            h, w = img.shape[:2]
            f = min(1.0, 1280 / max(h, w))
            cv2.imwrite(pth, cv2.resize(img, (int(w * f), int(h * f))) if f < 1 else img)
            args.append(f'--image={pth}')
        top = [exe] + (['--search'] if search else [])
        try:
            r = run_codex(top + ['exec', '--skip-git-repo-check', '--enable', 'image_generation', '-c', 'approval_policy="never"',
                                 '-s', 'read-only', '-C', d, one_line(prompt), *args], stdin=subprocess.DEVNULL, env=codex_env(),
                          capture_output=True, text=True, timeout=timeout, encoding='utf8', errors='ignore')
        except subprocess.TimeoutExpired:
            raise RuntimeError(f'Codex 가 {timeout // 60}분 안에 끝내지 못했어요.') from None
        log = (r.stdout or '') + (r.stderr or '')
        gen = Path.home() / '.codex' / 'generated_images'
        sid = re.search(r'session id:\s*([0-9a-f-]{36})', log)
        if sid and (gen / sid.group(1)).exists():
            gen = gen / sid.group(1)
        cand = sorted((str(p) for p in gen.rglob('*.png') if p.stat().st_mtime >= start), key=os.path.getmtime, reverse=True) if gen.exists() else []
        out = next((im for im in (cv2.imread(c) for c in cand) if im is not None), None)
    if out is None:
        low = log.lower()
        if 'usage limit' in low or 'rate limit' in low:
            raise RuntimeError('ChatGPT 구독 한도에 걸렸어요. 잠시 뒤에 다시 해주세요.')
        print('Codex 출력:', log[-2000:])
        raise RuntimeError('Codex 가 사진을 만들지 못했어요.')
    h, w = out.shape[:2]   # 세로 비율(기본 9:16)로 가운데 자르기
    if w / h > ratio + 0.01:
        nw = int(h * ratio)
        out = out[:, (w - nw) // 2:(w - nw) // 2 + nw]
    return out


NAVER_UA = {'User-Agent': 'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36',
            'Accept-Language': 'ko-KR,ko;q=0.9'}


def cp_blogs(info, want=5):
    """네이버 블로그에서 이 숙소 실제 방문 후기 글을 몇 개 찾아 본문을 가져온다 (사용자 요청 2026-12-13).
    글은 사실 확인·요약용 — 문장을 그대로 옮기지 않는다."""
    import html as _html
    name = info.get('name') or ''
    try:
        u = 'https://search.naver.com/search.naver?ssc=tab.blog.all&query=' + urllib.parse.quote(f'{name} 후기')
        with urllib.request.urlopen(urllib.request.Request(u, headers={**NAVER_UA, 'User-Agent': CP_UA['User-Agent']}), timeout=20) as r:
            h = r.read().decode('utf8', 'ignore')
    except Exception as e:
        print('네이버 블로그 검색 실패', e)
        return []
    keys = [w for w in re.split(r'\s+', name) if len(w) >= 3] or [name]
    out = []
    for bid, no in list(dict.fromkeys(re.findall(r'https?://(?:m\.)?blog\.naver\.com/([\w-]+)/(\d{9,})', h)))[:12]:
        if len(out) >= want:
            break
        url = f'https://m.blog.naver.com/{bid}/{no}'
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=NAVER_UA), timeout=20) as r:
                page = r.read().decode('utf8', 'ignore')
        except Exception:
            continue
        paras = re.findall(r'<p class="se-text-paragraph[^"]*"[^>]*>(.*?)</p>', page, re.S)
        text = re.sub(r'[\s\u200b]+', ' ', ' '.join(_html.unescape(re.sub(r'<[^>]+>', '', x)) for x in paras)).strip()
        squash = text.replace(' ', '')
        if len(text) < 300 or not any(k.replace(' ', '') in squash for k in keys):   # 다른 숙소 글은 빼기
            continue
        photos = [re.sub(r'\?type=\w+', '?type=w400', x) for x in re.findall(r'data-lazy-src="(https://[^"]+pstatic\.net[^"]+)"', page)]
        out.append({'url': f'https://blog.naver.com/{bid}/{no}', 'text': text[:3000], 'photos': photos[1:9] or photos[:8]})
    return out


def cp_blog_photos(blogs, most=10):
    """블로그 사진은 '실제로 있는지 확인'용으로 AI 에게 보여만 줌 — 파일로 저장하지 않고, 만들 때 참고 사진으로도 안 씀."""
    out = []
    for b in blogs:
        for u in b.get('photos') or []:
            if len(out) >= most:
                return out
            try:
                req = urllib.request.Request(u, headers={**NAVER_UA, 'Referer': 'https://m.blog.naver.com/'})
                with urllib.request.urlopen(req, timeout=20) as r:
                    im = cv2.imdecode(np.frombuffer(r.read(), np.uint8), cv2.IMREAD_COLOR)
                if im is not None and min(im.shape[:2]) >= 150:
                    out.append(im)
            except Exception:
                pass
    return out


CP_HOOK = ('[후킹 말투 — 2027-01-02 사용자 요청, 요즘 먹히는 트렌드] hook 첫 줄, caption 첫 줄, threads 본문 3개의 첫 줄은 전부 '
           '"이 지역 관공서는 여기 왜 홍보 안 함?" 식의 후킹으로 시작할 것. 주소에서 시·군·구를 읽어 실제 관공서 이름을 쓸 것 '
           '(가평군 → 가평군청, 강릉시 → 강릉시청, 서울 마포구 → 마포구청, 제주 → 제주도청, 해외는 다낭시·푸꾸옥·베트남 관광청처럼, 일본 온천 마을은 하코네 관광청·유후인 관광청처럼 한국 사람이 아는 지명으로 — "하코네정", "유후시청" 같은 어색한 행정명 금지). '
           '예: "가평군청은 여기 왜 홍보 안 함??", "강릉시청 여기 아는 사람 있냐고;;", "양양군은 이런 데를 왜 숨겨둠?ㅋㅋ", '
           '"다낭시 관광청 일 안 하냐;; 여기 왜 홍보 안 해". hook·caption·본문 3개의 첫 줄은 서로 다른 문장으로 바꿔 쓸 것(같은 문장 반복 금지). '
           '둘째 줄부터는 왜 홍보해야 하는지 근거(뷰·시설·가격처럼 확인된 사실)를 이어서. 관공서를 욕하거나 비하하지 말고 장난스럽게만. '
           '숙소 이름은 여전히 쓰지 말 것. ')


def cp_plan(info, imgs, blogs=(), blog_imgs=(), style='vivid'):
    """숙소 정보 + 실제 사진을 보고 훅 문구·캡션·6컷 콘티(JSON)를 짠다. 주변 명소는 웹 검색으로 실제 모습 확인."""
    season = season_of(datetime.now().month)
    cut1, staging = CP_PLAN_LOOK.get('vivid' if style in ('photo', 'pop', 'mix', 'dusk', 'snap') else style) or CP_PLAN_LOOK['vivid']
    tags = ', '.join(f'img{k:02d}={im["group"] or "사진"}' for k, im in enumerate(info['images'][:len(imgs)], 1))
    prompt = (
        (f"※ 이 상품은 숙소가 아니라 {info.get('kind')} 상품이야 (쿠팡 티켓, 1인 가격). 아래 글의 '숙소'는 이 {info.get('kind')}(으)로 바꿔 읽고, "
         "객실·침실·거실·스파 컷 대신 대표 공간·작품·포토존·풍경·코스·밤 분위기 컷으로, 글도 1박 대신 1인 기준으로. 상세 설명 이미지의 글자는 사실 확인용. "
         + (f"상품 정보: {', '.join(info.get('keyInfos') or [])}. " if info.get('keyInfos') else '') if info.get('kind', '숙소') != '숙소' else '')
        + f"첨부 사진 img01~img{len(imgs):02d} 은 쿠팡 트래블에 올라온 숙소 '{info['name']}'의 실제 사진이야 (쿠팡 분류: {tags}). "
        f"숙소 정보 — 종류: {info['type']}, 주소: {info['address']}, 가까운 곳: {info['landmark']}, 평점: {info['rating']}, "
        f"시설: {', '.join(info['facilities'])}, 소개: {info['intro']}, 대표 후기: {info['review']}. "
        + (f"같은 폴더의 blogs.txt 에 이 숙소에 실제로 묵은 사람들의 네이버 블로그 후기 {len(blogs)}개가 있어. 꼭 읽고, 여러 후기에서 확인되는 실제 장점·꿀팁(뷰, 객실, 수영장, 조식, 주차, 걸어갈 수 있는 맛집·시장 등)을 hook·caption 에 녹일 것. "
           "후기 문장을 그대로 베끼지 말고 내 말로 바꿔 쓸 것. 협찬 글의 과장은 빼고 공통된 사실 위주로. "
           + (f"첨부 사진 중 blog01~blog{len(blog_imgs):02d} 는 방문자 블로그 사진이야. 이 숙소에 실제로 어떤 뷰·시설이 있는지 확인하는 데만 쓸 것 "
              "(예: 객실 창밖으로 바다가 정말 보이는지, 수영장 밤 조명, 조식). 블로그 사진으로 확인된 사실은 scene 에 반영해도 되지만, "
              "블로그 사진의 구도·소품을 따라 하지 말고 refs 에는 절대 넣지 말 것 (refs 는 img 번호만). " if blog_imgs else '')
           + '그리고 JSON 에 "blog":{"points":["장점 요약"],"tips":["꿀팁 요약"],"cons":["아쉬운 점 요약"]} 도 넣을 것 (각 2~5개, 짧게). ' if blogs else '')
        + 
        f"이 숙소를 소개하는 인스타 숏폼(세로 사진 6장 슬라이드)과 스레드 글을 기획해줘. 계절은 {season}. "
        + ((f"가격: 1인 {info['price']:,}원 — 글에는 정확한 숫자 절대 쓰지 말고 '{price_vague(info['price'])}'처럼 애매하게만. " if info.get('kind', '숙소') != '숙소' else
            f"가격: 평일 1박 2인 최저 {info['price']:,}원 — 글에는 정확한 숫자 절대 쓰지 말고 '1박 {price_vague(info['price'])}'처럼 애매하게만. ") if info.get('price') else '가격 정보 없음 (가격은 쓰지 말 것). ')
        + '반드시 JSON 하나만 출력: {"hook":["줄1","줄2"],"caption":"...","threads":{"main":[["본문1 문단1","본문1 문단2","본문1 문단3"],["본문2 문단1","..."],["본문3 문단1","..."]],"pin":"...","points":["...","...","..."],"facts":[["위치","..."],["온천","..."],["혜택","..."],["객실","..."]],"tip":"..."},"cuts":[{"title":"...","scene":"...","people":"none","refs":[1],"kind":"place"}]}. '
        'threads: 스레드에 올릴 글. main 은 서로 다른 각도의 본문 정확히 3개 (2026-12-18 사용자 예시 말투): '
        '① 숨은 곳 발견·썰 풀기(예: 서울에서 1시간 거리에 이런 데 숨어있는 거 실화냐;;) ② 돈·고생 아끼라는 반전(예: ~하느라 고생하지 마;;) ③ 가성비·가격 썰(예: 1박 20만원 후반대로 ~ 잡은 썰 푼다ㅋㅋㅋ). '
        '각 본문은 짧게 2~4줄(줄마다 한 문장) 반말 구어체 — 1줄: 아래 [후킹 말투] 의 관공서 훅, 2줄: 위치·거리 같은 구체적 사실 + ㅋㅋ, 3줄: 무료 혜택·시설 핵심을 숫자로(예: 프라이빗 전세탕 5개에 야식 라멘까지 전부 무료임.). ㅋㅋㅋ·;;·ㄷㄷ·🔥 는 자연스럽게 조금만. '
        'pin 은 인포크 제목으로 쓸 아주 짧은 한 줄 요약 — 12~18자, 지역 + 핵심 매력 1~2개, 이름 없이, 꾸밈말 빼고 (예: 남해 오션뷰 스파 풀빌라, 강릉 아르떼 미디어아트 전시). points 는 특징 요약 3개(각 한 문장). facts 는 스레드 타래(답글)에 「- 항목: 내용」 으로 들어갈 4~5개 — [항목, 내용] 쌍, 항목은 위치·온천/스파/수영장 같은 이 숙소 핵심 시설·혜택·객실 등 2~4글자, 내용은 숫자 넣어 한 줄(예: ["위치","역에서 도보 1분"], ["혜택","웰컴 라운지, 밤 야식 라멘 무료"]). tip 은 💡 뒤에 붙일 알아두면 좋은 꿀팁 한 줄. '
        '숫자·사실은 쿠팡 정보·블로그 후기·사진으로 확인된 것만. 숙소 이름은 threads 에도 절대 쓰지 말 것. '
        '숙소 이름은 hook·caption·해시태그 어디에도 절대 쓰지 말 것 (어딘지 궁금해서 링크를 누르게). 위치는 서해 바다 앞, 강원도 숲속처럼 넓은 지역까지만. '
        + CP_HOOK +
        'hook: 영상 위에 얹을 짧은 문구 4~6줄, 한 줄 20자 안팎, 반말 구어체, 첫 줄은 [후킹 말투] 의 관공서 훅, '
        'ㄷㄷ·ㅋㅋㅋ 같은 말투 조금, 가격·사실은 확실한 것만(모르면 쓰지 말 것). '
        'caption: 인스타 본문 5~8줄 (첫 줄은 [후킹 말투] 의 관공서 훅, 넓은 지역, 이런 사람에게 추천, 특징 2~3개, 마지막 줄 바로 위에 📍 숙소 정보·예약은 프로필 링크에서, 지역·여행 해시태그 6~8개), 줄바꿈은 \\n. '
        f'cuts: 정확히 6개, 이 순서: {cut1} 2 뷰 컷(객실 창가·테라스·풀 가장자리에서 보이는 풍경, 사람 없음) '
        '3 명장면(노을·야경·노천탕 등 이 숙소에서 가장 멋진 순간, 1번 외관과 겹치지 않게 다른 장소·시간대로(예: 객실 창가·테라스에서 보는 노을), 사람 없음) 4 객실(사람 없음, 분류가 "객실:"인 사진 중 침대·거실·창밖 뷰가 보이는 실내 사진을 refs 로, 수영장만 나온 사진은 객실 컷에 쓰지 말 것, 객실 타입 이름을 title 에) '
        '5 저녁 또는 시설(수영장·노천탕·라운지·바비큐 등 사진에 실제로 있고 보기 좋은 것. 주차장·입구·복도·계단·화장실·안내판처럼 밋밋한 곳은 절대 고르지 말 것) 6 주변 명소(근처 실제 관광지·먹거리, 사람 없음, kind=nearby). '
        '각 cut 에 "motion" 도 넣을 것: 이 사진 한 장을 5초 AI 영상(이미지→영상, 드리미나 등)으로 만들 때 쓸 영어 프롬프트 한두 문장 — 카메라 움직임(slow drone push-in, gentle dolly forward, slow pan 등) + 사진 속에서 자연스럽게 움직일 것(파도, 물결, 커튼, 김, 불빛 반짝임, 구름) + photorealistic, no text. 건물·구조는 바뀌지 않게. '
        'title 은 "외관: 해변 앞 호텔 (쨍한 낮)" 처럼 "종류: 짧은 설명". scene 은 한두 문장 한국어 장면 묘사(시간대·날씨·구도·보이는 것, 계절감). ' + staging +
        'kind=place 인 컷은 그 모습이 실제로 찍힌 사진 번호를 refs 에 1~3개 반드시 넣을 것 (창밖 풍경이 보이는 컷은 그 뷰가 찍힌 사진도). '
        '사진에 없는 시설·뷰·구조는 절대 지어내지 말 것 (사진에 바다가 안 보이면 오션뷰 금지, 사진에 없는 수영장·노천탕 금지). '
        '맞는 사진이 없는 장면은 사진이 있는 다른 장면으로 바꿀 것. 6컷은 서로 다른 장소·구도여야 하고, 같은 사진 번호를 두 컷 이상의 refs 에 쓰지 말 것 (비슷한 객실 창가 컷이 두 번 나오면 안 됨). '
        'kind=nearby 컷은 웹 검색으로 그 명소의 실제 생김새를 확인하고 scene 에 실제 모양을 구체적으로 적을 것, refs 는 []. JSON 외에는 아무것도 쓰지 말 것.')
    if style in ('photo', 'pop', 'mix', 'dusk', 'snap'):
        a, b = prompt.index('cuts: 정확히 6개, 이 순서:'), prompt.index('각 cut 에 "motion"')
        prompt = prompt[:a] + CP_PHOTO_CUTS + prompt[b:]
        prompt = prompt.replace('kind=nearby 컷은 웹 검색으로 그 명소의 실제 생김새를 확인하고 scene 에 실제 모양을 구체적으로 적을 것, refs 는 []. ', '')
    exe = codex_exe()
    with tempfile.TemporaryDirectory() as d:
        args = []
        if blogs:
            Path(d, 'blogs.txt').write_text('\n\n'.join(f"[후기 {k}] {b['url']}\n{b['text']}" for k, b in enumerate(blogs, 1)), encoding='utf8')
        for k, img in enumerate(imgs, 1):   # 짧은 이름으로 (Windows 명령줄 8191자 한도 — 해외 숙소처럼 사진 많으면 넘쳐서 콘티 실패했음)
            pth = os.path.join(d, f'img{k:02d}.jpg')
            cv2.imwrite(pth, cv2.resize(img, (512, int(512 * img.shape[0] / img.shape[1]))))
            args.append(f'--image=img{k:02d}.jpg')
        for k, img in enumerate(blog_imgs[:8], 1):
            pth = os.path.join(d, f'blog{k:02d}.jpg')
            cv2.imwrite(pth, cv2.resize(img, (384, int(384 * img.shape[0] / img.shape[1]))))
            args.append(f'--image=blog{k:02d}.jpg')
        outp = os.path.join(d, 'answer.txt')
        r = run_codex([exe, '--search', 'exec', '--skip-git-repo-check', '-c', 'approval_policy="never"', '-s', 'read-only', '-C', d,
                       '-o', 'answer.txt', prompt, *args], stdin=subprocess.DEVNULL, env=codex_env(), capture_output=True,
                      text=True, timeout=420, encoding='utf8', errors='ignore', cwd=d)
        ans = Path(outp).read_text(encoding='utf8', errors='ignore') if os.path.exists(outp) else (r.stdout or '')
        if not ans.strip():
            print('콘티 Codex 실패', r.returncode, (r.stderr or '')[-300:])
    m = re.search(r'\{.*\}', ans, re.S)
    if not m:
        raise RuntimeError('콘티를 짜지 못했어요.')
    plan = json.loads(m.group(0))
    cuts = []
    for c in (plan.get('cuts') or [])[:6]:
        refs = [int(x) for x in (c.get('refs') or []) if str(x).isdigit() and 1 <= int(x) <= len(imgs)][:3]
        kind = 'nearby' if c.get('kind') == 'nearby' else 'place'
        if kind == 'place' and not refs:   # 실제 사진이 없는 숙소 컷은 만들지 않음 (창작 금지)
            continue
        cuts.append({'title': one_line(c.get('title'), 60), 'scene': one_line(c.get('scene'), 400), 'motion': one_line(c.get('motion'), 400),
                     'people': 'none',   # 사람은 넣지 않음 (2026-12-14 사용자: 인물 별로)
                     'refs': refs, 'kind': kind})
    hook = [one_line(x, 40) for x in (plan.get('hook') or []) if str(x).strip()][:6]
    blog = plan.get('blog') if isinstance(plan.get('blog'), dict) else {}
    blog = {k: [one_line(x, 120) for x in (blog.get(k) or []) if str(x).strip()][:5] for k in ('points', 'tips', 'cons')}
    th = plan.get('threads') if isinstance(plan.get('threads'), dict) else {}
    mains = th.get('main') or []
    if mains and not any(isinstance(x, list) for x in mains):   # 예전 형식(줄 목록 하나) → 본문 하나
        mains = [mains]
    mains = [[one_line(p, 160) for p in (b if isinstance(b, list) else [b]) if str(p).strip()] for b in mains]
    threads = {'main': [b for b in mains if b][:3], 'pin': one_line(th.get('pin'), 80),
               'points': [one_line(x, 160) for x in (th.get('points') or []) if str(x).strip()][:3],
               'facts': [[one_line(f[0], 12), one_line(f[1], 120)] for f in (th.get('facts') or []) if isinstance(f, (list, tuple)) and len(f) >= 2 and str(f[1]).strip()][:5],
               'tip': one_line(th.get('tip'), 120)}
    return hook, str(plan.get('caption') or '').replace('\\n', '\n').strip(), cuts, blog, threads


def cp_prompt(no, cut, first_person, style='vivid'):
    """사용자 예시와 같은 모양의 사진 프롬프트 (규칙 문장은 코드가 항상 붙임)."""
    parts = [cut['scene']]
    if cut['people'] == 'one':
        who = f'인물: {CP_PERSON}' if not first_person or first_person == no else f'인물: {first_person}번과 같은 가상의 인물 (어깨 길이 검은 머리의 같은 여성).'
        parts.append(who + ' 뒷모습이나 옆뒤 모습만, 얼굴이 보이지 않게. 화면의 1/4 정도 크기로, 풍경이 주인공. '
                           '실존 인물·연예인 닮은 모습 금지, 참고 사진 속 사람을 옮기지 말 것.')
    elif cut['people'] == 'group':
        parts.append('사람: 여행객 몇 명이 작게, 뒷모습·옆모습으로 무리 지어 있는 정도. 한 사람만 크게 강조하지 말고 얼굴 클로즈업 금지. 모두 실존하지 않는 가상의 인물.')
    else:
        parts.append('사람: 없음 (사람·인물·손이나 발도 한 명도 넣지 말 것, 풍경과 공간만).')
    if cut['kind'] == 'place':
        parts.append(CP_REAL)
    else:
        parts.append('건물·시설·지형 모양은 웹 검색으로 확인한 실제 모습 그대로, 계절만 겨울로.')
    parts.append(CP_COMMON + (CP_LOOK.get(style) or CP_LOOK['vivid']))
    return f"{no}. {cut['title']}\n\n" + ' '.join(parts)


CP_DREAM_SEASON = {
    # 2026-12-17 사용자: 어딜 가나 눈 덮인 나무 → 실사에 없는 눈은 넣지 않고 실사폼 유지. 겨울 느낌은 빛·조명·김으로만
    '겨울': 'Give it a cozy winter mood using only light: low warm winter sunlight or soft overcast, warm interior lights, '
            'steam rising from any hot tub or heated pool. Do NOT add any snow, frost or snow-covered trees - keep every tree, plant, '
            'ground and the background landscape exactly as they look in the real photo. ',
    '봄': 'Make it a fresh spring day: soft sunlight, fresh green leaves and a few blossoms outside. ',
    '여름': 'Make it a bright early summer day: lush green trees outside, soft dappled sunlight. ',
    '가을': 'Make it a calm autumn day: warm golden leaves outside, soft low sunlight. ',
}


# 2026-12-17 사용자: 남쪽 지방인데 눈 있는 건 이상함 → 눈은 눈 오는 지역만 (중부·강원·산간·눈 많은 해외)
SNOW_PLACES = ('강원', '경기', '서울', '인천', '충북', '충청북', '세종', '대전', '충남', '충청남', '평창', '홍천', '가평', '양평', '포천', '파주',
               '춘천', '원주', '횡성', '속초', '고성', '양양', '강릉', '설악', '정선', '태백', '인제', '철원', '단양', '제천',
               '무주', '진안', '장수', '거창', '함양', '문경', '봉화', '영주', '울릉', '덕유산', '지리산',
               '홋카이도', '삿포로', '니세코', '오타루', '나가노', '하쿠바', '아오모리', '니가타', '알프스', '스위스')


def cp_snowy(info):
    """눈이 어울리는 곳인지 (주소·이름 기준). 겨울이 아니면 상관없음."""
    text = f"{(info or {}).get('address') or ''} {(info or {}).get('name') or ''}"
    return any(w in text for w in SNOW_PLACES)


def cp_season_text(snowy):
    season = season_of(datetime.now().month)
    if season == '겨울' and False:   # 눈은 이제 어느 지역에도 새로 넣지 않음 (위 '겨울' 문구가 공통)
        return ('Give it a clear crisp winter feeling WITHOUT any snow (this region rarely gets snow): bright low winter sunlight, clear blue sky, '
                'warm cozy light, steam rising from any hot tub or heated pool. No snow anywhere. ')
    return CP_DREAM_SEASON.get(season, '')


CP_STYLE_NOSNOW = ('06', '07')   # 작업실/스타일/쿠팡감성 중 눈이 안 나온 예시 (테이블 정물, 원목 다락방)


def cp_dream(real, cut, no, look='photo', snowy=True):
    """사용자 요청(2026-12-16): 쿠팡 실제 사진을 예시 사진(작업실/스타일/쿠팡감성)처럼 — 세로 3:4, 계절감, 따뜻한 조명, 잡지 같은 감성.
    숙소 구조(건물·창·가구 배치·재질)는 실제 사진 그대로."""
    is_night = any(w in (cut.get('title') or '') for w in ('야경', '밤', '저녁')) or (no == 3 and not cut.get('typed'))
    if look == 'pop' and '스파' in (cut.get('title') or ''):   # 2026-12-17 사용자: 몽환적인 미디어아트 전시 같은 밤 느낌도 쨍함에 같이
        return cp_twilight(real, cut)
    if look == 'pop' and not is_night:   # 2026-12-17 사용자: 쨍함의 화려한 밤은 과함 → 야경 컷만 감성 숙소 느낌으로
        return cp_pop(real, cut, no, snowy)
    sdir = WORK / '스타일' / '쿠팡감성'
    styles = sorted(sdir.glob('*.jpg')) if sdir.exists() else []
    styles = [f for f in styles if f.stem in CP_STYLE_NOSNOW] or styles
    picks = [styles[(no - 1 + k * 3) % len(styles)] for k in range(min(1 if look == 'mix' else 3, len(styles)))] if styles else []
    refs = [('real_photo.jpg', real)] + [(f'style_ref{k}.jpg', rt.imread(f)) for k, f in enumerate(picks, 1)]
    refs = [(nm, im) for nm, im in refs if im is not None]
    title = cut.get('title') or ''
    night = any(w in title for w in ('야경', '밤', '저녁')) or (no == 3 and not cut.get('typed'))   # 밤 컷
    detail = '디테일' in title
    # 2026-12-16 사용자: "좀 더 AI스러운 느낌" → 예시처럼 매끈하고 몽환적인 AI 렌더 느낌을 더 강하게
    prompt = ('Use your image generation tool to create ONE new dreamy, idealized vertical image (3:4 portrait) for an Instagram accommodation post, '
              'in the polished AI-rendered look of the style_ref*.jpg images. '
              'real_photo.jpg is a real photo of this accommodation: keep it recognizable as the same place (building shape, windows, pool, furniture types, '
              'materials, view), and keep it a real photograph (photoreal, like a professional camera shot, not an illustration): only perfect the light, color, styling and framing. '
              + ('Match the style_ref*.jpg look strongly: ultra clean and smooth surfaces, glowing soft light, warm golden spotlights and lamps, creamy whites, '
                 'honey wood tones, airy calm mood, perfectly styled minimal interior, soft haze and gentle glow, flawless symmetrical composition, '
                 'rich but soft colors, crisp high-detail render quality. Do not copy objects or content from the style references. ' if len(refs) > 1 else
                 'Look: ultra clean and smooth, glowing soft light, warm golden lamps, creamy whites, honey wood tones, dreamy calm mood, flawless composition, '
                 'crisp high-detail render quality. ')
              + ('Balance it halfway between that warm cozy look and a bright vivid travel-ad look: clear blue sky and clean turquoise water outside, '
                 'brighter and more saturated colors and a bit more contrast than the style references, while the interior keeps its warm golden glow. '
                 if look == 'mix' else '')
              + cp_season_text(snowy)
              + ('Make this one a magical night scene: deep navy starry sky' + ', warm golden light glowing from every window, '
                 'small warm garden lights' + (', a few sparkling string lights' if look == 'mix' else '') + '. ' if night else '')
              + ('This is a close-up detail shot: shallow depth of field, a few beautiful objects in sharp focus in this space '
                 '(for example coffee and pastries on a table by the window, cozy bedding, a lamp), background softly blurred but still showing this place. '
                 if detail else '')
              + 'Eye-level vertical shot with perfectly straight vertical lines, focusing on the most attractive part of the scene: '
              + one_line(cut.get('scene') or cut.get('title') or '', 120) + '. '
              'Do NOT add any trees, pine branches, bushes, plants or foliage that are not in the real photo - no foreground branches framing the shot. '
              'Everything spotless and tidy (no clutter, no signs, no text, no logos, no watermarks). No people at all. '
              'Use only the image generation tool. Do not run code, do not write or modify any files. Do nothing else.')
    return codex_generate(prompt, refs, ratio=3 / 4)


CP_GRADE = {
    'snap': 'natural recent-phone-camera look: true-to-life colors, clear blue sky and fresh greens only slightly richer than reality, normal contrast, '
            'real indoor light (some shadows and uneven light are fine), like an unedited but well-exposed photo a guest would post',
    'photo': 'warm cozy grading: golden warm light, creamy whites, honey wood tones, soft gentle glow',
    'mix': 'bright clean grading: clear fresh blue sky and water, crisp whites, interior lights slightly warm, balanced natural saturation',
    # 2026-12-29 사용자: 너무 AI스럽지 않게 → 몽환 글로우·파스텔 빼고 맑고 산뜻하게만
    # 2026-12-30 사용자: 너무 안 이쁨 → 조금 더 화사하고 생기 있게 (글로우·HDR 은 여전히 없음)
    'pop': 'bright fresh vibrant grading: deep clear blue sky and turquoise clean water, lush greens, warm sunlit highlights, lively rich colors, clearly brighter and more vivid than the original but still believable',
    # 2026-12-30 사용자: 다른 계정(감성 숙소 스레드) 사진 스타일 따줘 → 해질녘·블루아워·눈 오는 밤·일출 무드
    'dusk': 'premium boutique-hotel architectural photography grading: deep blue or soft pink-violet sky, warm amber interior and indirect cove lights glowing, '
            'cool-warm contrast, clean minimal surfaces, calm cinematic mood',
}
DUSK_MOOD = itertools.cycle((   # dusk 스타일: 컷마다 시간대 번갈아 (실외는 하늘·물, 실내는 창밖 빛·조명)
    'blue hour just after sunset: deep blue sky, every window and lamp glowing warm amber, soft reflections',
    'sunrise or sunset golden hour: low sun on the horizon, soft orange-pink sky, warm light across surfaces',
    'snowy winter night: fresh white snow on roofs, ground and trees, deep blue sky, warm glowing windows and lanterns, steam rising from any hot bath',
    'soft pink-violet dusk sky with the first warm lights turned on',
))
# 2027-01-01 사용자: 다낭 야자수에 눈 → 더운 나라는 눈 무드 빼기
WARM_PLACES = ('베트남', '다낭', '나트랑', '냐짱', '깜란', '캄란', '푸꾸옥', '호이안', '태국', '방콕', '푸켓', '파타야', '끄라비', '코사무이', '발리', '인도네시아',
               '필리핀', '세부', '보라카이', '보홀', '괌', '사이판', '하와이', '오키나와', '코타키나발루', '말레이시아', '싱가포르', '몰디브', '대만', '타이베이', '캄보디아', '라오스')


def is_warm_place(*texts):
    t = ' '.join(str(x or '') for x in texts)
    return any(w in t for w in WARM_PLACES) or bool(re.search(r'Vietnam|Thailand|Bali|Philippines|Guam|Okinawa|Hawaii|Malaysia|Singapore|Nha ?Trang|Da ?Nang|Phu ?Quoc|Cam ?Ranh|Hoi ?An|Phuket|Bangkok|Pattaya|Krabi|Samui|Cebu|Boracay|Bohol|Saipan|Kota ?Kinabalu|Maldives|Taipei|Taiwan', t, re.I))


def dusk_mood(warm=False):
    m = next(DUSK_MOOD)
    return next(DUSK_MOOD) if warm and m.startswith('snowy') else m


CP_SLIGHT = itertools.cycle((   # 2026-12-30 사용자: 쿠팡도 각도 조정 → 직접 서서 찍은 것처럼 살짝만 (15~20도)
    'take one or two steps to the right and turn the camera about 15-20 degrees to the left',
    'take one or two steps to the left and turn the camera about 15-20 degrees to the right',
    'step one step back and shoot from a slightly lower, natural standing eye level',
    'shoot from slightly higher, as if holding the camera up a little, looking a bit down at the scene',
))


SNAP_POV = itertools.cycle((   # 2027-01-02 snap: 손님이 폰으로 찍은 듯한 자리
    'standing just inside the doorway or entrance, looking into the space toward the window or view.',
    'from a corner of the room or deck, about three to five steps away from where real_photo.jpg was taken, turned toward the main subject.',
    'sitting down (on the bed edge, sofa, bath step or sunbed) at a lower eye level, looking toward the window, water or view.',
    'a little closer to the main subject (bath, bed, pool or building) so it fills more of the frame, as if the guest walked up to it.',
))
SNAP_TIME = itertools.cycle((   # 대부분 원래 시간대 그대로, 가끔만 늦은 오후 햇살
    'Keep the original time of day; if the sky is grey or washed out, make it a clear sunny day with a natural blue sky. ',
    'Keep the original time of day; if the sky is grey or washed out, make it a clear sunny day with a natural blue sky. ',
    'Make it a natural late afternoon with soft warm sunlight (not a dramatic sunset); indoor lamps may be on. ',
))


CP_COMP = (   # 2026-12-30 사용자: 조회수 잘 나오는 감성 숙소 계정 구도 따기 (컷 이름 → 구도)
    (('스파', '욕실', '욕조', '노천', '탕', '온천'),
     'Composition: symmetrical one-point view straight at the bath, the bath water filling the lower third in the foreground, '
     'the window or open view centered right behind it like a picture frame, horizon at the middle; calm still water reflecting the light. '),
    (('침실', '객실', '방'),
     'Composition: from the foot or the side of the bed at a low eye level, the bed in the lower foreground, '
     'the big window and its view centered behind it, walls and ceiling lines straight and symmetrical. '),
    (('뷰', '테라스', '오션', '바다', '일출', '수영장', '풀'),
     'Composition: a terrace edge, bath or pool edge in the foreground leading the eye to the view, horizon on the middle line, wide open sky. '),
    (('외관', '야경'),
     'Composition: building straight-on or at a slight three-quarter angle at eye level, centered and symmetrical, whole building visible, '
     'sky filling the upper third, warm lit windows, a clean path or low lawn in front. '),
    (('거실', '라운지', '주방', '다이닝'),
     'Composition: symmetrical wide view from the room corner or center at eye level, straight vertical lines, the window view visible, '
     'warm indirect lights on ceiling and walls. '),
)


def cp_comp(title):
    t = str(title or '')
    for keys, comp in CP_COMP:
        if any(k in t for k in keys):
            return comp
    return ''


def cp_grade(real, look='photo', food=False, hero=False, title='', warm=False):
    """쿠팡 실제 사진을 바탕으로 색감·빛 보정 + 각도를 살짝 바꿔 직접 찍은 사진처럼. 음식 사진은 각도 그대로.
    hero(외관·야경): 숙소 건물이 주인공으로 크게 부각되게."""
    h, w = real.shape[:2]
    angle = ('Keep the exact same framing and camera angle. ' if food else
             'Change the camera position just a little, as if the traveler stood in a slightly different spot: ' + next(CP_SLIGHT) + '. '
             'The same main subject stays in the center and the whole space stays in view; keep vertical lines straight, '
             'no strong perspective change, no fisheye, do not crop or zoom in a lot. '
             # 2026-12-30 사용자: 제발 이런 식으로 숙소가 돋보이고 가고 싶게
             'Make the place itself (room, bath, pool, view, lounge) the clear hero that makes people want to go: nothing blocking it in the foreground '
             '(no branches, plants, poles, clutter or messy objects in front), tidy and inviting, the best spot of the stay shown at its best. ')
    if hero:   # 2026-12-30 사용자: 숙소가 부각되게
        angle = ('Make the accommodation building the clear HERO of the photo: move the camera closer to the main building of real_photo.jpg '
                 'so that this building fills about 60-70% of the frame and stands out (seen slightly from the side, a natural eye-level or slightly raised view, '
                 'vertical lines straight). Show the building exactly as in real_photo.jpg (same shape, windows, balconies, materials, colors) - '
                 'do not invent new floors, wings or decorations. Give the facade beautiful warm sunlight (or warm glowing windows if it is evening), '
                 'crisp clean walls and glass. '
                 # 2026-12-30 사용자: 앞에 나무가 건물을 가려서 이상함 → 나무 치우고 건물이 시원하게 보이게
                 'Choose a camera spot with a CLEAR, UNOBSTRUCTED view of the building: no trees, bushes or branches in the foreground '
                 'and nothing covering the facade, windows or balconies. Trees and garden may appear only small at the sides or behind the building, '
                 'and a low tidy lawn or path may be in front. The whole building should be visible, not cut off at the sides. '
                 'Parking lots, roads, poles and empty fields should be small or out of the frame. ')
    if not food:
        comp = cp_comp(title)
        if comp and look == 'dusk' and not hero:   # 2026-12-30 사용자: 색만 말고 구도도 바꿔서 → 구도가 원본 각도보다 우선
            angle = ('Re-shoot this place as a NEW photo from a different camera position that follows this composition '
                     '(the composition matters more than matching the original camera angle): ' + comp +
                     'If real_photo.jpg is a high drone or top-down view, shoot instead from human eye level on the ground, deck or terrace. '
                     'Only the camera position changes: keep the place itself the same (same pool or bath shape, buildings, rooms, materials, furniture and colors); '
                     'do not invent new buildings, rooms or views. Nothing blocking the subject in the foreground. '
                     # 2026-12-31 사용자: 보정은 예쁜데 구도가 맘에 안 듦 → 구도도 신경써서: 잘 찍은 숙소 사진처럼 반듯하고 시원하게
                     'Frame it like a skilled hotel photographer: camera at chest height, perfectly level horizon, vertical lines of walls and windows perfectly straight '
                     '(no tilted, dutch or distorted fisheye angle), the main subject (bath, bed, pool or view) clearly centered and not cut off at the edges, '
                     'show enough of the space to feel open and airy, balanced left and right, clean uncluttered frame. ')
        else:
            angle += comp
    if look == 'snap' and not food:   # 2027-01-02 사용자: 너무 과하지 않게, 날것인데 실제로 찍은 듯한 구도로 바꿔서
        angle = ('Re-shoot this place as a NEW casual photo taken by a guest during the stay with a phone, from a different natural spot: '
                 + next(SNAP_POV) + ' Handheld at natural eye level, a relaxed real-life framing (subject slightly off-center is fine, not a perfectly '
                 'symmetrical advertising shot), vertical lines roughly straight, normal phone lens (no wide fisheye, no drone). '
                 'If real_photo.jpg is a high drone or top-down view, shoot instead from the ground, deck or terrace at eye level. '
                 'Only the camera position changes: keep the place itself exactly the same (same shapes, rooms, furniture, materials, colors and view); '
                 'do not invent anything new and do not make it bigger or fancier than it is. Nothing ugly blocking the subject in the foreground. '
                 # 2027-01-02 사용자: 그지같은 식물 넣지 말자 → 앞·모서리에 걸친 잎·가지 금지
                 'NO plants, leaves, branches, palm fronds or flowers in the foreground or hanging into the edges or corners of the frame '
                 '(do not frame the shot with foliage, do not add potted plants); trees may appear only in the background where they really are. ')
    prompt = ('Use your image generation tool to EDIT the attached photo (real_photo.jpg) of an accommodation. '
              + angle +
              'Keep the same building, rooms, furniture, materials, '
              'objects, trees, plants and landscape - do not add, remove or invent anything; show only parts that logically exist. '
              # 2026-12-25 사용자: 쿠팡도 약간 이쁘게 → 구도는 그대로, 시간대·날씨만 번갈아 + 잡지처럼 밝게
              # 2026-12-29 사용자: 너무 AI스럽게 만들지 말기 → 시간대 바꾸기·몽환 글로우 빼고, 실제 사진을 잘 찍은 것처럼만
              + ('Change the time of day and weather to: ' + dusk_mood(warm) + ' (no snow or frost anywhere: this is a warm tropical place) ' * warm + ' (indoor rooms: change the light through the windows to match, '
                 'turn on warm indirect cove lighting, wall lights and lamps so the room glows cozy and calm; keep the room bright enough to see clearly). '
                 if look == 'dusk' else
                 next(SNAP_TIME) if look == 'snap' else
                 'Keep the original time of day and weather; only make a grey or washed-out sky a little clearer and bluer. Do not turn day into sunset or night. ') +
              # 2026-12-29 사용자: AI 느낌 안 나게 직촬 느낌, 잘 찍은 사진처럼
              'Make it look like a real photo a traveler who is good at photography took themselves during the stay with a good camera or a recent phone (직촬 느낌): natural daylight or room light, true colors, real textures, natural soft shadows, a very slight natural lens vignette. '
              # 2026-12-30 사용자: 너무 안 이쁨 → 자연스러움은 지키되 확실히 예쁘고 가고 싶게
              + ('A pleasant, inviting real snapshot - nicer than real_photo.jpg only in a believable way (a good day, good light), '
                 'NOT a polished advertising or magazine render: no perfect symmetry, no dramatic sky, no glowing lights everywhere, no extra luxury. '
                 if look == 'snap' else
              'It must be clearly MORE BEAUTIFUL and more inviting than real_photo.jpg - the best, most eye-catching shot of the trip that makes people want to book: '
              'beautiful flattering light (soft warm sunlight on surfaces, cozy warm lamps indoors), rich but natural colors (deep blue sky and water, fresh greens, warm wood), '
              'good depth and a pleasant mood. Never plain, flat, dull, grey or washed-out. ') +
              'Bright, clean, balanced contrast with detail in shadows and highlights; never darker, greyer or duller than real_photo.jpg. '
              # 2026-12-26 사용자: 음식 퀄리티 떨어짐 → 음식 사진은 다시 그리지 않고 자연스럽게만
              'If the photo is mainly food, drinks or a dining table: keep every dish, texture and plate exactly as it is '
              '(never redraw, smooth or plasticize the food), only make it look fresh and appetizing like a natural food magazine photo with soft daylight and true colors. '
              'Apply ' + CP_GRADE.get(look, CP_GRADE['photo']) + '. Improve exposure and white balance, lift shadows a little, '
              'make it a little sharper and cleaner, keeping real textures (wood grain, fabric, stone, water). '
              'No glow, no bloom, no haze, no HDR look, no oversaturation, no plastic-smooth surfaces: it must look like an untouched real photo taken on a good day, not AI. '
              'Keep signs and building lettering exactly as in the photo (do not rewrite, sharpen into new words or invent names). '
              'Only remove overlaid text, watermarks or logos if there are any. '
              'Use only the image generation tool. Do not run code, do not write or modify any files. Do nothing else.')
    out = codex_generate(prompt, [('real_photo.jpg', real)], ratio=max(w / h, 0.3))
    return cv2.resize(out, (w, h), interpolation=cv2.INTER_CUBIC)


def real_is_aerial(img):
    """드론으로 위에서 내려다본 사진: 위쪽에 하늘이 거의 없고 바깥(초록·물) 비중이 큼."""
    hsv = cv2.cvtColor(cv2.resize(img, (160, 120)), cv2.COLOR_BGR2HSV)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    top = slice(0, 18)
    sky = (((h >= 90) & (h <= 130) & (s < 160) & (v > 150)) | ((s < 30) & (v > 200)))[top].mean()
    nature = (((h >= 35) & (h <= 100) & (s > 60)) | ((h >= 85) & (h <= 110) & (s > 90)))
    return sky < 0.08 and nature.mean() > 0.45 and nature[top].mean() > 0.35


def real_straighten(img):
    """벽·창틀 세로선이 기울었으면 반듯하게 (최대 4도)."""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    sc = 800 / max(g.shape)
    e = cv2.Canny(cv2.resize(g, None, fx=sc, fy=sc), 60, 160)
    lines = cv2.HoughLinesP(e, 1, np.pi / 360, 60, minLineLength=int(e.shape[0] * 0.18), maxLineGap=6)
    angs = []
    for x1, y1, x2, y2 in (lines.reshape(-1, 4) if lines is not None else []):
        a = np.degrees(np.arctan2(x2 - x1, y2 - y1))
        a = (a + 90) % 180 - 90
        if abs(a) < 6:
            angs.append(a)
    if len(angs) < 4:
        return img
    a = float(np.median(angs))
    if abs(a) < 0.3:
        return img
    a = max(-4, min(4, a))
    hh, ww = img.shape[:2]
    rad = np.radians(abs(a))
    z = np.cos(rad) + max(ww / hh, hh / ww) * np.sin(rad)   # 돌리고 생긴 빈 모서리가 안 보이게 확대
    M = cv2.getRotationMatrix2D((ww / 2, hh / 2), -a, z)
    return cv2.warpAffine(img, M, (ww, hh), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT)


def real_crop(img, w=1080, h=1350, tight=0.9):
    """세로 4:5 로 '가장 볼 게 많은' 부분을 골라 자르고 살짝 당겨 찍은 것처럼."""
    ih, iw = img.shape[:2]
    wide = iw / ih > w / h
    if wide:   # 가로 사진은 이미 양옆이 많이 잘리니 더 당기지 않음
        ch = ih; cw = int(ch * w / h)
    else:
        cw = int(iw * tight); ch = int(cw * h / w)
    cw, ch = min(cw, iw), min(ch, ih)
    g = cv2.cvtColor(cv2.resize(img, (iw // 4, ih // 4)), cv2.COLOR_BGR2GRAY).astype(np.float32)
    mag = cv2.GaussianBlur(np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0)) + np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1)), (0, 0), 6)
    cx, cy = (iw - cw) / 2, (ih - ch) / 2
    best, bx, by = -1, int(cx), int(cy)
    # 주인공(침대·욕조·풀)은 보통 가운데 → 가운데에서 조금만 움직여 보며 고르기 (가장자리 잡동사니로 쏠리지 않게)
    for x in np.linspace(cx - (iw - cw) * 0.18, cx + (iw - cw) * 0.18, 7).astype(int):
        for y in np.linspace(cy - (ih - ch) * 0.25, cy + (ih - ch) * 0.1, 4).astype(int):
            x, y = max(0, min(iw - cw, x)), max(0, min(ih - ch, y))
            sc = mag[y // 4:(y + ch) // 4, x // 4:(x + cw) // 4].mean()
            off = abs((x + cw / 2) / iw - 0.5) + abs((y + ch / 2) / ih - 0.47)
            sc *= 1 - 2.0 * off
            if sc > best:
                best, bx, by = sc, x, y
    im = img[by:by + ch, bx:bx + cw]
    return cv2.resize(im, (w, h), interpolation=cv2.INTER_AREA if im.shape[1] > w else cv2.INTER_CUBIC)


def real_grade(img, seed=0):
    """직접 가서 잘 찍은 사진처럼: 맑고 산뜻한 색, 따뜻한 실내, 과하지 않은 선명도 (AI 없이)."""
    im = img.astype(np.float32) / 255
    m = im.reshape(-1, 3).mean(0); g = m.mean()
    warm = m[2] > m[0] * 1.25
    im = im * (1 + (0.12 if warm else 0.3) * (g / np.maximum(m, 1e-3) - 1))   # 색 쏠림만 살짝
    L = cv2.cvtColor(np.clip(im, 0, 1), cv2.COLOR_BGR2GRAY)
    lo, hi = np.percentile(L, 0.3), np.percentile(L, 99.6)
    im = np.clip((im - lo * 0.7) / max(hi - lo * 0.7, 0.25), 0, 1)
    lab = cv2.cvtColor((im * 255).astype(np.uint8), cv2.COLOR_BGR2LAB)
    l = lab[..., 0]
    lab[..., 0] = cv2.addWeighted(l, 0.7, cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8)).apply(l), 0.3, 0)
    im = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR).astype(np.float32) / 255
    im = np.power(im, 1 / 1.1)   # 밝고 산뜻하게
    im = im + 0.08 * (im - 0.5) * (1 - np.abs(2 * im - 1))   # 부드러운 대비
    hsv = cv2.cvtColor(np.clip(im, 0, 1), cv2.COLOR_BGR2HSV)
    hh, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    s = s * (1 + 0.35 * (1 - s))
    blue = cv2.GaussianBlur(((hh > 180) & (hh < 250) & (v > 0.35)).astype(np.float32), (0, 0), 5)
    green = cv2.GaussianBlur(((hh > 70) & (hh < 170)).astype(np.float32), (0, 0), 5)
    s = s * (1 + 0.2 * blue + 0.12 * green); v = v * (1 - 0.04 * blue)
    hsv[..., 1], hsv[..., 2] = np.clip(s, 0, 1), np.clip(v, 0, 1)
    im = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
    im[..., 2] *= 1.025; im[..., 1] *= 1.005; im[..., 0] *= 0.98   # 햇살처럼 살짝 따뜻하게
    im = cv2.addWeighted(im, 1.25, cv2.GaussianBlur(im, (0, 0), 1.0), -0.25, 0)
    hh_, ww_ = im.shape[:2]
    y, x = np.ogrid[:hh_, :ww_]
    r = np.sqrt(((x - ww_ / 2) / (ww_ / 2)) ** 2 + ((y - hh_ / 2) / (hh_ / 2)) ** 2)
    im *= (1 - 0.08 * np.clip(r - 0.6, 0, 1) ** 1.5)[..., None]   # 렌즈처럼 가장자리 살짝 어둡게
    im += np.random.default_rng(seed).normal(0, 0.006, im.shape[:2])[..., None].astype(np.float32)   # 아주 약한 입자감
    return (np.clip(im, 0, 1) * 255).astype(np.uint8)


def cp_real(img, seed=0):
    """2027-01-02 사용자: AI 광고 사진 티 없이, 직접 가서 찍은 것처럼 + 더 예쁘게 → AI 안 쓰고 실제 사진을 반듯하게·잘 자르고·보정."""
    return real_grade(real_crop(real_straighten(img)), seed)


def cp_fit(im, w=1080, h=1350):
    """모든 사진을 같은 크기(세로 4:5, 인스타·스레드 기본)로: 가운데 기준으로 잘라 맞춤."""
    ih, iw = im.shape[:2]
    if iw / ih > w / h:
        nw = int(ih * w / h)
        x = (iw - nw) // 2
        im = im[:, x:x + nw]
    else:
        nh = int(iw * h / w)
        y = max(0, (ih - nh) // 2 - (ih - nh) // 8)   # 세로가 길면 살짝 위쪽을 살림
        im = im[y:y + nh]
    return cv2.resize(im, (w, h), interpolation=cv2.INTER_AREA if im.shape[1] > w else cv2.INTER_CUBIC)


def cp_renumber(it):
    """못 만든 컷은 빼고 남은 사진 파일 이름을 2_사진01, 02, … 순서대로 다시 붙인다."""
    keep = [c for c in it['cuts'] if c.get('file')]
    tmp = []
    for c in keep:   # 이름 겹치지 않게 임시 이름으로 먼저
        f = WORK / urllib.parse.unquote(c['file'].replace('/files/', '', 1))
        t = f.with_name('_tmp_' + f.name)
        if f.exists():
            f.rename(t)
        tmp.append(t)
    for k, (c, t) in enumerate(zip(keep, tmp), 1):
        c['no'] = k
        f = (Path(it['folder']) / safe_name(f"2_사진{k:02d}_{c['title'].split(':')[0]}")).with_suffix('.jpg')
        if t.exists():
            t.rename(f)
        c['file'] = save_img_rel(f)
    it['cuts'] = keep


def cp_photo_ok(im):
    """사진 컷으로 쓸 수 있는 실제 사진인지 — 티켓 상세 설명의 세로로 긴 글자 포스터는 뺌."""
    return im is not None and im.shape[0] <= im.shape[1] * 1.5


CP_WOW = (('스파', '수영장', '풀', '노천', '온천', '자쿠지', '월풀', '히노키', '욕조'), ('야경', '밤', '노을', '불멍'),
          ('뷰', '전망', '테라스', '데크', '바다', '계곡', '오션'), ('침실', '객실', '침대'), ('거실', '라운지'), ('외관',))


def cp_wow(c):
    """예쁜(클릭 부르는) 컷 먼저: 스파·수영장 → 야경·노을 → 뷰 → 침실 → 거실 → 외관 → 나머지(부엌·식탁 등)."""
    return next((i for i, ks in enumerate(CP_WOW) if any(k in c['title'] for k in ks)), 9)


def cp_moments(info, blogs, most=3, bphotos=()):
    """블로그 후기 '글'만 읽고 (사진은 안 씀) 가고 싶어지는 경험·풍경 장면을 고른다 (2026-12-18 사용자: 친구도 글 기반).
    전시·투어(bphotos 있음): 2026-12-18 사용자 "진짜가 아니면 못 올림 → 블로그 후기 사진 가져와서 재구성" — 사진에 실제로 찍힌 장면만, refs 로 사진 번호."""
    if not blogs:
        return []
    if bphotos:
        texts = ' || '.join(f'[후기{i + 1}] ' + re.sub(r'["\\<>|&^%\r\n]', ' ', b['text'][:300]) for i, b in enumerate(blogs[:10]))
        try:
            ans = codex_ask(f'{info.get("kind")} "{info.get("name")}" 방문 블로그 사진 img01~img{len(bphotos):02d} 와 후기야. 숏폼에 쓸 장면 {most}개를 골라줘 - '
                            '반드시 첨부 사진에 실제로 찍힌 작품·공간·풍경만, 서로 다른 장면, 선명하고 예쁜 것. 이 상품과 관계없는 사진(음식점·카페·차 안·다른 장소)은 빼. '
                            '보는 사람이 여기 가고 싶어지는 대표 명소·풍경·포토존 위주로. 집결지·버스·깃발·티켓·영수증·예약 화면 캡처·평범한 도시 거리·음식은 절대 고르지 마. 사진 속 사람은 나중에 지우니 사람이 있어도 장소가 예쁘면 골라도 돼. '
                            'JSON 배열로만 답해: [{"title":"한국어 4~8자","scene":"English: exactly what the real artwork/space/view looks like (colors, motifs, structure)","refs":[1,2]}] '
                            'refs 는 그 장면이 찍힌 사진 번호 1~3개. 코드 실행 금지. 후기: ' + texts, list(bphotos), timeout=300, width=400)
            m = re.findall(r'\[.*\]', ans, re.S)
            out = [{'title': str(x['title'])[:20], 'scene': str(x['scene']),
                    'brefs': [int(r) for r in (x.get('refs') or []) if str(r).isdigit() and 0 < int(r) <= len(bphotos)][:3]}
                   for x in json.loads(m[-1])[:most] if x.get('scene')] if m else []
            return [x for x in out if x['brefs']]
        except Exception as e:
            print('블로그 사진 장면 고르기 실패:', e)
            return []
    texts = ' || '.join(f'[후기{i + 1}] ' + re.sub(r'["\\<>|&^%\r\n]', ' ', b['text'][:500]) for i, b in enumerate(blogs[:10]))
    try:
        ans = codex_ask(f'{info.get("kind") or "숙소"} "{info.get("name")}" 방문 블로그 후기 {len(blogs[:10])}개야. 숏폼 첫 장에 쓸 "가고 싶어지는" 경험·풍경 장면 {most}개를 골라줘 '
                        '(예: 숙소 강아지·동물, 계곡 데크, 불멍, 바비큐 그릴, 노을, 별, 노천탕 김, 수영장 물빛, 근처 바다·명소, 조식 한 상). 후기에 실제로 나온 것만, 서로 다른 장면·다른 시간대(낮 하나, 노을이나 밤 하나 포함), 사람 없는 장면. '
                        '부엌·식탁·화장실은 빼. JSON 배열로만 답해: [{"title":"한국어 4~8자","scene":"English: subject in the foreground, the place around it, time of day"}] '
                        '코드 실행 금지. 후기: ' + texts, [], timeout=240)
        m = re.findall(r'\[.*\]', ans, re.S)
        out = [{'title': str(s['title'])[:20], 'scene': str(s['scene'])} for s in json.loads(m[-1])[:most] if s.get('scene')] if m else []
    except Exception as e:
        print('블로그 장면 고르기 실패:', e)
        out = []
    return out


CP_ANGLES = (   # 블로그 사진과 구도가 겹치지 않게 카메라를 확실히 바꿈
    'shot from the side at a 40-degree angle instead of straight on, showing the depth of the space',
    'a close-up detail shot moving much closer to the main artwork or subject, filling the frame',
    'a wide shot from much further back and lower, showing more of the floor reflections and surroundings',
    'a low-angle shot from near the floor looking up at the main subject',
    'shot from a higher position looking slightly down across the whole scene',
)


def cp_moment(c, place_imgs, blog_imgs=()):
    """블로그 글에서 고른 장면을 '주인공 컷'으로 새로 그린다: 주인공 크게, 역광 햇살·빛 번짐, 숙소 모습은 쿠팡 실제 사진 기준.
    분위기 참고: 작업실/스타일/주인공컷 (사용자가 '깔 괜찮다' 한 예시)."""
    blog_imgs = [im for im in blog_imgs if im is not None][:3]
    if blog_imgs:   # 전시·투어: 블로그 실제 사진 속 장면을 다른 구도로 재구성 (실제 모습 유지)
        refs = [(f'real_scene{k}.jpg', im) for k, im in enumerate(blog_imgs, 1)]
        prompt = ('Use your image generation tool to create ONE new vertical photo for an Instagram travel post. '
                  'The attached real_scene photos are real visitor photos of this exact place. Recreate THE SAME real scene faithfully - '
                  'same artwork, colors, motifs, lights, structures and surroundings, nothing invented - as a new clean shot: '
                  'BUT with a clearly different camera: ' + CP_ANGLES[sum(map(ord, c.get('title') or '')) % len(CP_ANGLES)] + ' - '
                  'the framing must look obviously different from every reference photo (2026-12-18 사용자: 구도만 바꿔줘), sharp and clear. '
                  'Scene: ' + c['scene'] + '. Remove all people, hands, phones, text, logos and watermarks. '
                  'Make it feel like a dreamy travel moment (2026-12-18 사용자: 여행 느낌): warm golden-hour sunlight with a soft sun flare, or glowing evening lanterns and a deep blue or pink sky if that fits the place; '
                  'show a wide sense of the destination, rich vivid colors, polished travel-ad look that still feels like a real photo. '
                  'Use only the image generation tool. Do not run code, do not write or modify any files. Do nothing else.')
        return codex_generate(prompt, refs, ratio=4 / 5)
    refs = [(f'place_photo{k}.jpg', im) for k, im in enumerate(place_imgs[:2], 1) if im is not None]
    sdir = WORK / '스타일' / '주인공컷'
    style = sorted(sdir.glob('*.jpg'))[:1] if sdir.exists() else []
    for f in style:
        im = rt.imread(f)
        if im is not None:
            refs.append(('style_mood.jpg', im))
    prompt = ('Use your image generation tool to create ONE new vertical photo for an Instagram travel post. '
              'Scene: ' + c['scene'] + '. The main subject is large and close to the camera in the foreground. '
              'The place in the background (accommodation, exhibition space or tour spot) must look like the attached place_photo images (same buildings, rooms, artworks, materials, surroundings), slightly out of focus. '
              + ('Light and mood like style_mood.jpg (use it ONLY for light, color and lens style, not its content): ' if style else '')
              + 'light that fits the scene time - for daytime: golden late-afternoon backlight with a soft sun flare and glowing rim light; for sunset or night: warm glowing lights, deep blue or pink sky, soft reflections - lush rich colors, dreamy shallow depth of field, '
              'polished AI-enhanced travel-ad look that still feels like a real phone photo. '
              'No people, no hands, no text, no logos, no watermark, no snow unless it is in the place photos. '
              'No autumn red/orange maple leaves and no cherry blossoms (it is not that season) - keep the trees and plants like the place photos. '
              'Use only the image generation tool. Do not run code, do not write or modify any files. Do nothing else.')
    return codex_generate(prompt, refs, ratio=4 / 5)


def cp_twilight(real, cut):
    """몽환 컷 (사용자가 보여준 부산 미디어아트 전시 사진 느낌): 해 진 직후 깊은 보랏빛·남색 하늘과 별, 물 위에 번지는 빛 반사, 옅은 물안개.
    사진처럼 실감 나게, 숙소 구조와 풍경은 실제 사진 그대로, 사람 없음."""
    prompt = ('Use your image generation tool to create ONE new vertical photo (3:4 portrait) for a viral travel post. '
              'real_photo.jpg is a real photo of this accommodation: keep the same place exactly (building, pool or bath, windows, furniture, '
              'trees, plants and the background landscape as they really are; do not add snow). '
              'Show it at dreamy blue hour just after sunset, like an immersive media-art scene but still a real photograph: deep violet and navy sky '
              'with the first stars, a thin glowing band of orange-pink light on the horizon, the water surface glowing and mirroring the sky and warm lights, '
              'soft mist or steam drifting over the water, a few warm lights glowing, calm cinematic mood. Photoreal, like a professional long-exposure camera shot, '
              'not an illustration. Focus on: ' + one_line(cut.get('scene') or cut.get('title') or '', 120) + '. '
              'Do NOT add any trees, pine branches, bushes, plants or foliage that are not in the real photo - no foreground branches framing the shot. '
              'No text, no logos, no watermarks, no people at all. '
              'Use only the image generation tool. Do not run code, do not write or modify any files. Do nothing else.')
    return codex_generate(prompt, [('real_photo.jpg', real)], ratio=3 / 4)


def cp_pop(real, cut, no, snowy=True):
    """쨍한 스레드 감성: 진한 색감·HDR·극적인 빛, 밤은 눈 내리는 화려한 조명. 숙소 구조는 실제 사진 그대로."""
    title = cut.get('title') or ''
    night = any(w in title for w in ('야경', '밤', '저녁')) or (no == 3 and not cut.get('typed'))
    detail = '디테일' in title
    season = season_of(datetime.now().month)
    prompt = ('Use your image generation tool to create ONE new eye-catching vertical image (3:4 portrait) for a viral travel post on Threads/Instagram. '
              'real_photo.jpg is a real photo of this accommodation: keep it recognizable as the same place (building shape, windows, pool, furniture, '
              'materials, view), and keep it a real photograph (photoreal, like a professional camera shot, not an illustration): only make the light, color and framing jaw-dropping. '
              'Look: bold vivid saturated colors, punchy contrast, crisp HDR detail, glossy polished AI-render quality, dramatic light. '
              + ('Deep blue sky, turquoise clear water, ' if not night else '')
              + ('crisp clear winter sunlight, NO added snow or snow-covered trees anywhere, every tree, plant and the landscape exactly as in the real photo, ' if season == '겨울' else 'lush vivid greenery and flowers, ')
              + ('magical night: dark navy sky' + ' full of stars' + ', glowing warm windows, sparkling colorful lights and illuminations around, '
                 'steam rising from warm water. ' if night else 'bright sunny day with a few soft clouds. ')
              + ('Close-up detail shot with shallow depth of field, rich colors, this place softly visible behind. ' if detail else
                 'Use a dynamic, impressive angle (high drone view for exteriors, wide low angle for pools and views, wide eye-level for rooms) '
                 'with perfectly straight vertical lines. ')
              + 'Focus on: ' + one_line(cut.get('scene') or title, 120) + '. '
              'Do NOT add any trees, pine branches, bushes, plants or foliage that are not in the real photo - no foreground branches framing the shot. '
              'Spotless and tidy, no text, no logos, no watermarks, no people at all. '
              'Use only the image generation tool. Do not run code, do not write or modify any files. Do nothing else.')
    return codex_generate(prompt, [('real_photo.jpg', real)], ratio=3 / 4)


def cp_threads(th):
    """스레드 본글 + 답글 (2026-12-14 사용자가 보여준 @dontthinkboy 형식: 본글 훅 → 답글 📍 요약·링크 번호·✔️ 3개)."""
    if not th or not th.get('main'):
        return {}
    if th.get('facts'):   # 2026-12-18 사용자 예시 형식: 📍 프로필링크 N번 / - 항목: 내용 / 💡 꿀팁
        reply = '\n'.join(['📍 프로필링크 [ ]번', '', *(f'- {a}: {b}' for a, b in th['facts']),
                           *(['', '💡 ' + th['tip']] if th.get('tip') else []), '', CP_NOTICE])
    else:
        reply = '\n'.join([f"📍 {th.get('pin') or ''}".strip(), '프로필 > 링크 [ 번 ] 에 정리해뒀어!', '-' * 40,
                           *('✔️ ' + x for x in th.get('points') or []), '', CP_NOTICE])
    bodies = [b if isinstance(b, list) else [b] for b in th['main']] if any(isinstance(b, list) for b in th['main']) else [th['main']]
    main = '\n\n'.join(f'===== 본문 {k} =====\n' + '\n\n'.join(b) for k, b in enumerate(bodies, 1))
    return {'main': main, 'reply': reply}


def cp_rehook(item):
    """이미 만든 숙소 글(훅·캡션·스레드 본문)을 [후킹 말투] 로 다시 쓴다 (2027-01-02 사용자 요청). 사진·사실은 그대로."""
    info, feat = item.get('info') or {}, item.get('feat') or {}
    src = {'주소': info.get('address'), '종류': CP_TYPE_KO.get(info.get('type'), info.get('type')), '가까운 곳': info.get('landmark'),
           '평점': info.get('rating'), '시설': (info.get('facilities') or [])[:20],
           '가격': (f"1박 {price_vague(info['price'])}" if info.get('price') else None),
           '특징': feat.get('points'), '정보': feat.get('facts'), '꿀팁': feat.get('tip'), '블로그': item.get('blog'),
           '예전 훅': item.get('hook'), '예전 캡션': item.get('caption'), '예전 스레드 본문': feat.get('main')}
    prompt = ('아래는 한 숙소의 확인된 정보와 예전에 쓴 홍보 글이야 (JSON). 숙소 이름은 일부러 뺐어. '
              '같은 사실만 써서 글을 새 말투로 다시 써줘. ' + CP_HOOK +
              '반드시 JSON 하나만 출력: {"hook":["줄1",...],"caption":"...","main":[["본문1 줄1","줄2","줄3"],["본문2 ..."],["본문3 ..."]]}. '
              'hook: 사진 위 문구 4~6줄, 한 줄 20자 안팎, 반말. caption: 인스타 본문 5~8줄, 마지막 줄 바로 위에 📍 숙소 정보·예약은 프로필 링크에서, '
              '그 아래 지역·여행 해시태그 6~8개, 줄바꿈은 \\n. main: 스레드 본문 정확히 3개, 각 2~4줄 반말 구어체(1줄 관공서 훅, 2줄 위치·거리 사실, '
              '3줄 시설·혜택 핵심을 숫자로). 정확한 가격 숫자 금지(예전 글처럼 애매하게). 예전 글에 없는 사실은 지어내지 말 것. ㅋㅋㅋ·;;·ㄷㄷ 는 조금만. '
              'JSON 외에는 아무것도 쓰지 말 것. Do not run code. 숙소 정보: '   # 줄바꿈이 있으면 Codex 가 첫 줄까지만 받음
              + re.sub(r'\s*\n+\s*', ' / ', json.dumps(src, ensure_ascii=False)))
    ans = codex_ask(prompt, [], timeout=240)
    m = re.search(r'\{.*\}', ans, re.S)
    if not m:
        raise RuntimeError('글을 다시 쓰지 못했어요.')
    plan = json.loads(m.group(0))
    hook = [one_line(x, 40) for x in (plan.get('hook') or []) if str(x).strip()][:6]
    caption = str(plan.get('caption') or '').replace('\\n', '\n').strip()
    mains = [[one_line(p, 160) for p in (b if isinstance(b, list) else [b]) if str(p).strip()] for b in (plan.get('main') or [])]
    mains = [b for b in mains if b][:3]
    if not (hook and caption and mains):
        raise RuntimeError('다시 쓴 글이 비어 있어요.')
    item['hook'], item['caption'] = hook, caption
    feat['main'] = mains
    item['feat'] = feat
    item['threads'] = cp_threads(feat)
    cp_write(item)


def price_vague(p):
    """가격 애매하게 (2026-12-18 사용자: 27만원대는 가격이 다 나오니까 '20만원 후반대'처럼)."""
    man = int(p) // 10000
    if man < 1:
        return '1만원 안쪽'
    if man < 10:
        return f'{man}만원대'
    r = man % 10
    return f"{man - r}만원 {'초반' if r < 4 else '중반' if r < 7 else '후반'}대"


CP_TYPE_KO = {'PENSION': '펜션', 'HOTEL': '호텔', 'RESORT': '리조트', 'CAMPING': '캠핑·글램핑', 'MOTEL': '모텔',
              'POOL_VILLA': '풀빌라', 'EXHIBITION': '전시', 'LOCAL_TOUR': '현지 투어', 'ATTRACTION': '입장권', 'GUEST_HOUSE': '게스트하우스', 'HANOK': '한옥'}


def cp_write(item):
    """사용자 요청(2026-12-16): 숙소 폴더 하나에 ① 쿠팡 링크 ② 사진 ③ 특징 글 — 이 세 가지만. 원본사진·프롬프트는 작업용 폴더로."""
    d = Path(item['folder'])
    d.mkdir(parents=True, exist_ok=True)
    info, feat, blog = item.get('info') or {}, item.get('feat') or {}, item.get('blog') or {}
    (d / '1_쿠팡링크.txt').write_text('\n'.join([
        item['name'], item['link'], '', '※ 올릴 때는 쿠팡 파트너스에서 이 링크를 파트너스 링크로 바꿔서 쓰기']), encoding='utf8')
    it_th = item.get('threads') or {}
    sec = lambda title, rows: ([f'[{title}]', *rows, ''] if [r for r in rows if r] else [])
    (d / '3_특징글.txt').write_text('\n'.join([
        item['name'], '',
        *sec('인포크 한 줄', [feat.get('pin') or '']),   # 2026-12-26 사용자: 인포크에 올릴 1줄 같이 → 맨 위에 이름 바꿔 보이게
        *sec('기본 정보', [x for x in (
            f"종류: {CP_TYPE_KO.get(info.get('type'), info.get('type'))}" if info.get('type') else '',
            f"위치: {info.get('address')}" if info.get('address') else '',
            f"가까운 곳: {info.get('landmark')}" if info.get('landmark') else '',
            (f"가격: 1인 {info['price']:,}원부터" if info.get('kind', '숙소') != '숙소' else f"가격: 평일 1박 2인 {info['price']:,}원부터") if info.get('price') else '',
            f"평점: {info.get('rating')}" if info.get('rating') else '') if x]),
        *sec('특징', ['✔️ ' + x for x in feat.get('points') or []] + (['자세한 정보는 프로필 링크 [ ]번에!'] if feat.get('points') else []) + ['· ' + x for x in blog.get('points') or []]),   # 2026-12-19 사용자: ✔️ 아래 링크 안내 한 줄
        *sec('꿀팁', ['· ' + x for x in blog.get('tips') or []]),
        *sec('아쉬운 점', ['· ' + x for x in blog.get('cons') or []]),
        *sec('시설', [', '.join((info.get('facilities') or [])[:30])]),
        '=' * 40, '아래는 올릴 때 쓰는 글', '=' * 40, '',
        *sec('훅 문구 (사진 위 글씨)', item.get('hook', [])),
        *sec('인스타 캡션', [item.get('caption', '')]),
        *(sec('스레드 본문 (3개 중 골라 쓰기)', [it_th['main']]) + sec('스레드 답글 (링크 번호는 쿠팡 인플루언서 페이지 번호로 바꾸기)', [it_th['reply']]) if it_th.get('main') else []),
        f'[꼭 넣기] {CP_NOTICE}', '[권장] 인스타 올릴 때 "AI 정보" 표시 켜기 (AI로 만든 사진)',
        *(['', '[후기 출처]', *item.get('blogUrls', [])] if item.get('blogUrls') else [])]), encoding='utf8')
    w = d / '작업용'
    w.mkdir(exist_ok=True)
    (w / '프롬프트.txt').write_text('\n\n```\n\n'.join(c['prompt'] for c in item.get('cuts', [])), encoding='utf8')
    if any(c.get('motion') for c in item.get('cuts', [])):   # 드리미나 같은 '사진 1장 → 영상' 용
        (w / '영상프롬프트.txt').write_text('\n\n'.join(
            f"{c['no']:02d} ({c['title']}) — 사진: {Path(c['file']).name if c.get('file') else '(아직 없음)'}\n{c.get('motion') or ''}"
            for c in item.get('cuts', [])), encoding='utf8')
    for old in ('글.txt', '프롬프트.txt', '영상프롬프트.txt'):   # 예전 방식 파일 정리
        if (d / old).exists():
            (d / old).unlink()


def cp_save_list(job):
    d = Path(job['dir'])
    d.mkdir(parents=True, exist_ok=True)
    (d / '목록.json').write_text(json.dumps(job['items'], ensure_ascii=False, indent=1), encoding='utf8')


def cp_last():
    runs = sorted(f for f in CP_DIR.glob('*/목록.json') if re.match(r'\d{4}-\d{2}-\d{2}_\d{4}$', f.parent.name)) if CP_DIR.exists() else []   # 테스트 폴더는 빼기
    if not runs:
        return None, []
    try:
        return runs[-1].parent, json.loads(runs[-1].read_text(encoding='utf8'))
    except Exception:
        return runs[-1].parent, []


def cp_start(links=(), resume=False, n=0, style='photo'):
    if CP.get('running'):
        return {'error': '쿠팡 숏폼 작업이 이미 돌고 있어요.'}
    if resume:
        d, items = cp_last()
        if not d or all(cp_settled(it) and it.get('state') != '끝 (중지)' and '못 만듦' not in it.get('state', '') for it in items):
            return {'error': '이어서 할 게 없어요.'}
        CP.clear()
        CP.update({'running': True, 'stop': False, 'items': items, 'dir': str(d), 'zip': '', 'error': '', 'step': '이어서 하는 중', 'want': 0, 'style': style})
    else:
        links = [l.strip() for l in links if re.match(r'https?://([\w-]+\.)*coupang\.com/', l.strip())]
        links = list(dict.fromkeys(links))[:100]
        if not links:
            return {'error': '쿠팡 숙소 링크를 넣어주세요 (trip.coupang.com/tp/products/...)'}
        done = cp_done_ids()
        fresh = [u for u in links if not cp_id(u) or cp_id(u) not in done]   # 전에 만든 숙소는 빼기
        if not fresh:
            return {'error': '전부 전에 만든 숙소예요.'}
        links = fresh
        CP.clear()
        CP.update({'running': True, 'stop': False, 'dir': str(CP_DIR / datetime.now().strftime('%Y-%m-%d_%H%M')), 'zip': '', 'error': '',
                   'step': '시작', 'style': style, 'want': n if n > 0 else len(links), 'items': [{'no': k, 'url': u, 'name': '', 'link': u, 'state': '기다리는 중', 'cuts': [], 'src': []}
                                            for k, u in enumerate(links, 1)]})
    threading.Thread(target=cp_run, args=(CP,), daemon=True).start()
    return {'ok': True}


def cp_run(job):
    try:
        for it in job['items']:
            if job['stop']:
                break
            if job.get('want') and sum(1 for x in job['items'] if str(x.get('state', '')).startswith('끝')) >= job['want']:
                break   # 원하는 개수만큼 만들었으면 끝
            if cp_settled(it) and it.get('state') == '끝':
                continue
            if str(it.get('state', '')).startswith('건너뜀'):
                continue
            try:
                cp_one(job, it)
            except SkipItem as e:
                it['state'] = f'건너뜀: {e}'
            except Exception as e:
                traceback.print_exc()
                it['state'] = f'멈춤: {e}'
            cp_save_list(job)
            cp_chunk(job)
        cp_chunk(job, last=not job['stop'])   # 중지했을 땐 5개 안 된 묶음은 안 만듦 (이어서 할 때 채움)
        if not job['stop']:   # 차례가 안 온 링크는 목록에서 빼기
            job['items'] = [x for x in job['items'] if x.get('state') != '기다리는 중']
            cp_save_list(job)
        job['step'] = '압축파일 만드는 중'
        import zipfile
        d = Path(job['dir'])
        if any(c.get('file') for it in job['items'] for c in it.get('cuts', [])):
            zpath = downloads_dir() / f'숙소딸깍_쿠팡숏폼{len(job["items"])}개_{d.name}.zip'
            with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_STORED) as z:
                for f in sorted(d.rglob('*')):
                    if f.is_file() and '원본사진' not in f.parts and '작업용' not in f.parts and f.name != '목록.json':
                        z.write(f, f'{d.name}/{f.relative_to(d).as_posix()}')
            job['zip'] = str(zpath)
            if not os.environ.get('NO_BROWSER'):
                subprocess.Popen(['explorer', '/select,', str(zpath)])
        job['step'] = '중지했어요' if job['stop'] else '다 끝났어요'
    except Exception as e:
        traceback.print_exc()
        job['error'] = str(e)
        job['step'] = '멈췄어요'
    finally:
        job['running'] = False


def cp_chunk(job, last=False):
    """2026-12-31 사용자: 쿠팡도 5개씩 끊어서 → 끝난 숙소가 5개 모일 때마다 다운로드\\숙소딸깍_쿠팡_<작업>\\묶음N 폴더로 (바로 올리게)."""
    try:
        ready = [x for x in job['items'] if str(x.get('state', '')).startswith('끝') and x.get('state') != '끝 (중지)' and x.get('folder') and not x.get('chunk')]
        while len(ready) >= CHUNK or (last and ready):
            part, ready = ready[:CHUNK], ready[CHUNK:]
            n = max([x.get('chunk') or 0 for x in job['items']] + [0]) + 1
            dest = downloads_dir() / f'숙소딸깍_쿠팡_{Path(job["dir"]).name}' / f'묶음{n}'
            for x in part:
                shutil.copytree(x['folder'], dest / Path(x['folder']).name, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns('작업용', '원본사진'))
                x['chunk'] = n
            job['chunks'] = n
            cp_save_list(job)
            print('쿠팡: 묶음', n, dest)
            if not os.environ.get('NO_BROWSER'):
                subprocess.Popen(['explorer', str(dest)])
    except Exception as e:
        print('쿠팡 묶음 폴더 만들기 실패:', e)


def cp_one(job, it):
    n = len(job['items'])
    # 1) 쿠팡 상품 정보 + 실제 사진
    if not it.get('info'):
        job['step'] = f"쿠팡 숙소 정보 가져오는 중 ({it['no']}/{n})"
        it['state'] = '정보 가져오는 중'
        info = coupang_product(it['url'])
        it.update({'info': info, 'name': info['name'], 'link': info['link'],
                   'folder': str(Path(job['dir']) / safe_name(f"{it['no']:02d}_{info['name']}"))})
    info = it['info']
    srcdir = Path(it['folder']) / '작업용' / '원본사진'
    srcdir.mkdir(parents=True, exist_ok=True)
    if len(it.get('src') or []) < len(info['images']):
        it['src'] = []
        for k, im in enumerate(info['images'], 1):
            f = srcdir / f'{k:02d}.jpg'
            try:
                if not f.exists():
                    img = cv2.imdecode(np.frombuffer(download_bytes(im['url']), np.uint8), cv2.IMREAD_COLOR)
                    if img is None:
                        continue
                    h, w = img.shape[:2]
                    s = min(1.0, 1600 / max(h, w))
                    save_img(f, cv2.resize(img, (int(w * s), int(h * s))) if s < 1 else img)
                it['src'].append(save_img_rel(f))
            except Exception as e:
                print('쿠팡 사진 받기 실패', im['url'], e)
    imgs = [rt.imread(WORK / urllib.parse.unquote(f.replace('/files/', '', 1))) for f in it['src']]
    if not any(im is not None for im in imgs):
        raise RuntimeError('쿠팡 사진을 받지 못했어요')
    # 2) 훅 문구 + 캡션 + 6컷 콘티 (주변 명소는 웹 검색)
    if not it.get('cuts'):
        job['step'] = f"콘티 짜는 중 ({it['no']}/{n}) · {it['name']}"
        it['state'] = '콘티 짜는 중'
        good = [im for im in imgs if im is not None]
        job['step'] = f"블로그 후기 찾는 중 ({it['no']}/{n}) · {it['name']}"
        blogs = cp_blogs(info, 10)
        it['blogUrls'] = [b['url'] for b in blogs]
        job['step'] = f"콘티 짜는 중 ({it['no']}/{n}) · {it['name']}" + (f" (블로그 후기 {len(blogs)}개 참고)" if blogs else '')
        photo = job.get('style') in ('photo', 'pop', 'mix', 'dusk', 'snap')
        hook, caption, cuts, blog, threads = cp_plan(info, good, blogs[:5], cp_blog_photos(blogs[:5]), job.get('style', 'vivid'))
        if photo:   # 사용자 요청(2026-12-16): 쿠팡 실제 사진을 인스타 AI 가공처럼 보정 → 실제 사진이 있는 컷만, 같은 사진은 한 번만
            used, keep = set(), []
            job['step'] = f"사람 나온 사진 빼는 중 ({it['no']}/{n}) · {it['name']}"
            withp = {k for k, f in enumerate(people_flags([im if im is not None else np.zeros((64, 64, 3), np.uint8) for im in imgs]), 1) if f}   # 2026-12-18: 쿠팡 원본에 사람 나온 사진은 색감 보정만 하니 아예 뺌
            def looks_used(r):   # 2026-12-26 사용자: 비슷한 사진 중복 → 이미 쓴 사진과 같은 장면이면 안 씀
                return imgs[r - 1] is not None and any(same_scene(scene_sig(imgs[r - 1]), scene_sig(imgs[u - 1])) for u in used if imgs[u - 1] is not None)

            def kind_of(t):
                t = (t or '').split(':')[0]
                return 'out' if any(w in t for w in ('외관', '야경', '밤')) else 'bed' if any(w in t for w in ('침실', '디테일', '객실')) else t

            cap = {'out': 1, 'bed': 1}   # 2026-12-31 사용자: 외관 사진이 겹쳐 나옴 → 외관·야경 합쳐 1장
            for c in cuts:
                k = kind_of(c.get('title'))
                if k in cap and sum(1 for x in keep if kind_of(x.get('title')) == k) >= cap[k]:
                    continue
                r = next((r for r in c['refs'] if r - 1 < len(it['src']) and r not in used and r not in withp and cp_photo_ok(imgs[r - 1]) and info['images'][r - 1].get('group') != '상세 설명' and not looks_used(r)), None)
                if r is None or c.get('kind') == 'nearby':
                    continue
                used.add(r)
                c['refs'] = [r]
                c['typed'] = True
                keep.append(c)
            # 2026-12-31 사용자: 꼭 내부 객실 사진도 → 객실 컷이 없으면 쿠팡 '객실' 분류 사진으로 하나 넣기
            if not any(kind_of(x.get('title')) == 'bed' or any(w in x.get('title', '') for w in ('거실', '침실', '객실', '방')) for x in keep):
                r = next((r for r in range(1, len(it['src']) + 1) if r - 1 < len(info['images']) and str(info['images'][r - 1].get('group', '')).startswith('객실')
                          and r not in used and r not in withp and imgs[r - 1] is not None and cp_photo_ok(imgs[r - 1]) and not looks_used(r)), None)
                if r:
                    used.add(r)
                    keep.append({'title': '침실: 아늑한 객실 내부', 'scene': '쿠팡 실제 객실 사진 보정', 'people': 'none', 'refs': [r], 'kind': 'place', 'typed': True})
            for r in range(1, len(it['src']) + 1):   # 4장 안 되면만 안 쓴 실제 사진으로 채우기 (2026-12-28 사용자: 아무 사진이나 채우니 침실 중복·쓸데없는 컷 → 6장 못 채워도 됨)
                if len(keep) >= 4:
                    break
                if r not in used and r not in withp and cp_photo_ok(imgs[r - 1]) and info['images'][r - 1].get('group') != '상세 설명' and not any(same_scene(scene_sig(imgs[r - 1]), scene_sig(imgs[u - 1])) for u in used if imgs[u - 1] is not None):
                    used.add(r)
                    keep.append({'title': f'추가 사진 {r}', 'scene': '쿠팡 실제 사진 보정', 'people': 'none', 'refs': [r], 'kind': 'place'})
            # 2026-12-18 사용자: 클릭 유도 → 5장 = 블로그 글 기반 '주인공 컷' 2장 + 쿠팡 '와' 컷 3장 (예쁜 컷 먼저)
            outside = next((c['refs'][0] for c in keep if '외관' in c['title']), keep[0]['refs'][0] if keep else None)
            keep = sorted(keep, key=cp_wow)[:6]   # 2026-12-18 사용자: 7~10장, 다양한 소스로
            job['step'] = f"블로그 후기에서 장면 고르는 중 ({it['no']}/{n}) · {it['name']}"
            bphotos, bfiles = [], []
            if info.get('kind', '숙소') != '숙소' and blogs:   # 전시·투어: 블로그 후기 사진을 참고로 실제 모습 재구성 (2026-12-18 사용자)
                job['step'] = f"블로그 후기 사진 모으는 중 ({it['no']}/{n}) · {it['name']}"
                for b in blogs:
                    b['photos'] = [u.replace('type=w400', 'type=w966') for u in b.get('photos') or []]
                bphotos = cp_blog_photos(blogs, 16)
                # 2026-12-18 사용자 "여행 느낌이 안 나": 블로그엔 버스·티켓·캡처뿐일 때가 많음 → 사람 때문에 뺀 쿠팡 실제 명소 사진도 재구성 참고로 (사람은 지우고 구도만 바꿈)
                bphotos = [imgs[k - 1] for k in sorted(withp) if imgs[k - 1] is not None and cp_photo_ok(imgs[k - 1]) and info['images'][k - 1].get('group') != '상세 설명'][:8] + bphotos
                bdir = Path(it['folder']) / '작업용' / '블로그참고'
                bdir.mkdir(parents=True, exist_ok=True)
                for k, im in enumerate(bphotos, 1):
                    save_img(bdir / f'b{k:02d}.jpg', im)
                    bfiles.append(save_img_rel(bdir / f'b{k:02d}.jpg'))
            job['step'] = f"블로그 후기에서 장면 고르는 중 ({it['no']}/{n}) · {it['name']}"
            # 2026-12-26 사용자(28번): 연못 속 물고기·아침뷰처럼 후기 글만 보고 지어낸 컷이 이상함 → 숙소는 지어낸 컷 없이 실제 사진 보정만
            moments = cp_moments(info, blogs, min(6, max(3, 8 - len(keep))), bphotos) if bphotos else []   # 전시·투어는 블로그 실제 사진 재구성만
            for m in moments:
                m['blogRefFiles'] = [bfiles[r - 1] for r in m.pop('brefs', []) if r - 1 < len(bfiles)]
            for m in moments:
                m.update({'people': 'none', 'kind': 'moment', 'typed': True,
                          'refs': [r for r in dict.fromkeys([outside] + (keep[0]['refs'][:1] if keep else [])) if r]})
            cuts = []
            for k in range(max(len(keep), len(moments) * 2)):   # 주인공 컷 → 실제 2장 → 주인공 컷 … 섞기
                if k % 2 == 0 and k // 2 < len(moments):
                    cuts.append(moments[k // 2])
                if k < len(keep):
                    cuts.append(keep[k])
        it['blog'] = blog if any(blog.values()) else {}
        if not cuts:
            raise RuntimeError('실제 사진으로 만들 수 있는 장면이 없어요')
        first = next((k for k, c in enumerate(cuts, 1) if c['people'] == 'one'), 0)
        for k, c in enumerate(cuts, 1):
            c['no'] = k
            c['prompt'] = cp_prompt(k, c, first, 'vivid' if job.get('style') in ('photo', 'pop', 'mix', 'dusk', 'snap') else job.get('style', 'vivid'))
            c['refFiles'] = [it['src'][r - 1] for r in c['refs'] if r - 1 < len(it['src'])]
        it.update({'hook': hook, 'caption': caption, 'cuts': cuts, 'threads': cp_threads(threads), 'feat': threads})
        cp_write(it)
        cp_save_list(job)
    # 3) 컷마다 사진 만들기 (한 장씩, 이미 만든 컷은 건너뜀 → 이어서 하기 가능)
    person_img = None
    for c in it['cuts']:
        if c.get('file') and c['people'] == 'one':
            person_img = rt.imread(WORK / urllib.parse.unquote(c['file'].replace('/files/', '', 1)))
    for c in it['cuts']:
        if job['stop']:
            break
        if c.get('file'):
            continue
        job['step'] = f"사진 만드는 중 ({it['no']}/{n}) · {it['name']} · {c['no']}/{len(it['cuts'])} {c['title']}"
        it['state'] = f"사진 만드는 중 {c['no']}/{len(it['cuts'])}"
        refs = [(f'real_photo{k}.jpg', rt.imread(WORK / urllib.parse.unquote(f.replace('/files/', '', 1)))) for k, f in enumerate(c.get('refFiles') or [], 1)]
        refs = [(nm, im) for nm, im in refs if im is not None]
        guide = ''
        if refs:
            guide += (f'첨부한 real_photo*.jpg 는 이 숙소({info["name"]})의 실제 사진이야. 장소의 모양은 이 사진과 똑같아야 해. ')
        if c['people'] == 'one' and person_img is not None:
            refs.append(('same_person.jpg', person_img))
            guide += 'same_person.jpg 는 앞 컷에서 만든 사진이야: 같은 인물(머리 모양·옷차림)로 이어지게 하되, 장소는 real_photo 기준. '
        prompt = ('Use your image generation tool to create ONE new realistic vertical photo (9:16 portrait) for an Instagram travel reel. '
                  + guide + '아래 지시대로 만들어: ' + c['prompt'].split('\n\n', 1)[-1]
                  + ' Use only the image generation tool. Do not run code, do not write or modify any files. Do nothing else.')
        try:
            if job.get('style') in ('photo', 'pop', 'mix', 'dusk', 'snap'):
                if not refs and c.get('kind') != 'moment':
                    raise RuntimeError('이 컷에 쓸 실제 사진이 없어요')
                for tries in (1, 2):   # Codex 가 가끔 못 만듦 → 한 번 더
                    try:
                        out = (cp_moment(c, [im for _, im in refs], [rt.imread(WORK / urllib.parse.unquote(f.replace('/files/', '', 1))) for f in c.get('blogRefFiles') or []])
                               if c.get('kind') == 'moment'
                               else cp_grade(refs[0][1], job.get('style'),
                                             food=any(k in str(c.get('title', '')) for k in ('음식', '조식', '식사', '다이닝', '요리', '디저트', '브런치', '바비큐')),
                                             hero=str(c.get('title', '')).startswith(('외관', '야경')), title=c.get('title', ''),
                                             warm=is_warm_place(info.get('address'), info.get('name'))))   # 2026-12-17 사용자: 사진 변형 말고 색감 보정만, AI 티는 약간만
                        break
                    except Exception:
                        if tries == 2:
                            raise
            else:
                out = codex_generate(prompt, refs, search=c['kind'] == 'nearby')
            f = Path(it['folder']) / safe_name(f"2_사진{c['no']:02d}_{c['title'].split(':')[0]}")
            f = f.with_suffix('.jpg')
            if job.get('style') in ('photo', 'pop', 'mix', 'dusk', 'snap'):
                out = cp_fit(out)   # 2026-12-18 사용자: 사진 크기 맞추기 → 전부 세로 4:5 (1080x1350)
            save_img(f, out)
            c['file'] = save_img_rel(f)
            c.pop('error', None)
            if c['people'] == 'one' and person_img is None:
                person_img = out
        except Exception as e:
            c['error'] = str(e)
            print('쿠팡 컷 실패', it['name'], c['title'], e)
        cp_save_list(job)
    if not job['stop'] and any(not c.get('file') for c in it['cuts']) and sum(1 for c in it['cuts'] if c.get('file')) >= 5:
        cp_renumber(it)   # 2026-12-18: 못 만든 컷은 빼고 사진 번호를 1,2,3… 빈칸 없이
    bad = sum(1 for c in it['cuts'] if not c.get('file'))
    # 사진 6장 → 숏폼 영상 자동 만들기는 뺌 (2026-12-14 사용자: "숏폼 빼주삼 구림"). 영상은 영상프롬프트.txt 로 드리미나 등에서.
    it['state'] = '끝' if not bad else ('끝 (중지)' if job['stop'] else f'끝 ({bad}컷 못 만듦)')
    cp_write(it)
    if it['state'] == '끝' and it['info'].get('id'):
        done = cp_done_ids() | {it['info']['id']}
        CP_DONE.parent.mkdir(parents=True, exist_ok=True)
        CP_DONE.write_text(json.dumps(sorted(done)), encoding='utf8')


def ffmpeg_exe():
    f = shutil.which('ffmpeg')
    if f:
        return f
    import glob
    c = sorted(glob.glob(os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Microsoft', 'WinGet', 'Packages', '*FFmpeg*', '*', 'bin', 'ffmpeg.exe')))
    return c[-1] if c else ''


def cp_text_layer(lines, W, H):
    """릴스 자막 느낌: 굵은 흰 글씨 + 검은 테두리, 화면 위쪽 1/3."""
    from PIL import Image, ImageDraw, ImageFont
    layer = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    if not lines:
        return np.array(layer)
    font_path = next((f for f in (r'C:\Windows\Fonts\Pretendard-ExtraBold.ttf', r'C:\Windows\Fonts\malgunbd.ttf') if os.path.exists(f)), None)
    size = 84
    font = ImageFont.truetype(font_path, size) if font_path else ImageFont.load_default()
    dr = ImageDraw.Draw(layer)
    while size > 40 and max(dr.textlength(l, font=font) for l in lines) > W * 0.88:
        size -= 4
        font = ImageFont.truetype(font_path, size)
    y = int(H * 0.26) - len(lines) * size * 0.65
    for l in lines:
        w = dr.textlength(l, font=font)
        dr.text(((W - w) / 2, y), l, font=font, fill=(255, 255, 255, 255), stroke_width=max(4, size // 12), stroke_fill=(0, 0, 0, 255))
        y += size * 1.3
    return np.array(layer)


def cp_video(it, sec=2.6, fps=30):
    """만든 사진 6장 → 세로 숏폼 영상 2개 (훅 문구 자막 있음/없음). 음악은 인스타에서 직접 넣기 (저작권·노출에 유리)."""
    ff = ffmpeg_exe()
    if not ff:
        raise RuntimeError('ffmpeg 가 없어서 영상을 못 만들었어요')
    W, H = 1080, 1920
    shots = [rt.imread(WORK / urllib.parse.unquote(c['file'].replace('/files/', '', 1))) for c in it['cuts'] if c.get('file')]
    shots = [cv2.resize(im, (W, H), interpolation=cv2.INTER_AREA) for im in shots if im is not None]
    if not shots:
        raise RuntimeError('영상에 넣을 사진이 없어요')
    hook = list(it.get('hook') or [])
    per = int(sec * fps)
    fade = int(0.35 * fps)
    folder = Path(it['folder'])
    out = {}
    for name, with_text in (('숏폼.mp4', False),):   # 사용자 요청(2026-12-13): 영상에 자막 넣지 않기
        dst = folder / name
        cmd = [ff, '-y', '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{W}x{H}', '-r', str(fps), '-i', '-',
               '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '19', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', str(dst)]
        pr = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        layers = []
        for k in range(len(shots)):   # 훅 한 줄씩 컷마다 (마지막 컷엔 남은 줄 전부)
            lines = [l for l in (hook[k:k + 1] if k < len(shots) - 1 else hook[k:]) if l.strip()]
            lay = cp_text_layer(lines if with_text else [], W, H)
            ys, xs = np.nonzero(lay[..., 3])
            if not len(ys):
                layers.append(None)
                continue
            y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1   # 글자 있는 곳만 섞기 (빠르게)
            box = lay[y0:y1, x0:x1]
            layers.append(((y0, y1, x0, x1), box[..., :3][..., ::-1].astype(np.float32), box[..., 3:].astype(np.float32) / 255))

        def frame(k, t, text=True):   # 천천히 확대 + 살짝 옆으로 (켄 번스)
            z = 1.0 + 0.08 * t
            dx = (0.03 if k % 2 else -0.03) * W * t
            M = np.float32([[z, 0, (1 - z) * W / 2 + dx], [0, z, (1 - z) * H / 2]])
            f = cv2.warpAffine(shots[k], M, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
            if text and layers[k] is not None:
                (y0, y1, x0, x1), rgb, a = layers[k]
                f[y0:y1, x0:x1] = (f[y0:y1, x0:x1] * (1 - a) + rgb * a).astype(np.uint8)
            return f

        for k in range(len(shots)):
            nxt = frame(k + 1, 0, False) if k + 1 < len(shots) else None
            for i in range(per):
                fading = nxt is not None and i >= per - fade
                f = frame(k, i / per, not fading)   # 넘어가는 동안엔 글자 없이 (겹쳐 보이지 않게)
                if fading:   # 다음 컷으로 부드럽게
                    w = (i - (per - fade) + 1) / (fade + 1)
                    f = cv2.addWeighted(f, 1 - w, nxt, w, 0)
                pr.stdin.write(f.tobytes())
        pr.stdin.close()
        err = pr.stderr.read().decode('utf8', 'ignore')
        if pr.wait() != 0:
            raise RuntimeError('영상 만들기 실패: ' + err[-300:])
        out['plain'] = save_img_rel(dst)
    return out


def cp_status(stop=False):
    if stop and CP.get('running'):
        CP['stop'] = True
    if not CP:
        d, items = cp_last()
        if not d or not items:
            return {'ok': True, 'none': True}
        for it in items:
            if not cp_settled(it):
                it['state'] = '중간에 멈춤'
        return {'ok': True, 'running': False, 'items': items, 'dir': str(d), 'step': '지난번 결과', 'old': True}
    return {'ok': True, **{k: v for k, v in CP.items()}}


def enhance_light(img):
    """살짝 보정: 원본 느낌 그대로, 보정 필터를 은은하게 (밝기·대비·색감 조금, 아주 약한 선명도)."""
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    l2 = cv2.createCLAHE(clipLimit=1.2, tileGridSize=(8, 8)).apply(l)
    l = cv2.addWeighted(l, 0.6, l2, 0.4, 0)
    out = cv2.cvtColor(cv2.merge([l, a, b]), cv2.COLOR_LAB2BGR).astype(np.float32)
    out = 255.0 * (out / 255.0) ** 0.93            # 조금 밝게
    out[..., 2] *= 1.03                             # 조금 따뜻하게
    out[..., 0] *= 0.98
    out = np.clip(out, 0, 255).astype(np.uint8)
    hsv = cv2.cvtColor(out, cv2.COLOR_BGR2HSV).astype(np.float32)
    hsv[..., 1] = np.clip(hsv[..., 1] * 1.1, 0, 255)
    out = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
    return cv2.addWeighted(out, 1.25, cv2.GaussianBlur(out, (0, 0), 1.2), -0.25, 0)


# ---------------- 작업 ----------------
JOBS = {}  # 이미지 경로 → 결과


def fetch(url, account, permitted):
    sc = SHORT.search(url or '')
    if not sc:
        raise RuntimeError('인스타 게시물/릴스 링크가 아니에요. (instagram.com/p/… 또는 /reel/…)')
    code = sc.group(2)
    account = (account or '').strip().lstrip('@').lower()
    clean = url.split('?')[0]
    info = SEARCH_CACHE.get(code)
    if info and not (info['images'] or info['videos']):
        info = None
    # 1) 링크로 바로 가져오기 (yt-dlp) — 계정 종류와 상관없이 공개 게시물이면 됨
    if not info:
        info = ytdlp_info(clean, code, sc.group(1))
    if not account:
        account = ((info or {}).get('author') or lookup_author(code) or '').lstrip('@').lower()
    if not account:
        raise RuntimeError('이 게시물을 열 수 없어요 (비공개·삭제·연령 제한 게시물일 수 있어요). '
                           '링크가 맞는지 인스타에서 열어 확인해 주세요.')
    p = permits()
    if account not in p:
        if settings().get('permitAll'):   # 전체 허락 설정: 묻지 않고 기록만 남김
            permitted = True
            url = f'{url} · 전체 허락 설정'
        if not permitted:
            return {'need': 'permit', 'code': code, 'account': account,
                    'message': f'@{account} 은(는) 처음 보는 계정이에요. 사용 허락을 받았다면 체크해 주세요.'}
        p[account] = {'account': account, 'date': datetime.now().strftime('%Y-%m-%d %H:%M'), 'note': f'작업실 ({url})'}
        save_permits(p)
    # 2) 안 되면 공식 API (비즈니스·크리에이터 계정의 최근 100개)
    if not info:
        try:
            info = find_in_account(account, code)
        except Exception as e:
            print('API 로 찾기 실패:', e)
    if not info:
        raise RuntimeError(f'@{account} 의 게시물을 가져오지 못했어요. 잠시 뒤 다시 해 보거나, 안 되면 화면 캡처 후 캡처자동보정을 써주세요.')
    info['author'] = '@' + account
    folder = WORK / '가져온것' / account / code
    imgs, looks = [], []

    def look(im):   # 비슷한 장면 비교용
        h = cv2.calcHist([cv2.cvtColor(cv2.resize(im, (96, 120)), cv2.COLOR_BGR2HSV)], [0, 1], None, [24, 16], [0, 180, 0, 256])
        return cv2.normalize(h, h)

    thumbs = []   # 장면 지문 (scene_sig)

    def add_frames(frames, vi, want):   # 표지·앞 장면과 거의 같은 장면은 빼고 want 장까지
        fi = 0
        for fr in frames:
            lk, sg = look(fr), scene_sig(fr)
            if any(cv2.compareHist(lk, o, cv2.HISTCMP_CORREL) > 0.9 for o in looks) or any(same_scene(sg, o) for o in thumbs):
                continue
            thumbs.append(sg)
            fi += 1
            looks.append(lk)
            imgs.append(save_img(folder / f'영상{vi}_장면{fi}.jpg', fr))
            if fi >= want:
                break
    for old in folder.glob('영상*_장면*.jpg') if folder.exists() else []:
        old.unlink()   # 다시 가져오면 예전 장면은 지우고 새로
    nv = len(info['videos'])   # 캐러셀은 표지 포함 8장 안팎으로
    per = 6 if nv <= 1 and not info['images'] else max(1, min(6, (9 - len(info['images'])) // max(1, nv)))

    def get_img(u):
        return cv2.imdecode(np.frombuffer(download_bytes(u), np.uint8), cv2.IMREAD_COLOR)

    def get_frames(v):
        try:
            return video_frames(v, min(14, per * 2 + 4))   # 후보를 넉넉히 (같은 장면·사람 장면을 빼도 모자라지 않게)
        except Exception as e:
            print('영상 캡처 실패:', e)
            return []
    with ThreadPoolExecutor(6) as ex:   # 사진·영상을 동시에 받기
        pics = list(ex.map(get_img, info['images']))
        vids = list(ex.map(get_frames, info['videos']))
    pics = [im for im in pics if im is not None]
    # 사람 찾기는 사진·영상 장면을 모아 한 번만. 사람 나온 사진·장면은 아예 안 씀 (2026-12-14 사용자: 인스타도 사람 넣지 말기)
    tags = iter(scene_tags(pics + [f for fr in vids for f in fr], timeout=90) if (pics or any(vids)) else [])
    for i, img in enumerate(pics, 1):
        if next(tags)[1]:
            continue
        imgs.append(save_img(folder / f'{i:02d}.jpg', img))
        looks.append(look(img))
        thumbs.append(scene_sig(img))
    for vi, frames in enumerate(vids, 1):
        tg = [next(tags) for _ in frames]
        keep = [k for k in range(len(frames)) if not tg[k][1]]
        picked = pick_scenes([frames[k] for k in keep], [tg[k] for k in keep], per)
        # 자막 없는 장면을 먼저 (자막 빼기가 필요 없어 빠르고 원본 화질 그대로, 2026-12-14 '오래 걸리고 퀄리티 떨어짐')
        picked = sorted(picked, key=lambda fr: rt.text_mask(fr) is not None)
        add_frames(picked, vi, per)
    note = ''
    if info['kind'] == 'reel' and not any('장면' in x for x in imgs):
        for attempt in range(3):   # 인스타 연결이 잠깐 끊겨도 다시 시도
            try:
                add_frames(no_people(ytdlp_frames(info['url'], 16), 6), 1, 6)
                break
            except Exception as e:
                print(f'yt-dlp 영상 캡처 실패 ({attempt + 1}/3):', e)
                time.sleep(3)
        else:
            note = '영상 자동 촬영이 잠깐 실패했어요. [다시 촬영하기]를 눌러주세요.'
    if not imgs and (pics or any(vids)):
        raise RuntimeError('사람이 안 나온 장면이 없어서 쓸 사진이 없어요. 다른 게시글을 골라주세요.')
    if not imgs:
        raise RuntimeError('이미지를 받지 못했어요. 저작권 음원 릴스 등은 인스타가 파일을 주지 않아요. 캡처자동보정을 써주세요.')
    return {'ok': True, 'post': {**info, 'images': None, 'videos': None}, 'files': imgs, 'note': note}


def scene_sig(im):
    """같은 장면 찾기용 지문: 모양 특징점(ORB) + 흑백 작은 구도."""
    h, w = im.shape[:2]
    g = cv2.cvtColor(cv2.resize(im, (360, max(1, int(h * 360 / w)))), cv2.COLOR_BGR2GRAY)
    # 자막·'광고' 표시처럼 모든 장면 같은 자리에 있는 글자는 빼고 비교 (2026-12-20: 글자 때문에 다른 장면을 같은 장면으로 봐서 사진이 2~3장만 남음)
    keep = np.full(g.shape, 255, np.uint8)
    keep[:int(g.shape[0] * 0.07)] = 0
    try:
        tm = rt.text_mask(im)
    except Exception:
        tm = None
    if tm is not None:
        tm = cv2.dilate(cv2.resize(tm, (g.shape[1], g.shape[0]), interpolation=cv2.INTER_NEAREST), np.ones((15, 15), np.uint8))
        keep[tm > 0] = 0
    k, d = cv2.ORB_create(800).detectAndCompute(cv2.createCLAHE(2.0, (8, 8)).apply(g), keep)
    t = cv2.resize(g, (36, 64), interpolation=cv2.INTER_AREA).astype(np.float32)
    return [p.pt for p in k], d, (t - t.mean()) / (t.std() + 1e-6)


def same_scene(a, b):
    """확대·옆으로 흘러가는 카메라, 낮/노을처럼 빛만 다른 같은 장면도 '같음' (2026-12-14 중복 사진 많다는 요청).
    기준은 2026-12-13 자동 15개 결과로 맞춤: 특징점 일치 20개 이상 또는 구도 상관 0.82 이상."""
    (pa, da, ta), (pb, db, tb) = a, b
    if float((ta * tb).mean()) >= 0.82:
        return True
    if da is None or db is None or len(pa) < 20 or len(pb) < 20:
        return False
    m = [x for x in cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True).match(da, db) if x.distance < 64]
    if len(m) < 20:
        return False
    _, mask = cv2.findHomography(np.float32([pa[x.queryIdx] for x in m]), np.float32([pb[x.trainIdx] for x in m]), cv2.RANSAC, 6.0)
    return mask is not None and int(mask.sum()) >= 20


def drop_same_scenes(files):
    """사진 주소 목록에서 앞 사진과 같은 장면인 것은 뺌 (앞에 있는 것을 남김)."""
    keep, sigs = [], []
    for f in files:
        im = rt.imread(WORK / urllib.parse.unquote(f.split('?')[0].replace('/files/', '', 1)))
        if im is None:
            keep.append(f)
            continue
        s = scene_sig(im)
        if any(same_scene(s, o) for o in sigs):
            continue
        keep.append(f)
        sigs.append(s)
    return keep


SCENE_KINDS = ('room', 'bath', 'pool', 'outside', 'view', 'food', 'other')


def scene_tags(frames, timeout=60):
    """각 장면이 무엇인지 + 사람이 있는지 한 번에 → [(종류, 사람있음)]. 실패하면 전부 ('other', False)."""
    if not frames or not codex_exe():
        return [('other', False)] * len(frames)
    try:
        ans = codex_ask(f'There are {len(frames)} attached photos named img01.jpg, img02.jpg, ... in order, photos and video frames from an Instagram post about '
                        'an accommodation. For each photo give its kind: "room" (bedroom, living room, kitchen or other indoor '
                        'space of the stay), "bath" (bathroom, bathtub, indoor spa or sauna), "pool" (swimming pool, jacuzzi, '
                        'outdoor bath), "outside" (building exterior, terrace, yard, glamping tent), "view" (scenery, sea, sky, '
                        'aerial shot), "food" or "other"; and whether any person or part of a person is visible. '
                        'Answer ONLY a JSON array like [["room", false], ["view", true]], one per photo, in order. '
                        'No other text. Do not run code.', frames[:40], timeout)
        m = re.findall(r'\[\s*\[.*\]\s*\]', ans, re.S)
        out = [(str(k).lower() if str(k).lower() in SCENE_KINDS else 'other', bool(p)) for k, p in json.loads(m[-1])] if m else []
    except Exception as e:
        print('장면 종류 찾기 실패:', e)
        out = []
    return (out + [('other', False)] * len(frames))[:len(frames)]


def pick_scenes(frames, tags, want):
    """숙소컷 위주로 고르기 (사용자 요청 2026-12-13): 객실·욕실 먼저 3장, 그다음 수영장·외관·풍경 한 장씩,
    음식은 한 장까지. 사람 나온 장면은 맨 뒤. 고른 순서대로 앞에, 나머지는 뒤에 (중복이 빠져도 채울 수 있게)."""
    idx = list(range(len(frames)))
    clean = [k for k in idx if not tags[k][1]]
    order = []

    def take(kinds, n):
        for k in clean:
            if n <= 0:
                break
            if k not in order and tags[k][0] in kinds:
                order.append(k)
                n -= 1
    take(('room',), 2)
    take(('bath',), 1)
    take(('room', 'bath'), 3 - len(order))
    take(('pool',), 1)
    take(('outside',), 1)
    take(('view',), 1)
    take(('room', 'bath', 'pool', 'outside', 'other'), want)
    take(('view',), want)
    take(('food',), 1)
    chosen = sorted(order[:want])                       # 고른 것은 영상 순서대로
    rest = [k for k in order[want:] + clean + idx if k not in chosen]
    rest = list(dict.fromkeys(rest))
    return [frames[k] for k in chosen + rest]


def no_people(frames, want):
    """숙소컷 위주로 고르고, 사람이 나온 장면은 뺌."""
    if not frames:
        return frames
    tags = scene_tags(frames, 60)
    keep = [k for k in range(len(frames)) if not tags[k][1]]   # 사람 나온 장면은 아예 뺌
    return pick_scenes([frames[k] for k in keep], [tags[k] for k in keep], want)


def fix(file, engine, level='light', account=''):
    """level: text(자막만) / light(자막 + 살짝 보정) / ai(AI 가 자막 빼고 전체 리터치)"""
    src = WORK / urllib.parse.unquote(file.replace('/files/', '', 1))
    img = rt.imread(src)
    if img is None:
        raise RuntimeError('이미지를 열 수 없어요.')
    mask = rt.text_mask(img)
    n = int(cv2.connectedComponents(mask)[0] - 1) if mask is not None else 0
    if engine in ('codex', 'gpt'):
        mask = halo_mask(img, mask)
    if level in ('ai', 'style', 'person'):
        if engine != 'codex':
            raise RuntimeError('AI 전부 가공·스타일 가공은 "ChatGPT 구독으로 빼기"(Codex) 에서만 돼요. 이미지 칸에서 바꿔주세요.')
        m = mask if mask is not None else np.zeros(img.shape[:2], np.uint8)
        out = codex_edit(img, m, mode=level, refs=style_refs(account) if level == 'style' else (), account=account)
        level = level + ('_' + safe_name(account) if level == 'style' and account else '')
    elif level == 'retouch' and engine in ('codex', 'gpt'):
        m = mask if mask is not None else np.zeros(img.shape[:2], np.uint8)
        out = codex_edit(img, m, True) if engine == 'codex' else gpt_edit(img, m, True)
    else:
        if engine == 'codex' and people_flags([img])[0]:
            out = remove_people(img, mask)          # 사람 + 자막 지우기
        elif mask is None:
            out = img.copy()
        elif engine == 'local':
            out, n = rt.remove_text(img)
        elif engine == 'codex':
            out = codex_edit(img, mask)
        else:
            out = gpt_edit(img, mask)
        if level == 'light':
            out = enhance_light(out)
    rel = src.relative_to(WORK / '가져온것')
    dst = WORK / '결과' / rel.parent / f'{rel.stem}_{engine}_{level}.jpg'
    return {'ok': True, 'result': save_img(dst, out), 'areas': n}


# ---------------- 카드뉴스 저장 ----------------
def safe_name(name):
    name = re.sub(r'[\\/:*?"<>|\s]+', '_', (name or '').strip())[:40].strip('_')
    return name or datetime.now().strftime('카드뉴스_%m%d_%H%M')


def save_cards(name, pngs):
    folder = WORK / '카드뉴스' / safe_name(name)
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob('*.png'):
        old.unlink()
    for i, data in enumerate(pngs, 1):
        (folder / f'{i:02d}.png').write_bytes(base64.b64decode(data.split(',', 1)[-1]))
    # 찾기 쉽게 다운로드 폴더에 압축파일로도 저장 (사용자 요청 2026-12-13)
    import zipfile
    zpath = downloads_dir() / f'{folder.name}_{datetime.now():%m%d_%H%M}.zip'
    with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_STORED) as z:
        for f in sorted(folder.glob('*.png')):
            z.write(f, f'{folder.name}/{f.name}')
    if not os.environ.get('NO_BROWSER'):
        subprocess.Popen(['explorer', '/select,', str(zpath)])   # 다운로드 폴더에서 그 파일을 골라 보여줌
    return {'ok': True, 'folder': str(folder), 'zip': str(zpath), 'count': len(pngs)}


def downloads_dir():
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-Command',
                            "(New-Object -ComObject Shell.Application).NameSpace('shell:Downloads').Self.Path"],
                           capture_output=True, text=True, timeout=15)
        d = Path(r.stdout.strip())
        if d.is_dir():
            return d
    except Exception:
        pass
    d = Path.home() / 'Downloads'
    d.mkdir(exist_ok=True)
    return d


def upload(data_url, url, account='', code='', frame=0):
    """내 사진(dataURL) 또는 이미지 주소를 저장. frame 이 있으면 그 게시물 폴더에 영상 장면으로 저장."""
    if data_url:
        raw = base64.b64decode(data_url.split(',', 1)[-1])
    elif url:
        raw = download_bytes(url)
    else:
        raise RuntimeError('사진이 없어요.')
    img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError('이미지로 읽을 수 없어요.')
    stamp = datetime.now().strftime('%m%d_%H%M%S_') + uuid.uuid4().hex[:4]
    if frame:
        folder = WORK / '가져온것' / safe_name(account or '내영상') / safe_name(code or stamp[:11])
        return {'ok': True, 'file': save_img(folder / f'영상_장면{int(frame)}_{stamp[-4:]}.jpg', img)}
    return {'ok': True, 'file': save_img(WORK / '가져온것' / '내사진' / f'{stamp}.jpg', img)}


def project_save(name, data):
    d = WORK / '프로젝트'
    d.mkdir(parents=True, exist_ok=True)
    name = safe_name(name)
    (d / f'{name}.json').write_text(json.dumps(data, ensure_ascii=False), encoding='utf8')
    return {'ok': True, 'name': name}


def project_load(name):
    f = WORK / '프로젝트' / f'{safe_name(name)}.json'
    if not f.exists():
        raise RuntimeError('저장된 작업을 찾지 못했어요.')
    return {'ok': True, 'data': json.loads(f.read_text(encoding='utf8'))}


# ---------------- 웹 서버 ----------------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype='application/json; charset=utf-8'):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode('utf8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ('/', '/index.html'):
            return self.send(200, (Path(__file__).parent / 'studio.html').read_bytes(), 'text/html; charset=utf-8')
        if path == '/api/state':
            k = keys()
            return self.send(200, {
                'hashtags': config().get('instagramHashtags', []),
                'hasIg': bool(k.get('IG_ACCESS_TOKEN')), 'hasGpt': bool(k.get('OPENAI_API_KEY')), 'hasCodex': bool(codex_exe()), 'codexLogin': codex_logged_in(),
                'permits': sorted(permits().values(), key=lambda x: x['account']),
                'permitAll': bool(settings().get('permitAll')),
                'exclude': sorted(excluded()),
                'workDir': str(WORK), 'keysFile': str(KEYS),
            })
        if path.startswith('/files/'):
            f = (WORK / urllib.parse.unquote(path[len('/files/'):])).resolve()
            if WORK.resolve() in f.parents and f.exists():
                return self.send(200, f.read_bytes(), 'image/jpeg')
        if path == '/api/projects':
            d = WORK / '프로젝트'
            files = sorted(d.glob('*.json'), key=lambda f: f.stat().st_mtime, reverse=True) if d.exists() else []
            return self.send(200, {'items': [{'name': f.stem, 'date': datetime.fromtimestamp(f.stat().st_mtime).strftime('%m/%d %H:%M')} for f in files]})
        if path == '/api/open-folder':
            WORK.mkdir(parents=True, exist_ok=True)
            os.startfile(str(WORK))
            return self.send(200, {'ok': True})
        if path == '/api/open-keys':
            open_keys_file()
            return self.send(200, {'ok': True})
        if path == '/api/codex-login':
            exe = codex_exe()
            if not exe:
                return self.send(200, {'error': 'Codex 앱을 찾지 못했어요.'})
            subprocess.Popen([exe, 'login'], env=codex_env(), creationflags=getattr(subprocess, 'CREATE_NEW_CONSOLE', 0))
            return self.send(200, {'ok': True})
        self.send(404, {'error': '없는 주소'})

    def do_POST(self):
        try:
            n = int(self.headers.get('Content-Length') or 0)
            req = json.loads(self.rfile.read(n) or b'{}')
            path = urllib.parse.urlparse(self.path).path
            if path == '/api/search':
                return self.send(200, {'ok': True, 'items': search(req.get('tag', ''))})
            if path == '/api/fetch':
                return self.send(200, fetch(req.get('url'), req.get('account'), req.get('permitted')))
            if path == '/api/fix':
                return self.send(200, fix(req['file'], req.get('engine', 'gpt'), req.get('level', 'light'), req.get('account', '')))
            if path == '/api/collected':
                return self.send(200, {'items': mark_done_used(with_must(load_collected()))})
            if path == '/api/account-reels':
                return self.send(200, account_reels(req.get('account', ''), '해외' if req.get('set') == '해외' else '국내'))
            if path == '/api/collected-save':
                return self.send(200, save_collected(req.get('items') or []))
            if path == '/api/fix-batch':
                return self.send(200, batch_start(req.get('files') or [], req.get('engine', 'codex'), req.get('level', 'light')))
            if path == '/api/fix-status':
                return self.send(200, batch_status(req.get('job', ''), bool(req.get('stop'))))
            if path == '/api/auto-start':
                return self.send(200, auto_start(max(1, min(50, int(req.get('n') or 20))), req.get('level', 'light'), bool(req.get('resume')), req.get('picks'), str(req.get('tag') or '')[:20], min(50, int(req.get('want') or 0))))
            if path == '/api/auto-status':
                return self.send(200, auto_status(bool(req.get('stop'))))
            if path == '/api/cp-start':
                return self.send(200, cp_start(req.get('links') or [], bool(req.get('resume')), int(req.get('n') or 0), req.get('style') if req.get('style') in ('film', 'vivid', 'pop', 'mix', 'dusk', 'snap') else 'photo'))
            if path == '/api/cp-status':
                return self.send(200, cp_status(bool(req.get('stop'))))
            if path == '/api/open-path':
                return self.send(200, open_path(req.get('path', '')))
            if path == '/api/order':
                return self.send(200, scene_order(req.get('files') or []))
            if path == '/api/save-cards':
                return self.send(200, save_cards(req.get('name', ''), req.get('pngs', [])))
            if path == '/api/info':
                return self.send(200, post_info(req.get('url', '')))
            if path == '/api/settings':
                d = settings()
                d.update({k: v for k, v in req.items() if k in ('permitAll',)})
                if 'exclude' in req:
                    d['exclude'] = [a.strip().lstrip('@').lower() for a in req['exclude'] if a.strip()]
                d['since'] = datetime.now().strftime('%Y-%m-%d %H:%M')
                save_settings(d)
                return self.send(200, {'ok': True, **d})
            if path == '/api/upload':
                return self.send(200, upload(req.get('data', ''), req.get('url', ''), req.get('account', ''), req.get('code', ''), req.get('frame', 0)))
            if path == '/api/project-save':
                return self.send(200, project_save(req.get('name', ''), req.get('data')))
            if path == '/api/project-load':
                return self.send(200, project_load(req.get('name', '')))
            self.send(404, {'error': '없는 주소'})
        except RuntimeError as e:
            self.send(200, {'error': str(e)})
        except Exception as e:
            traceback.print_exc()
            self.send(200, {'error': f'처리 중 오류: {e}'})


def open_keys_file():
    HOME.mkdir(parents=True, exist_ok=True)
    if not KEYS.exists():
        KEYS.write_text(
            '# 숙소 작업실 키 파일 (이 PC 에만 저장돼요. 다른 사람에게 보여주지 마세요)\n'
            '# = 뒤에 값을 붙여넣고 저장(Ctrl+S)한 뒤, 작업실을 새로고침하세요.\n\n'
            'IG_USER_ID=\nIG_ACCESS_TOKEN=\nOPENAI_API_KEY=\n'
            '# 비우면 가장 싼 모델을 자동 선택 · 품질 low(가장 쌈)/medium/high\nOPENAI_IMAGE_MODEL=\nOPENAI_IMAGE_QUALITY=low\n', encoding='utf8')
    os.startfile(str(KEYS)) if hasattr(os, 'startfile') else None


def open_in_chrome(url):
    """크롬이 있으면 크롬으로 (즐겨찾기·인스타 로그인이 크롬에 있음), 없으면 기본 브라우저."""
    for base in (os.environ.get('PROGRAMFILES', r'C:\Program Files'), os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)'),
                 os.environ.get('LOCALAPPDATA', '')):
        exe = Path(base) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'
        if base and exe.exists():
            subprocess.Popen([str(exe), url])
            return
    os.startfile(url)


COLLECTED = WORK / '모은목록.json'
COL_LOCK = threading.Lock()


def load_collected():
    try:
        return json.loads(COLLECTED.read_text(encoding='utf8'))
    except Exception:
        return []


def account_media(acc, must=False, pages=9):
    """business_discovery 로 한 계정의 최근 게시글 (페이지당 12개, 최대 pages 쪽). 비즈니스·크리에이터 계정만 가능."""
    uid = keys().get('IG_USER_ID')
    fields = 'media_type,media_product_type,permalink,caption,timestamp,like_count,comments_count,media_url,thumbnail_url'
    out, after = [], None
    for _ in range(pages):
        page = f'.after({after})' if after else ''
        r, err = None, None
        for _try in range(3):
            try:
                r = ig_get(uid, {'fields': f'business_discovery.username({acc}){{media{page}.limit(12){{{fields}}}}}'})
                break
            except Exception as e:
                err = e
                print(f'@{acc} 게시글 못 가져옴:', e)
        if not r:
            if not out and err and not must:
                raise err
            break
        media = r.get('business_discovery', {}).get('media', {})
        for m in media.get('data', []):
            sc = SHORT.search(m.get('permalink', ''))
            if not sc:
                continue
            reel = m.get('media_product_type') == 'REELS' or sc.group(1) != 'p'
            x = {
                'code': sc.group(2), 'url': f"https://www.instagram.com/{'reel' if reel else 'p'}/{sc.group(2)}/",
                'type': '릴스' if reel else ('캐러셀' if m.get('media_type') == 'CAROUSEL_ALBUM' else '사진'),
                'added': int(time.time() * 1000), 'fresh': not must, 'loading': False,
                'likes': m.get('like_count'), 'comments': m.get('comments_count'),
                'date': (m.get('timestamp') or '')[:19], 'author': '@' + acc, 'caption': (m.get('caption') or '')[:2000],
                'thumb': m.get('thumbnail_url') or m.get('media_url') or '',
            }
            if must:
                x['must'] = True
            out.append(x)
        after = media.get('paging', {}).get('cursors', {}).get('after')
        if not after:
            break
    return out


# 사용자 요청(2026-12-20): 인스타 아이디를 넣으면 그 계정 릴스를 '숙소 인스타 찾기' 목록에 모으기
def account_reels(acc, where='국내'):
    acc = (acc or '').strip()
    m = re.search(r'instagram\.com/([\w.]+)', acc)
    acc = (m.group(1) if m else acc).lstrip('@').strip().lower()
    if not re.fullmatch(r'[\w.]{1,30}', acc):
        return {'error': '인스타 아이디를 넣어주세요 (예: @travel___4u)'}
    try:
        posts = account_media(acc, pages=40)   # 최근 게시글 최대 약 480개
    except Exception as e:
        msg = str(e)
        if 'business' in msg.lower() or 'Invalid user id' in msg or '110' in msg:
            return {'error': f'@{acc} 계정을 못 읽었어요. 아이디가 맞는지, 비즈니스·크리에이터 계정인지 확인해 주세요 (개인 계정은 못 읽어요).'}
        return {'error': f'@{acc} 계정을 못 읽었어요: {msg[:120]}'}
    reels = [x for x in posts if x['type'] == '릴스']
    if not posts:
        return {'error': f'@{acc} 계정에서 게시글을 못 찾았어요. 아이디가 맞는지, 비즈니스·크리에이터 계정인지 확인해 주세요.'}
    if not reels:
        return {'error': f'@{acc} 계정에 릴스가 없어요 (게시글 {len(posts)}개는 전부 사진·캐러셀이에요).'}
    with COL_LOCK:
        items = load_collected()
    have = {x.get('code') for x in items}
    for x in items:
        x['fresh'] = False
    new = [dict(x, set=where) for x in reels if x['code'] not in have]
    save_collected(new + items)
    return {'ok': True, 'account': acc, 'reels': len(reels), 'added': len(new)}


# 사용자 요청(2026-12-15): config.json 의 mustAccounts 계정 게시글은 무조건 목록에 넣고, 자동 모음에서도 맨 먼저
MUST_CACHE = {'at': 0, 'items': []}


def must_accounts():
    return [a.lstrip('@').lower() for a in config().get('mustAccounts', []) if a.strip()]


def must_posts():
    """mustAccounts 계정의 최근 게시글 (최대 100개, 30분 캐시). 비즈니스·크리에이터 계정만 가능."""
    if time.time() - MUST_CACHE['at'] < 1800:
        return MUST_CACHE['items']
    out = []
    for acc in must_accounts():
        out += account_media(acc, must=True)
    if out:
        MUST_CACHE.update(at=time.time(), items=out)
    return out


def with_must(items):
    """모은 목록에 mustAccounts 게시글을 빠짐없이 넣는다 (새로 넣은 게 있으면 파일에도 저장)."""
    try:
        must = must_posts()
    except Exception as e:
        print('고정 계정 게시글 못 가져옴:', e)
        return items
    accs = {'@' + a for a in must_accounts()}
    have = {x.get('code'): x for x in items}
    new = []
    for m in must:
        x = have.get(m['code'])
        if x:
            if not x.get('must') or x.get('loading') or x.get('failed'):   # 이미 있던 것도 고정 표시 + 정보 채우기
                x.update({k: v for k, v in m.items() if k not in ('added', 'used')})
                x.pop('failed', None)
                new.append(None)
        else:
            new.append(m)
    for x in items:   # 계정에서 지워진 게시글은 고정 표시만 유지
        if (x.get('author') or '').lower() in accs:
            x['must'] = True
    if new:
        items = [m for m in new if m] + items
        save_collected(items)
    return items


def mark_done_used(items):
    """자동 가공까지 끝낸 게시글은 목록에서 '쓴 것'으로 (2026-12-21 사용자: 사용했던 건 다시 안 나오게)."""
    done = auto_done_codes()
    ch = [x for x in items if x.get('code') in done and not x.get('used')]
    for x in ch:
        x['used'] = True
    if ch:
        save_collected(items)
    return items


def save_collected(items):
    with COL_LOCK:
        tmp = COLLECTED.with_suffix('.tmp')
        tmp.write_text(json.dumps(items, ensure_ascii=False), encoding='utf8')
        os.replace(tmp, COLLECTED)
    return {'ok': True, 'count': len(items)}


def codex_cleanup(days=2):
    """2026-12-26 사용자: C 드라이브가 꽉 참 → 알아서 지워줘.
    Codex 가 사진 만들 때마다 ~/.codex 에 쌓는 자동 작업 기록(codex_exec)과 그 사진 복사본 중 며칠 지난 것만 지움.
    Codex 앱에서 직접 한 대화는 건드리지 않음. 결과 사진은 작업실에 따로 저장돼 있음."""
    home = Path.home() / '.codex'
    cut = time.time() - days * 86400
    ids, freed, n = set(), 0, 0
    for f in (home / 'sessions').rglob('*.jsonl') if (home / 'sessions').exists() else ():
        try:
            st = f.stat()
            if st.st_mtime >= cut:
                continue
            with open(f, 'rb') as fh:
                first = fh.readline(65536)
            if b'"originator":"codex_exec"' not in first:
                continue
            m = re.search(r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', f.name)
            if m:
                ids.add(m.group(1))
            f.unlink()
            freed += st.st_size
            n += 1
        except OSError:
            pass
    gi = home / 'generated_images'
    for d in gi.iterdir() if gi.exists() else ():
        if d.is_dir() and d.name in ids:
            try:
                freed += sum(x.stat().st_size for x in d.rglob('*') if x.is_file())
                shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass
    if n:
        print(f'🧹 지난 ChatGPT 자동 작업 기록 {n}개 정리 ({freed / 1e9:.1f}GB 비움)', flush=True)


def codex_cleanup_loop():
    while True:
        try:
            codex_cleanup()
        except Exception as e:
            print('정리 실패', e)
        time.sleep(6 * 3600)   # 오래 도는 작업 중에도 6시간마다


def keep_awake_loop():
    """2026-12-29 사용자: 밤새 절전으로 6시간씩 멈춤 → 쿠팡·인스타 작업 중에만 절전 막기 (끝나면 원래대로, 전원 설정은 안 건드림)"""
    import ctypes
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    on = None
    while True:
        busy = bool(CP.get('running') or AUTO.get('running'))
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if busy else 0))
        except Exception:
            pass
        if busy != on:
            print('💡 작업 중이라 절전 안 함' if busy else '💤 작업 끝, 절전 원래대로')
            on = busy
        time.sleep(30)


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=codex_cleanup_loop, daemon=True).start()
    threading.Thread(target=keep_awake_loop, daemon=True).start()
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), H)
    print('━' * 50)
    print(f' 숙소 딸깍 실행 중 → http://localhost:{PORT}')
    print(f' 작업 폴더: {WORK}')
    print(' 끝내려면 이 창을 닫으세요.')
    print('━' * 50)
    if not os.environ.get('NO_BROWSER'):
        threading.Timer(1.0, lambda: open_in_chrome(f'http://localhost:{PORT}')).start()
    srv.serve_forever()


if __name__ == '__main__':
    main()
