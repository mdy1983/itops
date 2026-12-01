# eventlog_fetch.ps1 - fetch Windows event logs (System/Application, Level 1-2)
# from remote hosts listed in config.json -> eventlog.targets, then write JSON to
# data/eventlog_events.json for eventlog_monitor.py (aggregation + DingTalk alert).
# Scheduled as a task every 30 minutes (task name: ZhanTingBoKong ShiJianRiZhi CaiJi).
# ASCII-only on purpose: PowerShell 5.1 reads BOM-less .ps1 as ANSI and would
# garble non-ASCII comments.

$ErrorActionPreference = 'Continue'
$Root = $PSScriptRoot
if (-not $Root) { $Root = Split-Path -Parent $MyInvocation.MyCommand.Path }
$CfgPath = Join-Path $Root 'config.json'
$OutPath = Join-Path $Root 'data\eventlog_events.json'

$result = New-Object System.Collections.ArrayList
try {
    $cfgRaw = Get-Content -Raw -Encoding UTF8 $CfgPath | ConvertFrom-Json
    $ev = $cfgRaw.eventlog
    if (-not $ev -or -not $ev.targets) {
        throw "config has no eventlog.targets"
    }
    $hours = 26
    if ($ev.window_hours) { $hours = [int]$ev.window_hours + 2 }

    foreach ($t in $ev.targets) {
        $err = ''
        $events = New-Object System.Collections.ArrayList
        try {
            if (-not $t.host) { throw "target without host" }
            $since = (Get-Date).AddHours(-$hours)
            $cred = $null
            if ($t.user) {
                $secp = ConvertTo-SecureString $t.pwd -AsPlainText -Force
                $cred = New-Object System.Management.Automation.PSCredential($t.user, $secp)
            }
            foreach ($log in @('System','Application')) {
                $filter = @{ LogName = $log; Level = @(1,2); StartTime = $since }
                # Get-WinEvent -FilterHashtable（远程 DCOM；Get-EventLog 不支持 -Credential）。
                # ⚠ 每个查询独立 try/catch：无匹配事件会抛"找不到匹配"（不算错误），
                #   而连接/权限失败必须写 error —— edy 未加 Event Log Readers 组时
                #   权限不足曾表现为"空结果"，当时靠无级别筛选对照实验定性。
                try {
                    if ($cred) {
                        $rows = Get-WinEvent -ComputerName $t.host -Credential $cred -FilterHashtable $filter -MaxEvents 600 -ErrorAction Stop
                    } else {
                        $rows = Get-WinEvent -ComputerName $t.host -FilterHashtable $filter -MaxEvents 600 -ErrorAction Stop
                    }
                } catch {
                    $msg = $_.Exception.Message
                    if ($msg -notmatch 'NoEvents|No events were found|找不到任何与指定的选择条件匹配的事件') {
                        $err = ($log + ': ' + $msg)
                    }
                    continue
                }
                foreach ($e in $rows) {
                    $m = ''
                    if ($e.Message) { $m = ($e.Message -replace "`r?`n", ' ').Trim() }
                    if ($m.Length -gt 220) { $m = $m.Substring(0, 220) }
                    [void]$events.Add([pscustomobject]@{
                        log = $log
                        t = $e.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss')
                        p = $e.ProviderName
                        i = $e.Id
                        m = $m
                    })
                }
            }
        } catch {
            $err = $_.Exception.Message
        }
        [void]$result.Add([pscustomobject]@{
            name = $t.name
            host = $t.host
            at = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
            error = $err
            events = $events
        })
    }
} catch {
    [void]$result.Add([pscustomobject]@{
        name = ''; host = ''; at = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
        error = ('fetcher: ' + $_.Exception.Message); events = @()
    })
}

$dir = Split-Path -Parent $OutPath
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
$result | ConvertTo-Json -Depth 4 -Compress | Out-File -FilePath $OutPath -Encoding UTF8
