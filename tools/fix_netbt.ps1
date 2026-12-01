# fix_netbt.ps1 - stop NetBT 4321 (WORKGROUP :1d Master Browser name conflict) noise
# on exhibition player PCs. Run as Administrator.
#
# Root cause: several player PCs in 192.0.2.x share the WORKGROUP workgroup with
# "NetBIOS over TCP/IP" enabled, so they all try to register the <1D> Master Browser
# name. The winner rejects the others -> NetBT 4321 every ~5 minutes.
#
# Mode Browser (default, SAFE):
#   stop + disable the "Computer Browser" service and set MaintainServerList=No.
#   The PC stops registering the <1D> name. SMB/file shares/name resolution untouched.
# Mode Netbios (THOROUGH):
#   additionally disables NetBIOS over TCP/IP on every IP-enabled NIC.
#   Do NOT use if player software accesses shares like \\HOSTNAME\share.
#
# Usage (on the player PC, elevated PowerShell):
#   powershell -ExecutionPolicy Bypass -File .\fix_netbt.ps1 -Report        # read-only
#   powershell -ExecutionPolicy Bypass -File .\fix_netbt.ps1                # fix (safe)
#   powershell -ExecutionPolicy Bypass -File .\fix_netbt.ps1 -Mode Netbios  # thorough
#
# Remotely (needs a real admin account; the "edy" account is refused by WMI/DCOM):
#   .\fix_netbt.ps1 -ComputerName 192.0.2.20,192.0.2.9 -User '.\admin' -Password 'xxx'
#
# Result is written to data\_netbt_fix.json (stdout may be empty under some hosts).
# ASCII-only comments on purpose: PS 5.1 reads BOM-less .ps1 as ANSI.

param(
    [string[]]$ComputerName = @('localhost'),
    [ValidateSet('Browser', 'Netbios')]
    [string]$Mode = 'Browser',
    [switch]$Report,
    [string]$User,
    [string]$Password
)

$ErrorActionPreference = 'Continue'
$Root = $PSScriptRoot
if (-not $Root) { $Root = Split-Path -Parent $MyInvocation.MyCommand.Path }
if ((Split-Path -Leaf $Root) -eq 'tools') { $Root = Split-Path -Parent $Root }
$OutPath = Join-Path $Root 'data\_netbt_fix.json'

$out = New-Object System.Collections.ArrayList

$cred = $null
if ($User -and $Password) {
    $secp = ConvertTo-SecureString $Password -AsPlainText -Force
    $cred = New-Object System.Management.Automation.PSCredential($User, $secp)
}

foreach ($h in $ComputerName) {
    $wmi = @{}
    if ($h -and $h -ne 'localhost' -and $h -ne '203.0.113.1') {
        $wmi['ComputerName'] = $h
        if ($cred) { $wmi['Credential'] = $cred }
    }

    $rec = [ordered]@{ host = $h; mode = $Mode; report_only = [bool]$Report
        ok = $false; error = ''; steps = @(); netbios_names_after = @() }

    try {
        # --- 1. Computer Browser service -------------------------------------
        $svc = Get-WmiObject -Class Win32_Service -Filter "Name='Browser'" @wmi -ErrorAction Stop
        if ($svc) {
            $rec.steps += ([ordered]@{ step = 'browser.service'; before = ($svc.State + '/' + $svc.StartMode) })
            if (-not $Report) {
                if ($svc.State -eq 'Running') { [void]$svc.StopService() }
                if ($svc.StartMode -ne 'Disabled') { [void]$svc.ChangeStartMode('Disabled') }
                $svc = Get-WmiObject -Class Win32_Service -Filter "Name='Browser'" @wmi -ErrorAction SilentlyContinue
                $rec.steps += ([ordered]@{ step = 'browser.service'; after = ($svc.State + '/' + $svc.StartMode) })
            }
        } else {
            $rec.steps += ([ordered]@{ step = 'browser.service'; before = 'absent' })
        }

        # --- 2. MaintainServerList=No (do not campaign for Master Browser) ----
        $p = 'HKLM:\SYSTEM\CurrentControlSet\Services\Browser\Parameters'
        $cur = $null
        try { $cur = (Get-ItemProperty -Path $p -Name 'MaintainServerList' -ErrorAction SilentlyContinue).MaintainServerList } catch {}
        $rec.steps += ([ordered]@{ step = 'browser.MaintainServerList'; before = $cur })
        if (-not $Report) {
            try {
                if (-not (Test-Path $p)) { New-Item -Path $p -Force | Out-Null }
                Set-ItemProperty -Path $p -Name 'MaintainServerList' -Value 'No' -Type String -Force
                $rec.steps += ([ordered]@{ step = 'browser.MaintainServerList'; after = 'No' })
            } catch {
                $rec.steps += ([ordered]@{ step = 'browser.MaintainServerList'; after = ('FAILED: ' + $_.Exception.Message) })
            }
        }

        # --- 3. (Netbios mode) disable NetBIOS over TCP/IP --------------------
        if ($Mode -eq 'Netbios') {
            $nics = Get-WmiObject -Class Win32_NetworkAdapterConfiguration -Filter 'IPEnabled=True' @wmi -ErrorAction SilentlyContinue
            if ($nics) {
                foreach ($n in @($nics)) {
                    $before = $n.TcpipNetbiosOptions
                    if (-not $Report) { $rv = $n.SetTcpipNetbios(2) } else { $rv = $null }
                    $rec.steps += ([ordered]@{ step = 'netbt.nic'; nic = $n.Description
                        ip = @($n.IPAddress); before = $before; after = $(if ($Report) { '(report)' } else { $rv.ReturnValue }) })
                }
            }
        }

        # --- 4. verify: is <1D> still registered? ----------------------------
        if (-not $Report) {
            try {
                $names = & nbtstat -n 2>$null | Select-String -Pattern '1[Dd]\b|__MSBROWSE__'
                if ($names) { $rec.netbios_names_after = @($names | ForEach-Object { $_.Line.Trim() }) }
            } catch {}
        }

        $rec.ok = $true
    } catch {
        $rec.error = $_.Exception.Message
    }
    [void]$out.Add($rec)
}

$dir = Split-Path -Parent $OutPath
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
$out | ConvertTo-Json -Depth 6 | Out-File -FilePath $OutPath -Encoding UTF8
