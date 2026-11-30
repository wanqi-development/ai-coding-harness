function Resolve-AbsoluteHostPath {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Name
    )
    if (-not [IO.Path]::IsPathRooted($Path)) {
        throw "$Name must be an absolute Windows path: $Path"
    }
    return [IO.Path]::GetFullPath($Path)
}

function Get-HarnessHostRuntime {
    $root = if ($env:HARNESS_HOST_HOME) {
        $env:HARNESS_HOST_HOME
    }
    elseif ($env:LOCALAPPDATA) {
        Join-Path $env:LOCALAPPDATA "ai-coding-harness"
    }
    else {
        Join-Path ([Environment]::GetFolderPath("LocalApplicationData")) "ai-coding-harness"
    }
    $root = Resolve-AbsoluteHostPath -Path $root -Name "HARNESS_HOST_HOME"

    $data = if ($env:HARNESS_HOST_DATA_DIR) {
        $env:HARNESS_HOST_DATA_DIR
    }
    else {
        Join-Path $root "data"
    }
    $logs = if ($env:HARNESS_HOST_LOG_DIR) {
        $env:HARNESS_HOST_LOG_DIR
    }
    else {
        Join-Path $root "logs"
    }
    $credentials = if ($env:HARNESS_HOST_CREDENTIALS_DIR) {
        $env:HARNESS_HOST_CREDENTIALS_DIR
    }
    else {
        Join-Path $root "credentials"
    }
    $backups = if ($env:HARNESS_HOST_BACKUP_DIR) {
        $env:HARNESS_HOST_BACKUP_DIR
    }
    else {
        Join-Path $root "backups"
    }
    $projects = if ($env:HARNESS_HOST_PROJECTS_DIR) {
        $env:HARNESS_HOST_PROJECTS_DIR
    }
    else {
        Join-Path $root "projects"
    }

    $result = [pscustomobject]@{
        Root = $root
        Data = Resolve-AbsoluteHostPath -Path $data -Name "HARNESS_HOST_DATA_DIR"
        Logs = Resolve-AbsoluteHostPath -Path $logs -Name "HARNESS_HOST_LOG_DIR"
        Credentials = Resolve-AbsoluteHostPath -Path $credentials -Name "HARNESS_HOST_CREDENTIALS_DIR"
        Backups = Resolve-AbsoluteHostPath -Path $backups -Name "HARNESS_HOST_BACKUP_DIR"
        Projects = Resolve-AbsoluteHostPath -Path $projects -Name "HARNESS_HOST_PROJECTS_DIR"
    }
    foreach ($path in @(
        $result.Data,
        $result.Logs,
        $result.Credentials,
        $result.Backups,
        $result.Projects
    )) {
        New-Item -ItemType Directory -Path $path -Force | Out-Null
    }
    return $result
}

function Reset-HarnessLogFile {
    param([Parameter(Mandatory = $true)][string]$Path)
    New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null
    [IO.File]::WriteAllText($Path, "", [Text.UTF8Encoding]::new($false))
}

function ConvertFrom-HarnessWslLog {
    param([Parameter(Mandatory = $true)][string]$Path)
    $prefix = [byte[]]::new(8)
    $stream = [IO.File]::OpenRead($Path)
    try {
        if ($stream.Read($prefix, 0, $prefix.Length) -ne $prefix.Length -or
            [Text.Encoding]::Unicode.GetString($prefix) -ne "wsl:") {
            return
        }
    }
    finally {
        $stream.Dispose()
    }
    $bytes = [IO.File]::ReadAllBytes($Path)
    $text = [Text.StringBuilder]::new()
    $offset = 0
    # WSL host diagnostics are UTF-16LE; the Linux process writes UTF-8.
    while ($offset + 8 -le $bytes.Length -and
        [Text.Encoding]::Unicode.GetString($bytes, $offset, 8) -eq "wsl:") {
        $end = $offset
        while ($end + 1 -lt $bytes.Length -and
            ($bytes[$end] -ne 10 -or $bytes[$end + 1] -ne 0)) {
            $end += 2
        }
        $end = [Math]::Min($end + 2, $bytes.Length)
        [void]$text.Append([Text.Encoding]::Unicode.GetString($bytes, $offset, $end - $offset))
        $offset = $end
    }
    if ($offset -gt 0) {
        [void]$text.Append([Text.Encoding]::UTF8.GetString($bytes, $offset, $bytes.Length - $offset))
        [IO.File]::WriteAllText($Path, $text.ToString(), [Text.UTF8Encoding]::new($true))
    }
}
