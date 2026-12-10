"""
캡처 자동 보정: 켜두면 클립보드에 새 이미지가 들어올 때마다(Win+Shift+S 등)
글자를 지운 이미지를 다시 클립보드에 넣고, 원본/결과를 '글자제거결과/캡처' 폴더에 저장한다.

config.json 의 "captureEnhance": true 로 두면 밝기·선명도 자동 보정도 아주 약하게 더한다.
"""
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import sys
import time
import winsound
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageGrab

sys.path.insert(0, str(Path(__file__).resolve().parent))
from remove_text import MODEL, OUT, ROOT, imwrite, remove_text  # noqa: E402

SAVE = OUT / '캡처'


def enhance(bgr):
    """아주 약한 자동 보정: 밝기 대비(CLAHE)를 살짝, 선명도를 살짝."""
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    l2 = cv2.createCLAHE(clipLimit=1.2, tileGridSize=(8, 8)).apply(l)
    l = cv2.addWeighted(l, 0.5, l2, 0.5, 0)
    out = cv2.cvtColor(cv2.merge([l, a, b]), cv2.COLOR_LAB2BGR)
    blur = cv2.GaussianBlur(out, (0, 0), 1.0)
    return cv2.addWeighted(out, 1.25, blur, -0.25, 0)


# ---------- 클립보드에 이미지 넣기 (Windows) ----------
CF_DIB, GMEM_MOVEABLE = 8, 0x0002
k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
k32.GlobalAlloc.argtypes, k32.GlobalAlloc.restype = [wt.UINT, ctypes.c_size_t], wt.HGLOBAL
k32.GlobalLock.argtypes, k32.GlobalLock.restype = [wt.HGLOBAL], ctypes.c_void_p
k32.GlobalUnlock.argtypes = [wt.HGLOBAL]
u32.OpenClipboard.argtypes = [wt.HWND]
u32.SetClipboardData.argtypes, u32.SetClipboardData.restype = [wt.UINT, wt.HANDLE], wt.HANDLE


def set_clipboard(bgr):
    ok, buf = cv2.imencode('.bmp', bgr)
    data = buf.tobytes()[14:]  # BMP 파일 헤더를 뺀 DIB
    for _ in range(10):
        if u32.OpenClipboard(None):
            break
        time.sleep(0.1)
    else:
        return False
    try:
        u32.EmptyClipboard()
        h = k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        p = k32.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        k32.GlobalUnlock(h)
        return bool(u32.SetClipboardData(CF_DIB, h))
    finally:
        u32.CloseClipboard()


def digest(img):
    return hashlib.md5(np.ascontiguousarray(cv2.resize(img, (64, 64))).tobytes()).hexdigest()


def main():
    if not MODEL.exists():
        sys.exit('AI 모델 파일이 없어요. 캡처자동보정.bat 으로 실행해 주세요.')
    try:
        enhance_on = json.loads((ROOT / 'config.json').read_text(encoding='utf8')).get('captureEnhance', False)
    except Exception:
        enhance_on = False

    print('━' * 50)
    print(' 캡처 자동 보정 실행 중')
    print(' Win + Shift + S 로 캡처하면 글자를 지워서 클립보드에 다시 넣어요.')
    print(f' 밝기·선명도 보정: {"켜짐" if enhance_on else "꺼짐 (config.json 의 captureEnhance)"}')
    print(f' 저장 폴더: {SAVE}')
    print(' 끝내려면 이 창을 닫으세요.')
    print('━' * 50)

    seen = None
    first = True
    while True:
        try:
            clip = ImageGrab.grabclipboard()
        except Exception:
            clip = None
        if isinstance(clip, Image.Image):
            img = cv2.cvtColor(np.array(clip.convert('RGB')), cv2.COLOR_RGB2BGR)
            d = digest(img)
            if first:
                seen, first = d, False  # 켜기 전부터 있던 이미지는 건너뜀
            elif d != seen:
                seen = d
                stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                print(f'\n[{stamp}] 새 캡처 {img.shape[1]}x{img.shape[0]} 처리 중...', flush=True)
                t = time.time()
                res, n = remove_text(img)
                if enhance_on:
                    res = enhance(res)
                imwrite(SAVE / f'{stamp}_원본.jpg', img)
                imwrite(SAVE / f'{stamp}_결과.jpg', res)
                if set_clipboard(res):
                    seen = digest(res)  # 방금 넣은 결과는 다시 처리하지 않음
                    print(f'  ✓ 글자 영역 {n}곳 처리 ({time.time() - t:.1f}초) → 클립보드에 넣었어요. Ctrl+V 로 붙여넣으세요.')
                    winsound.MessageBeep()
                else:
                    print('  ✕ 클립보드에 넣지 못했어요. 저장 폴더에서 결과를 확인하세요.')
        elif first:
            first = False
        time.sleep(0.7)


if __name__ == '__main__':
    main()
