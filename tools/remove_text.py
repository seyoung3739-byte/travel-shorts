"""
허락받은 인스타 계정 게시물 이미지에서 글자만 지우는 도구.

동작
  1. 홈페이지 수집 결과(feed.json)에서 config.json 의 textRemovalAccounts 계정 게시물을 고른다.
     (해시태그로 모인 게시물은 허락 범위 밖이라 처리하지 않는다)
  2. 캐러셀은 모든 장, 릴스는 커버 이미지를 내려받는다.
  3. 글자 위치를 찾고(RapidOCR 검출), 그 부분만 LaMa 로 채운다.
     글자가 없는 픽셀은 원본 그대로 둔다.
  4. 결과를 '글자제거결과' 폴더에 원본/결과로 나눠 저장하고, 비교 페이지를 만든다.

사용법
  python remove_text.py            # 새 게시물만 처리
  python remove_text.py --redo     # 이미 처리한 것도 다시
  python remove_text.py --file 사진.jpg   # 내 PC의 사진 한 장 처리
"""
import argparse
import html
import json
import os
import sys
import urllib.request
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort
from rapidocr_onnxruntime import RapidOCR

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / '글자제거결과'
FEED_URL = 'https://raw.githubusercontent.com/seyoung3739-byte/travel-shorts/main/data/feed.json'
MODEL = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'travel-shorts' / 'models' / 'lama_fp32.onnx'
SIZE = 512


# ---------- 글자 찾기 ----------
_ocr = None


def faint_boxes(img, boxes):
    """반투명 워터마크(@아이디 등)는 일부만 잡힌다 → 대비를 키운 사진에서 다시 찾아,
    이미 잡힌 글자 줄을 옆으로 이어가는 상자만 더한다 (엉뚱한 곳은 안 건드림)."""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    cl = cv2.createCLAHE(4.0, (8, 8)).apply(g)
    more, _ = _ocr(cv2.cvtColor(cl, cv2.COLOR_GRAY2BGR), use_det=True, use_cls=False, use_rec=False)
    if not more:
        return []

    def rect(b):
        p = np.array(b, dtype=np.float32).reshape(-1, 2)
        return p[:, 0].min(), p[:, 1].min(), p[:, 0].max(), p[:, 1].max()

    kept = [rect(b) for b in boxes]
    cand = [(rect(b), b) for b in more]
    added, grew = [], True
    while grew:
        grew = False
        for c in list(cand):
            (x0, y0, x1, y1), b = c
            bh = y1 - y0
            for (a0, b0, a1, b1) in kept:
                ov = min(y1, b1) - max(y0, b0)
                gap = max(a0 - x1, x0 - a1, 0)
                if ov > 0.5 * min(bh, b1 - b0) and gap < 1.5 * bh and bh < 2.5 * (b1 - b0):
                    kept.append((x0, y0, x1, y1))
                    added.append(b)
                    cand.remove(c)
                    grew = True
                    break
    return added


def text_mask(img):
    """글자 영역을 흰색(255)으로 칠한 마스크. 글자가 없으면 None."""
    global _ocr
    if _ocr is None:
        _ocr = RapidOCR()
    h, w = img.shape[:2]
    boxes, _ = _ocr(img, use_det=True, use_cls=False, use_rec=False)
    if not boxes:
        return None
    boxes = list(boxes) + faint_boxes(img, boxes)
    mask = np.zeros((h, w), np.uint8)
    for b in boxes:
        pts = np.array(b, dtype=np.int32).reshape(-1, 2)
        cv2.fillPoly(mask, [pts], 255)
    # 글자 테두리/그림자까지 덮도록 조금 넓힌다
    k = max(5, int(min(h, w) * 0.012)) | 1
    mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)), iterations=1)
    return mask


# ---------- 글자 지우기 ----------
_lama = None


def lama(crop_bgr, crop_mask):
    global _lama
    if _lama is None:
        _lama = ort.InferenceSession(str(MODEL), providers=['CPUExecutionProvider'])
    ch, cw = crop_bgr.shape[:2]
    rgb = cv2.cvtColor(cv2.resize(crop_bgr, (SIZE, SIZE), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
    m = cv2.resize(crop_mask, (SIZE, SIZE), interpolation=cv2.INTER_NEAREST)
    image = (rgb.astype(np.float32) / 255.0).transpose(2, 0, 1)[None]
    mask = (m > 127).astype(np.float32)[None, None]
    out = _lama.run(None, {'image': image, 'mask': mask})[0][0].transpose(1, 2, 0)
    if out.max() <= 1.5:  # 모델에 따라 0~1 또는 0~255 로 나온다
        out = out * 255.0
    out = cv2.cvtColor(np.clip(out, 0, 255).astype(np.uint8), cv2.COLOR_RGB2BGR)
    return cv2.resize(out, (cw, ch), interpolation=cv2.INTER_CUBIC)


def remove_text(img):
    """(결과 이미지, 글자 영역 수) — 글자 영역 밖의 픽셀은 원본과 동일."""
    mask = text_mask(img)
    if mask is None:
        return img.copy(), 0
    h, w = img.shape[:2]
    result = img.copy()
    # 가까운 글자 영역끼리 묶어서 한 번에 처리
    group = cv2.dilate(mask, np.ones((31, 31), np.uint8))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(group)
    for i in range(1, n):
        x, y, bw, bh, _ = stats[i]
        # 주변 맥락을 넉넉히 포함한 정사각형에 가까운 영역
        side = int(max(bw, bh) * 1.6) + 64
        cx, cy = x + bw // 2, y + bh // 2
        x0, y0 = max(0, cx - side // 2), max(0, cy - side // 2)
        x1, y1 = min(w, x0 + side), min(h, y0 + side)
        x0, y0 = max(0, x1 - side), max(0, y1 - side)
        region = (labels[y0:y1, x0:x1] == i)
        m = np.where(region, mask[y0:y1, x0:x1], 0).astype(np.uint8)
        if not m.any():
            continue
        filled = lama(result[y0:y1, x0:x1], m)
        # 경계가 티 나지 않도록 마스크 가장자리만 살짝 부드럽게 섞는다
        soft = cv2.GaussianBlur(m, (0, 0), 1.5).astype(np.float32)[..., None] / 255.0
        soft = np.maximum(soft, (m > 0).astype(np.float32)[..., None])
        part = result[y0:y1, x0:x1].astype(np.float32)
        result[y0:y1, x0:x1] = (part * (1 - soft) + filled.astype(np.float32) * soft).astype(np.uint8)
    return result, n - 1


# ---------- 입출력 ----------
def imread(path):
    data = np.fromfile(str(path), np.uint8)  # 한글 경로 대응
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def imwrite(path, img):
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 95])
    if ok:
        buf.tofile(str(path))


def download(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = np.frombuffer(r.read(), np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def load_feed(local):
    if local:
        return json.loads((ROOT / 'data' / 'feed.json').read_text(encoding='utf8'))
    with urllib.request.urlopen(FEED_URL, timeout=30) as r:
        return json.loads(r.read().decode('utf8'))


def write_compare_page(records):
    rows = []
    for r in sorted(records, key=lambda r: r['date'], reverse=True):
        rows.append(
            f'<tr><td><a href="{html.escape(r["url"])}" target="_blank">{html.escape(r["account"])}<br>{html.escape(r["code"])}</a>'
            f'<div class="t">{html.escape(r["title"])}</div><div class="n">글자 영역 {r["areas"]}곳</div></td>'
            f'<td><img src="{html.escape(r["orig"])}" loading="lazy"></td><td><img src="{html.escape(r["done"])}" loading="lazy"></td></tr>')
    page = f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><title>글자 제거 결과</title>
<style>body{{background:#0f1115;color:#e8eaef;font-family:'Malgun Gothic',sans-serif;margin:20px}}
table{{border-collapse:collapse;width:100%}}td{{border-bottom:1px solid #2a2f3a;padding:10px;vertical-align:top}}
td:first-child{{width:220px;font-size:14px}}a{{color:#3ecf8e}}.t{{color:#aaa;margin-top:6px}}.n{{color:#777;font-size:12px;margin-top:4px}}
img{{max-width:100%;max-height:520px;border-radius:8px}}th{{text-align:left;color:#8b93a3;padding:10px}}</style></head>
<body><h2>글자 제거 결과 ({len(records)}장)</h2><table><tr><th>게시물</th><th>원본</th><th>결과</th></tr>{''.join(rows)}</table></body></html>"""
    (OUT / '비교보기.html').write_text(page, encoding='utf8')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--redo', action='store_true', help='이미 처리한 이미지도 다시 처리')
    ap.add_argument('--local', action='store_true', help='GitHub 대신 내 PC의 data/feed.json 사용')
    ap.add_argument('--file', help='내 PC의 이미지 한 장만 처리')
    args = ap.parse_args()

    if not MODEL.exists():
        sys.exit(f'AI 모델 파일이 없어요: {MODEL}\n글자지우기.bat 으로 실행하면 자동으로 내려받아요.')

    if args.file:
        src = Path(args.file)
        img = imread(src)
        if img is None:
            sys.exit(f'이미지를 열 수 없어요: {src}')
        res, n = remove_text(img)
        dst = src.with_name(src.stem + '_글자제거.jpg')
        imwrite(dst, res)
        print(f'글자 영역 {n}곳 처리 → {dst}')
        return

    config = json.loads((ROOT / 'config.json').read_text(encoding='utf8'))
    allowed = {a.lstrip('@').lower() for a in config.get('textRemovalAccounts', config.get('instagramAccounts', []))}
    feed = load_feed(args.local)
    items = [it for it in feed['items']
             if it.get('platform') == 'ig' and it.get('images')
             and (it.get('author') or '').lstrip('@').lower() in allowed]
    print(f'허락받은 계정 {len(allowed)}개 · 처리할 게시물 {len(items)}개')

    log_path = OUT / '처리기록.json'
    records = {}
    if log_path.exists():
        records = {r['key']: r for r in json.loads(log_path.read_text(encoding='utf8'))}

    done = skipped = failed = 0
    for it in items:
        account = it['author'].lstrip('@')
        for idx, url in enumerate(it['images'], 1):
            key = f"{it['embedId']}_{idx}"
            orig = OUT / '원본' / account / f'{key}.jpg'
            out = OUT / '결과' / account / f'{key}.jpg'
            if key in records and out.exists() and not args.redo:
                skipped += 1
                continue
            try:
                img = imread(orig) if orig.exists() else download(url)
                if img is None:
                    raise ValueError('이미지를 읽지 못함')
                imwrite(orig, img)
                res, n = remove_text(img)
                imwrite(out, res)
                records[key] = {
                    'key': key, 'account': '@' + account, 'code': f'{it["embedId"]} ({idx}/{len(it["images"])})',
                    'url': it['url'], 'title': it.get('title', ''), 'date': it.get('publishedAt', ''), 'areas': n,
                    'orig': f'원본/{account}/{key}.jpg', 'done': f'결과/{account}/{key}.jpg',
                }
                done += 1
                print(f'  ✓ @{account} {key}  글자 영역 {n}곳')
            except Exception as e:  # 주소 만료 등
                failed += 1
                print(f'  ✕ @{account} {key}  실패: {e}')

    OUT.mkdir(parents=True, exist_ok=True)
    log_path.write_text(json.dumps(list(records.values()), ensure_ascii=False, indent=1), encoding='utf8')
    write_compare_page(list(records.values()))
    print(f'\n완료: 새로 처리 {done}장 · 이미 처리됨 {skipped}장 · 실패 {failed}장')
    print(f'결과 폴더: {OUT}')
    if failed:
        print('※ 실패한 것은 이미지 주소가 만료된 경우가 많아요. 다음 자동 수집(6시간마다) 뒤에 다시 실행하면 처리돼요.')


if __name__ == '__main__':
    main()
