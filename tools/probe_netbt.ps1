# probe_netbt.ps1 - READ-ONLY probe of NetBIOS / Computer Browser state on remote
# exhibition player PCs, to confirm the root cause of NetBT 4321 name conflicts
# (WORKGROUP :1d Master Browser contention).
# Uses WMI/DCOM (WinRM is not enabled on targets). ASCII-only comments on purpose:
# PowerShell 5.1 reads BOM-less .ps1 as ANSI and would garble non-ASCII.
# Output: data/_netbt_probe.json (read back with python - stdout may be empty).

$ErrorActionPreference = 'Continue'
$Root = $PSScriptRoot
if (-not $Root) { $Root = Split-Path -Parent $MyInvocation.MyCommand.Path }
if ((Split-Path -Leaf $Root) -eq 'tools') { $Root = Split-Path -Parent $Root }
$CfgPath = Join-Path $Root 'config.json'
$OutPath = Join-Path $Root 'data\_netbt_probe.json'

$out = New-Object System.Collections.ArrayList

function Get-RegValue($reg, $hive, $subkey, $name) {
    # returns $null when missing / unreadable
    try {
        switch ($reg.GetStringValue($hive, $subkey, $name).ReturnValue) {
            0 { return $reg.GetStringValue($hive, $subkey, $name).sValue }
        }
    } catch {}
    return $null
}
function Get-RegDword($reg, $hive, $subkey, $name) {
    try { return $reg.GetDWORDValue($hive, $subkey, $name).uValue } catch {}
    return $null
}

try {
    $cfg = Get-Content -Raw -Encoding UTF8 $CfgPath | ConvertFrom-Json
    $cred = $null
    if ($cfg.eventlog.targets -and $cfg.eventlog.targets[0].user) {
        $t0 = $cfg.eventlog.targets[0]
        $secp = ConvertTo-SecureString $t0.pwd -AsPlainText -Force
        $cred = New-Object System.Management.Automation.PSCredential($t0.user, $secp)
    }

    $hosts = @('192.0.2.20', '192.0.2.9')

    foreach ($h in $hosts) {
        $rec = [ordered]@{ host = $h; ok = $false; error = ''; computer = $null;
            workgroup = $null; adapters = @(); browser_service = $null;
            netbt_interfaces = @(); browser_params = $null; smb1 = $null; shares = @() }
        try {
            $cs = Get-WmiObject -Class Win32_ComputerSystem -ComputerName $h -Credential $cred -ErrorAction Stop
            $rec.computer = $cs.Name
            $rec.workgroup = if ($cs.Domain) { $cs.Domain } else { $cs.Workgroup }

            $nics = Get-WmiObject -Class Win32_NetworkAdapterConfiguration -ComputerName $h -Credential $cred -Filter 'IPEnabled=True' -ErrorAction SilentlyContinue
            if ($nics) {
                foreach ($n in @($nics)) {
                    $rec.adapters += ([ordered]@{
                        desc   = $n.Description
                        ip     = @($n.IPAddress)
                        netbios_option = $n.TcpipNetbiosOptions   # 0=DHCP 1=Enable 2=Disable
                        index  = $n.Index
                    })
                }
            }

            $svc = Get-WmiObject -Class Win32_Service -ComputerName $h -Credential $cred -Filter "Name='Browser'" -ErrorAction SilentlyContinue
            if ($svc) {
                $rec.browser_service = [ordered]@{ state = $svc.State; startmode = $svc.StartMode }
            }

            $reg = $null
            try {
                $reg = Get-WmiObject -List -Namespace 'root\default' -ComputerName $h -Credential $cred -ErrorAction Stop |
                       Where-Object { $_.Name -eq 'StdRegProv' }
            } catch {}
            if ($reg) {
                $HKLM = 2147483650
                $base = 'SYSTEM\CurrentControlSet\Services\NetBT\Parameters\Interfaces'
                $keys = @()
                try { $keys = @($reg.EnumKey($HKLM, $base).sNames) } catch {}
                foreach ($k in $keys) {
                    $rec.netbt_interfaces += ([ordered]@{
                        iface = $k
                        netbios_options = (Get-RegDword $reg $HKLM ($base + '\' + $k) 'NetbiosOptions')
                    })
                }
                $bp = 'SYSTEM\CurrentControlSet\Services\Browser\Parameters'
                $rec.browser_params = [ordered]@{
                    MaintainServerList = (Get-RegValue $reg $HKLM $bp 'MaintainServerList')
                    IsDomainMaster     = (Get-RegValue $reg $HKLM $bp 'IsDomainMaster')
                }
                $lp = 'SYSTEM\CurrentControlSet\Services\LanmanServer\Parameters'
                $rec.smb1 = (Get-RegDword $reg $HKLM $lp 'SMB1')
            } else {
                $rec.error = 'StdRegProv unavailable (Remote Registry service off?)'
            }

            $sh = Get-WmiObject -Class Win32_Share -ComputerName $h -Credential $cred -ErrorAction SilentlyContinue
            if ($sh) { foreach ($s in @($sh)) { $rec.shares += $s.Name } }

            $rec.ok = $true
        } catch {
            $rec.error = $_.Exception.Message
        }
        [void]$out.Add($rec)
    }
} catch {
    [void]$out.Add([ordered]@{ host = ''; ok = $false; error = ('probe: ' + $_.Exception.Message) })
}

$out | ConvertTo-Json -Depth 6 | Out-File -FilePath $OutPath -Encoding UTF8
