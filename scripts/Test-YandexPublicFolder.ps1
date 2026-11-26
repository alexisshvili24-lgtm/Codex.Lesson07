param(
    [string]$PublicUrl,

    [switch]$Recurse,
    [switch]$DownloadFirst,
    [ValidateRange(0, 1440)]
    [int]$WatchMinutes = 0,
    [ValidateRange(5, 300)]
    [int]$PollSeconds = 15
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
if ([string]::IsNullOrWhiteSpace($PublicUrl)) { $PublicUrl = Read-Host "Вставьте публичную ссылку Яндекс.Диска" }

try {
    $shareUri = [Uri]$PublicUrl
    if ($shareUri.Scheme -ne "https" -or $shareUri.Host -notmatch '(^|\.)yandex\.(ru|com)$') {
        throw "Укажите HTTPS-ссылку на публичный ресурс Яндекс.Диска."
    }
}
catch {
    throw "Некорректная публичная ссылка. Секрет ссылки не выводится в журнал."
}

$apiBase = "https://cloud-api.yandex.net/v1/disk/public/resources"
$testRoot = Join-Path (Split-Path $PSScriptRoot -Parent) ".test-data\cloud-probes\yandex"

function Invoke-PublicResourceRequest {
    param([AllowNull()][string]$RelativePath, [int]$Offset = 0, [switch]$DownloadLink)

    $endpoint = if ($DownloadLink) { "$apiBase/download" } else { $apiBase }
    $query = "public_key=$([Uri]::EscapeDataString($PublicUrl))"
    if ($RelativePath) { $query += "&path=$([Uri]::EscapeDataString($RelativePath))" }
    if (-not $DownloadLink) { $query += "&limit=100&offset=$Offset&sort=name" }
    try {
        Invoke-RestMethod -Method Get -Uri "$endpoint`?$query" -Headers @{ Accept = "application/json" } -TimeoutSec 45
    }
    catch {
        $status = "неизвестен"
        if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
            $status = [int]$_.Exception.Response.StatusCode
        }
        throw "Публичный API Яндекс.Диска вернул ошибку (HTTP $status). Проверьте, что ссылка доступна публично и разрешает просмотр/скачивание."
    }
}

function Get-FolderEntries {
    param([AllowNull()][string]$RelativePath)

    $offset = 0
    do {
        $page = Invoke-PublicResourceRequest -RelativePath $RelativePath -Offset $offset
        if ($page.type -eq "file") { return $page }
        if ($page.type -ne "dir" -or -not $page._embedded) {
            throw "API не вернул содержимое папки. Возможно, ссылка ведёт не на папку или запрещён просмотр."
        }
        $items = @($page._embedded.items)
        foreach ($item in $items) { $item }
        $offset += $items.Count
    } while ($items.Count -eq 100)
}

function Get-Snapshot {
    $rows = [System.Collections.Generic.List[object]]::new()
    $queue = [System.Collections.Generic.Queue[object]]::new()
    $queue.Enqueue([PSCustomObject]@{ Path = $null; Root = $true })

    while ($queue.Count -gt 0) {
        $folder = $queue.Dequeue()
        $entries = @(Get-FolderEntries -RelativePath $folder.Path)
        foreach ($item in $entries) {
            $relative = if ($folder.Path) { "$($folder.Path)/$($item.name)" } else { [string]$item.name }
            $rows.Add([PSCustomObject]@{
                Name = [string]$item.name
                Path = $relative
                Type = [string]$item.type
                Size = $item.size
                Modified = $item.modified
                Md5 = $item.md5
                ResourceId = $item.resource_id
                DownloadPath = if ($folder.Root -and $item.type -eq "file") { $null } else { $relative }
            })
            if ($Recurse -and $item.type -eq "dir") {
                $queue.Enqueue([PSCustomObject]@{ Path = $relative; Root = $false })
            }
        }
    }
    return @($rows | Sort-Object Path)
}

function Get-SnapshotMap($Rows) {
    $map = @{}
    foreach ($row in $Rows) {
        $map[$row.Path] = "$($row.Type)|$($row.Size)|$($row.Modified)|$($row.Md5)|$($row.ResourceId)"
    }
    return $map
}

Write-Host "Проверяю публичную ссылку через API Яндекс.Диска (OAuth не передаётся)."
$initial = @(Get-Snapshot)
if ($initial.Count -eq 0) { Write-Host "Папка доступна, но файлов/подпапок в ней не найдено." }
else { $initial | Format-Table Name, Type, Size, Modified, Path -AutoSize }
Write-Host ("Объектов найдено: {0}" -f $initial.Count)

if ($DownloadFirst) {
    $file = $initial | Where-Object { $_.Type -eq "file" -and $_.Name -match '\.(mp4|webm|mp3|wav|m4a|flac|ogg)$' } | Select-Object -First 1
    if (-not $file -and $initial.Count -eq 1 -and $initial[0].Type -eq "file") { $file = $initial[0] }
    if (-not $file) { throw "Не найден аудио- или видеофайл для тестового скачивания. Для вложенных папок запустите с -Recurse." }

    $download = Invoke-PublicResourceRequest -RelativePath $file.DownloadPath -DownloadLink
    if (-not $download.href) { throw "API не выдал ссылку скачивания." }
    New-Item -ItemType Directory -Path $testRoot -Force | Out-Null
    $safeName = [IO.Path]::GetFileName($file.Name) -replace '[<>:"/\\|?*]', "_"
    $destination = Join-Path $testRoot ("{0}-{1}" -f [Guid]::NewGuid().ToString("N"), $safeName)
    try {
        Invoke-WebRequest -Uri $download.href -OutFile $destination -TimeoutSec 600 -MaximumRedirection 10
        $downloaded = Get-Item -LiteralPath $destination
        if ($downloaded.Length -eq 0) { throw "Получен пустой файл." }
        Write-Host ("Тестовая копия сохранена: {0} ({1:N0} байт)" -f $destination, $downloaded.Length)
    }
    catch {
        Remove-Item -LiteralPath $destination -Force -ErrorAction SilentlyContinue
        throw "Ссылка найдена, но тестовое скачивание не завершилось. Детали URL и ключа скрыты."
    }
}

if ($WatchMinutes -gt 0) {
    Write-Host ("Опрос списка каждые {0} сек. в течение {1} мин.; Ctrl+C завершает тест." -f $PollSeconds, $WatchMinutes)
    $previous = Get-SnapshotMap $initial
    $deadline = [DateTime]::UtcNow.AddMinutes($WatchMinutes)
    while ([DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Seconds ([Math]::Min($PollSeconds, [Math]::Max(1, ($deadline - [DateTime]::UtcNow).TotalSeconds)))
        $currentRows = @(Get-Snapshot)
        $current = Get-SnapshotMap $currentRows
        $new = @($current.Keys | Where-Object { -not $previous.ContainsKey($_) })
        $removed = @($previous.Keys | Where-Object { -not $current.ContainsKey($_) })
        $changed = @($current.Keys | Where-Object { $previous.ContainsKey($_) -and $current[$_] -ne $previous[$_] })
        foreach ($path in $new) { Write-Host "НОВЫЙ: $path" }
        foreach ($path in $changed) { Write-Host "ИЗМЕНЁН: $path" }
        foreach ($path in $removed) { Write-Host "УДАЛЁН: $path" }
        if (($new.Count + $changed.Count + $removed.Count) -eq 0) { Write-Host ("{0:HH:mm:ss}: изменений нет." -f [DateTime]::Now) }
        $previous = $current
    }
}
