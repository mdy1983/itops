# probe_netbt_evlog.ps1 - READ-ONLY: check NetBT/Browser events on both player PCs
# via Get-WinEvent -ComputerName (DCOM, works with the "edy" account) because WMI
# (root\cimv2) is refused for that account. Confirms both sides of the
# WORKGROUP :1d Master Browser conflict (192.0.2.20 vs 192.0.2.9).
# ASCII-only comments on purpose. Result: data\_netbt_probe2.json

$ErrorActionPreference = 'Continue'
$Root = $PSScriptRoot
if (-not $Root) { $Root = Split-Path -Parent $MyInvocation.MyCommand.Path }
if ((Split-Path -Leaf $Root) -eq 'tools') { $Root = Split-Path -Parent $Root }
$CfgPath = Join-Path $Root 'config.json'
$OutPath = Join-Path $Root 'data\_netbt_probe2.json'

$out = New-Object System.Collections.ArrayList

try {
    $cfg = Get-Content -Raw -Encoding UTF8 $CfgPath | ConvertFrom-Json
    $t0 = $cfg.eventlog.targets[0]
    $secp = ConvertTo-SecureString $t0.pwd -AsPlainText -Force
    $cred = New-Object System.Management.Automation.PSCredential($t0.user, $secp)

    foreach ($h in @('192.0.2.20', '192.0.2.9')) {
        $rec = [ordered]@{ host = $h; ok = $false; error = ''; netbt = 0; browser = 0
            samples = @(); other_top = @() }
        try {
            $rows = Get-WinEvent -ComputerName $h -Credential $cred -FilterHashtable @{
                LogName = 'System'; Level = @(1, 2, 3); StartTime = (Get-Date).AddHours(-24)
            } -MaxEvents 1500 -ErrorAction Stop
            $cnt = @{}
            foreach ($e in $rows) {
                if ($e.ProviderName -match 'NetBT|Browser') {
                    if ($e.ProviderName -match 'NetBT') { $rec.netbt++ } else { $rec.browser++ }
                    if ($rec.samples.Count -lt 6) {
                        $m = ''
                        if ($e.Message) { $m = ($e.Message -replace "`r?`n", ' ').Trim() }
                        if ($m.Length -gt 200) { $m = $m.Substring(0, 200) }
                        $rec.samples += ([ordered]@{
                            t = $e.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss')
                            p = $e.ProviderName; i = $e.Id; l = $e.LevelDisplayName; m = $m })
                    }
                }
                $k = [string]$e.ProviderName + '#' + [string]$e.Id
                if ($cnt.ContainsKey($k)) { $cnt[$k]++ } else { $cnt[$k] = 1 }
            }
            $rec.other_top = @($cnt.GetEnumerator() | Sort-Object -Property Value -Descending |
                Select-Object -First 12 | ForEach-Object { [ordered]@{ k = $_.Key; n = $_.Value } })
            $rec.ok = $true
        } catch {
            $rec.error = $_.Exception.Message
        }
        [void]$out.Add($rec)
    }
} catch {
    [void]$out.Add([ordered]@{ host = ''; ok = $false; error = ('probe: ' + $_.Exception.Message) })
}

$dir = Split-Path -Parent $OutPath
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
$out | ConvertTo-Json -Depth 5 | Out-File -FilePath $OutPath -Encoding UTF8
