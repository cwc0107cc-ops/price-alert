# 네이버/카카오 키를 GitHub Secrets에 저장하고 카카오톡 연결까지 한 번에 합니다.
# 키는 이 창에만 입력되고 GitHub에 암호화되어 저장됩니다 (화면에 표시되지 않음).
$ErrorActionPreference = 'Stop'
$gh = 'C:\Program Files\GitHub CLI\gh.exe'
if (-not (Test-Path $gh)) { $gh = 'gh' }
$repo = (& $gh api user -q .login) + '/price-alert'
$redirect = 'http://localhost:8080'

function Read-Secret($prompt) {
    $s = Read-Host $prompt -AsSecureString
    [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)).Trim()
}
function Save-Secret($name, $value) {
    $value | & $gh secret set $name -R $repo
    if ($LASTEXITCODE -ne 0) { throw "$name 저장 실패" }
    Write-Host "  저장됨: $name" -ForegroundColor Green
}
function ConvertTo-Form($h) {
    ($h.GetEnumerator() | ForEach-Object { [uri]::EscapeDataString($_.Key) + '=' + [uri]::EscapeDataString([string]$_.Value) }) -join '&'
}
function Invoke-KakaoPost($uri, $form, $headers = @{}) {
    $bytes = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Form $form))
    Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -Body $bytes `
        -ContentType 'application/x-www-form-urlencoded;charset=utf-8'
}

Write-Host "저장소: $repo" -ForegroundColor Cyan
Write-Host '붙여넣기는 마우스 오른쪽 클릭 또는 Ctrl+V. 입력한 글자는 화면에 안 보이는 게 정상입니다.'
Write-Host ''

Save-Secret 'NAVER_CLIENT_ID' (Read-Secret '1) 네이버 Client ID')
Save-Secret 'NAVER_CLIENT_SECRET' (Read-Secret '2) 네이버 Client Secret')
$rest = Read-Secret '3) 카카오 REST API 키'
Save-Secret 'KAKAO_REST_API_KEY' $rest
$secret = Read-Secret '4) 카카오 Client Secret (없으면 그냥 Enter)'
if ($secret) { Save-Secret 'KAKAO_CLIENT_SECRET' $secret }

$listener = New-Object Net.HttpListener
$listener.Prefixes.Add("$redirect/")
$listener.Start()
$authUrl = "https://kauth.kakao.com/oauth/authorize?response_type=code&scope=talk_message" +
    "&client_id=$([uri]::EscapeDataString($rest))&redirect_uri=$([uri]::EscapeDataString($redirect))"
Write-Host ''
Write-Host '5) 브라우저가 열리면 카카오 로그인 후 [동의하고 계속하기]를 눌러주세요...' -ForegroundColor Yellow
Start-Process $authUrl
$ctx = $listener.GetContext()
$code = $ctx.Request.QueryString['code']
$err = $ctx.Request.QueryString['error_description']
$msg = if ($code) { '완료! 이 창을 닫으셔도 됩니다.' } else { "실패: $err" }
$page = [Text.Encoding]::UTF8.GetBytes("<html><meta charset='utf-8'><body style='font-family:sans-serif;padding:40px'><h2>$msg</h2></body></html>")
$ctx.Response.ContentType = 'text/html; charset=utf-8'
$ctx.Response.OutputStream.Write($page, 0, $page.Length)
$ctx.Response.Close()
$listener.Stop()
if (-not $code) { throw "카카오 인증 실패: $err" }

$form = @{ grant_type = 'authorization_code'; client_id = $rest; redirect_uri = $redirect; code = $code }
if ($secret) { $form.client_secret = $secret }
$tok = Invoke-KakaoPost 'https://kauth.kakao.com/oauth/token' $form
Save-Secret 'KAKAO_REFRESH_TOKEN' $tok.refresh_token

$tmpl = '{"object_type":"text","text":"가격 알림 연결 완료! 최저가가 나오면 여기로 알려드릴게요.","link":{"web_url":"https://search.shopping.naver.com","mobile_web_url":"https://search.shopping.naver.com"}}'
Invoke-KakaoPost 'https://kapi.kakao.com/v2/api/talk/memo/default/send' @{ template_object = $tmpl } @{ Authorization = "Bearer $($tok.access_token)" } | Out-Null

Write-Host ''
Write-Host '모든 설정 완료! 카톡 "나와의 채팅"에 테스트 메시지가 왔는지 확인하세요.' -ForegroundColor Green
