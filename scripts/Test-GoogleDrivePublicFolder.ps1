param(
    [string]$PublicUrl,
    [ValidatePattern('^[A-Za-z0-9_-]+$')]
    [string]$FileId,
    [switch]$DownloadFirst,
    [ValidateRange(0, 60)]
    [int]$WatchMinutes = 0,
    [ValidateRange(5, 300)]
    [int]$PollSeconds = 15
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
if (-not $PublicUrl) { $PublicUrl = Read-Host "Вставьте публичную ссылку на папку Google Drive" }

$shareUri = $PublicUrl -as [Uri]
if (-not $shareUri -or -not $shareUri.IsAbsoluteUri -or
    $shareUri.Scheme -ne "https" -or $shareUri.Host -ne "drive.google.com" -or
    $shareUri.AbsolutePath -notmatch '^/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]+)/?$') {
    throw "Укажите публичную HTTPS-ссылку на папку Google Drive."
}
$folderId = $Matches[1]
$listUrl = "https://drive.google.com/embeddedfolderview?id=$folderId"
if ($shareUri.Query -match '(?:^|[?&])resourcekey=([A-Za-z0-9_-]+)') {
    $listUrl += "&resourcekey=$($Matches[1])"
}

function Get-PublicEntries {
    $response = Invoke-WebRequest -Uri $listUrl -UseBasicParsing -TimeoutSec 30
    $html = [string]$response.Content
    $entries = [regex]::Matches($html, '(?s)id="entry-(?<id>[A-Za-z0-9_-]+)"(?:(?!id="entry-").)*?class="flip-entry-title"[^>]*>(?<name>[^<]+)<')
    if ($entries.Count -eq 0 -and $html -notmatch '<div class="flip-entries">\s*</div>') {
        throw "Страница не содержит ожидаемого списка. Проверьте публичный доступ и разметку Google."
    }
    Write-Host "Список Google Drive: HTTP $($response.StatusCode), записей $($entries.Count)."
    foreach ($entry in $entries) {
        [pscustomobject]@{
            Id = $entry.Groups['id'].Value
            Name = [Net.WebUtility]::HtmlDecode($entry.Groups['name'].Value).Trim()
        }
    }
}

function Get-PublicFile {
    param([string]$Id)

    $url = "https://drive.google.com/uc?export=download&id=$Id"
    $response = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 60
    if (-not $response.Headers['Content-Disposition'] -or
        [string]$response.Headers['Content-Type'] -match 'text/html') {
        throw "Для ID $Id Google не вернул файл как вложение. Проверьте права, лимит и страницу подтверждения."
    }

    $stream = $response.RawContentStream
    $stream.Position = 0
    $sha256 = (Get-FileHash -InputStream $stream -Algorithm SHA256).Hash
    [pscustomobject]@{
        Id = $Id
        Http = $response.StatusCode
        Bytes = $response.RawContentLength
        SHA256 = $sha256
    }
}

function Get-Snapshot($Entries) {
    $snapshot = [System.Collections.Generic.Dictionary[string, object]]::new([StringComparer]::Ordinal)
    foreach ($entry in $Entries) {
        $file = Get-PublicFile -Id $entry.Id
        $snapshot[$entry.Id] = [pscustomobject]@{ Name = $entry.Name; SHA256 = $file.SHA256 }
    }
    return ,$snapshot
}

$entries = @(Get-PublicEntries)
if ($entries.Count) { $entries | Format-Table Name, Id -AutoSize }
if (-not $FileId -and $DownloadFirst -and $entries.Count) { $FileId = $entries[0].Id }
if ($FileId) { Get-PublicFile -Id $FileId | Format-List }
elseif ($DownloadFirst) { Write-Host "Список пуст. Для отдельной проверки скачивания укажите -FileId." }

if ($WatchMinutes -gt 0) {
    $previous = Get-Snapshot $entries
    $deadline = [DateTime]::UtcNow.AddMinutes($WatchMinutes)
    while ([DateTime]::UtcNow -lt $deadline) {
        $remaining = ($deadline - [DateTime]::UtcNow).TotalSeconds
        if ($remaining -le 0) { break }
        Start-Sleep -Milliseconds ([int]([Math]::Min($PollSeconds, $remaining) * 1000))
        try {
            $current = Get-Snapshot @(Get-PublicEntries)
        }
        catch {
            Write-Warning "Опрос не завершился. Сохранён последний успешный снимок. $($_.Exception.Message)"
            continue
        }
        foreach ($id in $current.Keys) {
            $state = if (-not $previous.ContainsKey($id)) { 'NEW' }
                     elseif ($current[$id].SHA256 -ne $previous[$id].SHA256) { 'MODIFIED' }
                     else { 'UNCHANGED' }
            Write-Host "$state $id $($current[$id].Name)"
        }
        foreach ($id in $previous.Keys) {
            if (-not $current.ContainsKey($id)) { Write-Host "DELETED $id $($previous[$id].Name)" }
        }
        $previous = $current
    }
}
