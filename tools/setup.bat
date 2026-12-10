@echo off
rem 글자 지우기 도구 공용 설치 (처음 한 번만 실제로 설치함)
set "HOME_DIR=%LOCALAPPDATA%\travel-shorts"
set "PY=%HOME_DIR%\venv\Scripts\python.exe"

if not exist "%PY%" (
  echo [처음 한 번만] 필요한 프로그램을 설치하고 있어요. 5~10분 걸릴 수 있어요...
  python -m venv "%HOME_DIR%\venv" || (echo 파이썬이 설치되어 있지 않아요. & exit /b 1)
)
"%PY%" -c "import rapidocr_onnxruntime, onnxruntime, cv2, PIL" 2>nul || (
  echo 필요한 프로그램을 설치하고 있어요...
  "%PY%" -m pip install -q --disable-pip-version-check rapidocr_onnxruntime onnxruntime opencv-python-headless numpy pillow yt-dlp || (echo 설치에 실패했어요. & exit /b 1)
)

if not exist "%HOME_DIR%\models\lama_fp32.onnx" (
  echo [처음 한 번만] 글자 지우기 AI 모델을 내려받고 있어요. 약 200MB...
  mkdir "%HOME_DIR%\models" 2>nul
  curl -L -o "%HOME_DIR%\models\lama_fp32.onnx" "https://huggingface.co/Carve/LaMa-ONNX/resolve/main/lama_fp32.onnx" || (echo 모델을 내려받지 못했어요. & exit /b 1)
)
exit /b 0
