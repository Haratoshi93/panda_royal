@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

set "GCLOUD_CMD=C:\Users\harad\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"
if not exist "%GCLOUD_CMD%" set "GCLOUD_CMD=gcloud.cmd"

set "CLOUDSDK_METRICS_ENVIRONMENT=datacloud.antigravity"
set "ADMIN_PW="

if exist ".env" (
  for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if /i "%%A"=="ADMIN_PASSWORD" set "ADMIN_PW=%%B"
  )
)

if "%ADMIN_PW%"=="" (
  set /p "ADMIN_PW=Enter ADMIN_PASSWORD for Cloud Run: "
)
if "%ADMIN_PW%"=="" (
  echo [ERROR] ADMIN_PASSWORD is required.
  pause
  exit /b 1
)

set "TMP_ENV=%TEMP%\panda_cloud_run_env.yaml"
py -c "import os, pathlib; p = pathlib.Path(os.environ['TMP_ENV']); pw = os.environ['ADMIN_PW'].strip(); p.write_text(f'ADMIN_PASSWORD: \"{pw}\"\nPANDA_DB_BACKEND: \"firestore\"\nPANDA_FIRESTORE_PROJECT: \"gen-lang-client-0353962024\"\nPANDA_FIRESTORE_DATABASE: \"(default)\"\nPANDA_FIRESTORE_ROOT: \"prod\"\nPANDA_PUBLIC_URL: \"https://panda-royal-885552808197.asia-northeast1.run.app\"\n', encoding='utf-8')"
if errorlevel 1 (
  echo [ERROR] Failed to prepare environment file.
  pause
  exit /b 1
)

echo Deploying panda-royal to Google Cloud Run (Firestore backend)...
call "%GCLOUD_CMD%" run deploy panda-royal ^
  --source . ^
  --project gen-lang-client-0353962024 ^
  --region asia-northeast1 ^
  --platform managed ^
  --allow-unauthenticated ^
  --min-instances 0 ^
  --max-instances 3 ^
  --memory 512Mi ^
  --cpu 1 ^
  --cpu-throttling ^
  --concurrency 80 ^
  --timeout 900 ^
  --env-vars-file "%TMP_ENV%"

set "DEPLOY_RC=%errorlevel%"
if exist "%TMP_ENV%" del /q "%TMP_ENV%" >nul 2>&1

if not "%DEPLOY_RC%"=="0" (
  echo Deployment failed.
  pause
  exit /b %DEPLOY_RC%
)

echo Deployment completed.
pause
exit /b 0
