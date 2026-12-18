# Windows PowerShell 5.1 - CC3 ENERGIA
$ErrorActionPreference = 'Stop'
$homeDir = Join-Path $HOME 'Downloads'
$logDir = Join-Path $PSScriptRoot 'logs'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$logFile = Join-Path $logDir ('startup_{0}.log' -f (Get-Date -Format 'yyyyMMdd_HHmmss'))
$script:failed = $false
$script:started = @()
$script:allFiles = $null

function Say([string]$message, [string]$color = 'White') {
    Write-Host ('[{0}] {1}' -f (Get-Date -Format 'HH:mm:ss'), $message) -ForegroundColor $color
}
function Wait-Until([scriptblock]$test, [int]$seconds) {
    $deadline = (Get-Date).AddSeconds($seconds)
    do {
        try { if (& $test) { return $true } } catch { }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    return $false
}
function Test-Docker {
    try {
        & docker info 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}
function Test-Port([int]$port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync('127.0.0.1', $port)
        return ($task.Wait(1000) -and $client.Connected)
    } catch { return $false } finally { $client.Dispose() }
}
function Find-Files([string[]]$names) {
    if ($null -eq $script:allFiles) {
        $roots = @($homeDir, $PSScriptRoot, (Split-Path $PSScriptRoot -Parent), (Join-Path $HOME 'Desktop')) |
            Where-Object { $_ -and (Test-Path -LiteralPath $_) -and $_ -ne $HOME } | Select-Object -Unique
        $script:allFiles = @(foreach ($root in $roots) {
            Get-ChildItem -LiteralPath $root -Filter '*.py' -File -Recurse -ErrorAction SilentlyContinue
        })
    }
    return @($script:allFiles | Where-Object { $names -contains $_.Name } | Sort-Object FullName -Unique)
}
function Choose-File($items, [string]$label) {
    $items = @($items | Where-Object { $_ } | Sort-Object FullName -Unique)
    if ($items.Count -eq 0) { throw "Fichier introuvable : $label. Place les fichiers extraits dans Downloads ou a cote du lanceur." }
    if ($items.Count -eq 1) { return $items[0] }
    Say "Plusieurs copies trouvees pour $label. Choisis la bonne version :" Yellow
    for ($i=0; $i -lt $items.Count; $i++) { Write-Host ('  {0}. {1}' -f ($i+1), $items[$i].FullName) }
    do {
        $index = 0
        $valid = [int]::TryParse((Read-Host 'Numero'), [ref]$index)
    } until ($valid -and $index -ge 1 -and $index -le $items.Count)
    return $items[$index-1]
}
function Is-PythonRunning([string[]]$names) {
    $running = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%.exe' OR Name = 'py.exe'" -ErrorAction Stop
    foreach ($proc in $running) {
        foreach ($name in $names) {
            if ($proc.CommandLine -and $proc.CommandLine -match ('(?i)(?:^|[\\/\s"])' + [regex]::Escape($name) + '(?:$|[\s"])')) { return $true }
        }
    }
    return $false
}
function Launch-Python($file, [string[]]$names, [switch]$IsApp) {
    if (-not $IsApp -and (Is-PythonRunning $names)) {
        Say "$($file.Name) tourne deja - conserve." Green
        return
    }
    # Each script has its own console and retains errors for troubleshooting.
    $escapedExe = $script:pythonExe.Replace("'", "''")
    $escapedFile = $file.FullName.Replace("'", "''")
    $command = "& '$escapedExe' -u '$escapedFile'; Write-Host 'Processus termine. Code de sortie :' `$LASTEXITCODE"
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
    Start-Process -FilePath 'powershell.exe' -WorkingDirectory $file.DirectoryName -ArgumentList @('-NoLogo','-NoExit','-EncodedCommand',$encoded) | Out-Null
    $script:started += $file.Name
    Say "$($file.Name) demarre." Cyan
    Start-Sleep -Seconds 2
}
function Mongo-Count {
    $out = & docker exec mongo-cc3 mongosh --quiet --eval "db.getSiblingDB('wind_farm').measurements.countDocuments({})" 2>&1
    if ($LASTEXITCODE -ne 0) { throw "MongoDB : $out" }
    $lines = @($out | ForEach-Object { "$_".Trim() } | Where-Object { $_ -match '^\d+$' })
    if ($lines.Count -eq 0) { throw "Compteur MongoDB non reconnu : $out" }
    return [long]$lines[-1]
}
function Redis-LastId {
    $out = @(& docker exec redis-cc3 redis-cli --raw XREVRANGE wind:measurements + - COUNT 1 2>&1)
    if ($LASTEXITCODE -ne 0) { throw "Redis : $out" }
    if ($out.Count -eq 0 -or [string]::IsNullOrWhiteSpace("$($out[0])")) { return '0-0' }
    $id = "$($out[0])".Trim()
    if ($id -notmatch '^\d+-\d+$') { throw "Redis : $out" }
    return $id
}
function Test-Energia {
    try {
        $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8765/' -UseBasicParsing -TimeoutSec 3
        return ($r.StatusCode -eq 200 -and $r.Content -match '(?i)ENERGIA')
    } catch { return $false }
}

# Prevent concurrent launcher runs; the named mutex is released when the launcher exits.
$mutex = [System.Threading.Mutex]::new($false, 'Local\CC3_ENERGIA_START')
$locked = $false
try {
    try { $locked = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { Write-Host 'Un lanceur ENERGIA est deja actif.' -ForegroundColor Yellow; return }
    Start-Transcript -Path $logFile | Out-Null
    Say 'ENERGIA - demarrage complet CC3' Cyan
    $python = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $python) { throw 'Python introuvable dans PATH. Utilise ton installation Python habituelle.' }
    $script:pythonExe = $python.Source
    & $script:pythonExe --version
    if ($LASTEXITCODE -ne 0) { throw 'Python ne fonctionne pas.' }
    Get-Command docker.exe -ErrorAction Stop | Out-Null
    # Locate project, favor the existing scripts_wind_turbine directory.
    $preferred = Join-Path $homeDir 'scripts_wind_turbine'
    $candidates = @()
    if (Test-Path -LiteralPath $preferred) {
        $candidates = @(Get-ChildItem -LiteralPath $preferred -Filter 'mqtt_to_redis.py' -Recurse -File -ErrorAction SilentlyContinue)
    }
    if ($candidates.Count -eq 0) { $candidates = @(Find-Files @('mqtt_to_redis.py')) }
    $mqttFile = Choose-File $candidates 'mqtt_to_redis.py'
    $pipelineDir = $mqttFile.DirectoryName
    Say "Pipeline : $pipelineDir" Gray
    $jobs = @(
        @{ names = @('redis_to_mongo.py'); optional = $false },
        @{ names = @('mqtt_to_redis.py'); optional = $false },
        @{ names = @('Turibne_101_Data_Generator.py','Turbine_101_Data_Generator.py'); optional = $false },
        @{ names = @('Turibne_102_Data_Generator.py','Turbine_102_Data_Generator.py'); optional = $false },
        @{ names = @('Turibne_103_Data_Generator.py','Turbine_103_Data_Generator.py'); optional = $false },
        @{ names = @('surveillance_eoliennes.py'); optional = $true }
    )
    foreach ($job in $jobs) {
        $matchesLocal = @(foreach ($name in $job.names) {
            $p = Join-Path $pipelineDir $name
            if (Test-Path -LiteralPath $p -PathType Leaf) { Get-Item -LiteralPath $p }
        })
        if ($matchesLocal.Count -eq 0) { $matchesLocal = @(Find-Files $job.names) }
        if ($matchesLocal.Count -eq 0 -and $job.optional) { Say 'surveillance_eoliennes.py absent : alertes automatiques non lancees.' Yellow; continue }
        $job.file = Choose-File $matchesLocal ($job.names -join ' / ')
    }
    $appCandidates = @(Find-Files @('app.py') | Where-Object {
        $_.DirectoryName -match '(?i)energia' -and (Test-Path -LiteralPath (Join-Path $_.DirectoryName 'web\index.html'))
    })
    if ($appCandidates.Count -eq 0) {
        $appCandidates = @(Find-Files @('app.py') | Where-Object { $_.DirectoryName -match '(?i)energia' })
    }
    $app = Choose-File $appCandidates 'ENERGIA_PRO/app.py'
    Say "ENERGIA : $($app.DirectoryName)" Gray

    # Start Docker if needed, preserving existing containers and data.
    Say 'Verification Docker...' Cyan
    if (-not (Test-Docker)) {
        $desktop = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
        if (Test-Path -LiteralPath $desktop) { Start-Process -FilePath $desktop }
        else { Say 'Ouvre Docker Desktop manuellement si necessaire.' Yellow }
        if (-not (Wait-Until { Test-Docker } 150)) { throw 'Docker ne repond pas.' }
    }
    foreach ($container in @('mosquitto-cc3','redis-cc3','mongo-cc3')) {
        $status = & docker inspect --format '{{.State.Running}}' $container 2>$null
        if ($LASTEXITCODE -ne 0) { throw "Conteneur $container introuvable. Aucun conteneur ne sera recree." }
        if ("$status" -ne 'true') {
            & docker start $container | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Impossible de demarrer $container." }
        }
        Say "$container actif." Green
    }
    foreach ($port in @(1883,6380,27018)) {
        if (-not (Wait-Until { Test-Port $port } 30)) { throw "Port local $port indisponible. Verifie docker ps et les ports publies." }
    }
    if (-not (Wait-Until { $r = & docker exec redis-cc3 redis-cli ping 2>$null; $LASTEXITCODE -eq 0 -and "$r" -match 'PONG' } 30)) { throw 'Redis ne repond pas au PING.' }
    if (-not (Wait-Until { $r = & docker exec mongo-cc3 mongosh --quiet --eval 'db.adminCommand({ping:1}).ok' 2>$null; $LASTEXITCODE -eq 0 -and "$r".Trim() -eq '1' } 45)) { throw 'MongoDB ne repond pas au PING.' }
    Say 'Ports MQTT, Redis, MongoDB et ping Redis/MongoDB OK.' Green
    & docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'

    $redisBefore = Redis-LastId
    $mongoBefore = Mongo-Count
    foreach ($job in $jobs) { if ($job.file) { Launch-Python $job.file $job.names } }

    # Do not kill a running app or any unrelated process occupying its port.
    if (Test-Port 8765) {
        if (-not (Test-Energia)) { throw 'Port 8765 deja occupe par un service non identifie. Ferme-le manuellement.' }
        Say 'ENERGIA repond deja - conserve.' Green
    } else {
        Launch-Python $app @('app.py') -IsApp
    }
    if (-not (Wait-Until { Test-Energia } 45)) { throw 'ENERGIA ne repond pas sur le port 8765. Consulte sa console Python.' }
    Start-Process 'http://127.0.0.1:8765/'
    Say 'ENERGIA ouvert dans le navigateur.' Green

    Say 'Verification de nouvelles mesures (jusqu a 45 secondes)...' Cyan
    $redisAfter = $redisBefore
    $mongoAfter = $mongoBefore
    $deadline = (Get-Date).AddSeconds(45)
    do {
        Start-Sleep -Seconds 5
        $redisAfter = Redis-LastId
        $mongoAfter = Mongo-Count
        if ($redisAfter -ne $redisBefore -and $mongoAfter -gt $mongoBefore) { break }
    } while ((Get-Date) -lt $deadline)
    Say "Redis dernier ID : $redisBefore -> $redisAfter"
    Say "MongoDB documents : $mongoBefore -> $mongoAfter"
    if ($redisAfter -eq $redisBefore) { Say 'ATTENTION : pas de nouveau message Redis. Verifie MQTT et les generateurs.' Yellow; $script:failed = $true }
    if ($mongoAfter -le $mongoBefore) { Say 'ATTENTION : le compteur MongoDB ne progresse pas. Verifie redis_to_mongo.py.' Yellow; $script:failed = $true }
    if (-not $script:failed) { Say 'Nouvelles mesures confirmees dans Redis et MongoDB.' Green }

    try {
        $ips = @(Get-NetIPConfiguration -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceAlias -match 'Wi-Fi|WLAN|Wireless' } | ForEach-Object { $_.IPv4Address.IPAddress } | Where-Object { $_ })
        if ($ips.Count) { Say ('IP Wi-Fi actuelle : ' + ($ips -join ', ') + ' - doit correspondre a MQTT_HOST de l ESP32.') Cyan }
        else { Say 'IP Wi-Fi non detectee : verifie ipconfig pour l ESP32.' Yellow }
    } catch { Say 'Impossible de lire l IP Wi-Fi.' Yellow }
    Say 'ESP32 : connexion materielle et etat LED a verifier separement.' Yellow
    Say 'Verifie aussi le mode LIVE et les 3/3 turbines dans ENERGIA.' Cyan
    if ($script:failed) { Say 'DEMARRAGE AVEC AVERTISSEMENTS.' Yellow }
    else { Say 'DEMARRAGE TERMINE - pipeline actif et ENERGIA accessible.' Green }
} catch {
    $script:failed = $true
    Say ('ERREUR : ' + $_.Exception.Message) Red
    Say 'Les donnees et conteneurs existants ont ete conserves.' Yellow
} finally {
    if ($locked) {
        Say "Journal : $logFile" Gray
        try { Stop-Transcript | Out-Null } catch { }
        $mutex.ReleaseMutex()
    }
    $mutex.Dispose()
}
if ($script:failed) { exit 1 }
